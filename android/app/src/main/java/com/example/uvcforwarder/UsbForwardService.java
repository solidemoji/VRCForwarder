package com.example.uvcforwarder;

import android.app.Notification;
import android.app.NotificationChannel;
import android.app.NotificationManager;
import android.app.PendingIntent;
import android.app.Service;
import android.content.BroadcastReceiver;
import android.content.Context;
import android.content.Intent;
import android.content.IntentFilter;
import android.hardware.usb.UsbDevice;
import android.hardware.usb.UsbDeviceConnection;
import android.hardware.usb.UsbManager;
import android.net.wifi.WifiManager;
import android.os.Build;
import android.os.Handler;
import android.os.HandlerThread;
import android.os.IBinder;
import android.util.Log;

import androidx.core.app.NotificationCompat;

import java.util.ArrayList;
import java.util.List;

/**
 * 多路前台服务：会话槽管理，全部 USB 操作在专用 HandlerThread 串行执行。
 *  - 主线程(广播/命令回调)只投递任务，绝不执行 USB 打开/释放（防 ANR）；
 *  - 每摄像头一个槽(sender+收流会话)，自动分类 BULK/ISO；
 *  - 拔出：只停对应槽，其余路继续；插入：自动增量纳管已授权设备。
 */
public class UsbForwardService extends Service {

    private static final String TAG = "UVC_SERVICE";
    public static final String CHANNEL_ID = "uvc_forward_channel";
    private static final int NOTIFY_ID = 1;

    public static final String EXTRA_IP = "pc_ip";
    public static final String EXTRA_PORT = "pc_port";
    /** Service 内部自动授权请求的广播 action */
    private static final String ACTION_SVC_PERM = "com.example.uvcforwarder.SVC_USB_PERMISSION";
    /** 正在等待自动授权弹窗结果的设备名（去重，防 attach 风暴重复弹窗） */
    private final java.util.Set<String> pendingPerms =
            java.util.concurrent.ConcurrentHashMap.newKeySet();

    /** 一个摄像头会话槽 */
    private static class Slot {
        int sid;
        UsbDevice device;
        UsbDeviceConnection conn;   // 用于读 UVC 描述符名称(独立连接)
        UvcStreamer.UvcKind kind;
        FrameSender sender;
        UvcStreamer bulk;
        IsoUvcSession iso;
        boolean active = false;
        String specsJson;          // 支持的规格组合(JSON 数组)，供接收端下拉
        long lastFrames;           // 上次检查时的已发送帧数
    }

    private UsbManager usbManager;
    private UvcControl uvcControl;
    /** 服务正在销毁：此时不要再安排“延后结束进程”这类善后 */
    private volatile boolean destroying = false;
    /** 休眠时被关闭的设备（key）：唤醒/重枚举后保持关闭，直到用户主动开始 */
    private static final String PREF_CTL = "uvc_ctl";
    private static final String PREF_KEEP_OFF = "keep_off";
    private final java.util.Set<String> keepOff =
            java.util.Collections.synchronizedSet(new java.util.HashSet<>());

    public static final String ACTION_RESUME = "uvc.resume.pending";
    /** 只回放当前转发状态给界面，不做任何启动动作（打开 App / 插拔相机时用） */
    public static final String ACTION_STATUS_ONLY = "uvc.status.only";
    /** 界面点“停止转发”：只停相机，服务保持常驻（PC 端仍可远程开始） */
    public static final String ACTION_STOP_ALL = "uvc.stop.all";
    private static final String PREF_PENDING = "pending_start";

    private void dieWithProcess(String why) {
        Log.i(TAG, why + " → 结束进程（下次启动为全新进程）");
        try { stopForeground(true); } catch (Exception ignored) {}
        stopSelf();
        android.os.Process.killProcess(android.os.Process.myPid());
    }

    private void savePendingStart(String dev) {
        try {
            // 必须用 commit()：紧接着就要杀进程，apply() 是异步的会丢
            getSharedPreferences(PREF_CTL, MODE_PRIVATE).edit()
                    .putString(PREF_PENDING, (targetIp == null ? "" : targetIp) + "|"
                            + targetPort + "|" + (dev == null ? "" : dev)).commit();
        } catch (Exception ignored) {
        }
    }

    private void clearPendingStart() {
        try {
            getSharedPreferences(PREF_CTL, MODE_PRIVATE).edit()
                    .remove(PREF_PENDING).commit();
        } catch (Exception ignored) {
        }
    }

    private String[] takePendingStart() {
        try {
            android.content.SharedPreferences sp = getSharedPreferences(PREF_CTL, MODE_PRIVATE);
            String v = sp.getString(PREF_PENDING, null);
            if (v == null) return null;
            sp.edit().remove(PREF_PENDING).apply();
            String[] a = v.split("\\|", -1);
            return a.length == 3 ? a : null;
        } catch (Exception e) {
            return null;
        }
    }

    /** 用 Alarm 在进程退出后把服务拉起来（全新进程） */
    private void armSelfRestart(long delayMs) {
        try {
            android.app.AlarmManager am =
                    (android.app.AlarmManager) getSystemService(Context.ALARM_SERVICE);
            if (am == null) return;
            Intent i = new Intent(this, UsbForwardService.class).setAction(ACTION_RESUME);
            int flags = android.app.PendingIntent.FLAG_UPDATE_CURRENT;
            if (Build.VERSION.SDK_INT >= 23) flags |= android.app.PendingIntent.FLAG_IMMUTABLE;
            android.app.PendingIntent pi = android.app.PendingIntent
                    .getForegroundService(this, 1001, i, flags);
            am.set(android.app.AlarmManager.RTC_WAKEUP, System.currentTimeMillis() + delayMs, pi);
            Log.i(TAG, "已安排 " + delayMs + "ms 后用新进程重试");
        } catch (Exception e) {
            Log.w(TAG, "安排重启失败: " + e);
        }
    }

