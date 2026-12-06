# VRCForwarder · USB Camera Forwarding for VR

> **Discord — questions & feedback: <https://discord.gg/gZE22b6dG>** — drop by and report issues or share your setup.

Forward USB UVC camera feeds (eye tracking / face tracking modules, etc.) plugged into a VR standalone headset or Android phone to a PC over your local network, so desktop software such as Baballonia, ETVR, or PPFT-NEXT can consume the stream directly for VRChat face and eye tracking.

> Short overview for sharing: [中文](docs/INTRO.md) · [English](docs/INTRO.en.md) ｜ [中文 README](README.md)

## Features

**Headset / phone side (VRCForwarder)**

- Reads UVC cameras directly over USB Host, **auto-detecting both transports**: bulk (XIAO ESP32-S3 and similar custom modules) and standard driver-free ISO
- **Up to 6 cameras in parallel**, hot-plug recovery, each stream started/stopped independently
- **Automatic camera naming** (UVC descriptor name → USB product name → VID:PID fallback), same-model units can be told apart
- **Manual video format selection** (format × resolution × frame rate) with the **actually active** format shown — auto mode also reports which profile it picked (e.g. "Auto (MJPEG 640x480@120)")
- **Automatic discovery** of the PC receiver on the LAN — no IP typing
- **PC-side remote start/stop**; cameras follow VR screen-off and wake to reduce headset power draw
- UI language **follows the system**: Chinese / English / Japanese / Korean / Russian (others fall back to English)
- High-contrast orange card UI, tuned for reading inside a headset

**PC side (VRCReceiver)**

- **Multi-stream panels**, show/hide individually, desktop notification on new streams
- **Built-in MJPEG over HTTP bridge**: `http://127.0.0.1:8080/cam/<device>` — same format as the OpenIris firmware stream, compatible with the existing eye-tracking ecosystem
- **Optional OBS virtual camera output** (for software that only accepts UVC)
- **Steam Frame support**: remote install, remote start/stop, cameras follow system sleep
- Five UI languages; frame rate, scaling and ports configurable from the command line
- **Wizard-based installer** (custom install location, optional autostart) plus a portable zip

## Supported devices

**Every model listed below has been verified on real hardware; unlisted devices are welcome — please test and report back.**

| Device | OS | Status |
|---|---|---|
| **Pico 4 Ultra** | PICO OS 5 / Android 14 | ✅ Verified (ours) |
| **Quest 3 / 3S** | Horizon OS / Android 14 | ✅ Verified (ours; Quest 3S used in testing) |
| **Pico 4** | Android 10 / PICO OS 5.13.7 | ✅ Verified (ours) — OV9281: MJPEG 640×480@120, 100–121 fps; GC0308 and our XIAO modules also work |
| **Pico 4 Pro** | PICO OS 4 / Android 10 | ✅ Verified by users |
| **Quest 2** | Horizon OS | ✅ Verified by users |
| Other Android phones / tablets | Android 9+ | ❓ Not tested |

### Pico 4 (Android 10) — ✅ verified by us

We bought a Pico 4 (`A8110 / Phoenix`, **Android 10 / SDK 29, PICO OS 5.13.7**) and tested it end to end:

- Standard driver-free UVC camera (OV9281, `0C45:636D`) enumerates fully — video control interface plus video streaming interface with several alternate settings and an ISO endpoint
- Capability parsing, auto profile selection and streaming all work; frame rate matches the Quest 3S baseline: **MJPEG 640×480@120, measured 100–121 fps**
- Installation is unobstructed (`minSdk 28` ≤ Android 10)

**Conclusion: all three camera types we tested work on Pico 4 (Android 10)** — including the ones where the system refuses to expose any interface.

