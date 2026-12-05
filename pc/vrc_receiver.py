# -*- coding: utf-8 -*-
"""
VRCReceiver 接收端 — 多路 UVC 推流桌面接收客户端（PySide6 UI）

配合 Android 端 VRCForwarder App 使用：
  - 监听 UDP 5000，按 stream-id 分离多路摄像头流（复用 vrc_protocol.py 的协议/重组逻辑）
  - 每路一个画面面板，可手动开关显示
  - 检测到新推流时弹出系统通知提示
  - 响应 Android「自动搜索」(UDP 5001) —— 由 receiver.py 的 beacon_loop 守护线程提供
  - 内置 MJPEG over HTTP 桥（默认 8080），供 Baballonia/OBS 等桌面软件拉流

用法:
  python vrc_receiver.py [--port 5000] [--lang zh/en/ja/ko/ru]
  （需要 pip install pyside6；虚拟摄像头另需 pip install pyvirtualcam）
"""
import argparse
import json
import os
import socket
import struct
import subprocess
import sys
import tempfile
import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

import numpy as np
# 图像处理：优先用完整 opencv（开发环境），不可用时回退到轻量 shim（打包环境，
# 体积从 98MB 降到 ~5MB）——两者 API 调用方式一致
try:
    import cv2
except ImportError:
    import cv2_shim as cv2

# Windows 默认定时器粒度 15.6ms，会让 60fps(16.7ms) 的 sleep 节流抖动成
# 15.6/31.2ms 交替 → 视觉像 30fps 卡顿。提高到 1ms 精度。
if os.name == "nt":
    try:
        import ctypes
        ctypes.windll.winmm.timeBeginPeriod(1)
    except Exception:
        pass

from PySide6.QtCore import Qt, QThread, QTimer, QProcess, Signal
from PySide6.QtGui import QAction, QColor, QImage, QPainter, QPalette, QPixmap
from PySide6.QtWidgets import (
    QApplication, QMainWindow, QWidget, QLabel, QVBoxLayout, QHBoxLayout,
    QPushButton, QScrollArea, QGridLayout, QSystemTrayIcon, QMenu,
    QStyle, QFrame, QLineEdit, QMessageBox, QPlainTextEdit, QTabWidget, QComboBox,
)

import vrc_protocol as receiver  # 复用: MAGIC/HEADER_LEN/Reassembler/beacon_loop/local_ip 等
import i18n      # 多语言(跟随系统语言, 支持 zh/en/ja/ko/ru, 其它回退英语)
from i18n import t

MAX_STREAMS = receiver.MAX_STREAMS

# ★★ 版本号单一口径：界面上会显示（标题栏 / 状态栏常驻 / 中央提示），
#    打包脚本 read_version 会从这里读出来生成安装包版本 —— 不要在多处手改。
APP_VERSION = "0.3.7"


def force_dark(app):
    """固定深色外观。

    本程序 UI 是按深色设计的（大量硬编码深色背景 + 浅色文字）。
    跟随系统时，一旦系统是浅色模式，Qt 会把对话框/下拉/滚动条等控件
    染成浅色，与硬编码深色背景混在一起 → 配色错乱（用户实测报障）。
    这里直接固定深色，不再跟随系统主题。
    """
    try:                                     # Qt ≥ 6.5：直接声明用深色方案
        app.styleHints().setColorScheme(Qt.ColorScheme.Dark)
    except Exception:
        pass
    try:
        app.setStyle("Fusion")
    except Exception:
        pass
    pal = QPalette()
    BG, CARD, FG, DIM = (QColor("#141416"), QColor("#1b1b1f"),
                         QColor("#e8e8e8"), QColor("#7a7a7a"))
    ACC = QColor("#ff7a00")
    for role, col in ((QPalette.Window, BG), (QPalette.WindowText, FG),
                      (QPalette.Base, CARD), (QPalette.AlternateBase, QColor("#202024")),
                      (QPalette.ToolTipBase, CARD), (QPalette.ToolTipText, FG),
                      (QPalette.Text, FG), (QPalette.Button, CARD),
                      (QPalette.ButtonText, FG), (QPalette.BrightText, ACC),
                      (QPalette.Link, ACC), (QPalette.Highlight, ACC),
                      (QPalette.HighlightedText, QColor("#1a1a1a")),
                      (QPalette.PlaceholderText, DIM)):
        pal.setColor(role, col)
    for role in (QPalette.Text, QPalette.ButtonText, QPalette.WindowText):
        pal.setColor(QPalette.Disabled, role, DIM)
    app.setPalette(pal)


# =====================================================================
#  用户设置（目前只有语言）：%LOCALAPPDATA%\VRCReceiver\settings.json
# =====================================================================
SETTINGS_PATH = os.path.join(
    os.environ.get("LOCALAPPDATA", os.path.expanduser("~")),
    "VRCReceiver", "settings.json")


def load_settings() -> dict:
    try:
        with open(SETTINGS_PATH, encoding="utf-8") as f:
            d = json.load(f)
            return d if isinstance(d, dict) else {}
    except Exception:
        return {}


def save_settings(d: dict):
    try:
        os.makedirs(os.path.dirname(SETTINGS_PATH), exist_ok=True)
        with open(SETTINGS_PATH, "w", encoding="utf-8") as f:
            json.dump(d, f, ensure_ascii=False, indent=2)
    except Exception:
        pass


# =====================================================================
#  防火墙自检 / 一键修复（Windows）
#  背景：客户机上「App 搜不到 + 手输 IP 也连不上 + 接收端一包没收到」，
#        根因几乎都是入站 UDP 没被放行（安装时选了「仅为我安装」→ 规则一条都没加）。
#        这里在启动时自检，缺失就在界面上明确提示，并可一键提权修复。
# =====================================================================
FW_UDP_RULE = "VRCReceiver UDP 5000-5020"
FW_TCP_RULE = "VRCReceiver TCP 8080-8090"
FW_LEGACY = ("VRCReceiver UDP 5000", "VRCReceiver MJPEG TCP 8080")


def _nowindow():
    return 0x08000000 if os.name == "nt" else 0


def _netsh_path():
    return os.path.join(os.environ.get("SystemRoot", r"C:\Windows"),
                        "System32", "netsh.exe")


def _run_quiet(cmd, timeout=8):
    try:
        p = subprocess.run(cmd, capture_output=True, timeout=timeout,
                           creationflags=_nowindow())
        out = (p.stdout or b"").decode("mbcs", "ignore")
        err = (p.stderr or b"").decode("mbcs", "ignore")
        return p.returncode, out, err
    except Exception as e:
        return -1, "", str(e)


def firewall_check():
    """返回 (是否OK, 原因代码, 附加信息)；原因代码: ok / missing / block / error"""
    if os.name != "nt":
        return True, "ok", ""
    netsh = _netsh_path()
    missing = []
    for name in (FW_UDP_RULE, FW_TCP_RULE):
        rc, out, err = _run_quiet([netsh, "advfirewall", "firewall",
                                   "show", "rule", "name=" + name])
        if rc != 0:
            missing.append(name)
    # 阻止规则优先级高于放行规则 —— 必须单独查（管理员装也一样中招）
    block = ""
    rc, out, err = _run_quiet([
        "powershell", "-NoProfile", "-Command",
        "Get-NetFirewallRule -Enabled True -Direction Inbound -Action Block | "
        "Where-Object { $_.DisplayName -like '*VRC*' } | "
        "Select-Object -First 1 -ExpandProperty DisplayName"])
    if rc == 0 and out.strip():
        block = out.strip().splitlines()[0]
    if block:
        return False, "block", block
    if missing:
        return False, "missing", ", ".join(missing)
    return True, "ok", ""


def firewall_fix(timeout=30):
    """弹一次 UAC，把放行规则加上（幂等）。返回是否真的修好了。"""
    if os.name != "nt":
        return True
    netsh = _netsh_path()
    cmds = []
    for name in (FW_UDP_RULE, FW_TCP_RULE) + FW_LEGACY:
        cmds.append(f'"{netsh}" advfirewall firewall delete rule name="{name}"')
    cmds.append(f'"{netsh}" advfirewall firewall add rule name="{FW_UDP_RULE}" '
                f'dir=in action=allow protocol=UDP localport=5000-5020 profile=any')
    cmds.append(f'"{netsh}" advfirewall firewall add rule name="{FW_TCP_RULE}" '
                f'dir=in action=allow protocol=TCP localport=8080-8090 profile=any')
    bat = os.path.join(tempfile.gettempdir(), "vrc_fix_firewall.bat")
    try:
        with open(bat, "w", encoding="ascii", errors="ignore") as f:
            f.write("@echo off\r\n")
            for c in cmds:
                f.write(c + "\r\n")
        import ctypes
        rc = ctypes.windll.shell32.ShellExecuteW(
            None, "runas", "cmd.exe", '/c "%s"' % bat, None, 0)
        if int(rc) <= 32:        # 用户取消了 UAC
            return False
        t0 = time.time()
        while time.time() - t0 < timeout:
            ok, reason, _info = firewall_check()
            if ok:
                return True
            time.sleep(0.8)
    except Exception:
        return False
    return False