    /** 处理接收端控制包（UVC 控制线程调用）：start / stop / ping */
    public String handleControl(String json) {
        try {
            org.json.JSONObject o = new org.json.JSONObject(json);
            String cmd = o.optString("cmd", "");
            String key = o.optString("key", "");
            if ("ping".equals(cmd)) return "pong";
            UsbDevice dev = findDeviceByKey(key);
            if (dev == null) return "device not found";
            String name = dev.getDeviceName();
            if ("start".equals(cmd)) {
                if (findSlotByDevice(dev) != null) return "already running";
                Log.i(TAG, "接收端要求开始转发: " + name);
                clearKeepOff(name);
                postSlotOp(() -> addOneDeviceOnThread(name));
                return "started";
            }
            if ("stop".equals(cmd)) {
                if (findSlotByDevice(dev) == null) return "not running";
                Log.i(TAG, "接收端要求停止转发: " + name);
                postSlotOp(() -> removeDeviceByNameOnThread(name));
                return "stopped";
            }
            return "unknown cmd";
        } catch (Exception e) {
            return "bad json";
        }
    }

    private UsbDevice findDeviceByName(String name) {
        if (name == null || usbManager == null) return null;
        try {
            for (UsbDevice d : usbManager.getDeviceList().values()) {
                if (name.equals(d.getDeviceName())) return d;
            }
        } catch (Exception ignored) {
        }
        return null;
    }

    private UsbDevice findDeviceByKey(String key) {
        if (key == null || key.isEmpty() || usbManager == null) return null;
        try {
            for (UsbDevice d : usbManager.getDeviceList().values()) {
                if (key.equals(UvcStreamer.deviceKey(d))) return d;
            }
        } catch (Exception ignored) {
        }
        return null;
    }

    private int healCount(String dev) {
        try {
            return getSharedPreferences(PREF_CTL, MODE_PRIVATE)
                    .getInt("heal_" + dev.replace('/', '_').replace(':', '_'), 0);
        } catch (Exception e) {
            return 0;
        }
    }

    private void clearAllHealCounts() {
        try {
            android.content.SharedPreferences sp = getSharedPreferences(PREF_CTL, MODE_PRIVATE);
            android.content.SharedPreferences.Editor ed = sp.edit();
            for (String k : sp.getAll().keySet()) {
                if (k.startsWith("heal_")) ed.remove(k);
            }
            ed.commit();
        } catch (Exception ignored) {
        }
    }

    private void setHealCount(String dev, int n) {
        try {
            getSharedPreferences(PREF_CTL, MODE_PRIVATE).edit()
                    .putInt("heal_" + dev.replace('/', '_').replace(':', '_'), n).commit();
        } catch (Exception ignored) {
        }
    }

    private boolean stopOnSleepEnabled() {
        try {
            return getSharedPreferences(PREF_CTL, MODE_PRIVATE)
                    .getBoolean("stop_on_sleep", true);
        } catch (Exception e) {
            return false;
        }
    }

    private void saveKeepOff() {
        try {
            getSharedPreferences(PREF_CTL, MODE_PRIVATE).edit()
                    .putStringSet(PREF_KEEP_OFF, new java.util.HashSet<>(keepOff)).apply();
        } catch (Exception ignored) {
        }
    }

    private void clearKeepOff(String devName) {
        try {
            if (usbManager == null) return;
            for (UsbDevice d : usbManager.getDeviceList().values()) {
                if (devName != null && devName.equals(d.getDeviceName())) {
                    keepOff.remove(UvcStreamer.deviceKey(d));
                    saveKeepOff();
                    return;
                }
            }
        } catch (Exception ignored) {
        }
    }

    /** 休眠：关闭相机；唤醒不做任何事（保持关闭） */
    /** 休眠前正在转发的设备名（唤醒后自动恢复用） */
    private static final String PREF_RESUME = "resume_devices";

    private void saveResumeDevices(java.util.Set<String> names) {
        try {
            getSharedPreferences(PREF_CTL, MODE_PRIVATE).edit()
                    .putStringSet(PREF_RESUME, new java.util.HashSet<>(names)).commit();
        } catch (Exception ignored) {
        }
    }

    private java.util.Set<String> takeResumeDevices() {
        java.util.Set<String> out = new java.util.HashSet<>();
        try {
            android.content.SharedPreferences sp = getSharedPreferences(PREF_CTL, MODE_PRIVATE);
            java.util.Set<String> v = sp.getStringSet(PREF_RESUME, null);
            if (v != null) out.addAll(v);
            sp.edit().remove(PREF_RESUME).apply();
        } catch (Exception ignored) {
        }
        return out;
    }

    /** 休眠：延后 1.5 秒关闭所有相机（避开熄屏切换瞬间） */
    public void doSleepClose() {
        // ★ 必须延后 1.5 秒：熄屏瞬间系统正在切 USB 状态，立刻关会把相机留在半挂状态，
        //   之后无法再打开（之前踩过）。延后关闭 = 等同于此刻手动停止。
        Log.i(TAG, "进入休眠：1.5 秒后关闭相机");
        slotHandler.postDelayed(() -> {
            java.util.Set<String> names = new java.util.HashSet<>();
            for (Slot s : slots) {
                if (s != null && s.active && s.device != null) {
                    // 存稳定 key（VID:PID:序列号）：软复位后设备节点路径可能变化
                    names.add(UvcStreamer.deviceKey(s.device));
                }
            }
            if (names.isEmpty()) {
                Log.i(TAG, "休眠：当前没有在转发的相机");
                return;
            }
            saveResumeDevices(names);
            for (int k = slots.length - 1; k >= 0; k--) {
                Slot s = slots[k];
                if (s == null || !s.active) continue;
                try {
                    stopAndFreeSlotOnThread(k, false, false);
                } catch (Exception e) {
                    Log.w(TAG, "休眠停止该路异常: " + e);
                }
            }
            Log.i(TAG, "休眠：已关闭 " + names.size() + " 路相机（唤醒后自动恢复）");
        }, 1500);
    }

    /** 唤醒：自动恢复休眠前正在转发的那几路 */
    public void doWakeResume() {
        java.util.Set<String> names = takeResumeDevices();
        if (names.isEmpty()) return;
        Log.i(TAG, "唤醒：自动恢复 " + names.size() + " 路相机");
        slotHandler.postDelayed(() -> {
            for (String n : names) {
                String devName = n;
                if (!n.startsWith("/")) {                 // 稳定 key → 解析成当前节点
                    UsbDevice d = findDeviceByKey(n);
                    if (d == null) {
                        Log.w(TAG, "唤醒恢复：找不到设备 " + n);
                        continue;
                    }
                    devName = d.getDeviceName();
                }
                clearKeepOff(devName);
                addOneDeviceOnThread(devName);
            }
        }, 1200);
    }