> ⚠️ **Background: the Android 10 enumeration layer fails on some composite descriptors.**
> AOSP's `UsbDescriptorParser` throws and aborts parsing on such descriptors, which leaves the app with **zero interfaces**.
> This app has worked around that platform bug since v0.0.7 / v0.0.10 (it parses the raw configuration descriptor itself and claims interfaces via reflection, while streaming goes through the native UVC stack). Measured results:
>
> | Camera | Result on Pico 4 (Android 10) |
> |---|---|
> | OV9281 driver-free (`0C45:636D`) | ✅ full enumeration, **MJPEG 640×480@120, 100–121 fps** |
> | GC0308 module (`0581:0B20`, composite with microphone) | ✅ works, **MJPEG 25 fps** stable |
> | Our XIAO / OpenIris hardware (CDC + UVC composite) | ✅ works via raw-descriptor fallback + BULK streaming |
>
> These cameras also tend to enumerate the CDC serial part first — the UVC interface appears a few seconds later after re-enumeration. Since v0.0.12 the UI no longer labels them as unusable.
>
> Android 10 additionally gates UVC devices behind a `CAMERA` runtime permission for apps with `targetSdk >= 28`; this app targets **27** and requests the permission anyway.

## Requirements

| Item | Requirement |
|---|---|
| Headset / phone OS | **Android 9 or newer** (`minSdk 28`); Android 14 verified, Android 10–13 not tested |
| Network | Same LAN as the PC (Wi-Fi or wired; wired or 5 GHz Wi-Fi recommended for multiple streams) |
| USB | USB Host (OTG) support; an **externally powered USB hub** is recommended for multiple cameras |
| PC | Windows 10 / 11 64-bit |

## Download & installation

**Download**: <https://github.com/solidemoji/VRCForwarder/releases>

### 1. Android (APK sideload)

Download `VRCForwarder-*.apk` from Releases. **This app is not published in any store — sideload only.** Enable developer mode on the device (Pico: PICO apps / Quest: Meta Horizon → device settings), then turn on **USB debugging**.