def _candidate_ports(want, span=10):
    """生成候选 UDP 视频端口：先要的那个，再顺延（跳过所有应答口候选）。"""
    skip = set(receiver.BEACON_PORT_CANDIDATES)
    out = [want]
    p = want + 1
    while len(out) < span:
        if p not in skip:
            out.append(p)
        p += 1
    return out


# =====================================================================
# 接收线程: UDP 收包 + 按流重组 + 统计（解码/显示留在主线程）
# =====================================================================
class StreamWorker(QThread):
    frame_ready = Signal(int, bytes)          # sid, jpeg
    new_stream = Signal(int)                  # 首次收到某 sid 的帧
    stream_specs = Signal(int, list, dict)    # sid, 支持的规格组合, 当前规格
    meta_ready = Signal(int, str, str, str)   # sid, name, kind, key(稳定设备key)
    stats_ready = Signal(int, str)            # sid, 统计文本
    log_line = Signal(str)                    # 界面日志

    def __init__(self, port, parent=None):
        super().__init__(parent)
        self.port = port
        self._stop = False
        self._reasm = {}     # sid -> Reassembler
        self._seq = {}       # sid -> last_seq
        self._st = {}        # sid -> dict(stats 计数)
        self._t0 = {}        # sid -> time
        self._last_bytes = {}  # sid -> 字节计数
        self._announced = set()
        self.last_addr = {}          # sid -> (ip, port) 发送方地址
        # 最新完整帧缓存（供 MJPEG 桥/其它消费方读取）
        self.latest = {}     # sid -> jpeg bytes
        self.latest_seq = {}  # sid -> 序号(消费方判断新帧)
        self.latest_lock = threading.Lock()
        # 元数据: 设备名与稳定 key(sid 会漂移, key=VID:PID+序列号恒定)
        self.meta_name = {}  # sid -> name
        self.meta_key = {}   # sid -> key
        self.sid_by_key = {}  # key -> sid(最新)

    def get_latest_frame(self, sid):
        """线程安全读取某路最新完整帧; 返回 (seq, bytes) 或 None"""
        with self.latest_lock:
            seq = self.latest_seq.get(sid, -1)
            if seq < 0:
                return None
            return seq, self.latest[sid]

    def stop(self):
        self._stop = True

    def run(self):
        sock = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
        # ★ 关键：高帧率 MJPEG 一帧约 80KB（≈68 个分片），系统默认 64KB 接收缓冲
        #   装不下一帧，必然丢片 → 永远拼不出完整画面。这里主动放大。
        try:
            want_buf = 8 << 20
            sock.setsockopt(socket.SOL_SOCKET, socket.SO_RCVBUF, want_buf)
            got_buf = sock.getsockopt(socket.SOL_SOCKET, socket.SO_RCVBUF)
            self.log_line.emit(f"UDP 接收缓冲: {got_buf//1024} KB")
        except Exception as e:
            self.log_line.emit(f"设置接收缓冲失败: {e}")
        # 注意: 不用 SO_REUSEADDR —— Windows 上它允许同端口双 bind，
        # 新实例 bind "成功"但旧实例劫持全部包(极难排查)；端口被占应明确报错
        # ★★ 但**不能就此放弃**：很多机器上 5000 被系统/其它软件占用（用户实测报
        #    "端口 5000 绑定失败"），此时完全没有画面。改为自动顺延到下一个空闲端口，
        #    并通过「自动搜索」应答把**实际端口**告诉 App（App 侧已支持读取）。
        want = self.port
        last_err = None
        bound = False
        for cand in _candidate_ports(want):
            try:
                sock.bind(("0.0.0.0", cand))
                self.port = cand          # ★ 实际端口（beacon 应答会带走它）
                bound = True
                break
            except OSError as e:
                last_err = e
        if not bound:
            self.log_line.emit(t("port_bind_fail", port=want, err=last_err))
            return
        if self.port != want:
            self.log_line.emit(t("port_shifted", want=want, got=self.port))
        self.log_line.emit(t("listening_udp", port=self.port))

        while not self._stop:
            # 周期统计：独立于收帧（帧已停止的流也照常出统计）
            now = time.time()
            for sid in list(self._t0.keys()):
                st = self._st[sid]
                if st["frames"] > 0 and now - self._t0[sid] >= 1.0:
                    dt = now - self._t0[sid]
                    fps = st["frames"] / dt
                    mbps = st["bytes"] * 8 / dt / 1e6
                    self.stats_ready.emit(sid, t("stats_line", fps=f"{fps:.0f}",
                                                 mbps=f"{mbps:.2f}",
                                                 late=st["dup"], bad=st["bad"]))
                    st["frames"] = st["dup"] = st["bad"] = st["bytes"] = 0
                    self._t0[sid] = now
            try:
                data, addr = sock.recvfrom(receiver.PAYLOAD_MAX + receiver.HEADER_LEN + 16)
            except socket.timeout:
                continue
            except ConnectionResetError:
                # Windows UDP 坑: 收到 ICMP port-unreachable 后 recvfrom 抛 10054，
                # 属可忽略噪声，绝不能 break（否则接收线程静默死亡）
                continue
            except OSError:
                # 休眠/发送端停流时 Windows 可能回 ICMP 不可达，绝不能 break：
                # 接收线程一旦退出就再也接不到流（休眠唤醒后无画面的根因）
                if getattr(self, "_closing", False):
                    break
                time.sleep(0.05)
                continue
            if len(data) < receiver.HEADER_LEN or data[:2] != receiver.MAGIC:
                continue
            sid = data[2]
            seq, fidx, fcnt = struct.unpack_from("<IHH", data, 3)
            payload = data[receiver.HEADER_LEN:]
            if sid == 255:
                # 元数据控制包（sid=255, 无重组）: {"sid":N,"name":"...","kind":"...","key":"..."}
                try:
                    m = json.loads(payload.decode("utf-8", "replace"))
                    msid = int(m.get("sid", -1))
                    if msid >= 0:
                        # 元数据包只在新会话开始时发 → 重置该路重组状态，
                        # 否则发送端重启后序号从 0 开始会被当成旧包全丢
                        self._reasm.pop(msid, None)
                        self._seq[msid] = -1
                        self._st[msid] = {"frames": 0, "dup": 0, "bad": 0, "bytes": 0}
                        if msid not in self._announced:
                            self._announced.add(msid)
                            self.new_stream.emit(msid)
                        self.meta_name[msid] = str(m.get("name", ""))
                        k = str(m.get("key", ""))
                        if k:
                            self.meta_key[msid] = k
                            self.sid_by_key[k] = msid
                        if isinstance(m.get("specs"), list):
                            self.stream_specs.emit(msid, m["specs"], m.get("cur") or {})
                        self.meta_ready.emit(msid, self.meta_name.get(msid, ""),
                                             str(m.get("kind", "")), k)
                except Exception:
                    pass
                continue
            if sid >= MAX_STREAMS:
                continue
            if addr and self.last_addr.get(sid) != addr:
                self.last_addr[sid] = addr

            if sid not in self._reasm:
                self._reasm[sid] = receiver.Reassembler()
                self._seq[sid] = -1
                self._st[sid] = {"frames": 0, "dup": 0, "bad": 0, "bytes": 0}
                self._t0[sid] = time.time()
            if sid not in self._announced:
                self._announced.add(sid)
                self.new_stream.emit(sid)

            st = self._st[sid]
            last = self._seq[sid]
            if last >= 0:
                if last - seq > 1000:      # 序号大幅回退 = 发送端重启（休眠唤醒等）
                    self._reasm[sid].reset()
                    st["frames"] = st["dup"] = st["bad"] = 0
                    last = -1
                if last >= 0 and seq < last and (last - seq) < 1000:
                    st["dup"] += 1
                    continue
                if last >= 0 and seq > last + 1000:      # 发送端重启
                    self._reasm[sid].reset()
            jpeg = self._reasm[sid].push(seq, fidx, fcnt, payload)
            if os.environ.get("VRC_DEBUG_UDP"):
                print(f"[udp] sid={sid} seq={seq} fidx={fidx}/{fcnt} len={len(payload)} -> {0 if jpeg is None else len(jpeg)}", flush=True)
            if jpeg is None:
                continue
            self._seq[sid] = seq
            st["frames"] += 1
            st["bytes"] += len(jpeg)
            with self.latest_lock:
                self.latest[sid] = jpeg
                self.latest_seq[sid] = seq
            self.frame_ready.emit(sid, jpeg)
        sock.close()
        self.log_line.emit(t("recv_thread_exit"))