    private final BroadcastReceiver screenReceiver = new BroadcastReceiver() {
        @Override
        public void onReceive(Context c, Intent i) {
            if (i == null || !stopOnSleepEnabled()) return;
            if (Intent.ACTION_SCREEN_OFF.equals(i.getAction())) doSleepClose();
            else if (Intent.ACTION_SCREEN_ON.equals(i.getAction())) doWakeResume();
        }
    };
    private WifiManager.WifiLock wifiLock;
    private final Slot[] slots = new Slot[UvcProto.MAX_STREAMS];
    private volatile String targetIp;
    private volatile int targetPort;
    private volatile boolean stopped = false;
    private volatile boolean repeaterStarted = false;

    /** 槽操作专用线程：所有 USB 启停都在这里串行跑 */
    private HandlerThread slotThread;
    private Handler slotHandler;

    private final BroadcastReceiver usbReceiver = new BroadcastReceiver() {
        @Override
        public void onReceive(Context context, Intent intent) {
            String action = intent.getAction();
            if (UsbManager.ACTION_USB_DEVICE_DETACHED.equals(action)) {
                UsbDevice dev = intent.getParcelableExtra(UsbManager.EXTRA_DEVICE);
                Log.w(TAG, "USB 拔出: " + (dev != null ? dev.getDeviceName() : "?"));
                // 只投递任务，主线程不做任何 USB 操作
                if (dev != null) postSlotOp(() -> removeDeviceSlotOnThread(dev));
            } else if (UsbManager.ACTION_USB_DEVICE_ATTACHED.equals(action)) {
                UsbDevice dev = intent.getParcelableExtra(UsbManager.EXTRA_DEVICE);
                Log.i(TAG, "USB 插入: " + (dev != null ? dev.getDeviceName() : "?"));
                // ★ 插入不再自动开始转发：只刷新界面状态，由用户点“转发”决定
                postSlotOp(UsbForwardService.this::replayDeviceStates);
            } else if (ACTION_SVC_PERM.equals(action)) {
                // 自动授权弹窗结果：允许则重扫纳管，拒绝则提示
                boolean granted = intent.getBooleanExtra(UsbManager.EXTRA_PERMISSION_GRANTED, false);
                UsbDevice dev = intent.getParcelableExtra(UsbManager.EXTRA_DEVICE);
                String name = dev != null ? dev.getDeviceName() : null;
                if (name != null) pendingPerms.remove(name);
                if (granted) {
                    Log.i(TAG, "自动授权成功: " + name);
                    postSlotOp(UsbForwardService.this::addMissingDevicesOnThread);
                } else {
                    Log.w(TAG, "自动授权被拒绝: " + name);
                    broadcast(getString(R.string.svc_perm_denied, name));
                }
            }
        }
    };

    @Override
    public void onCreate() {
        super.onCreate();
        usbManager = (UsbManager) getSystemService(Context.USB_SERVICE);
        createChannel();
        startForeground(NOTIFY_ID, buildNotification(getString(R.string.notify_starting)));
        slotThread = new HandlerThread("uvc-slots");
        slotThread.start();
        slotHandler = new Handler(slotThread.getLooper());
        IntentFilter f = new IntentFilter(UsbManager.ACTION_USB_DEVICE_DETACHED);
        f.addAction(UsbManager.ACTION_USB_DEVICE_ATTACHED);
        f.addAction(ACTION_SVC_PERM);
        if (Build.VERSION.SDK_INT >= 33) {
            registerReceiver(usbReceiver, f, Context.RECEIVER_NOT_EXPORTED);
            IntentFilter sf = new IntentFilter(Intent.ACTION_SCREEN_OFF);
            sf.addAction(Intent.ACTION_SCREEN_ON);
            registerReceiver(screenReceiver, sf, Context.RECEIVER_NOT_EXPORTED);
        } else {
            registerReceiver(usbReceiver, f);
            IntentFilter sf = new IntentFilter(Intent.ACTION_SCREEN_OFF);
            sf.addAction(Intent.ACTION_SCREEN_ON);
            registerReceiver(screenReceiver, sf);
        }
        uvcControl = new UvcControl(this);
        uvcControl.start();

        try {
            java.util.Set<String> saved = getSharedPreferences(PREF_CTL, MODE_PRIVATE)
                    .getStringSet(PREF_KEEP_OFF, null);
            if (saved != null) keepOff.addAll(saved);
        } catch (Exception ignored) {
        }
    }

    @Override
    public int onStartCommand(Intent intent, int flags, int startId) {
        if (intent == null) { stopSelf(); return START_NOT_STICKY; }
        if (ACTION_STATUS_ONLY.equals(intent.getAction())) {
            postSlotOp(UsbForwardService.this::replayDeviceStates);
            return START_STICKY;
        }

        if (ACTION_STOP_ALL.equals(intent.getAction())) {
            postSlotOp(UsbForwardService.this::stopAllOnThread);
            return START_STICKY;
        }

        if (ACTION_RESUME.equals(intent.getAction())) {
            String[] pen = takePendingStart();
            if (pen != null) {
                targetIp = pen[0];
                targetPort = Integer.parseInt(pen[1].isEmpty() ? "5000" : pen[1]);
                String d = pen[2];
                if (!d.isEmpty()) {
                    Log.i(TAG, "新进程恢复上次那路: " + d);
                    clearKeepOff(d);
                    postSlotOp(() -> addOneDeviceOnThread(d));
                }
            }
            return START_STICKY;
        }
        targetIp = intent.getStringExtra(EXTRA_IP);
        targetPort = intent.getIntExtra(EXTRA_PORT, UvcProto.NET_PORT_DEFAULT);

        if (wifiLock == null) {
            WifiManager wm = (WifiManager) getApplicationContext().getSystemService(Context.WIFI_SERVICE);
            wifiLock = wm.createWifiLock(WifiManager.WIFI_MODE_FULL_HIGH_PERF, "uvc_forward_lock");
            wifiLock.setReferenceCounted(false);
            wifiLock.acquire();
        }

        // 单设备命令（设备列表 UI：单独转发/停止某一路）
        String devName = intent.getStringExtra(UvcProto.EXTRA_DEVICE_NAME);
        String devAction = intent.getStringExtra(UvcProto.EXTRA_DEVICE_ACTION);
        if (devName != null && devAction != null) {
            if (UvcProto.DEVICE_ACTION_START.equals(devAction)) {
                clearKeepOff(devName);
                setHealCount(devName, 0);
                postSlotOp(() -> addOneDeviceOnThread(devName));
            } else if (UvcProto.DEVICE_ACTION_STOP.equals(devAction)) {
                postSlotOp(() -> removeDeviceByNameOnThread(devName));
            }
            return START_STICKY;
        }

        // 用户点“开始转发”= 明确意图：清掉休眠留下的“保持关闭”标记
        keepOff.clear();
        saveKeepOff();
        clearAllHealCounts();

        // 首次启动或全量重扫都走同一串行任务
        postSlotOp(() -> {
            addMissingDevicesOnThread();
            updateNotification(forwardingText());
            replayDeviceStates();
        });
        // meta 周期重发线程（daemon）：保证 PC 端重启后能拿到名称/稳定 key
        if (!repeaterStarted) {
            repeaterStarted = true;
            Thread repeater = new Thread(this::metaRepeaterLoop, "uvc-meta-repeater");
            repeater.setDaemon(true);
            repeater.start();
        }
        return START_STICKY;
    }
    private void replayDeviceStates() {
        for (Slot s : slots) {
            if (s != null && s.active && s.device != null) {
                deviceStateBroadcast(s.device.getDeviceName(), true);
            }
        }
    }

