package com.example.uvcforwarder;

import android.content.Context;
import android.hardware.usb.UsbDevice;
import android.hardware.usb.UsbDeviceConnection;
import android.hardware.usb.UsbInterface;
import android.hardware.usb.UsbManager;
import android.provider.Settings;
import android.util.Log;

/** 释放 ISO 会话后，对 VideoStreaming 接口执行停流诊断。 */
public final class UvcPowerOff {

    private static final String TAG = "UVC_POWER";

    private static boolean resetProbeAttempted;

    private UvcPowerOff() {}

    /** 找 VideoStreaming 接口号（class=0x0E, subclass=0x02） */
    private static int findVsInterface(UsbDevice dev) {
        for (int i = 0; i < dev.getInterfaceCount(); i++) {
            UsbInterface itf = dev.getInterface(i);
            if (itf != null
                    && itf.getInterfaceClass() == UvcProto.USB_CLASS_VIDEO
                    && itf.getInterfaceSubclass() == UvcProto.VS_SUBCLASS_STREAMING) {
                return itf.getId();
            }
        }
        return -1;
    }

    /** 找 VideoStreaming 接口对象（class=0x0E, subclass=0x02） */
    private static UsbInterface findVsInterfaceObj(UsbDevice dev, int interfaceId) {
        for (int i = 0; i < dev.getInterfaceCount(); i++) {
            UsbInterface itf = dev.getInterface(i);
            if (itf != null && itf.getId() == interfaceId && itf.getAlternateSetting() == 0
                    && itf.getInterfaceClass() == UvcProto.USB_CLASS_VIDEO
                    && itf.getInterfaceSubclass() == UvcProto.VS_SUBCLASS_STREAMING) {
                return itf;
            }
        }
        return null;
    }

    /**
     * 默认保留旧版全零 commit，用全局诊断开关进行跳过命令的对照测试。
     *
     * @return 旧版 commit 完整传输，或跳过 commit 时成功回读 alt 0
     */
    public static boolean streamOff(Context ctx, UsbDevice dev) {
        if (ctx == null || dev == null) return false;
        int vsIface = findVsInterface(dev);
        if (vsIface < 0) {
            Log.i(TAG, dev.getDeviceName() + " 没有 VideoStreaming 接口，跳过 STREAM_OFF");
            return false;
        }
        UsbManager um = (UsbManager) ctx.getSystemService(Context.USB_SERVICE);
        if (um == null || !um.hasPermission(dev)) {
            Log.i(TAG, dev.getDeviceName() + " 无权限，跳过 STREAM_OFF");
            return false;
        }
        UsbDeviceConnection conn = null;
        try {
            conn = um.openDevice(dev);
            if (conn == null) {
                Log.w(TAG, dev.getDeviceName() + " 打开失败，跳过 STREAM_OFF");
                return false;
            }
            boolean skipCommit = Settings.Global.getInt(ctx.getContentResolver(),
                    "uvcforwarder_skip_zero_commit", 0) == 1;
            int committed = -1;
            if (skipCommit) {
                Log.i(TAG, dev.getDeviceName() + " STREAM_OFF diagnostic: skipping zero commit");
            } else {
                byte[] probe = new byte[UvcProto.PROBE_LEN];
                committed = conn.controlTransfer(
                        UvcProto.BMREQ_HOST_TO_DEV, UvcProto.REQ_SET_CUR,
                        UvcProto.SEL_VS_COMMIT_CONTROL, vsIface, probe, probe.length, 1000);
                Log.i(TAG, dev.getDeviceName() + " STREAM_OFF commit=" + committed
                        + " (iface " + vsIface + ")");
            }

            UsbInterface vs = findVsInterfaceObj(dev, vsIface);
            if (vs == null) {
                Log.w(TAG, "VideoStreaming alt 0 unavailable for interface " + vsIface);
                return committed == UvcProto.PROBE_LEN;
            }
            if (!conn.claimInterface(vs, true)) {
                Log.w(TAG, "VideoStreaming claim failed for interface " + vsIface);
                return committed == UvcProto.PROBE_LEN;
            }
            boolean confirmedAltZero;
            try {
                boolean selected = conn.setInterface(vs);
                byte[] current = new byte[1];
                int read = conn.controlTransfer(0x81, 0x0A, 0, vsIface, current, current.length, 500);
                int actualAlt = read == current.length ? current[0] & 0xFF : -1;
                Log.i(TAG, dev.getDeviceName() + " setInterface iface=" + vsIface
                        + " requestedAlt=" + vs.getAlternateSetting() + " success=" + selected
                        + " GET_INTERFACE=" + read + " actualAlt=" + actualAlt);
                logVideoPowerMode(conn, dev);
                confirmedAltZero = selected && actualAlt == 0;
            } finally {
                conn.releaseInterface(vs);
            }
            // 停止后一律软复位：实测只有复位才能让该相机真正停采（灯灭），
            // 复位后重新开始转发不需要重新授权。
            runResetOnStop(ctx, conn, dev);
            return skipCommit ? confirmedAltZero : committed == UvcProto.PROBE_LEN;
        } catch (Exception e) {
            Log.w(TAG, dev.getDeviceName() + " STREAM_OFF 异常: " + e);
            return false;
        } finally {
            if (conn != null) {
                try { conn.close(); } catch (Exception ignored) {}
            }
        }
    }