# =====================================================================
# 等比画面视图: paintEvent 里按原图宽高比绘制(居中+黑边)，不拉伸变形
#   - 无逐帧 CPU 缩放(解码仍走原链路)，绘制开销与 setScaledContents 相当
# =====================================================================
class CameraView(QWidget):
    def __init__(self, parent=None):
        super().__init__(parent)
        self._pix = None
        self._placeholder = t("waiting_frame")
        self.setMinimumSize(320, 200)
        self.setStyleSheet("background:#111; color:#888;")

    def set_image(self, img):
        """主线程调用: 存入 QImage 并触发重绘"""
        pm = QPixmap.fromImage(img)
        if pm.isNull():
            return
        self._pix = pm
        self._placeholder = None
        self.update()

    def clear_image(self):
        self._pix = None
        self._placeholder = t("waiting_frame")
        self.update()

    def has_image(self):
        return self._pix is not None and not self._pix.isNull()

    def set_placeholder(self, text):
        self._placeholder = text
        self.update()

    def paintEvent(self, ev):
        p = QPainter(self)
        p.fillRect(self.rect(), QColor("#111111"))
        if self._pix is not None and not self._pix.isNull():
            pr = self._pix.rect()
            wr = self.rect()
            if pr.width() > 0 and pr.height() > 0 and wr.width() > 0 and wr.height() > 0:
                # 等比缩放到窗口内(不拉伸变形)
                scale = min(wr.width() / pr.width(), wr.height() / pr.height())
                tw = max(1, int(pr.width() * scale))
                th = max(1, int(pr.height() * scale))
                tx = (wr.width() - tw) // 2
                ty = (wr.height() - th) // 2
                p.setRenderHint(QPainter.SmoothPixmapTransform, False)
                p.drawPixmap(tx, ty, tw, th, self._pix)
        elif self._placeholder:
            p.setPen(QColor("#888888"))
            p.drawText(self.rect(), Qt.AlignCenter, self._placeholder)
        p.end()


# =====================================================================
# 单路画面面板: 标题 + 画面 + 开关 + 统计
# =====================================================================
class CameraPanel(QFrame):
    spec_changed = Signal(int, dict)      # sid, {w,h,fps,fmt}
    remote_cmd = Signal(int, str)         # sid, start|stop

    def __init__(self, sid, display_fps=60, url=None, parent=None):
        super().__init__(parent)
        self.sid = sid
        self._enabled = True
        self._last_ui = 0.0
        # UI 显示限帧：默认 60fps；display_fps<=0 表示不限（全速显示）
        self._min_interval = (1.0 / display_fps) if display_fps and display_fps > 0 else 0.0

        self.setFrameStyle(QFrame.StyledPanel | QFrame.Raised)
        lay = QVBoxLayout(self)
        lay.setContentsMargins(6, 6, 6, 6)

        # 标题行: Cam N [状态]  [开关按钮]
        head = QHBoxLayout()
        self.title = QLabel(t("cam_label", sid=sid))
        f = self.title.font()
        f.setBold(True)
        self.title.setFont(f)
        # 深底白字标题：用 QPalette(原生渲染路径)而非 QSS，
        # 抗 Windows 高对比/深色主题强制覆盖
        pal = self.title.palette()
        pal.setColor(QPalette.Window, QColor("#3a3a4a"))
        pal.setColor(QPalette.WindowText, QColor("#ffffff"))
        pal.setColor(QPalette.Text, QColor("#ffffff"))
        self.title.setPalette(pal)
        self.title.setAutoFillBackground(True)
        self.title.setStyleSheet("padding:3px 8px; font-weight:bold;")
        head.addWidget(self.title)
        head.addStretch(1)
        self.btn = QPushButton(t("btn_close_view"))
        self.btn.setFixedWidth(88)
        self.btn.clicked.connect(self.toggle)
        head.addWidget(self.btn)
        lay.addLayout(head)

        # 相机规格（真实设备是离散组合，只能从设备上报的组合里选）
        spec_row = QHBoxLayout()
        self.cmbSpec = QComboBox()
        self.cmbSpec.setMinimumWidth(190)
        self._specs = []
        self.cmbSpec.blockSignals(True)
        self.cmbSpec.addItem(t("spec_wait"))
        self.cmbSpec.setEnabled(False)
        self.cmbSpec.blockSignals(False)
        spec_row.addWidget(self.cmbSpec)
        self.btnStart = QPushButton(t("btn_remote_start"))
        self.btnStop = QPushButton(t("btn_remote_stop"))
        for b in (self.btnStart, self.btnStop):
            b.setFixedWidth(62)
            spec_row.addWidget(b)
        self.btnStart.clicked.connect(lambda: self.remote_cmd.emit(self.sid, "start"))
        self.btnStop.clicked.connect(lambda: self.remote_cmd.emit(self.sid, "stop"))
        self.set_running(False)
        spec_row.addStretch(1)
        lay.addLayout(spec_row)
        self.cmbSpec.currentIndexChanged.connect(self._emit_spec)

        # 画面(自绘等比视图: 不拉伸变形，绘制开销同 setScaledContents)
        self.view = CameraView()
        lay.addWidget(self.view, 1)

        # 统计行
        self.stats = QLabel("")
        self.stats.setStyleSheet("color:#666;")
        lay.addWidget(self.stats)

        # 本地拉流地址（可复制）
        if url:
            url_row = QHBoxLayout()
            # 显式固定配色(浅底深字+边框)，避免受全局 palette/主题影响看不清
            qss = ("QLineEdit{font-size:11px; background:#ffffff; color:#111111;"
                   " border:1px solid #b0b0b0; border-radius:3px; padding:2px 6px;}"
                   "QLineEdit:focus{border:1px solid #ff7a1a;}")
            self.urlEdit = QLineEdit(url)
            self.urlEdit.setReadOnly(True)
            self.urlEdit.setCursorPosition(0)
            self.urlEdit.setStyleSheet(qss)
            url_row.addWidget(self.urlEdit, 1)
            btnCopy = QPushButton(t("btn_copy"))
            btnCopy.setFixedWidth(52)
            btnCopy.setStyleSheet("color:#111111; background:#e8e8e8;")
            btnCopy.clicked.connect(lambda: self._copy_url())
            url_row.addWidget(btnCopy)
            lay.addLayout(url_row)

            # ★ 再给一行「局域网地址」：上面那行是 127.0.0.1，**只在接收端这台机器上有效**。
            #   客户把 Baballonia / 浏览器放在另一台设备（或另一台 PC）时，
            #   必须用局域网 IP —— 实测这是「接收端能看画面、外部却拉不到」的头号原因。
            self.lanEdit = None
            try:
                lan = receiver.local_ip()
            except Exception:
                lan = ""
            if lan and not lan.startswith("127.") and "127.0.0.1" in url:
                self.lanEdit = QLineEdit(url.replace("127.0.0.1", lan))
                self.lanEdit.setReadOnly(True)
                self.lanEdit.setCursorPosition(0)
                self.lanEdit.setStyleSheet(qss)
                lan_row = QHBoxLayout()
                lan_row.addWidget(self.lanEdit, 1)
                btnCopy2 = QPushButton(t("btn_copy"))
                btnCopy2.setFixedWidth(52)
                btnCopy2.setStyleSheet("color:#111111; background:#e8e8e8;")
                btnCopy2.clicked.connect(
                    lambda: QApplication.clipboard().setText(self.lanEdit.text()))
                lan_row.addWidget(btnCopy2)
                lay.addLayout(lan_row)

    def _copy_url(self):
        QApplication.clipboard().setText(self.urlEdit.text())

    def set_name(self, name):
        """元数据到达后把标题从 Cam N 更新为摄像头名称"""
        if name:
            self.title.setText(f"{name} · s{self.sid}")

    def set_url_key(self, key):
        self._key = key
        url_edit = getattr(self, "urlEdit", None)
        if not (url_edit and key):
            return
        try:
            import urllib.parse
            suffix = "/cam/" + urllib.parse.quote(key, safe="")
            self.urlEdit.setText(self.urlEdit.text().rsplit("/cam/", 1)[0] + suffix)
            self.urlEdit.setCursorPosition(0)
            # 局域网那一行也要跟着换 key（否则插拔后会指向旧 sid）
            lan = getattr(self, "lanEdit", None)
            if lan is not None:
                lan.setText(lan.text().rsplit("/cam/", 1)[0] + suffix)
                lan.setCursorPosition(0)
        except Exception:
            pass

    def set_specs(self, specs, cur=None):
        """填入设备真实支持的规格组合，并选中当前正在用的那个。

        自动档时发送端不上报 cur —— 此时插入「自动」占位项，绝不默认选中第一项
        （否则会把 320x240@120 显示成当前规格，跟实际画面不符）。
        """
        self._specs = list(specs or [])
        self._spec_off = 0
        self.cmbSpec.blockSignals(True)
        self.cmbSpec.clear()
        if not self._specs:
            self.cmbSpec.addItem(t("spec_wait"))
            self.cmbSpec.setEnabled(False)
        else:
            for s in self._specs:
                self.cmbSpec.addItem(f"{s.get('w')}x{s.get('h')}@{s.get('fps')} {s.get('fmt', '')}")
            self.cmbSpec.setEnabled(True)
            matched = False
            if cur:
                for i, s in enumerate(self._specs):
                    if (s.get("w"), s.get("h"), s.get("fps"), s.get("fmt")) == \
                       (cur.get("w"), cur.get("h"), cur.get("fps"), cur.get("fmt")):
                        self.cmbSpec.setCurrentIndex(i)
                        matched = True
                        break
            if not matched:
                self.cmbSpec.insertItem(0, t("spec_auto"))
                self._spec_off = 1
                self.cmbSpec.setCurrentIndex(0)
        self.cmbSpec.blockSignals(False)

    def set_running(self, running: bool):
        """按这一路是否真的在出流，切换 开始/停止 按钮可用状态。"""
        try:
            self.btnStart.setEnabled(not running)
            self.btnStop.setEnabled(running)
        except Exception:
            pass

    def _emit_spec(self, idx=0):
        i = idx - getattr(self, "_spec_off", 0)
        if 0 <= i < len(self._specs):
            self.spec_changed.emit(self.sid, dict(self._specs[i]))

    def toggle(self):
        self._enabled = not self._enabled
        self.btn.setText(t("btn_show_view") if not self._enabled else t("btn_close_view"))
        if not self._enabled:
            self.view.clear_image()
            self.view.set_placeholder(t("frame_closed"))
        else:
            self.view.set_placeholder(t("waiting_frame"))

    def is_enabled(self):
        return self._enabled

    def show_jpeg(self, jpeg):
        """主线程解码显示（按 display_fps 限帧；关闭时丢弃）"""
        if not self._enabled:
            return
        now = time.time()
        if self._min_interval > 0 and now - self._last_ui < self._min_interval:
            return
        img = QImage.fromData(jpeg, "JPG")
        if img.isNull():
            return
        self._last_ui = now
        self.view.set_image(img)

    def set_stats(self, text):
        self.stats.setText(text)

    def mark_active(self):
        self.title.setText(f"Cam {self.sid} ●")
        s = self.title.styleSheet()
        self.title.setStyleSheet("color:#1a7a1a;")