    /** 周期重发所有活动槽的 meta：PC 端随时重启/新开都能拿到名称+稳定 key URL */
    private void metaRepeaterLoop() {
        while (!stopped) {
            try {
                Thread.sleep(8000);
            } catch (InterruptedException e) {
                break;
            }
            try {
                for (Slot s : slots) {
                    if (s != null && s.active && s.device != null) {
                        sendMetaForDevice(s.device, s.sid);
                    }
                }
            } catch (Exception ignored) {}
        }
    }

    private void postSlotOp(Runnable r) {
        Handler h = slotHandler;
        if (h != null) h.post(r);
    }

    private int activeCount() {
        int n = 0;
        for (Slot s : slots) if (s != null && s.active) n++;
        return n;
    }

    /** 槽线程内：增量纳管"已授权且未纳管"的摄像头 */
    private void addMissingDevicesOnThread() {
        List<UsbDevice> cams = new ArrayList<>();
        for (UsbDevice d : usbManager.getDeviceList().values()) {
            if (UvcStreamer.classify(d) != UvcStreamer.UvcKind.NONE) cams.add(d);
        }
        // 按稳定身份排序后再分配槽位：同套设备(VID:PID+序列号)无论插入顺序，
        // 都得到相同的槽位/stream-id，避免序号漂移（左右眼不互换）
        cams.sort((a, b) -> UvcStreamer.deviceKey(a).compareTo(UvcStreamer.deviceKey(b)));
        boolean anyMissingAuth = false;
        for (UsbDevice dev : cams) {
            if (findSlotByDevice(dev) != null) continue; // 已纳管
            // 休眠时关掉的设备：唤醒后保持关闭，不自动拉起
            if (keepOff.contains(UvcStreamer.deviceKey(dev))) continue;
            if (!usbManager.hasPermission(dev)) {
                // ★ Quest (Horizon OS) 差异：dumpsys 显示已授权但 hasPermission()
                // 返回 false，且 requestPermission 1ms 内直接回调拒绝（非用户操作）。
                // 策略调整：仍发起一次授权请求（Pico/手机等正常设备需要），
                // 但**不阻塞纳管** —— 立即继续尝试打开，失败由会话层报告。
                anyMissingAuth = true;
                requestSvcPermission(dev);
            }
            int sid = freeSlotId();
            if (sid < 0) {
                Log.w(TAG, "槽位已满，忽略 " + dev.getDeviceName());
                broadcast(getString(R.string.svc_limit_reached, UvcProto.MAX_STREAMS));
                break;
            }
            startSlotOnThread(sid, dev);
        }
        if (anyMissingAuth && !hasActive()) {
            // 有设备但未授权：若完全没有活动路数，提示用户留意授权弹窗
            broadcast(getString(R.string.svc_please_allow));
        }
    }

    /** 槽线程内：为设备发起一次自动授权请求（同一设备去重，防重复弹窗） */
    private void requestSvcPermission(UsbDevice dev) {
        String name = dev.getDeviceName();
        if (!pendingPerms.add(name)) return; // 已有未决请求
        try {
            Intent intent = new Intent(ACTION_SVC_PERM);
            // ★ 显式限定包名（Android 12+ 隐式 Intent 限制；Quest 上隐式
            // PendingIntent 会导致系统对话框不弹出、回调永不触发）
            intent.setPackage(getPackageName());
            int flags = PendingIntent.FLAG_UPDATE_CURRENT;
            if (Build.VERSION.SDK_INT >= 31) flags |= PendingIntent.FLAG_MUTABLE;
            PendingIntent pi = PendingIntent.getBroadcast(this, 1, intent, flags);
            Log.i(TAG, "自动请求授权: " + name);
            usbManager.requestPermission(dev, pi);
            // ★ 超时兜底：部分系统(Quest/Horizon OS) 不显示 USB 权限对话框，
            // 回调永不触发。3 秒后清理去重标记，让后续 attach/重扫能重试；
            // 若系统实际已授权，下一轮扫描即会正常纳管。
            slotHandler.postDelayed(() -> pendingPerms.remove(name), 3000);
        } catch (Exception e) {
            Log.e(TAG, "自动授权请求失败: " + name, e);
            pendingPerms.remove(name);
        }
    }

    /** 槽线程内：按设备名纳管单一路（设备列表 UI 单独转发用） */
    private void addOneDeviceOnThread(String devName) {
        UsbDevice found = null;
        for (UsbDevice d : usbManager.getDeviceList().values()) {
            if (d.getDeviceName().equals(devName)
                    && UvcStreamer.classify(d) != UvcStreamer.UvcKind.NONE) {
                found = d;
                break;
            }
        }
        if (found == null) {
            broadcast(getString(R.string.svc_device_offline, devName));
            return;
        }
        if (findSlotByDevice(found) != null) {
            broadcast(getString(R.string.svc_already_forwarding, devName));
            return;
        }
        if (!usbManager.hasPermission(found)) {
            // ★ Quest (Horizon OS) 已知差异：dumpsys 显示权限已授予，
            // 但 hasPermission() 返回 false 且 requestPermission 立即回调拒绝。
            // 因此这里不再直接拒绝，改为放行让 openDevice 实际试探 ——
            // 真无权限时 openDevice 会返回 null，由会话层报错即可。
            Log.w(TAG, "hasPermission=false，仍尝试打开(Quest 权限查询差异): "
                    + devName);
        }
        int sid = freeSlotId();
        if (sid < 0) {
            broadcast(getString(R.string.svc_limit_reached_short, UvcProto.MAX_STREAMS));
            return;
        }
        startSlotOnThread(sid, found);
    }