| Device | Recommended method |
|---|---|
| **Pico 4 Ultra** | Connect via USB, copy the APK to the headset root, tap it in the headset file manager |
| **Quest 3 / 3S** | Use [SideQuest](https://sidequestvr.com/) or plain `adb` sideload |
| **Other Android devices** | `adb install -r VRCForwarder-*.apk`, or copy to the device and tap it |

> Release builds explicitly set `android:testOnly="false"`. If you hit `INSTALL_FAILED_TEST_ONLY`, you have a debug build — install with `-t`.

**Quest (Horizon OS) notes**

1. Quest requires the extra system permission `horizonos.permission.USB_CAMERA` — **tap "Allow"** the first time you press "Start forwarding". If the dialog does not appear or was denied, enable it under **Settings → Apps → VRCForwarder → Permissions**
2. That permission is not allowed in Horizon OS store review, so this app **can only be sideloaded on Quest** (that is also the reason it works). Pico and Android phones have no such restriction
3. Inserting a USB video device on Quest may raise a system dialog ("open with…" or a virtual-screen picker). You can **tap "Don't allow"** or simply dismiss it — it is triggered by Horizon OS itself and the app cannot suppress it

### 2. PC side

| Method | Description |
|---|---|
| **Installer (recommended)** | `VRCReceiver-Setup-x.y.z.exe` — wizard, **custom install path**, optional desktop shortcut and autostart, no Python needed |
| **Portable** | `VRCReceiver-win64.zip` — unzip and run `VRCReceiver.exe` (it needs the adjacent `_internal` folder, so **unzip the whole folder**) |
| **From source** | `cd pc && pip install pyside6 numpy && python vrc_receiver.py` (optionally `pyvirtualcam`) |

### 3. Usage

1. Plug the UVC camera into the headset / phone (use a powered hub for multiple cameras)
2. Open the app, enter the PC's LAN IP (or press "Auto discover"), press "Start forwarding" and allow USB access
3. Stream panels appear on the PC — copy the stream URL from the panel and paste it into your desktop software

## PC command-line options

```
VRCReceiver.exe                       # defaults are fine
  --port 5000                         # receive port
  --lang zh|en|ja|ko|ru               # UI language (default: system)
  --mjpeg-port 8080                   # MJPEG bridge port (0 = disabled)
  --mjpeg-fps 60                      # bridge output frame rate
  --mjpeg-max-width 0                 # bridge output scaling width (0 = original)
  --display-fps 60                    # UI display frame rate (0 = unlimited)
  --vcam off|auto|<n>                 # output to OBS virtual camera (off by default)
  --help                              # all options (shown in a dialog under the GUI)
```

## Building from source

**Android** (Android SDK + JDK 17+):

```bash
cd android
./gradlew assembleRelease        # output: app/build/outputs/apk/release/app-release.apk
```

> The repository does not contain signing keys: a plain build uses the debug signature (fine for testing).
> For a release build, copy `keystore.properties.example` to `keystore.properties` and fill in your keystore.

**PC executable**:

```bash
cd pc
pip install pyinstaller pillow pyside6 numpy
pyinstaller VRCReceiver.spec --noconfirm --clean
# output: dist/VRCReceiver/VRCReceiver.exe
```

## Third-party libraries

**Android**

| Library | Purpose | License |
|---|---|---|
| [AndroidX AppCompat / Activity / ConstraintLayout](https://developer.android.com/jetpack/androidx) | Compatibility and UI basics | Apache-2.0 |
| [Material Components](https://github.com/material-components/material-components-android) | Theme and widgets | Apache-2.0 |
| [AndroidUSBCamera](https://github.com/jiangdongguo/AndroidUSBCamera) 2.3.4 | Driver-free UVC (ISO) capture | Apache-2.0 |
| [saki4510t/UVCCamera](https://github.com/saki4510t/UVCCamera) | UVC core (bundled by the above) | Apache-2.0 |
| [saki4510t/libcommon](https://github.com/saki4510t/libcommon) 4.1.1 | UVCCamera runtime dependency | Apache-2.0 |

> ⚠️ `com.serenegiant:common` must not be excluded, otherwise `NoClassDefFoundError` at runtime.

**PC**

| Library | Purpose | License |
|---|---|---|
| [PySide6 (Qt for Python)](https://www.qt.io/qt-for-python) | GUI | LGPL-3.0 / commercial |
| [NumPy](https://numpy.org/) | Array math | BSD-3-Clause |
| [Pillow](https://python-pillow.org/) | Lightweight image codec (packaged build) | MIT-CMU |
| [OpenCV (opencv-python)](https://github.com/opencv/opencv-python) | Image codec (**dev only**; replaced by Pillow via `cv2_shim.py` when packaged) | Apache-2.0 |
| [pyvirtualcam](https://github.com/letmaik/pyvirtualcam) | Optional OBS virtual camera output | GPL-2.0 |

> **PySide6 (Qt)** is used under LGPL-3.0 (dynamic linking, no Qt source modifications). Keep Qt's license notice and the LGPL text when redistributing.

**Protocol reference**: the UDP stream protocol and MJPEG bridge output follow the StreamServer implementation of the [OpenIris](https://github.com/loopier/OpenIris) firmware, for compatibility with the existing eye-tracking ecosystem.

## License

**MIT License** — free to use, modify and redistribute, **including commercial use**.

**The only requirement**: keep the original copyright notice and attribution.

See [LICENSE](LICENSE).

> Bundled third-party libraries keep their own licenses: **pyvirtualcam is GPL-2.0**, **PySide6/Qt is LGPL-3.0**, and AndroidUSBCamera / UVCCamera / libcommon are Apache-2.0.

## Feedback

This is a personal DIY project with **limited device coverage**. Reach us on
[Discord](https://discord.gg/gZE22b6dG) or via [Issues](../../issues):

- Results on untested devices (works / does not work + OS version)
- Camera models and usable profiles (resolution / frame rate)
- Bugs and suggestions

## Credits

- [saki4510t](https://github.com/saki4510t) — UVCCamera / libcommon
- [jiangdongguo](https://github.com/jiangdongguo) — AndroidUSBCamera
- [OpenIris](https://github.com/loopier/OpenIris) — stream protocol and ecosystem reference

---

*Personal DIY project; not affiliated with or endorsed by the projects above.*