# =====================================================================
# 虚拟 UVC 摄像头输出: 把某路画面写进 OBS Virtual Camera 设备
#   - Baballonia 等软件切到 UVC 模式(本地摄像头)即可消费，绕开 HTTP/ffmpeg 缓冲
#   - 依赖: pip install pyvirtualcam; 设备为 OBS Virtual Camera(驱动已装)
# =====================================================================
class VCamThread(QThread):
    log_line = Signal(str)

    def __init__(self, worker, fps=60, sid=None, parent=None):
        """sid: None=自动选首路活跃流; 数字=固定某路; fps 最低 60"""
        super().__init__(parent)
        self.worker = worker
        self.fps = fps if fps and fps > 0 else 60
        self.sid = sid
        self._stop = False
        self._sent = 0

    def stop(self):
        self._stop = True

    def _pick_sid(self):
        if self.sid is not None:
            return self.sid
        ids = sorted(self.worker.latest_seq.keys())
        return ids[0] if ids else None

    def run(self):
        import pyvirtualcam
        cam = None
        seen_seq = -1
        w = h = 0
        self.log_line.emit("虚拟摄像头线程启动...")
        try:
            while not self._stop:
                sid = self._pick_sid()
                if sid is None:
                    time.sleep(0.2)
                    continue
                got = self.worker.get_latest_frame(sid)
                if got is None or got[0] == seen_seq:
                    time.sleep(0.005)
                    continue
                seen_seq = got[0]
                jpeg = got[1]
                frame = cv2.imdecode(np.frombuffer(jpeg, np.uint8), cv2.IMREAD_COLOR)
                if frame is None:
                    continue
                fh, fw = frame.shape[:2]
                if cam is None or (fh, fw) != (h, w):
                    if cam is not None:
                        try:
                            cam.close()
                        except Exception:
                            pass
                    w, h = fw, fh
                    cam = pyvirtualcam.Camera(width=w, height=h, fps=self.fps)
                    self.log_line.emit(
                        t("vcam_start", dev=cam.device, w=w, h=h,
                          fps=self.fps, sid=sid))
                # pyvirtualcam 期望 RGB；send 后必须 sleep_until_next_frame()
                # 对齐输出节奏(驱动端帧时序靠它维护，缺了会渐进卡顿)
                cam.send(cv2.cvtColor(frame, cv2.COLOR_BGR2RGB))
                self._sent += 1
                cam.sleep_until_next_frame()
        except Exception as e:
            self.log_line.emit(t("vcam_error", err=e))
        finally:
            if cam is not None:
                try:
                    cam.close()
                except Exception:
                    pass
            self.log_line.emit("虚拟摄像头线程退出")