    /** 槽线程内：界面“停止转发”——停掉所有相机但服务保持待命，
     *  否则控制通道会随服务一起消失，PC 端既开不了相机也会判定设备离线。 */
    private void stopAllOnThread() {
        boolean any = false;
        for (int i = 0; i < slots.length; i++) {
            Slot s = slots[i];
            if (s != null && s.active) {
                if (s.device != null) {
                    keepOff.add(UvcStreamer.deviceKey(s.device));
                    deviceStateBroadcast(s.device.getDeviceName(), false);
                }
                stopAndFreeSlotOnThread(i, false, false);
                any = true;
            }
        }
        Log.i(TAG, any ? "界面停止：已关闭全部相机，服务保持待命（PC 端仍可远程开始）"
                       : "界面停止：当前没有在转发的相机，服务保持待命");
        updateNotification(forwardingText());
    }

    /** 槽线程内：按设备名停止单一路 */
    private void removeDeviceByNameOnThread(String devName) {
        for (int i = 0; i < slots.length; i++) {
            Slot s = slots[i];
            if (s != null && s.active && s.device != null
                    && s.device.getDeviceName().equals(devName)) {
                stopAndFreeSlotOnThread(i, false);
                broadcast(getString(R.string.svc_stopped_device, devName));
                if (!hasActive()) {
                    // 保持服务存活：PC 端还要能通过控制通道把这一路再开起来
                    Log.i(TAG, "单设备停止后无活动会话，服务保持待命（不再自停）");
                    updateNotification(forwardingText());
                }
                return;
            }
        }
        broadcast(getString(R.string.svc_not_forwarding, devName));
    }

    private boolean hasActive() {
        for (Slot s : slots) if (s != null && s.active) return true;
        return false;
    }

    /**
     * 从当前设备列表按稳定 key(类型+VID:PID+序列号) 取最新设备对象。
     * 用于规避设备地址漂移（两段式枚举、重插）导致的陈旧 UsbDevice 快照。
     * 找不到（设备已拔出）时返回 null。
     */
    private UsbDevice findLatestByKey(UsbDevice ref) {
        if (ref == null) return null;
        final String key = UvcStreamer.deviceKey(ref);
        for (UsbDevice d : usbManager.getDeviceList().values()) {
            if (key.equals(UvcStreamer.deviceKey(d))) return d;
        }
        return null;
    }