    /**
     * 停止后软复位：Quest 3S 实测只有复位才能让相机真正停止采集（灯灭），
     * 而且复位后重新开始转发不需要重新授权。
     * 开关：Settings.Global "uvcforwarder_usb_reset_on_stop"，默认 1（开）。
     */
    private static void runResetOnStop(Context ctx, UsbDeviceConnection conn, UsbDevice dev) {
        // Quest（Oculus/Meta）需要复位才能让相机真正停采（灯灭）；
        // Pico 4 Ultra（A9210）同样不支持 UVC VIDEO_POWER_MODE（GET_INFO=-1），
        // 也必须靠复位；普通 Pico 4 停流后会自己灭灯，不做复位。
        String mf = android.os.Build.MANUFACTURER == null
                ? "" : android.os.Build.MANUFACTURER.toLowerCase(java.util.Locale.US);
        String model = android.os.Build.MODEL == null
                ? "" : android.os.Build.MODEL.toUpperCase(java.util.Locale.US);
        boolean need = mf.contains("oculus") || mf.contains("meta")
                || (mf.contains("pico") && model.contains("A921"));
        Log.i(TAG, dev.getDeviceName() + " 复位判断: mf=" + mf + " model=" + model + " need=" + need);
        if (!need) {
            return;
        }
        int enabled;
        try {
            enabled = Settings.Global.getInt(ctx.getContentResolver(),
                    "uvcforwarder_usb_reset_on_stop", 1);
        } catch (Exception e) {
            enabled = 1;
        }
        if (enabled != 1) {
            Log.i(TAG, dev.getDeviceName() + " 软复位已关闭（设置项=0）");
            return;
        }
        if (!RawUsb.AVAILABLE) {
            Log.w(TAG, dev.getDeviceName() + " 软复位不可用：native 库未加载");
            return;
        }
        int result = RawUsb.nativeResetDevice(conn.getFileDescriptor());
        Log.i(TAG, dev.getDeviceName() + " USB reset result=" + result + " (negative errno)");
    }

    private static void logVideoPowerMode(UsbDeviceConnection conn, UsbDevice dev) {
        final int videoControlSubclass = 0x01;
        final int videoPowerModeControl = 0x0100;
        final int classInterfaceIn = 0xA1;
        final int getInfo = 0x86;
        final int getCur = 0x81;
        for (int i = 0; i < dev.getInterfaceCount(); i++) {
            UsbInterface itf = dev.getInterface(i);
            if (itf.getInterfaceClass() != UvcProto.USB_CLASS_VIDEO
                    || itf.getInterfaceSubclass() != videoControlSubclass
                    || itf.getAlternateSetting() != 0) {
                continue;
            }
            int id = itf.getId();
            boolean claimed = conn.claimInterface(itf, false);
            try {
                byte[] value = new byte[1];
                int infoResult = conn.controlTransfer(classInterfaceIn, getInfo,
                        videoPowerModeControl, id, value, value.length, 500);
                int info = infoResult == value.length ? value[0] & 0xFF : -1;
                int modeResult = (info >= 0 && (info & 0x01) != 0)
                        ? conn.controlTransfer(classInterfaceIn, getCur,
                                videoPowerModeControl, id, value, value.length, 500)
                        : -1;
                int mode = modeResult == value.length ? value[0] & 0xFF : -1;
                Log.i(TAG, dev.getDeviceName() + " VIDEO_POWER_MODE iface=" + id
                        + " claimed=" + claimed + " GET_INFO=" + infoResult
                        + " capabilities=" + info + " GET_CUR=" + modeResult + " mode=" + mode);
            } finally {
                if (claimed) conn.releaseInterface(itf);
            }
        }
    }
}