# =====================================================================
# MJPEG over HTTP 桥: 让桌面软件(OpenCV 系/IP 摄像头方式)能拉流
#   GET /          人类可读页面(每路 <img> 预览)
#   GET /list      JSON: {"streams": [0,1,...]}
#   GET /video     首路活跃流 (IP Webcam 兼容)
#   GET /cam/<sid> 指定路 MJPEG 流 (OpenCV VideoCapture 可直接打开)
# 输出格式逐字节模仿 OpenIris ESP-IDF 固件 components/StreamServer 的实现：
#   - Content-Type: multipart/x-mixed-replace;boundary=123456789000000000000987654321 (无空格)
#   - 响应头 X-Framerate: 60
#   - 每帧 part: Content-Type/Length + X-Timestamp: <sec>.<6位usec>
#   - 帧边界: \r\n--<boundary>\r\n + 头 + JPEG(无尾CRLF)，chunked 传输
# Baballonia 对这套格式(OpenIris WiFi 直推)实测流畅 60fps
OI_BOUNDARY = "123456789000000000000987654321"
OI_BOUNDARY_B = OI_BOUNDARY.encode()
OI_STREAM_BOUNDARY = b"\r\n--" + OI_BOUNDARY_B + b"\r\n"
class MjpegBridge:
    def __init__(self, worker, port=8080, max_fps=60, max_width=0):
        self.worker = worker
        self.port = port
        self.min_interval = 1.0 / max_fps if max_fps and max_fps > 0 else 0.0
        # 输出缩放：>0 时把帧等比缩到该宽度再发（Baballonia 类客户端吃小图才流畅）
        self.max_width = max_width
        self.server = None
        self.thread = None

    class _Handler(BaseHTTPRequestHandler):
        bridge = None  # 类属性注入

        def log_message(self, *a):
            pass  # 静默访问日志

        def _stream_ids(self):
            return sorted(self.bridge.worker.latest_seq.keys())

        def _first_active_sid(self):
            """最小活跃流 sid（有最新帧的），无则 None"""
            ids = [s for s in self._stream_ids()
                   if self.bridge.worker.get_latest_frame(s) is not None]
            return ids[0] if ids else None

        def _resize_jpeg(self, jpeg, max_width):
            """等比缩小 JPEG 到 max_width 宽（大图客户端解码慢，缩小喂更流畅）"""
            try:
                frame = cv2.imdecode(np.frombuffer(jpeg, np.uint8), cv2.IMREAD_COLOR)
                if frame is None:
                    return jpeg
                h, w = frame.shape[:2]
                if w <= max_width:
                    return jpeg
                nh = int(h * max_width / w)
                if nh < 1:
                    nh = 1
                small = cv2.resize(frame, (max_width, nh), interpolation=cv2.INTER_AREA)
                ok, buf = cv2.imencode(".jpg", small, [cv2.IMWRITE_JPEG_QUALITY, 75])
                return buf.tobytes() if ok else jpeg
            except Exception:
                return jpeg

        def do_GET(self):
            path = self.path.split("?")[0]
            if path == "/":
                # 根路径：有活跃流则跳转 /video(兼容只填裸 IP 的客户端如 Baballonia)；
                # 无流则给出提示页
                sid = self._first_active_sid()
                if sid is None:
                    self._send_index()
                else:
                    self.send_response(302)
                    self.send_header("Location", "/video")
                    self.send_header("Content-Length", "0")
                    self.end_headers()
            elif path == "/video":
                # IP Webcam 兼容流路径：输出"首路活跃流"的 MJPEG
                sid = self._first_active_sid()
                if sid is None:
                    self.send_error(404, "no stream")
                    return
                self._stream_mjpeg(sid)
            elif path == "/list":
                self._send_json()
            elif path.startswith("/cam/"):
                seg = path[len("/cam/"):]
                try:
                    sid = int(seg)
                except ValueError:
                    # 按稳定设备 key 路由: /cam/<url编码key>
                    try:
                        import urllib.parse as _up
                        key = _up.unquote(seg)
                        sid = self.bridge.worker.sid_by_key.get(key, -1)
                    except Exception:
                        sid = -1
                if sid < 0:
                    self.send_error(404)
                    return
                self._stream_mjpeg(sid)
            elif path.startswith("/latest/"):
                try:
                    sid = int(path[len("/latest/"):])
                except (ValueError, IndexError):
                    self.send_error(404)
                    return
                self._send_single_jpeg(sid)
            else:
                self.send_error(404)

        def _send_index(self):
            import urllib.parse as _up
            sids = self._stream_ids()
            rows = ""
            for s in sids:
                k = self.bridge.worker.meta_key.get(s)
                addr = f"/cam/{_up.quote(k, safe='')}" if k else f"/cam/{s}"
                # ★ 绝不能写 server_address[0]：桥绑的是 0.0.0.0，
                #   那样页面会显示 http://0.0.0.0:8080/... —— 客户照着复制必然打不开。
                #   要显示**本机对外可达的局域网 IP**。
                try:
                    host = receiver.local_ip()
                except Exception:
                    host = "127.0.0.1"
                rows += (f"<h3>{s}: {self.bridge.worker.meta_name.get(s, '')}</h3>"
                         f"<img src='/cam/{s}' width='480'>"
                         f"<p>本机拉流: <code>http://127.0.0.1:{self.bridge.port}{addr}</code><br>"
                         f"局域网拉流（Baballonia/浏览器不在本机时用这个）: "
                         f"<code>http://{host}:{self.bridge.port}{addr}</code></p>")
            if not rows:
                rows = f"<p>{t('no_stream')}</p>"
            html = ("<html><head><title>VRCReceiver MJPEG</title></head>"
                    f"<body><h2>VRCReceiver · MJPEG 桥</h2>{rows}</body></html>")
            body = html.encode("utf-8")
            self.send_response(200)
            self.send_header("Content-Type", "text/html; charset=utf-8")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

        def _send_json(self):
            body = json.dumps({"streams": self._stream_ids()}).encode()
            self.send_response(200)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

        def _send_single_jpeg(self, sid):
            got = self.bridge.worker.get_latest_frame(sid)
            if got is None:
                self.send_error(404, "no stream")
                return
            _, jpeg = got
            self.send_response(200)
            self.send_header("Content-Type", "image/jpeg")
            self.send_header("Content-Length", str(len(jpeg)))
            self.end_headers()
            self.wfile.write(jpeg)

        def _stream_mjpeg(self, sid):
            """OpenIris StreamServer 同款 chunked MJPEG 流"""
            if self.bridge.worker.get_latest_frame(sid) is None:
                self.send_error(404, "no stream")
                return
            self.protocol_version = "HTTP/1.1"
            self.send_response(200)
            # 与 OpenIris 完全一致：boundary= 后无空格
            self.send_header("Content-Type",
                             f"multipart/x-mixed-replace;boundary={OI_BOUNDARY}")
            self.send_header("Access-Control-Allow-Origin", "*")
            self.send_header("X-Framerate", "60")
            self.send_header("Cache-Control", "no-store")
            self.send_header("Connection", "keep-alive")
            self.send_header("Transfer-Encoding", "chunked")
            self.end_headers()
            seen_seq = -1
            interval = self.bridge.min_interval or 0.0
            next_send = 0.0  # 累积目标发送时刻(精确对齐，消除 5ms 轮询抖动)
            try:
                while True:
                    now = time.time()
                    if now >= next_send:
                        got = self.bridge.worker.get_latest_frame(sid)
                        if got is not None and got[0] != seen_seq:
                            _, jpeg = got
                            mw = self.bridge.max_width
                            if mw and mw > 0:
                                jpeg = self._resize_jpeg(jpeg, mw)
                            # 与 OpenIris StreamServer 布局一致:
                            # \r\n--boundary\r\n + 头(X-Timestamp) + JPEG(无尾CRLF)
                            sec = int(now)
                            usec = int((now - sec) * 1_000_000)
                            part = (b"Content-Type: image/jpeg\r\n"
                                    + b"Content-Length: " + str(len(jpeg)).encode()
                                    + b"\r\nX-Timestamp: " + str(sec).encode() + b"."
                                    + ("%06d" % usec).encode() + b"\r\n\r\n")
                            body = OI_STREAM_BOUNDARY + part + jpeg
                            chunk = (b"%x\r\n" % len(body)) + body + b"\r\n"
                            self.wfile.write(chunk)
                            self.wfile.flush()
                            seen_seq = got[0]
                            # 下一帧目标时刻 = 本帧 + interval(累积制，漂移自动修正)
                            if interval > 0:
                                next_send += interval
                                if next_send < now:
                                    next_send = now + interval  # 落后太多则重锚
                            else:
                                next_send = now
                            continue
                        elif interval <= 0:
                            time.sleep(0.005)
                            continue
                    # 睡到下一目标点(分片 10ms，避免长睡阻塞新帧响应)
                    wait = next_send - time.time()
                    if wait > 0:
                        time.sleep(min(wait, 0.010))
                    else:
                        time.sleep(0.002)
            except (BrokenPipeError, ConnectionResetError, OSError):
                pass
            except Exception:
                pass
            finally:
                try:
                    self.wfile.write(b"0\r\n\r\n")
                    self.wfile.flush()
                except Exception:
                    pass

    # ★ allow_reuse_address 必须关掉：Windows 的 SO_REUSEADDR 会让**第二个实例也绑定成功**
    #   （实测过：两个进程同时 LISTENING 同一端口），连接落到哪个实例不确定 ——
    #   客户表现为「接收端窗口有画面，但本机 127.0.0.1:8080 拉不到」。
    #   关掉它，端口冲突才会**可见**，并触发下面的自动顺延。
    class _Server(ThreadingHTTPServer):
        allow_reuse_address = False

    def start(self):
        """绑定 MJPEG 端口；被占用时自动顺延到下一个空闲端口。

        成功时 self.port 会被更新为**真实绑定到的端口**（可能不是传入的）。
        """
        class Handler(self._Handler):
            pass
        Handler.bridge = self
        self.port_shifted = False
        self.bind_error = ""
        want = self.port
        for cand in range(want, want + 11):
            try:
                self.server = self._Server(("0.0.0.0", cand), Handler)
            except OSError as e:
                self.bind_error = str(e)
                continue
            self.port = cand
            self.port_shifted = (cand != want)
            self.thread = threading.Thread(target=self.server.serve_forever,
                                           daemon=True, name="mjpeg-bridge")
            self.thread.start()
            print(t("bridge_ready", port=cand))
            return True
        print(t("port_bind_fail", port=want, err=self.bind_error))
        return False

    def stop(self):
        if self.server is not None:
            try:
                self.server.shutdown()
                self.server.server_close()
            except Exception:
                pass