    /** 槽线程内：指定槽启动一路会话 */
    private void startSlotOnThread(int sid, UsbDevice dev) {
        // ★ 设备对象刷新（Quest/Horizon OS 两段式枚举必需）
        // XIAO 类设备插上后会先在 JTAG(303a:1001) 枚举、~2 秒后切换为 UVC(303a:8000)，
        // 期间设备地址从 /dev/bus/usb/001/002 变为 .../001/003。若沿用旧快照对象，
        // UsbUserPermissionManager.checkPermission() 会按已失效的地址查表而抛
        // SecurityException（"User has not given ... permission"），即使权限其实已授予。
        // 这里按 VID:PID+序列号重新从 getDeviceList() 取最新对象。
        UsbDevice fresh = findLatestByKey(dev);
        if (fresh != null && fresh != dev) {
            Log.i(TAG, "设备对象已刷新: " + dev.getDeviceName() + " -> "
                    + fresh.getDeviceName());
            dev = fresh;
        }
        final UvcStreamer.UvcKind kind = UvcStreamer.classify(dev);
        final String label = "路" + (sid + 1) + "[" + dev.getDeviceName() + "]";

        FrameSender fs = new FrameSender((sent, frags, qd) ->
                Log.d(TAG, "net s" + sid + ": frames=" + sent));
        fs.setStreamId(sid);
        // ★ 反向控制：接收端可下发规格（仅新增监听，不影响收流/发送逻辑）
        final UsbDevice specDev = dev;
        fs.setSpecListener((rsid, w, h, fps, fmt) -> applyRemoteSpec(specDev, w, h, fps, fmt));
        try {
            fs.start(targetIp, targetPort);
        } catch (Exception e) {
            Log.e(TAG, "sender 启动失败", e);
            broadcast(label + ": 网络启动失败 " + e.getMessage());
            return;
        }

        Slot slot = new Slot();
        slot.sid = sid;
        slot.device = dev;
        slot.kind = kind;
        slot.sender = fs;
        // 独立连接：仅用于读 UVC 描述符里的摄像头名称(读名不占用流会话的连接)
        // 失败时补发一次权限请求：设备地址漂移后旧地址的授权不被系统认可，
        // 需针对新地址重新请求（Quest/Horizon OS 两段式枚举场景）。
        try {
            slot.conn = usbManager.openDevice(dev);
        } catch (Exception e) {
            Log.w(TAG, "读名连接打开失败，重发授权请求: " + e.getMessage());
            requestSvcPermission(dev);
        }
        // 能力表只读一次并缓存：切换规格走的是「停→起」，若每次都全量枚举描述符，
        // 容易和旧会话的释放撞上（相机卡死）。缓存后后续启动零开销。
        final String specKey = UvcStreamer.deviceKey(dev);
        slot.specsJson = getSharedPreferences("uvc_spec_cache", MODE_PRIVATE)
                .getString(specCacheKey(specKey), null);
        if (slot.specsJson == null && slot.conn != null) {
            try {
                slot.specsJson = buildSpecsJson(UvcDescriptors.read(slot.conn, dev));
                if (slot.specsJson != null) {
                    getSharedPreferences("uvc_spec_cache", MODE_PRIVATE).edit()
                            .putString(specCacheKey(specKey), slot.specsJson).apply();
                }
            } catch (Exception e) {
                Log.w(TAG, "读规格表失败: " + e.getMessage());
            }
        }
        try {
            if (kind == UvcStreamer.UvcKind.BULK) {
                UvcStreamer st = new UvcStreamer(usbManager, new UvcStreamer.Listener() {
                    @Override
                    public void onFrame(byte[] jpeg) { fs.submit(jpeg); }

                    @Override
                    public void onState(String text) {
                        broadcast(label + "(BULK): " + text);
                    }

                    @Override
                    public void onStats(float fps, int avgBytes) {
                        updateNotification(getString(R.string.notify_forwarding_stats,
                                activeCount(), label,
                                String.format(java.util.Locale.US, "%.0f fps", fps)));
                    }
                });
                st.start(dev, UvcProto.FRAME_INTERVAL_60);
                slot.bulk = st;
            } else {
                IsoUvcSession iso = new IsoUvcSession(this, dev, fs,
                        new IsoUvcSession.Listener() {
                            @Override
                            public void onFrame(byte[] jpeg) { fs.submit(jpeg); }

                            @Override
                            public void onState(String text) {
                                broadcast(label + "(ISO): " + text);
                            }
                        });
                iso.start();
                slot.iso = iso;
            }
        } catch (Exception e) {
            Log.e(TAG, "会话启动失败", e);
            broadcast(label + ": 启动失败 " + e.getMessage());
            try { fs.stop(); } catch (Exception ignored) {}
            return;
        }
        slots[sid] = slot;
        slot.active = true;
        // ★ 本进程打开成功但一帧不出（休眠后常见）→ 换新进程重试，这是唯一可靠的自愈方式
        final int sidChk = sid;
        final String devChk = dev.getDeviceName();
        slotHandler.postDelayed(() -> {
            Slot s2 = slots[sidChk];
            if (s2 == null || !s2.active || s2.sender == null) return;
            if (s2.sender.getSentFrames() > 0) {                 // 正常出帧
                setHealCount(devChk, 0);
                return;
            }
            if (s2.iso != null && s2.iso.getLastFrameAt() > 0) return;
            // 打开失败（-99 多为设备正在重枚举 / 接口还没释放完）。
            // 先在本进程内重试（用户看不到任何重启），两次都不行才换进程，最后才放弃。
            if (s2.iso != null && !s2.iso.isOpened()) {
                int n0 = healCount(devChk);
                setHealCount(devChk, n0 + 1);
                if (n0 < 2) {
                    long delay = (n0 == 0) ? 1500L : 3000L;
                    Log.w(TAG, "该路打开失败，进程内重试（" + delay + "ms 后，第 "
                            + (n0 + 1) + "/2 次）: " + devChk);
                    slotHandler.postDelayed(() -> {
                        UsbDevice d = findDeviceByName(devChk);
                        if (d == null) return;
                        // 关键：这里不能允许“结束进程”，否则重试把自己杀了
                        stopAndFreeSlotOnThread(sidChk, false, false);
                        startSlotOnThread(sidChk, d);
                    }, delay);
                    return;
                }
                if (n0 == 2) {
                    Log.w(TAG, "进程内重试仍失败，换新进程最后试一次: " + devChk);
                    savePendingStart(devChk);
                    armSelfRestart(4000);
                    dieWithProcess("打开失败换进程");
                    return;
                }
                Log.w(TAG, "该路连续打开失败 " + (n0 + 1) + " 次，停止自动重试: " + devChk);
                broadcast(getString(R.string.msg_cam_open_failed));
                // ★ 关键：把这一路真正撤掉，否则 UI 会一直显示"转发中"、PC 会一直显示"等待画面"
                stopAndFreeSlotOnThread(sidChk, false, false);
                deviceStateBroadcast(devChk, false);
                setHealCount(devChk, 0);      // 下次用户点开始重新计次
                clearPendingStart();
                return;
            }
            int n = healCount(devChk);
            if (n >= 2) {
                Log.w(TAG, "该路连续 " + n + " 次无画面，停止自动重试: " + devChk);
                broadcast(getString(R.string.msg_no_frame_giveup));
                return;
            }
            setHealCount(devChk, n + 1);
            Log.w(TAG, "打开成功但 0 帧，换新进程重试（第 " + (n + 1) + "/2 次）: " + devChk);
            savePendingStart(devChk);
            armSelfRestart(1500);
            dieWithProcess("无画面自愈");
        }, 2500);
        // ★ 无帧自愈：切换规格后某些相机可能停在"已连上但不出帧"的状态，
        //   6 秒内没有新帧就自动重启这一路（最多 2 次），避免只能靠插拔恢复。
        final String watchKey = dev.getDeviceName();
        final int sidWatch = sid;
        final UsbDevice devWatch = dev;
        slot.lastFrames = fs.getSentFrames();
        updateNotification(forwardingText());
        broadcast(getString(R.string.svc_joined, label, kind));
        deviceStateBroadcast(dev.getDeviceName(), true);
        // 发送元数据（sid=255 控制包）：接收端显示摄像头名称 + 稳定 key(用于固定 URL)
        sendMetaForDevice(dev, sid);
    }

    /** 组装并发送某设备的 meta 包（槽线程/周期线程均可调用，sendMeta 自带线程安全） */
    private void sendMetaForDevice(UsbDevice dev, int sid) {
        try {
            Slot s = findSlotByDevice(dev);
            if (s == null || s.sender == null) return;
            String key = UvcStreamer.deviceKey(dev);
            StringBuilder js = new StringBuilder("{\"sid\":").append(sid)
                    .append(",\"name\":\"").append(UvcStreamer.jsonEscape(
                            UvcStreamer.deviceDisplayName(dev, s.conn)))
                    .append("\",\"kind\":\"").append(UvcStreamer.classify(dev))
                    .append("\",\"key\":\"").append(UvcStreamer.jsonEscape(key)).append('"');
            // 支持的规格组合（接收端据此列出可选项）
            if (s.specsJson != null) {
                js.append(",\"specs\":").append(s.specsJson);
                // ★ 优先上报「实际生效」的规格（自动档时偏好是空，只有它才准）
                String curJson = null;
                if (s.iso != null) curJson = specTextToJson(s.iso.getActiveSpecText());
                if (curJson == null) {
                    UvcSpecPrefs.Spec cur = UvcSpecPrefs.parse(UvcSpecPrefs.get(this, key));
                    if (cur != null) {
                        curJson = "{\"w\":" + cur.width + ",\"h\":" + cur.height
                                + ",\"fps\":" + cur.fps + ",\"fmt\":\""
                                + (cur.frameFormat == UvcDescriptors.FRAME_FORMAT_MJPEG ? "MJPG" : "YUYV")
                                + "\"}";
                    }
                }
                if (curJson != null) js.append(",\"cur\":").append(curJson);
            }
            js.append('}');
            s.sender.sendMeta(js.toString());
        } catch (Exception ignored) {}
    }

