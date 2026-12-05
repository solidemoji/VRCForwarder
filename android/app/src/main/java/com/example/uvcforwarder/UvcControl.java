package com.example.uvcforwarder;

import android.util.Log;

import java.net.DatagramPacket;
import java.net.DatagramSocket;
import java.net.InetSocketAddress;
import java.nio.charset.StandardCharsets;

/**
 * PC 接收端 → 设备侧 的控制通道（UDP 固定端口）。
 * 包格式："UC" + JSON，例如 {"cmd":"stop","key":"1:0C45:636D:SN0001"}
 * 处理：start / stop / ping（ping 用于接收端判断设备是否还在线）
 */
public final class UvcControl {

    private static final String TAG = "UVC_CTRL";

    private final UsbForwardService svc;
    private volatile boolean running;
    private DatagramSocket sock;
    private Thread thread;

    public UvcControl(UsbForwardService svc) {
        this.svc = svc;
    }

    public void start() {
        if (running) return;
        running = true;
        thread = new Thread(this::loop, "uvc-control");
        thread.setDaemon(true);
        thread.start();
    }

    public void stop() {
        running = false;
        try {
            if (sock != null) sock.close();
        } catch (Exception ignored) {
        }
        sock = null;
        thread = null;
    }

    private void loop() {
        try {
            sock = new DatagramSocket(null);
            sock.setReuseAddress(true);
            sock.bind(new InetSocketAddress(UvcProto.CONTROL_PORT));
            sock.setSoTimeout(1000);
            Log.i(TAG, "控制通道监听 UDP " + UvcProto.CONTROL_PORT);
            byte[] buf = new byte[2048];
            while (running) {
                DatagramPacket p = new DatagramPacket(buf, buf.length);
                try {
                    sock.receive(p);
                } catch (java.net.SocketTimeoutException e) {
                    continue;
                } catch (Exception e) {
                    if (!running) break;
                    continue;
                }
                String msg = new String(p.getData(), 0, p.getLength(), StandardCharsets.UTF_8);
                if (!msg.startsWith("UC")) continue;
                String reply = svc.handleControl(msg.substring(2));
                if (reply != null) {
                    try {
                        byte[] out = reply.getBytes(StandardCharsets.UTF_8);
                        sock.send(new DatagramPacket(out, out.length, p.getAddress(), p.getPort()));
                    } catch (Exception ignored) {
                    }
                }
            }
        } catch (Exception e) {
            Log.w(TAG, "控制通道异常: " + e);
        }
    }
}