# =====================================================================
# 主窗口
# =====================================================================
class MainWindow(QMainWindow):
    panel_offline = Signal(int)   # 探活线程 → 界面线程：移除某路面板
    # 防火墙自检结果（跨线程回主线程；reason: ok/missing/block）
    fw_state = Signal(bool, str, str)
    fw_log = Signal(str)

    def __init__(self, port, display_fps=60, mjpeg_port=8080, mjpeg_fps=60,
                 vcam=None, vcam_fps=60, mjpeg_max_width=0):
        super().__init__()
        self.setWindowTitle(f"{t('win_title')}  v{APP_VERSION}")
        self.resize(1080, 720)
        self.display_fps = display_fps
        self.mjpeg_port = mjpeg_port
        self.bridge = None
        self.vcam = None

        self.panels = {}     # sid -> CameraPanel
        self.worker = None

        # 托盘（系统通知提示用）
        self.tray = QSystemTrayIcon(self)
        self.tray.setIcon(self.style().standardIcon(QStyle.SP_DriveNetIcon))
        menu = QMenu()
        act_quit = QAction(t("tray_quit"), self)
        act_quit.triggered.connect(self.close)
        menu.addAction(act_quit)
        self.tray.setContextMenu(menu)
        self.tray.show()

        # 中央滚动区 + 网格
        self.grid = QGridLayout()
        self.grid.setSpacing(8)
        container = QWidget()
        container.setLayout(self.grid)
        scroll = QScrollArea()
        scroll.setWidgetResizable(True)
        scroll.setWidget(container)

        # ★★ 窗口底部常驻日志窗（用户建议）：自查 / 客户报障时一眼看出问题在哪一层，
        #    不必装 adb、也不依赖会自动消失的状态栏提示。
        self.logview = QPlainTextEdit()
        self.logview.setReadOnly(True)
        self.logview.setMaximumBlockCount(400)        # 只保留最近 400 行
        self.logview.setFixedHeight(150)
        self.logview.setStyleSheet(
            "background:#0d0d0d; color:#a8b0b8; border:0; border-top:1px solid #333;"
            "font-family:Consolas,\"Courier New\",monospace; font-size:12px;")

        # ★ 防火墙自检提示条（默认隐藏；缺失放行规则 / 存在阻止规则时显示）
        self.fwbar = QWidget()
        self.fwbar.setStyleSheet("background:#2a1a08; border-top:1px solid #ff7a00;")
        _fbl = QHBoxLayout(self.fwbar)
        _fbl.setContentsMargins(10, 6, 10, 6)
        self.fwlabel = QLabel()
        self.fwlabel.setWordWrap(True)
        self.fwlabel.setStyleSheet("color:#ffcf9e; font-size:13px; border:0;")
        _fbl.addWidget(self.fwlabel, 1)
        self.fwbtn = QPushButton(t("fw_fix_btn"))
        self.fwbtn.setCursor(Qt.PointingHandCursor)
        self.fwbtn.setStyleSheet(
            "QPushButton{background:#ff7a00; color:#1a1a1a; border:0;"
            "border-radius:4px; padding:6px 14px; font-weight:bold;}"
            "QPushButton:disabled{background:#7a5a3a; color:#e0e0e0;}")
        self.fwbtn.clicked.connect(self._on_fw_fix)
        _fbl.addWidget(self.fwbtn, 0)
        self.fwbar.setVisible(False)

        _recv_page = QWidget()
        _vbox = QVBoxLayout(_recv_page)
        _vbox.setContentsMargins(0, 0, 0, 0)
        _vbox.setSpacing(0)
        _vbox.addWidget(scroll, 1)
        _vbox.addWidget(self.fwbar)
        _vbox.addWidget(self.logview)

        # ★ 选项卡：① 接收端 ② Steam Frame 一键安装
        self.tabs = QTabWidget()
        self.tabs.setStyleSheet(
            "QTabWidget::pane{border:0;}"
            "QTabBar::tab{background:#1b1b1f; color:#9aa0a6; padding:7px 18px; border:0;"
            "border-top-left-radius:4px; border-top-right-radius:4px;}"
            "QTabBar::tab:selected{background:#ff7a00; color:#1a1a1a; font-weight:bold;}")
        self.tabs.addTab(_recv_page, t("tab_receiver"))
        try:
            import frame_tab
            self.frame_tab = frame_tab.FrameTab()
            self.tabs.addTab(self.frame_tab, t("tab_frame"))
        except Exception as e:
            # 缺 paramiko 等依赖时不影响接收端主功能
            self._append_log(f"Steam Frame 选项卡不可用: {e}")
        self.setCentralWidget(self.tabs)

        # 中央提示：尚无画面时占满窗口中央，大字告知「同一局域网 + 要填入 VR 端 App 的 IP:端口」
        self._port = port
        self.hint = QLabel()
        self.hint.setTextFormat(Qt.RichText)
        self.hint.setAlignment(Qt.AlignCenter)
        self.hint.setWordWrap(True)
        self.hint.setMinimumHeight(360)
        self.hint.setStyleSheet(
            "background:#161616; border:1px solid #333; border-radius:12px;")
        self.grid.addWidget(self.hint, 0, 0)
        self._update_hint()

        # 状态栏
        self.statusBar().showMessage(t("starting"))
        # ★ 版本号常驻状态栏右下角（showMessage 是临时消息会被覆盖，这里用 permanent widget）
        _ver = QLabel(f"v{APP_VERSION}")
        _ver.setStyleSheet("color:#888888; padding-right:8px;")
        self.statusBar().addPermanentWidget(_ver)

        # ★ 语言手动切换（切换后自动重启生效）
        self.langCombo = QComboBox()
        self.langCombo.setStyleSheet(
            "QComboBox{background:#1b1b1f; color:#d0d0d0; border:1px solid #333;"
            "border-radius:4px; padding:2px 8px; font-size:12px;}")
        self.langCombo.addItem(t("lang_auto"), "auto")
        for _c in i18n.LANGS:
            self.langCombo.addItem(i18n.LANG_NAMES[_c], _c)
        _cur = "auto" if getattr(i18n, "FOLLOW_SYSTEM", False) else i18n.LANG
        _idx = self.langCombo.findData(_cur)
        self.langCombo.setCurrentIndex(_idx if _idx >= 0 else 0)
        self.langCombo.currentIndexChanged.connect(self._on_lang_changed)
        self.statusBar().addPermanentWidget(self.langCombo)

        # ★ 防火墙自检：启动后 1.2 秒跑一次（后台线程，不阻塞界面）
        self.fw_state.connect(self._on_fw_state)
        self.fw_log.connect(self._append_log)
        QTimer.singleShot(1200, self._fw_check_start)

        # 启动接收线程
        self.frame_ts = {}
        self.meta_ts = {}       # 最近一次收到 meta 的时间（判断设备是否还在线）
        self._prune_pending = set()   # 正在探活的 sid（防止重复探活/重复删除）
        self.key_sid = {}      # 稳定 key -> 第一个使用的 sid
        self.dup_sids = set()  # 同 key 的重复流（不再建面板、丢掉帧）
        self.worker = StreamWorker(port)
        self.worker.frame_ready.connect(self.on_frame)
        self.worker.new_stream.connect(self.on_new_stream)
        self.worker.stream_specs.connect(self.on_specs)
        self.worker.meta_ready.connect(self.on_meta)
        self.worker.stats_ready.connect(self.on_stats)
        self.worker.log_line.connect(lambda s: self.statusBar().showMessage(s, 6000))
        # ★ 同一条日志也写进窗口底部的常驻日志窗（带时间戳）
        self.worker.log_line.connect(self._append_log)
        self._btn_timer = QTimer(self)
        self.panel_offline.connect(
            lambda sid: self._drop_panel(sid, "设备已离线（休眠退出），移除该路"))
        self._btn_timer.timeout.connect(self._refresh_stream_buttons)
        self._btn_timer.start(1000)
        self._append_log(f"VRCReceiver v{APP_VERSION} 启动 · UDP 视频口 {port} · "
                         f"MJPEG {mjpeg_port if mjpeg_port else '关闭'}")
        # ★ 端口被占会自动顺延（StreamWorker.port 在绑定成功后才更新）——
        #   顺带刷新中央提示里的 IP:端口，避免用户照抄请求端口（客户机实测报障）。
        self.worker.log_line.connect(lambda _s: self._update_hint())
        self.worker.start()

        # 虚拟 UVC 摄像头输出（可选：--vcam auto/数字 开启；默认关闭避免占用设备）
        if vcam is not None:
            vcam_sid = None if vcam == "auto" else vcam
            self.vcam = VCamThread(self.worker, fps=max(60, vcam_fps), sid=vcam_sid)
            self.vcam.log_line.connect(lambda s: self.statusBar().showMessage(s, 6000))
            self.vcam.start()

        # beacon 应答（自动搜索）守护线程
        import threading
        # ★ 把**实际**视频端口传进去（可调用对象：绑定是异步的，端口绑定成功后才确定）。
        #   接收端在 5000 被占用时会自动顺延，应答里带上真实端口，App 才能跟着改。
        # ★ on_event：把应答服务状态显示到状态栏 —— 「App 搜不到」时能立刻分清是
        #   本机没起来 / 5001 被占 / 还是压根没收到查询（跨线程走 Qt 信号，安全）。
        threading.Thread(target=receiver.beacon_loop,
                         kwargs={"video_port": lambda: self.worker.port,
                                 "on_event": self._on_beacon_event},
                         daemon=True).start()

        # MJPEG over HTTP 桥（供桌面软件以 IP 摄像头方式拉流）
        if mjpeg_port and mjpeg_port > 0:
            self.bridge = MjpegBridge(self.worker, port=mjpeg_port,
                                      max_fps=mjpeg_fps,
                                      max_width=mjpeg_max_width)
            if self.bridge.start():
                # ★ 面板地址必须用**实际绑定成功**的端口（可能已自动顺延）
                self.mjpeg_port = self.bridge.port
                if self.bridge.port_shifted:
                    QMessageBox.information(
                        self, t("win_title"),
                        t("bridge_port_shifted", want=mjpeg_port,
                          got=self.bridge.port))
            else:
                # ★ 原先这里是**静默失败**：只 print（打包版 console=False，输出被丢弃），
                #   调用处不看返回值，面板却照旧显示地址 —— 客户表现为
                #   「接收端窗口有画面，但本机 127.0.0.1:8080 打不开」。必须显式报警。
                QMessageBox.warning(self, t("win_title"),
                                    t("bridge_port_busy", port=mjpeg_port))

        self.statusBar().showMessage(t("status_listen", port=port,
                                       ip=receiver.local_ip(), mj=self.mjpeg_port))

    # ---------------- 槽 ----------------
    @staticmethod
    def _who_holds_port(port=receiver.BEACON_PORT):
        """查谁占着这个 UDP 端口 → 返回 "进程名 (PID 1234)"，查不到返回空串。

        ★ 客户机上 5001 被占时，App 永远搜不到。光说"被占用"用户没法处理，
          这里直接点名是谁占的（多半是另一个没关掉的接收端实例）。
        """
        try:
            import re
            import subprocess
            out = subprocess.run(["netstat", "-ano", "-p", "UDP"],
                                 capture_output=True, text=True, errors="replace").stdout
            pid = None
            for line in out.splitlines():
                if f":{port}" in line:
                    m = re.search(r"(\d+)\s*$", line.strip())
                    if m:
                        pid = m.group(1)
                        break
            if not pid:
                return ""
            tl = subprocess.run(["tasklist", "/FI", f"PID eq {pid}"],
                                capture_output=True, text=True, errors="replace").stdout
            for line in tl.splitlines():
                if line.strip().startswith("PID") or not line.strip():
                    continue
                if pid in line:
                    return f"{line.split()[0]}（PID {pid}）"
            return f"PID {pid}"
        except Exception:
            return ""

    def _on_beacon_event(self, kind, detail):
        """自动搜索应答服务状态 → **常驻**显示（状态栏 + 中央提示 + 底部日志）。

        ★ 一眼能看出：
            · 自动搜索：就绪 · 已应答 N 次   —— 正常，且说明收到过 App 的广播
            · 自动搜索：不可用（5001 被占用）—— App 必然搜不到；直接点名占用者
            · 自动搜索：启动中                —— 还没绑上
        beacon_loop 跑在普通线程里，这里通过 Qt 信号回主线程（跨线程安全）。
        """
        try:
            if kind == "listening":
                self._beacon = {"kind": "ready", "ip": detail, "count": 0, "err": "",
                                "who": ""}
                msg = f"自动搜索：就绪（本机 {detail}）"
            elif kind == "bind_fail":
                who = self._who_holds_port()
                self._beacon = {"kind": "fail", "ip": "", "count": 0, "err": detail,
                                "who": who}
                msg = (f"自动搜索：不可用 —— 端口 {receiver.BEACON_PORT} 已被占用"
                       + (f"，占用者：{who}" if who else "")
                       + "。若那是另一个接收端窗口，关掉它再重开本程序即可；"
                         "否则请查出该程序并关闭/改用其它端口")
            else:  # answered
                st = getattr(self, "_beacon", None) or {"kind": "ready", "ip": "",
                                                        "count": 0, "err": "", "who": ""}
                st["count"] = st.get("count", 0) + 1
                self._beacon = st
                msg = f"自动搜索：已应答查询（来自 {detail}），累计 {st['count']} 次"
            self.worker.log_line.emit(msg)
            print("[自动搜索]", msg)
            self._update_hint()          # ★ 常驻刷新
        except Exception:
            pass

    # ---------------- 语言切换 ----------------
    def _on_lang_changed(self, _idx):
        code = self.langCombo.currentData() or "auto"
        s = load_settings()
        s["lang"] = code
        save_settings(s)
        QMessageBox.information(self, t("lang_title"), t("lang_restart"))
        self._relaunch()

    def _relaunch(self):
        """带参数重启自己（去掉旧的 --lang，让新设置生效）。"""
        args, skip = [], False
        for a in sys.argv[1:]:
            if skip:
                skip = False
                continue
            if a == "--lang":
                skip = True
                continue
            if a.startswith("--lang="):
                continue
            args.append(a)
        try:
            QProcess.startDetached(sys.executable, args)
        except Exception:
            pass
        QApplication.quit()

    # ---------------- 防火墙自检 / 一键修复 ----------------
    def _fw_check_start(self):
        threading.Thread(target=self._fw_worker, daemon=True).start()

    def _fw_worker(self):
        try:
            ok, reason, info = firewall_check()
        except Exception:
            ok, reason, info = True, "ok", ""
        self.fw_state.emit(ok, reason, info)

    def _on_fw_state(self, ok, reason, info):
        self.fwbtn.setEnabled(True)
        self.fwbtn.setText(t("fw_fix_btn"))
        if ok:
            self.fwbar.setVisible(False)
            return
        self.fwlabel.setText(t("fw_warn_block", name=info) if reason == "block"
                             else t("fw_warn_missing"))
        self.fwbar.setVisible(True)

    def _on_fw_fix(self):
        self.fwbtn.setEnabled(False)
        self.fwbtn.setText(t("fw_fixing"))

        def work():
            fixed = firewall_fix()
            try:
                ok, reason, info = firewall_check()
            except Exception:
                ok, reason, info = bool(fixed), "ok", ""
            self.fw_state.emit(ok, reason, info)
            self.fw_log.emit(t("fw_ok") if ok else t("fw_failed"))

        threading.Thread(target=work, daemon=True).start()

    def _append_log(self, msg):
        """写入窗口内常驻日志（带时间戳，供自查与客户报障）"""
        try:
            msg = i18n.log_line(msg)
            self.logview.appendPlainText(f"{time.strftime('%H:%M:%S')}  {msg}")
        except Exception:
            pass

    def _beacon_line(self):
        """中央提示里那行常驻的自动搜索状态（纯文本）"""
        st = getattr(self, "_beacon", None) or {"kind": "starting", "count": 0}
        k = st.get("kind")
        if k == "ready":
            n = st.get("count", 0)
            return t("hint_auto_ok", n=n) if n else t("hint_auto_waiting")
        if k == "fail":
            who = st.get("who") or ""
            return (f"自动搜索不可用（端口 {receiver.BEACON_PORT} 已被占用"
                    + (f"：{who}" if who else "") + "）")
        return "自动搜索 启动中…"

    def _update_hint(self):
        """中央提示：同一局域网 + 要填入 VR 端 App 的 IP:端口（只是提醒，不多写废话）"""
        try:
            ip = receiver.local_ip()
        except Exception:
            ip = "0.0.0.0"
        # ★★ 必须显示**实际绑定成功**的端口：5000 被占用时 StreamWorker 会自动顺延
        #    （绑定成功后它自己的 .port 才是真值）。界面若仍写请求端口，用户照抄就填错
        #    —— 客户机实测报障："提示改成 5002 了但窗口内显示还是 5000"。
        port = getattr(self.worker, "port", None) or self._port
        self.hint.setText(
            f"<div style='color:#dddddd; font-size:17px;'>{t('hint_msg')}</div>"
            f"<div style='height:28px;'></div>"
            f"<div style='color:#ff8a1f; font-size:38px; font-weight:bold;'>"
            f"{ip}:{port}</div>"
            # ★ 版本号（用户据此判断要不要更新；数字无需翻译）
            f"<div style='height:14px;'></div>"
            f"<div style='color:#888888; font-size:14px;'>v{APP_VERSION}</div>"
            # ★ 常驻的自动搜索状态：诊断「App 搜不到」时一眼就能看出问题在哪一层
            f"<div style='height:10px;'></div>"
            f"<div style='color:#9aa0a6; font-size:14px;'>{self._beacon_line()}</div>")

    def _create_panel(self, sid):
        url = f"http://127.0.0.1:{self.mjpeg_port}/cam/{sid}" if self.mjpeg_port else None
        panel = CameraPanel(sid, self.display_fps, url)
        self.panels[sid] = panel
        panel.spec_changed.connect(self.on_spec_changed)
        panel.remote_cmd.connect(self.on_remote_cmd)
        col = sid % 2
        row = sid // 2
        self.grid.addWidget(panel, row, col)
        # 已经收到画面 -> 撤掉中央提示
        self.hint.hide()
        return panel

    def _refresh_stream_buttons(self):
        """3 秒内没有新帧 = 该路已停止，此时才允许点“开始”。"""
        now = time.time()
        for sid, p in self.panels.items():
            p.set_running((now - self.frame_ts.get(sid, 0)) < 3.0)
        self._prune_offline_panels(now)

    def _prune_offline_panels(self, now):
        """设备侧休眠会直接退出（不再发帧也不发 meta）：
        12 秒既无帧也无 meta 时，向控制端口探活；没有回应说明设备侧已经不在，删掉这一路。
        （手动停止时设备仍在，探活会回 pong，面板保留。）"""
        for sid in list(self.panels.keys()):
            last = max(self.frame_ts.get(sid, 0), self.meta_ts.get(sid, 0))
            if last <= 0 or (now - last) < 12.0:
                continue
            addr = getattr(self.worker, "last_addr", {}).get(sid)
            if not addr:
                continue
            if sid in self._prune_pending:
                continue
            self._prune_pending.add(sid)

            def probe(sid=sid, ip=addr[0]):
                alive = self._probe_device(ip)
                if not alive:
                    self.panel_offline.emit(sid)
                else:
                    self._prune_pending.discard(sid)

            threading.Thread(target=probe, daemon=True).start()

    def _probe_device(self, ip):
        payload = {"cmd": "ping"}
        try:
            with socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as s:
                s.settimeout(1.2)
                s.sendto(receiver.pack_cfg(payload), (ip, receiver.CONTROL_PORT))
                data, _ = s.recvfrom(256)
                return bool(data)
        except Exception:
            return False

    def _drop_panel(self, sid, why=""):
        self._prune_pending.discard(sid)
        p = self.panels.pop(sid, None)
        if p is not None:
            p.setParent(None)
            p.deleteLater()
        self.frame_ts.pop(sid, None)
        self.meta_ts.pop(sid, None)
        for k, v in list(self.key_sid.items()):
            if v == sid:
                self.key_sid.pop(k, None)
        self.dup_sids.discard(sid)
        # ★ 关键：还要清掉接收端"已宣告"状态，否则设备恢复推流后不会再
        #   通知新建卡片 —— 表现就是"数据在收、界面空白"（休眠唤醒后无画面）
        try:
            self.worker._announced.discard(sid)
            self.worker.meta_name.pop(sid, None)
            self.worker.meta_key.pop(sid, None)
            self.worker.sid_by_key = {k: v for k, v in self.worker.sid_by_key.items()
                                      if v != sid}
            self.worker._seq.pop(sid, None)
            self.worker._reasm.pop(sid, None)
            self.worker._st.pop(sid, None)
        except Exception:
            pass
        if not self.panels:
            self.hint.show()
        if why:
            self._append_log(why + f" (s{sid})")
        # 诊断落盘（便于无人值守复现时取证）
        try:
            import tempfile
            with open(os.path.join(tempfile.gettempdir(), "vrc_prune.log"), "a",
                      encoding="utf-8") as f:
                f.write("%s dropped s%s %s\n" % (time.strftime("%H:%M:%S"), sid, why))
        except Exception:
            pass

    def on_remote_cmd(self, sid, cmd):
        """向设备端下发开始/停止转发命令（固定控制端口）。"""
        addr = getattr(self.worker, "last_addr", {}).get(sid)
        if not addr:
            self.statusBar().showMessage(t("cmd_no_addr"), 5000)
            return
        panel = self.panels.get(sid)
        key = getattr(panel, "_key", "") if panel else ""
        payload = {"cmd": cmd, "key": key}
        try:
            with socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as s:
                s.settimeout(1.5)
                s.sendto(receiver.pack_cfg(payload), (addr[0], receiver.CONTROL_PORT))
                try:
                    data, _ = s.recvfrom(1024)
                    self.statusBar().showMessage(t("cmd_reply", text=data.decode("utf-8", "ignore")), 5000)
                except socket.timeout:
                    self.statusBar().showMessage(t("cmd_no_reply"), 6000)
        except Exception as e:
            self.statusBar().showMessage(f"{type(e).__name__}: {e}", 6000)

    def on_specs(self, sid, specs, cur):
        panel = self.panels.get(sid)
        if panel is None:
            panel = self._create_panel(sid)
            panel.mark_active()
        panel.set_specs(specs, cur)

    def on_spec_changed(self, sid, spec):
        """把面板上选的规格回发给该路发送端（Frame/安卓）。"""
        addr = getattr(self.worker, "last_addr", {}).get(sid)
        if not addr:
            self.statusBar().showMessage(t("spec_no_addr"), 4000)
            return
        payload = dict(spec)
        payload["sid"] = sid
        try:
            with socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as s:
                s.sendto(receiver.pack_cfg(payload), addr)
            desc = f"{spec['w']}x{spec['h']}@{spec['fps']}fps {spec['fmt']}"
            self.statusBar().showMessage(t("spec_sent", spec=desc), 5000)
        except Exception as e:
            self.statusBar().showMessage(f"{type(e).__name__}: {e}", 6000)

    def on_new_stream(self, sid):
        if sid in self.panels or sid in self.dup_sids:
            return
        panel = self._create_panel(sid)
        # 系统通知提示
        self.tray.showMessage(
            t("new_stream_title"),
            t("new_stream_body", sid=sid),
            QSystemTrayIcon.Information, 4000)
        self.statusBar().showMessage(t("new_stream_status", sid=sid), 5000)
        panel.mark_active()

    def on_meta(self, sid, name, kind, key):
        self.meta_ts[sid] = time.time()
        # 同一台设备被开了两路（休眠重枚举等）时，只保留第一路，避免多出一个空面板
        if key:
            owner = self.key_sid.get(key)
            if owner is not None and owner != sid:
                if sid not in self.dup_sids:
                    self.dup_sids.add(sid)
                    p = self.panels.pop(sid, None)
                    if p is not None:
                        p.setParent(None)
                        p.deleteLater()
                    self._append_log(f"忽略重复流 s{sid}（与 s{owner} 同一台设备）")
                return
            self.key_sid[key] = sid
        panel = self.panels.get(sid)
        if panel is None:
            panel = self._create_panel(sid)
            panel.mark_active()
        if name:
            panel.set_name(name)
        if key:
            panel.set_url_key(key)

    def on_frame(self, sid, jpeg):
        if sid in self.dup_sids:
            return
        self.frame_ts[sid] = time.time()
        p = self.panels.get(sid)
        if p is not None:
            p.show_jpeg(jpeg)

    def on_stats(self, sid, text):
        p = self.panels.get(sid)
        if p is not None:
            p.set_stats(text)

    def closeEvent(self, ev):
        if self.bridge is not None:
            self.bridge.stop()
        if getattr(self, "vcam", None) is not None:
            self.vcam.stop()
            self.vcam.wait(2000)
        if self.worker is not None:
            self.worker.stop()
            self.worker.wait(2000)
        super().closeEvent(ev)