    /**
     * 接收端下发的规格：写入该设备的规格偏好，再用现有「停 → 起」流程重启这一路。
     * 只调用既有接口，不改动识别与发送逻辑。
     */
    private void applyRemoteSpec(UsbDevice dev, int w, int h, int fps, String fmt) {
        try {
            if (w <= 0 || h <= 0) return;
            int frameFormat = ("MJPG".equalsIgnoreCase(fmt) || "MJPEG".equalsIgnoreCase(fmt))
                    ? UvcDescriptors.FRAME_FORMAT_MJPEG : UvcDescriptors.FRAME_FORMAT_YUYV;
            String key = UvcStreamer.deviceKey(dev);
            UvcSpecPrefs.set(this, key, UvcSpecPrefs.encode(frameFormat, w, h, fps));
            Log.i(TAG, "远端规格已保存: " + key + " -> " + w + "x" + h + "@" + fps + " " + fmt);
            broadcast("规格已切换: " + w + "x" + h + "@" + fps + " " + fmt);
            restartSlotByDevice(dev);
        } catch (Exception e) {
            Log.w(TAG, "远端规格应用失败: " + e);
        }
    }

    /** 在 USB 线程里重启该设备所在的槽（与界面切换规格同一条路径） */
    private void restartSlotByDevice(final UsbDevice dev) {
        slotHandler.post(() -> {
            int idx = -1;
            for (int i = 0; i < slots.length; i++) {
                Slot s = slots[i];
                if (s != null && s.active && s.device != null && s.device.equals(dev)) {
                    idx = i;
                    break;
                }
            }
            if (idx < 0) return;
            final int sid = slots[idx].sid;
            stopAndFreeSlotOnThread(idx, false);
            slotHandler.postDelayed(() -> startSlotOnThread(sid, dev), 700);
        });
    }

    /** "MJPEG 640x320@30" / "640x320" → {"w":640,"h":320,"fps":30,"fmt":"MJPG"} */
    private static String specTextToJson(String t) {
        if (t == null || t.trim().isEmpty()) return null;
        try {
            String s = t.trim();
            String fmt = (s.startsWith("YUYV")) ? "YUYV" : "MJPG";
            java.util.regex.Matcher m = java.util.regex.Pattern
                    .compile("(\\d+)\\s*x\\s*(\\d+)(?:\\s*@\\s*(\\d+))?").matcher(s);
            if (!m.find()) return null;
            int w = Integer.parseInt(m.group(1));
            int h = Integer.parseInt(m.group(2));
            int fps = (m.group(3) != null) ? Integer.parseInt(m.group(3)) : 0;
            return "{\"w\":" + w + ",\"h\":" + h + ",\"fps\":" + fps + ",\"fmt\":\"" + fmt + "\"}";
        } catch (Exception e) {
            return null;
        }
    }

    private static String specCacheKey(String key) {
        return key == null ? "unknown" : key.replace(':', '_').replace(' ', '_');
    }

    private final java.util.HashMap<String, Integer> retryMap = new java.util.HashMap<>();

    /** 能力表 → 规格 JSON（受单包 1200 字节限制，超长截断） */
    private static String buildSpecsJson(java.util.List<UvcDescriptors.Format> table) {
        if (table == null || table.isEmpty()) return null;
        StringBuilder sb = new StringBuilder("[");
        java.util.LinkedHashSet<String> seen = new java.util.LinkedHashSet<>();
        outer:
        for (UvcDescriptors.Format f : table) {
            String fmt = (f.frameFormat == UvcDescriptors.FRAME_FORMAT_MJPEG) ? "MJPG" : "YUYV";
            for (UvcDescriptors.Frame fr : f.frames) {
                if (fr.width <= 0 || fr.height <= 0) continue;
                float[] fpss = fr.fps();
                if (fpss.length == 0) {
                    if (!seen.add(fmt + fr.width + fr.height)) continue;
                    if (!appendSpec(sb, fmt, fr.width, fr.height, 0)) break outer;
                } else {
                    for (float v : fpss) {
                        int r = Math.round(v);
                        if (r <= 0 || !seen.add(fmt + fr.width + fr.height + r)) continue;
                        if (!appendSpec(sb, fmt, fr.width, fr.height, r)) break outer;
                    }
                }
            }
        }
        sb.append(']');
        return sb.length() > 2 ? sb.toString() : null;
    }

    private static boolean appendSpec(StringBuilder sb, String fmt, int w, int h, int fps) {
        String item = (sb.length() > 1 ? "," : "") + "{\"fmt\":\"" + fmt + "\",\"w\":" + w
                + ",\"h\":" + h + ",\"fps\":" + fps + "}";
        if (sb.length() + item.length() + 2 > 1100) return false;   // 留给 meta 其它字段
        sb.append(item);
        return true;
    }

    /** 槽线程内：拔出设备只停对应槽 */
    private void removeDeviceSlotOnThread(UsbDevice dev) {
        for (int i = 0; i < slots.length; i++) {
            Slot s = slots[i];
            if (s != null && s.active && s.device != null && s.device.equals(dev)) {
                stopAndFreeSlotOnThread(i, true);  // 设备已拔出：跳过与设备的 native 交互
                broadcast(getString(R.string.svc_detached));
                if (!hasActive()) {
                    Log.i(TAG, "无活动会话，服务保持待命（PC 端仍可远程开始）");
                    updateNotification(forwardingText());
                }
                return;
            }
        }
    }

    /** 槽线程内：停止并释放指定槽（deviceGone=true 表示设备已拔出，跳过原生停流交互） */
    private void stopAndFreeSlotOnThread(int i, boolean deviceGone) {
        stopAndFreeSlotOnThread(i, deviceGone, true);
    }

    /**
     * @param allowExit 会话从未出帧时是否允许“结束进程避开 native 崩溃”。
     *                  重试 / 休眠关闭 / onDestroy 场景必须传 false，否则会把正在重试的进程直接杀掉。
     */
    private void stopAndFreeSlotOnThread(int i, boolean deviceGone, boolean allowExit) {
        Slot s = slots[i];
        if (s == null) return;
        slots[i] = null;
        String devName = s.device != null ? s.device.getDeviceName() : null;
        if (s.bulk != null) { try { s.bulk.stop(); } catch (Exception ignored) {} }
        boolean neverDelivered = false;
        if (s.iso != null) {
            neverDelivered = (s.iso.getLastFrameAt() == 0);
            // 从未出过帧的会话：native 预览线程不存在，stopPreview 会 pthread_join 到坏句柄 → SIGABRT
            if (!neverDelivered) {
                try {
                    if (deviceGone) s.iso.stopForDetach(); else s.iso.stop();
                } catch (Exception ignored) {}
                // ★ 关完会话再发 STREAM_OFF：接口仍被 libuvc 占用时控制传输必失败(-1)，
                //   关闭命令根本到不了相机（表现就是相机灯一直亮）。
                if (!deviceGone && s.device != null) {
                    try { UvcPowerOff.streamOff(this, s.device); } catch (Exception ignored) {}
                }
            }
        }
        if (s.sender != null) { try { s.sender.stop(); } catch (Exception ignored) {} }
        // 关闭读名用的独立连接(拔出时设备已不在，直接吞异常)
        if (s.conn != null) { try { s.conn.close(); } catch (Exception ignored) {} }
        s.active = false;
        updateNotification(forwardingText());
        if (devName != null) deviceStateBroadcast(devName, false);
        if (neverDelivered && !destroying && allowExit) {
            // 接口被这个坏会话占着，只有进程退出才能还给系统。
            // ★ 服务正在销毁时 slotHandler 已被置空，且马上整进程就没了，不能再 post（曾因此 NPE 崩溃）
            Handler h = slotHandler;
            if (h != null) {
                h.postDelayed(() -> dieWithProcess("停止时会话从未出帧，避开崩溃"), 300);
            }
        }
    }

    private Slot findSlotByDevice(UsbDevice dev) {
        for (Slot s : slots) {
            if (s != null && s.active && s.device != null && s.device.equals(dev)) return s;
        }
        return null;
    }

    private int freeSlotId() {
        for (int i = 0; i < slots.length; i++) {
            if (slots[i] == null || !slots[i].active) return i;
        }
        return -1;
    }

    @Override
    public void onDestroy() {
        destroying = true;
        stopped = true;
        Handler h = slotHandler;
        slotHandler = null;
        if (h != null) {
            // 在槽线程完成收尾后再退出线程
            h.post(() -> {
                for (int i = 0; i < slots.length; i++) {
                    if (slots[i] != null) stopAndFreeSlotOnThread(i, false);
                }
                if (slotThread != null) slotThread.quitSafely();
            });
        }
        if (wifiLock != null && wifiLock.isHeld()) { try { wifiLock.release(); } catch (Exception ignored) {} wifiLock = null; }
        try { if (uvcControl != null) uvcControl.stop(); } catch (Exception ignored) {}
        try { unregisterReceiver(screenReceiver); } catch (Exception ignored) {}
        try { unregisterReceiver(usbReceiver); } catch (Exception ignored) {}
        broadcast(getString(R.string.svc_all_stopped));
        super.onDestroy();
    }

    @Override
    public IBinder onBind(Intent intent) { return null; }

    private void createChannel() {
        NotificationManager nm = (NotificationManager) getSystemService(NOTIFICATION_SERVICE);
        if (Build.VERSION.SDK_INT >= 26 && nm.getNotificationChannel(CHANNEL_ID) == null) {
            NotificationChannel c = new NotificationChannel(CHANNEL_ID,
                    getString(R.string.notify_channel), NotificationManager.IMPORTANCE_LOW);
            nm.createNotificationChannel(c);
        }
    }

    private Notification buildNotification(String text) {
        PendingIntent pi = PendingIntent.getActivity(this, 0,
                new Intent(this, MainActivity.class),
                PendingIntent.FLAG_IMMUTABLE | PendingIntent.FLAG_UPDATE_CURRENT);
        return new NotificationCompat.Builder(this, CHANNEL_ID)
                .setSmallIcon(android.R.drawable.ic_menu_camera)
                .setContentTitle(getString(R.string.notify_title))
                .setContentText(text)
                .setOngoing(true)
                .setContentIntent(pi)
                .build();
    }

    /** 统一的"转发中 N 路 → ip:port"通知文案 */
    private String forwardingText() {
        return getString(R.string.notify_forwarding, activeCount(),
                targetIp, targetPort);
    }

    private void updateNotification(String text) {
        NotificationManager nm = (NotificationManager) getSystemService(NOTIFICATION_SERVICE);
        if (nm != null) nm.notify(NOTIFY_ID, buildNotification(text));
    }

    private void broadcast(String text) {
        if (text != null) {
            Intent i = new Intent(UvcProto.ACTION_STATUS);
            i.setPackage(getPackageName());
            i.putExtra(UvcProto.EXTRA_STATUS, text);
            sendBroadcast(i);
        }
    }

    /** 设备级活动状态广播（MainActivity 设备列表同步按钮用） */
    private void deviceStateBroadcast(String devName, boolean active) {
        Intent i = new Intent(UvcProto.ACTION_DEVICE_STATE);
        i.setPackage(getPackageName());
        i.putExtra(UvcProto.EXTRA_DEVICE_NAME, devName);
        i.putExtra(UvcProto.EXTRA_DEVICE_ACTIVE, active);
        // 附带该路**实际生效**的视频规格（ISO 才有），让 UI 显示「自动（MJPEG 640x480@120）」
        if (active && devName != null && slots != null) {
            for (Slot s : slots) {
                if (s != null && s.active && s.device != null
                        && devName.equals(s.device.getDeviceName())) {
                    if (s.iso != null) {
                        String spec = s.iso.getActiveSpecText();
                        if (spec != null) i.putExtra(UvcProto.EXTRA_DEVICE_SPEC, spec);
                    }
                    break;
                }
            }
        }
        sendBroadcast(i);
    }
}