def _show_help_dialog(ap):
    """打包为 GUI exe 时用弹窗展示命令行参数(无控制台可读)"""
    try:
        from PySide6.QtWidgets import QApplication, QMessageBox
        _app = QApplication.instance() or QApplication([])
        box = QMessageBox()
        box.setWindowTitle("VRCReceiver — 命令行参数")
        box.setText("可用启动参数（在 PowerShell 中运行本程序时使用）")
        box.setDetailedText(ap.format_help())
        box.setInformativeText(
            "默认双击运行即可，无需任何参数。\n"
            "例：VRCReceiver.exe --lang zh --mjpeg-port 8080")
        box.exec()
    except Exception:
        # 兜底：无 GUI 环境时打印(仅在有控制台时可见)
        print(ap.format_help())


def main():
    ap = argparse.ArgumentParser(description="VRCReceiver — VR 外接摄像头多路接收端")
    ap.add_argument("--port", type=int, default=5000)
    ap.add_argument("--lang", default=None,
                    help="界面语言: zh/en/ja/ko/ru（默认跟随系统，其它语言显示英语）")
    ap.add_argument("--display-fps", type=int, default=60,
                    help="画面显示帧率上限（0=不限制，按流真实帧率显示）")
    ap.add_argument("--mjpeg-port", type=int, default=8080,
                    help="MJPEG over HTTP 桥端口（0=禁用），桌面软件拉流用")
    ap.add_argument("--mjpeg-fps", type=int, default=60,
                    help="MJPEG 桥输出帧率（默认 60=OpenIris WiFi 直推同水平，已实测流畅）")
    ap.add_argument("--mjpeg-max-width", type=int, default=0,
                    help="MJPEG 桥输出等比缩放宽度(0=原尺寸)。Baballonia 卡时先试 320："
                         "大图(640x480)客户端解码慢，缩成小图(如 XIAO WiFi 流的 240x240 特征)才流畅")
    ap.add_argument("--vcam", default="off",
                    help="虚拟 UVC 摄像头输出: auto=首路活跃流 / 数字=指定路 / off=禁用(默认)")
    ap.add_argument("--vcam-fps", type=int, default=60,
                    help="虚拟摄像头输出帧率（默认 60）")
    # 打包成 exe(无控制台)时 --help 无文字输出，用弹窗展示参数说明
    args, _unknown = ap.parse_known_args()
    if _unknown and any(a in ("-h", "--help") for a in _unknown + sys.argv[1:]):
        _show_help_dialog(ap)
        return

    # 语言：--lang 优先 > 上次手动选择 > 跟随系统（不支持的语言回退英语）
    _saved_lang = load_settings().get("lang", "auto")
    i18n.init(args.lang or (None if _saved_lang == "auto" else _saved_lang))
    i18n.FOLLOW_SYSTEM = (args.lang is None and _saved_lang == "auto")

    app = QApplication([])
    app.setApplicationName("VRCReceiver")
    force_dark(app)          # ★ 固定深色，避免系统浅色模式配色错乱
    vcam = None if args.vcam == "off" else (
        "auto" if args.vcam == "auto" else int(args.vcam))
    win = MainWindow(args.port, args.display_fps, args.mjpeg_port,
                     args.mjpeg_fps, vcam, args.vcam_fps, args.mjpeg_max_width)
    win.show()
    app.exec()


if __name__ == "__main__":
    main()
