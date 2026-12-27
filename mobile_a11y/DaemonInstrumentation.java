package dev.uitest.a11ydaemon;

import android.accessibilityservice.AccessibilityServiceInfo;
import android.app.Instrumentation;
import android.app.UiAutomation;
import android.graphics.Bitmap;
import android.graphics.Rect;
import android.net.Credentials;
import android.net.LocalServerSocket;
import android.net.LocalSocket;
import android.os.Build;
import android.os.Bundle;
import android.os.SystemClock;
import android.util.Base64;
import android.view.InputDevice;
import android.view.KeyEvent;
import android.view.MotionEvent;
import android.view.accessibility.AccessibilityEvent;
import android.view.accessibility.AccessibilityNodeInfo;
import android.view.accessibility.AccessibilityWindowInfo;
import java.io.BufferedReader;
import java.io.BufferedWriter;
import java.io.ByteArrayOutputStream;
import java.io.InputStreamReader;
import java.io.OutputStreamWriter;
import java.lang.reflect.Method;
import java.nio.charset.StandardCharsets;
import java.security.MessageDigest;
import java.util.ArrayList;
import java.util.List;
import java.util.Locale;
import java.util.concurrent.TimeoutException;
import java.util.concurrent.atomic.AtomicBoolean;
import java.util.concurrent.atomic.AtomicLong;

/**
 * Persistent unrooted on-device Android Accessibility daemon.
 *
 * Replaces repeated `uiautomator dump` subprocesses with a single long-lived
 * Instrumentation process communicating over an authenticated abstract Unix socket
 * (adbd uid 2000/0 + bearer token), combining:
 * - TalkBack-safe UiAutomation (FLAG_DONT_SUPPRESS_ACCESSIBILITY_SERVICES)
 * - Event-driven dirty tracking (OnAccessibilityEventListener + monotonic eventSeq)
 * - Deterministic sequential DFS traversal & direct UTF-8 JSON serialization
 * - Bounded waitForIdle (never hangs on continuous animations)
 */
public final class DaemonInstrumentation extends Instrumentation {
    private static final int MAX_NODES = 4000;
    private static final int MAX_DEPTH = 48;
    private static final long CACHE_MAX_AGE_MS = 350L;
    private static final int RELEVANT_EVENTS =
            AccessibilityEvent.TYPE_WINDOW_CONTENT_CHANGED
            | AccessibilityEvent.TYPE_WINDOW_STATE_CHANGED
            | AccessibilityEvent.TYPE_WINDOWS_CHANGED
            | AccessibilityEvent.TYPE_VIEW_SCROLLED
            | AccessibilityEvent.TYPE_VIEW_FOCUSED
            | AccessibilityEvent.TYPE_VIEW_CLICKED
            | AccessibilityEvent.TYPE_VIEW_TEXT_CHANGED
            | AccessibilityEvent.TYPE_VIEW_SELECTED;

    private String socketName = "uitest-a11y";
    private String authToken = "";
    private final AtomicLong eventSeq = new AtomicLong(1L);
    private final AtomicLong lastEventUptimeMs = new AtomicLong(0L);
    private final AtomicBoolean running = new AtomicBoolean(true);
    private long startedUptimeMs = 0L;

    private UiAutomation automation;
    private long cachedSeq = -1L;
    private long cachedAtUptimeMs = 0L;
    private String cachedBodyJson = null;
    private boolean cachedInvalidated = false;
    private long cachedExtractMs = 0L;
    private boolean cachedActiveOnly = false;

    @Override
    public void onCreate(Bundle arguments) {
        super.onCreate(arguments);
        if (arguments != null) {
            String sock = arguments.getString("socket");
            if (sock != null && !sock.isEmpty()) {
                socketName = sock;
            }
            String tok = arguments.getString("token");
            if (tok != null) {
                authToken = tok;
            }
        }
        start();
    }

    @Override
    public void onStart() {
        startedUptimeMs = SystemClock.uptimeMillis();

        try {
            automation = connectUiAutomation();
            configureServiceInfo(automation);
            automation.setOnAccessibilityEventListener(new UiAutomation.OnAccessibilityEventListener() {
                @Override
                public void onAccessibilityEvent(AccessibilityEvent event) {
                    if (event != null && (event.getEventType() & RELEVANT_EVENTS) != 0) {
                        eventSeq.incrementAndGet();
                        lastEventUptimeMs.set(SystemClock.uptimeMillis());
                    }
                }
            });

            LocalServerSocket server = new LocalServerSocket(socketName);
            System.out.println("UITA_A11Y_READY socket=" + socketName);
            System.out.flush();

            try {
                while (running.get()) {
                    LocalSocket client = server.accept();
                    handleClient(client);
                }
            } finally {
                try {
                    server.close();
                } catch (Throwable ignored) {
                }
            }
        } catch (Throwable t) {
            System.err.println("UITA_A11Y_ERROR " + t.getClass().getSimpleName() + ": " + t.getMessage());
            System.err.flush();
        } finally {
            if (automation != null) {
                try {
                    automation.setOnAccessibilityEventListener(null);
                } catch (Throwable ignored) {
                }
            }
            try {
                finish(0, new Bundle());
            } catch (Throwable ignored) {
                // During session teardown (e.g. adb shell am instrument exit), the host
                // IUiAutomationConnection binder may already be dead, causing
                // UiAutomation.disconnect() inside Instrumentation.finish() to throw
                // RuntimeException(DeadObjectException). Swallow it so the instrumentation
                // thread exits cleanly without logging a FATAL EXCEPTION to crash logcat.
            }
        }
    }

    private UiAutomation connectUiAutomation() {
        if (Build.VERSION.SDK_INT >= 24) {
            try {
                return getUiAutomation(UiAutomation.FLAG_DONT_SUPPRESS_ACCESSIBILITY_SERVICES);
            } catch (Throwable ignored) {
            }
        }
        return getUiAutomation();
    }

    private void configureServiceInfo(UiAutomation ua) {
        try {
            AccessibilityServiceInfo info = ua.getServiceInfo();
            if (info != null) {
                info.flags |= AccessibilityServiceInfo.FLAG_RETRIEVE_INTERACTIVE_WINDOWS
                        | AccessibilityServiceInfo.FLAG_INCLUDE_NOT_IMPORTANT_VIEWS
                        | AccessibilityServiceInfo.FLAG_REPORT_VIEW_IDS;
                ua.setServiceInfo(info);
            }
        } catch (Throwable ignored) {
        }
    }

    private boolean clearAccessibilityCache(UiAutomation ua) {
        if (Build.VERSION.SDK_INT >= 34) {
            try {
                Method clear = UiAutomation.class.getMethod("clearCache");
                Object ok = clear.invoke(ua);
                if (ok instanceof Boolean && ((Boolean) ok).booleanValue()) {
                    return true;
                }
            } catch (Throwable ignored) {
            }
        }
        try {
            AccessibilityServiceInfo info = ua.getServiceInfo();
            if (info != null) {
                ua.setServiceInfo(info);
                return true;
            }
        } catch (Throwable ignored) {
        }
        return false;
    }

    private void handleClient(LocalSocket client) {
        try {
            Credentials creds = client.getPeerCredentials();
            if (creds == null || (creds.getUid() != 2000 && creds.getUid() != 0)) {
                client.close();
                return;
            }
            BufferedReader reader = new BufferedReader(
                    new InputStreamReader(client.getInputStream(), StandardCharsets.UTF_8));
            BufferedWriter writer = new BufferedWriter(
                    new OutputStreamWriter(client.getOutputStream(), StandardCharsets.UTF_8));

            String line;
            while (running.get() && (line = reader.readLine()) != null) {
                line = line.trim();
                if (line.isEmpty()) {
                    continue;
                }
                String reply;
                try {
                    reply = dispatchLine(line);
                } catch (Throwable t) {
                    reply = "{\"ok\":false,\"error\":\"internal_" + t.getClass().getSimpleName() + "\"}";
                }
                writer.write(reply);
                writer.write('\n');
                writer.flush();
                if (!running.get()) {
                    break;
                }
            }
        } catch (Throwable ignored) {
        } finally {
            try {
                client.close();
            } catch (Throwable ignored) {
            }
        }
    }

    private boolean verifyToken(String provided) {
        if (authToken.isEmpty()) {
            return true;
        }
        if (provided == null) {
            return false;
        }
        return MessageDigest.isEqual(
                authToken.getBytes(StandardCharsets.UTF_8),
                provided.getBytes(StandardCharsets.UTF_8));
    }

    /**
     * Line protocol: `<token> <cmd> [key=val ...]`
     * Commands: ping, status, invalidate, windows, tap, swipe, path, multi, key, set_text, screenshot, snapshot, quit
     */
    private String dispatchLine(String line) {
        String[] parts = line.split("\\s+");
        if (parts.length < 2) {
            return "{\"ok\":false,\"error\":\"malformed_request\"}";
        }
        if (!verifyToken(parts[0])) {
            return "{\"ok\":false,\"error\":\"unauthorized\"}";
        }
        String cmd = parts[1];
        if ("ping".equals(cmd)) {
            return "{\"ok\":true,\"event_seq\":" + eventSeq.get()
                    + ",\"uptime_ms\":" + (SystemClock.uptimeMillis() - startedUptimeMs) + "}";
        }
        if ("status".equals(cmd)) {
            long now = SystemClock.uptimeMillis();
            long lastEv = lastEventUptimeMs.get();
            long quietMs = lastEv > 0 ? Math.max(0L, now - lastEv) : (now - startedUptimeMs);
            return "{\"ok\":true,\"event_seq\":" + eventSeq.get()
                    + ",\"quiet_ms\":" + quietMs
                    + ",\"uptime_ms\":" + (now - startedUptimeMs) + "}";
        }
        if ("invalidate".equals(cmd)) {
            boolean cleared = clearAccessibilityCache(automation);
            cachedSeq = -1L;
            cachedBodyJson = null;
            eventSeq.incrementAndGet();
            return "{\"ok\":true,\"cache_invalidated\":" + cleared
                    + ",\"event_seq\":" + eventSeq.get() + "}";
        }
        if ("quit".equals(cmd)) {
            running.set(false);
            return "{\"ok\":true,\"closing\":true}";
        }
        if ("windows".equals(cmd)) {
            return handleWindows();
        }
        if ("tap".equals(cmd)) {
            return handleTap(parts);
        }
        if ("swipe".equals(cmd)) {
            return handleSwipe(parts);
        }
        if ("path".equals(cmd)) {
            return handlePath(parts);
        }
        if ("multi".equals(cmd)) {
            return handleMulti(parts);
        }
        if ("key".equals(cmd)) {
            return handleKey(parts);
        }
        if ("set_text".equals(cmd)) {
            return handleSetText(parts);
        }
        if ("screenshot".equals(cmd)) {
            return handleScreenshot(parts);
        }
        if ("snapshot".equals(cmd)) {
            boolean forceRefresh = false;
            boolean includeHidden = true;
            boolean activeOnly = false;
            int waitIdleMs = 0;
            int waitQuietMs = 80;
            int maxDepth = MAX_DEPTH;
            for (int i = 2; i < parts.length; i++) {
                String arg = parts[i];
                if ("force=1".equals(arg)) {
                    forceRefresh = true;
                } else if ("hidden=0".equals(arg)) {
                    includeHidden = false;
                } else if ("scope=active".equals(arg)) {
                    activeOnly = true;
                } else if (arg.startsWith("idle=")) {
                    waitIdleMs = parseInt(arg.substring(5), 0);
                } else if (arg.startsWith("quiet=")) {
                    waitQuietMs = parseInt(arg.substring(6), 80);
                } else if (arg.startsWith("depth=")) {
                    maxDepth = Math.max(1, Math.min(MAX_DEPTH, parseInt(arg.substring(6), MAX_DEPTH)));
                }
            }
            return captureSnapshotJson(forceRefresh, includeHidden, activeOnly, waitIdleMs, waitQuietMs, maxDepth);
        }
        return "{\"ok\":false,\"error\":\"unknown_command\"}";
    }

    private static int parseInt(String s, int fallback) {
        try {
            return Integer.parseInt(s);
        } catch (NumberFormatException e) {
            return fallback;
        }
    }

    private void markMutated() {
        cachedSeq = -1L;
        cachedBodyJson = null;
        eventSeq.incrementAndGet();
    }

    private static void recycleQuietly(AccessibilityNodeInfo node) {
        if (node != null && Build.VERSION.SDK_INT < 33) {
            try {
                node.recycle();
            } catch (Throwable ignored) {
            }
        }
    }

    private static Rect parseBoundsRect(String spec) {
        if (spec == null || spec.isEmpty()) {
            return null;
        }
        String[] nums = spec.split(",");
        if (nums.length != 4) {
            return null;
        }
        try {
            int x = Integer.parseInt(nums[0]);
            int y = Integer.parseInt(nums[1]);
            int w = Integer.parseInt(nums[2]);
            int h = Integer.parseInt(nums[3]);
            if (w <= 0 || h <= 0) {
                return null;
            }
            return new Rect(x, y, x + w, y + h);
        } catch (NumberFormatException e) {
            return null;
        }
    }

    private static String readEditableText(AccessibilityNodeInfo node) {
        if (node == null) {
            return "";
        }
        boolean showingHint = Build.VERSION.SDK_INT >= 26 && node.isShowingHintText();
        if (showingHint) {
            return "";
        }
        CharSequence cur = node.getText();
        return cur != null ? cur.toString() : "";
    }

    private static boolean isMaskChar(char c) {
        return c == '\u2022' || c == '\u25cf' || c == '*' || c == '\u2219' || c == '\u25e6' || c == '\u25aa';
    }

    private static boolean isMaskedBullets(String s) {
        if (s == null || s.isEmpty()) {
            return false;
        }
        int len = s.length();
        boolean allMask = true;
        for (int i = 0; i < len; i++) {
            if (!isMaskChar(s.charAt(i))) {
                allMask = false;
                break;
            }
        }
        if (allMask) {
            return true;
        }
        if (len >= 2) {
            for (int i = 0; i < len - 1; i++) {
                if (!isMaskChar(s.charAt(i))) {
                    return false;
                }
            }
            return true;
        }
        return false;
    }

    private static boolean isImeVisible(UiAutomation ua) {
        if (ua == null || Build.VERSION.SDK_INT < Build.VERSION_CODES.LOLLIPOP) {
            return false;
        }
        List<AccessibilityWindowInfo> windows;
        try {
            windows = ua.getWindows();
        } catch (Throwable ignored) {
            return false;
        }
        if (windows == null) {
            return false;
        }
        boolean visible = false;
        try {
            for (AccessibilityWindowInfo w : windows) {
                if (w == null) {
                    continue;
                }
                if (!visible && w.getType() == AccessibilityWindowInfo.TYPE_INPUT_METHOD) {
                    Rect r = new Rect();
                    w.getBoundsInScreen(r);
                    if (r.width() > 0 && r.height() > 0) {
                        visible = true;
                    }
                }
                if (Build.VERSION.SDK_INT < 33) {
                    try {
                        w.recycle();
                    } catch (Throwable ignored) {
                    }
                }
            }
        } catch (Throwable ignored) {
        }
        return visible;
    }

    private static boolean hasOtherRidNodeAtTarget(
            UiAutomation ua, AccessibilityNodeInfo cand, String targetRid, Rect targetBounds) {
        if (ua == null || targetRid == null || targetRid.isEmpty() || targetBounds == null) {
            return false;
        }
        AccessibilityNodeInfo root = null;
        try {
            root = ua.getRootInActiveWindow();
            if (root == null) {
                return false;
            }
            List<AccessibilityNodeInfo> matches = root.findAccessibilityNodeInfosByViewId(targetRid);
            if (matches == null || matches.isEmpty()) {
                return false;
            }
            int tcx = targetBounds.centerX();
            int tcy = targetBounds.centerY();
            boolean foundOther = false;
            for (AccessibilityNodeInfo other : matches) {
                if (other == null) {
                    continue;
                }
                if (!foundOther && other.isEditable() && !other.equals(cand)) {
                    Rect r = new Rect();
                    other.getBoundsInScreen(r);
                    if (r.width() > 0 && r.height() > 0
                            && (r.contains(tcx, tcy) || targetBounds.contains(r.centerX(), r.centerY()))) {
                        foundOther = true;
                    }
                }
                recycleQuietly(other);
            }
            return foundOther;
        } catch (Throwable ignored) {
            return false;
        } finally {
            recycleQuietly(root);
        }
    }

    private static boolean matchesSetTextTarget(AccessibilityNodeInfo node, String targetRid, Rect targetBounds) {
        return matchesSetTextTarget(null, node, targetRid, targetBounds);
    }

    private static boolean matchesSetTextTarget(
            UiAutomation ua, AccessibilityNodeInfo node, String targetRid, Rect targetBounds) {
        if (node == null) {
            return false;
        }
        if (targetRid != null && !targetRid.isEmpty()) {
            String candRid = safeStr(node.getViewIdResourceName(), 512);
            if (!candRid.isEmpty()) {
                if (!candRid.equals(targetRid)) {
                    return false;
                }
                if (targetBounds != null) {
                    Rect candBounds = new Rect();
                    node.getBoundsInScreen(candBounds);
                    if (candBounds.width() > 0 && candBounds.height() > 0) {
                        if (candBounds.contains(targetBounds.centerX(), targetBounds.centerY())
                                || targetBounds.contains(candBounds.centerX(), candBounds.centerY())) {
                            return true;
                        }
                        if (candBounds.right <= targetBounds.left || candBounds.left >= targetBounds.right) {
                            return false;
                        }
                        int dx = Math.abs(candBounds.centerX() - targetBounds.centerX());
                        if (dx > Math.max(64, targetBounds.width() / 2)) {
                            return false;
                        }
                        // adjustPan shifts fields upward when the IME opens, never significantly downward.
                        if (candBounds.top > targetBounds.top + 80) {
                            return false;
                        }
                        int upwardShift = targetBounds.centerY() - candBounds.centerY();
                        int maxPanBand = Math.max(1200, targetBounds.height() * 6);
                        if (upwardShift > maxPanBand) {
                            return false;
                        }
                        // Only allow an upward shift when an IME window is actually visible AND no other
                        // editable node with the same resource_id still occupies targetBounds (prevents
                        // overwriting an upper RecyclerView/Column row while focus transfer lags).
                        if (!isImeVisible(ua) || hasOtherRidNodeAtTarget(ua, node, targetRid, targetBounds)) {
                            return false;
                        }
                    }
                }
                return true;
            }
            if (targetBounds == null) {
                return false;
            }
        }
        if (targetBounds != null) {
            Rect cur = new Rect();
            node.getBoundsInScreen(cur);
            if (cur.width() <= 0 || cur.height() <= 0) {
                return false;
            }
            if (cur.contains(targetBounds.centerX(), targetBounds.centerY())) {
                return true;
            }
            if (targetBounds.contains(cur.centerX(), cur.centerY())) {
                return true;
            }
            return false;
        }
        return true;
    }

    private String handleSetText(String[] parts) {
        String b64 = "";
        String ridB64 = "";
        Rect targetBounds = null;
        boolean replace = true;
        boolean verify = false;
        int waitMs = -1;
        for (int i = 2; i < parts.length; i++) {
            String arg = parts[i];
            if (arg.startsWith("b64=")) {
                b64 = arg.substring(4);
            } else if (arg.startsWith("replace=")) {
                replace = !"0".equals(arg.substring(8));
            } else if (arg.startsWith("rid=")) {
                ridB64 = arg.substring(4);
            } else if (arg.startsWith("bounds=")) {
                targetBounds = parseBoundsRect(arg.substring(7));
            } else if (arg.startsWith("wait_ms=")) {
                waitMs = Math.max(0, Math.min(2000, parseInt(arg.substring(8), 0)));
            } else if (arg.startsWith("verify=")) {
                verify = "1".equals(arg.substring(7));
            }
        }
        String text;
        String targetRid = "";
        try {
            byte[] raw = b64.isEmpty() ? new byte[0] : Base64.decode(b64, Base64.DEFAULT);
            text = new String(raw, StandardCharsets.UTF_8);
            if (!ridB64.isEmpty()) {
                targetRid = new String(Base64.decode(ridB64, Base64.DEFAULT), StandardCharsets.UTF_8);
            }
        } catch (IllegalArgumentException e) {
            return "{\"ok\":false,\"error\":\"invalid_base64\"}";
        }
        UiAutomation ua = this.automation;
        if (ua == null) {
            return "{\"ok\":false,\"error\":\"no_automation\"}";
        }
        boolean hasTarget = !targetRid.isEmpty() || targetBounds != null;
        long effectiveWaitMs = waitMs >= 0 ? (long) waitMs : (hasTarget ? 600L : 0L);
        AccessibilityNodeInfo focused = null;
        try {
            long deadline = SystemClock.uptimeMillis() + effectiveWaitMs;
            String lastError = "no_focused_input";
            while (true) {
                clearAccessibilityCache(ua);
                AccessibilityNodeInfo cand = null;
                try {
                    cand = ua.findFocus(AccessibilityNodeInfo.FOCUS_INPUT);
                } catch (Throwable ignored) {
                }
                if (cand != null) {
                    try {
                        cand.refresh();
                    } catch (Throwable ignored) {
                    }
                    if (!cand.isEditable()) {
                        lastError = "not_editable";
                        recycleQuietly(cand);
                    } else if (hasTarget && !matchesSetTextTarget(ua, cand, targetRid, targetBounds)) {
                        lastError = "focus_target_mismatch";
                        recycleQuietly(cand);
                    } else {
                        focused = cand;
                        break;
                    }
                } else {
                    lastError = "no_focused_input";
                }
                long now = SystemClock.uptimeMillis();
                if (now >= deadline) {
                    break;
                }
                SystemClock.sleep(Math.min(40L, deadline - now));
            }
            if (focused == null) {
                return "{\"ok\":false,\"error\":\"" + lastError + "\"}";
            }
            boolean isPassword = focused.isPassword();
            String beforeText = (!isPassword && (!replace || verify)) ? readEditableText(focused) : "";
            String desired = text;
            if (!replace) {
                if (isPassword || isMaskedBullets(beforeText)) {
                    return "{\"ok\":false,\"error\":\"append_password_unsupported\"}";
                }
                desired = beforeText + text;
            }
            Bundle args = new Bundle();
            args.putCharSequence(AccessibilityNodeInfo.ACTION_ARGUMENT_SET_TEXT_CHARSEQUENCE, desired);
            boolean applied = focused.performAction(AccessibilityNodeInfo.ACTION_SET_TEXT, args);
            if (!applied) {
                return "{\"ok\":false,\"error\":\"set_text_rejected\"}";
            }
            markMutated();
            if (verify && !isPassword) {
                String afterText = beforeText;
                long verifyDeadline = SystemClock.uptimeMillis() + 200L;
                while (true) {
                    clearAccessibilityCache(ua);
                    boolean refreshed = false;
                    try {
                        refreshed = focused.refresh();
                    } catch (Throwable ignored) {
                    }
                    AccessibilityNodeInfo probe = focused;
                    AccessibilityNodeInfo refocused = null;
                    if (!refreshed) {
                        try {
                            AccessibilityNodeInfo latest = ua.findFocus(AccessibilityNodeInfo.FOCUS_INPUT);
                            if (latest != null && (!hasTarget || matchesSetTextTarget(ua, latest, targetRid, targetBounds))) {
                                refocused = latest;
                                probe = latest;
                            } else {
                                recycleQuietly(latest);
                            }
                        } catch (Throwable ignored) {
                        }
                    }
                    afterText = readEditableText(probe);
                    recycleQuietly(refocused);
                    if (isMaskedBullets(afterText) && !isMaskedBullets(desired)) {
                        return "{\"ok\":true,\"applied\":true,\"verified\":false,\"masked\":true,\"length\":"
                                + desired.length() + "}";
                    }
                    boolean matched = replace
                            ? afterText.equals(desired)
                            : (afterText.contains(text) && !afterText.equals(beforeText));
                    if (matched) {
                        return "{\"ok\":true,\"applied\":true,\"verified\":true,\"length\":"
                                + desired.length() + "}";
                    }
                    long now = SystemClock.uptimeMillis();
                    if (now >= verifyDeadline) {
                        break;
                    }
                    SystemClock.sleep(Math.min(50L, verifyDeadline - now));
                }
                if (afterText.equals(beforeText) && !desired.equals(beforeText)) {
                    return "{\"ok\":false,\"applied\":false,\"error\":\"set_text_not_reflected\"}";
                }
                return "{\"ok\":true,\"applied\":true,\"verified\":false,\"length\":" + desired.length() + "}";
            }
            return "{\"ok\":true,\"applied\":true,\"length\":" + desired.length() + "}";
        } catch (Throwable t) {
            return "{\"ok\":false,\"error\":\"set_text_exception\"}";
        } finally {
            recycleQuietly(focused);
        }
    }

    private String handleScreenshot(String[] parts) {
        String fmt = "png";
        int quality = 75;
        int maxEdge = 0;
        for (int i = 2; i < parts.length; i++) {
            String arg = parts[i];
            if (arg.startsWith("fmt=")) {
                fmt = arg.substring(4);
            } else if (arg.startsWith("quality=")) {
                quality = Math.max(10, Math.min(100, parseInt(arg.substring(8), 75)));
            } else if (arg.startsWith("max_edge=")) {
                maxEdge = Math.max(0, Math.min(4096, parseInt(arg.substring(9), 0)));
            }
        }
        UiAutomation ua = this.automation;
        if (ua == null) {
            return "{\"ok\":false,\"error\":\"no_automation\"}";
        }
        Bitmap bmp = null;
        Bitmap scaled = null;
        try {
            bmp = ua.takeScreenshot();
            if (bmp == null) {
                return "{\"ok\":false,\"error\":\"screenshot_unavailable\"}";
            }
            Bitmap outBmp = bmp;
            int w = bmp.getWidth();
            int h = bmp.getHeight();
            if (maxEdge > 0 && Math.max(w, h) > maxEdge) {
                float ratio = (float) maxEdge / (float) Math.max(w, h);
                int nw = Math.max(1, Math.round(w * ratio));
                int nh = Math.max(1, Math.round(h * ratio));
                scaled = Bitmap.createScaledBitmap(bmp, nw, nh, true);
                outBmp = scaled;
                w = nw;
                h = nh;
            }
            ByteArrayOutputStream baos = new ByteArrayOutputStream(65536);
            boolean useJpeg = "jpeg".equalsIgnoreCase(fmt) || "jpg".equalsIgnoreCase(fmt);
            Bitmap.CompressFormat compressFmt = useJpeg ? Bitmap.CompressFormat.JPEG : Bitmap.CompressFormat.PNG;
            if (!outBmp.compress(compressFmt, useJpeg ? quality : 100, baos)) {
                return "{\"ok\":false,\"error\":\"compress_failed\"}";
            }
            String b64 = Base64.encodeToString(baos.toByteArray(), Base64.NO_WRAP);
            StringBuilder sb = new StringBuilder(b64.length() + 96);
            sb.append("{\"ok\":true,\"fmt\":\"").append(useJpeg ? "jpeg" : "png")
                    .append("\",\"width\":").append(w)
                    .append(",\"height\":").append(h)
                    .append(",\"data\":\"").append(b64).append("\"}");
            return sb.toString();
        } catch (Throwable t) {
            return "{\"ok\":false,\"error\":\"screenshot_exception\"}";
        } finally {
            if (scaled != null && scaled != bmp) {
                try {
                    scaled.recycle();
                } catch (Throwable ignored) {
                }
            }
            if (bmp != null) {
                try {
                    bmp.recycle();
                } catch (Throwable ignored) {
                }
            }
        }
    }

    private String handleTap(String[] parts) {
        int x = -1;
        int y = -1;
        int holdMs = 0;
        int count = 1;
        int intervalMs = 80;
        for (int i = 2; i < parts.length; i++) {
            String arg = parts[i];
            if (arg.startsWith("x=")) {
                x = parseInt(arg.substring(2), -1);
            } else if (arg.startsWith("y=")) {
                y = parseInt(arg.substring(2), -1);
            } else if (arg.startsWith("hold=")) {
                holdMs = Math.max(0, Math.min(10000, parseInt(arg.substring(5), 0)));
            } else if (arg.startsWith("count=")) {
                count = Math.max(1, Math.min(5, parseInt(arg.substring(6), 1)));
            } else if (arg.startsWith("interval=")) {
                intervalMs = Math.max(10, Math.min(1000, parseInt(arg.substring(9), 80)));
            }
        }
        if (x < 0 || y < 0) {
            return "{\"ok\":false,\"error\":\"invalid_coordinates\"}";
        }
        long t0 = SystemClock.uptimeMillis();
        try {
            for (int c = 0; c < count; c++) {
                long downTime = SystemClock.uptimeMillis();
                MotionEvent down = fingerEvent(downTime, downTime, MotionEvent.ACTION_DOWN, x, y);
                boolean okDown = automation.injectInputEvent(down, true);
                down.recycle();
                if (!okDown) {
                    return "{\"ok\":false,\"error\":\"inject_down_failed\"}";
                }
                if (holdMs > 0) {
                    SystemClock.sleep(holdMs);
                }
                long upTime = SystemClock.uptimeMillis();
                MotionEvent up = fingerEvent(downTime, upTime, MotionEvent.ACTION_UP, x, y);
                boolean okUp = automation.injectInputEvent(up, true);
                up.recycle();
                if (!okUp) {
                    MotionEvent cancel = fingerEvent(downTime, SystemClock.uptimeMillis(), MotionEvent.ACTION_CANCEL, x, y);
                    try {
                        automation.injectInputEvent(cancel, true);
                    } finally {
                        cancel.recycle();
                    }
                    return "{\"ok\":false,\"error\":\"inject_up_failed\"}";
                }
                if (c + 1 < count) {
                    SystemClock.sleep(intervalMs);
                }
            }
            markMutated();
            return "{\"ok\":true,\"method\":\"daemon_inject\",\"elapsed_ms\":" + (SystemClock.uptimeMillis() - t0) + "}";
        } catch (Throwable t) {
            return "{\"ok\":false,\"error\":\"inject_exception\"}";
        }
    }

    private String handleSwipe(String[] parts) {
        int x1 = -1, y1 = -1, x2 = -1, y2 = -1;
        int durationMs = 250;
        int steps = 16;
        int holdMs = 0;
        int endHoldMs = 0;
        for (int i = 2; i < parts.length; i++) {
            String arg = parts[i];
            if (arg.startsWith("x1=")) {
                x1 = parseInt(arg.substring(3), -1);
            } else if (arg.startsWith("y1=")) {
                y1 = parseInt(arg.substring(3), -1);
            } else if (arg.startsWith("x2=")) {
                x2 = parseInt(arg.substring(3), -1);
            } else if (arg.startsWith("y2=")) {
                y2 = parseInt(arg.substring(3), -1);
            } else if (arg.startsWith("duration=")) {
                durationMs = Math.max(20, Math.min(10000, parseInt(arg.substring(9), 250)));
            } else if (arg.startsWith("steps=")) {
                steps = Math.max(2, Math.min(60, parseInt(arg.substring(6), 16)));
            } else if (arg.startsWith("hold=")) {
                holdMs = Math.max(0, Math.min(5000, parseInt(arg.substring(5), 0)));
            } else if (arg.startsWith("end_hold=")) {
                endHoldMs = Math.max(0, Math.min(5000, parseInt(arg.substring(9), 0)));
            }
        }
        if (x1 < 0 || y1 < 0 || x2 < 0 || y2 < 0) {
            return "{\"ok\":false,\"error\":\"invalid_coordinates\"}";
        }
        UiAutomation ua = this.automation;
        if (ua == null) {
            return "{\"ok\":false,\"error\":\"no_automation\"}";
        }
        long t0 = SystemClock.uptimeMillis();
        try {
            long downTime = SystemClock.uptimeMillis();
            if (!injectMotion(ua, fingerEvent(downTime, downTime, MotionEvent.ACTION_DOWN, x1, y1), true)) {
                return "{\"ok\":false,\"error\":\"inject_down_failed\"}";
            }
            if (holdMs > 0) {
                SystemClock.sleep(holdMs);
            }
            long moveStart = SystemClock.uptimeMillis();
            int syncStride = Math.max(2, steps / 4);
            for (int step = 1; step <= steps; step++) {
                float frac = (float) step / (float) steps;
                float cx = x1 + (x2 - x1) * frac;
                float cy = y1 + (y2 - y1) * frac;
                long target = moveStart + (long) (durationMs * frac);
                long now = SystemClock.uptimeMillis();
                if (target > now) {
                    SystemClock.sleep(target - now);
                }
                // Sync first move, periodic checkpoints, and final move so InputDispatcher/Compose
                // never drops moves under SwiftShader load while keeping total duration bounded (#190).
                boolean syncMove = (step == 1 || step == steps || (step % syncStride) == 0);
                boolean moveOk = injectMotion(
                        ua,
                        fingerEvent(downTime, SystemClock.uptimeMillis(), MotionEvent.ACTION_MOVE, cx, cy),
                        syncMove);
                if (!moveOk && !syncMove) {
                    moveOk = injectMotion(
                            ua,
                            fingerEvent(downTime, SystemClock.uptimeMillis(), MotionEvent.ACTION_MOVE, cx, cy),
                            true);
                }
                if (!moveOk) {
                    injectMotion(ua, fingerEvent(downTime, SystemClock.uptimeMillis(), MotionEvent.ACTION_CANCEL, cx, cy), true);
                    return "{\"ok\":false,\"error\":\"inject_move_failed\"}";
                }
            }
            if (endHoldMs > 0) {
                SystemClock.sleep(endHoldMs);
                // Stationary synchronous ACTION_MOVE after endHoldMs zeroes Android/Compose
                // VelocityTracker so controlled scroll drags do not fling into overscroll (#190).
                if (!injectMotion(ua, fingerEvent(downTime, SystemClock.uptimeMillis(), MotionEvent.ACTION_MOVE, x2, y2), true)) {
                    injectMotion(ua, fingerEvent(downTime, SystemClock.uptimeMillis(), MotionEvent.ACTION_CANCEL, x2, y2), true);
                    return "{\"ok\":false,\"error\":\"inject_move_failed\"}";
                }
            }
            boolean upOk = injectMotion(ua, fingerEvent(downTime, SystemClock.uptimeMillis(), MotionEvent.ACTION_UP, x2, y2), true);
            if (!upOk) {
                injectMotion(ua, fingerEvent(downTime, SystemClock.uptimeMillis(), MotionEvent.ACTION_CANCEL, x2, y2), true);
                return "{\"ok\":false,\"error\":\"inject_up_failed\"}";
            }
            markMutated();
            return "{\"ok\":true,\"method\":\"daemon_inject\",\"elapsed_ms\":" + (SystemClock.uptimeMillis() - t0) + "}";
        } catch (Throwable t) {
            return "{\"ok\":false,\"error\":\"inject_exception\"}";
        }
    }

    private static boolean injectMotion(UiAutomation ua, MotionEvent event, boolean sync) {
        if (event == null) {
            return false;
        }
        try {
            if (ua == null) {
                return false;
            }
            return ua.injectInputEvent(event, sync);
        } finally {
            event.recycle();
        }
    }

    private String handlePath(String[] parts) {
        String pointsRaw = null;
        int durationMs = 450;
        int steps = 24;
        int holdMs = 0;
        int endHoldMs = 0;
        for (int i = 2; i < parts.length; i++) {
            String arg = parts[i];
            if (arg.startsWith("points=")) {
                pointsRaw = arg.substring(7);
            } else if (arg.startsWith("duration_ms=")) {
                durationMs = Math.max(20, Math.min(10000, parseInt(arg.substring(12), 450)));
            } else if (arg.startsWith("duration=")) {
                durationMs = Math.max(20, Math.min(10000, parseInt(arg.substring(9), 450)));
            } else if (arg.startsWith("steps=")) {
                steps = Math.max(2, Math.min(120, parseInt(arg.substring(6), 24)));
            } else if (arg.startsWith("hold_ms=")) {
                holdMs = Math.max(0, Math.min(5000, parseInt(arg.substring(8), 0)));
            } else if (arg.startsWith("hold=")) {
                holdMs = Math.max(0, Math.min(5000, parseInt(arg.substring(5), 0)));
            } else if (arg.startsWith("end_hold_ms=")) {
                endHoldMs = Math.max(0, Math.min(5000, parseInt(arg.substring(12), 0)));
            } else if (arg.startsWith("end_hold=")) {
                endHoldMs = Math.max(0, Math.min(5000, parseInt(arg.substring(9), 0)));
            }
        }
        if (pointsRaw == null || pointsRaw.isEmpty()) {
            return "{\"ok\":false,\"error\":\"invalid_points\"}";
        }
        String[] ptSpecs = pointsRaw.split(";", -1);
        if (ptSpecs.length < 2 || ptSpecs.length > 256) {
            return "{\"ok\":false,\"error\":\"invalid_points\"}";
        }
        int nPts = ptSpecs.length;
        float[] xs = new float[nPts];
        float[] ys = new float[nPts];
        for (int i = 0; i < nPts; i++) {
            String[] pair = ptSpecs[i].split(",", -1);
            if (pair.length != 2) {
                return "{\"ok\":false,\"error\":\"invalid_points\"}";
            }
            try {
                float px = Float.parseFloat(pair[0]);
                float py = Float.parseFloat(pair[1]);
                if (!Float.isFinite(px) || !Float.isFinite(py) || px < 0f || py < 0f) {
                    return "{\"ok\":false,\"error\":\"invalid_points\"}";
                }
                xs[i] = px;
                ys[i] = py;
            } catch (NumberFormatException e) {
                return "{\"ok\":false,\"error\":\"invalid_points\"}";
            }
        }
        UiAutomation ua = this.automation;
        if (ua == null) {
            return "{\"ok\":false,\"error\":\"no_automation\"}";
        }
        long t0 = SystemClock.uptimeMillis();
        try {
            long downTime = SystemClock.uptimeMillis();
            if (!injectMotion(ua, fingerEvent(downTime, downTime, MotionEvent.ACTION_DOWN, xs[0], ys[0]), true)) {
                return "{\"ok\":false,\"error\":\"inject_down_failed\"}";
            }
            if (holdMs > 0) {
                SystemClock.sleep(holdMs);
            }
            int segments = nPts - 1;
            int totalSteps = Math.max(segments, steps);
            int syncStride = Math.max(2, totalSteps / 4);
            long moveStart = SystemClock.uptimeMillis();
            for (int step = 1; step <= totalSteps; step++) {
                double progress = (double) step / (double) totalSteps;
                double segPos = progress * segments;
                int idx = Math.min(segments - 1, (int) Math.floor(segPos));
                double local = segPos - idx;
                float cx = (float) (xs[idx] + (xs[idx + 1] - xs[idx]) * local);
                float cy = (float) (ys[idx] + (ys[idx + 1] - ys[idx]) * local);
                long target = moveStart + Math.round(durationMs * progress);
                long now = SystemClock.uptimeMillis();
                if (target > now) {
                    SystemClock.sleep(target - now);
                }
                boolean syncMove = (step == 1 || step == totalSteps || (step % syncStride) == 0);
                boolean moveOk = injectMotion(ua, fingerEvent(downTime, SystemClock.uptimeMillis(), MotionEvent.ACTION_MOVE, cx, cy), syncMove);
                if (!moveOk && !syncMove) {
                    moveOk = injectMotion(ua, fingerEvent(downTime, SystemClock.uptimeMillis(), MotionEvent.ACTION_MOVE, cx, cy), true);
                }
                if (!moveOk) {
                    injectMotion(ua, fingerEvent(downTime, SystemClock.uptimeMillis(), MotionEvent.ACTION_CANCEL, cx, cy), true);
                    return "{\"ok\":false,\"error\":\"inject_move_failed\"}";
                }
            }
            if (endHoldMs > 0) {
                SystemClock.sleep(endHoldMs);
                if (!injectMotion(ua, fingerEvent(downTime, SystemClock.uptimeMillis(), MotionEvent.ACTION_MOVE, xs[nPts - 1], ys[nPts - 1]), true)) {
                    injectMotion(ua, fingerEvent(downTime, SystemClock.uptimeMillis(), MotionEvent.ACTION_CANCEL, xs[nPts - 1], ys[nPts - 1]), true);
                    return "{\"ok\":false,\"error\":\"inject_move_failed\"}";
                }
            }
            if (!injectMotion(ua, fingerEvent(downTime, SystemClock.uptimeMillis(), MotionEvent.ACTION_UP, xs[nPts - 1], ys[nPts - 1]), true)) {
                injectMotion(ua, fingerEvent(downTime, SystemClock.uptimeMillis(), MotionEvent.ACTION_CANCEL, xs[nPts - 1], ys[nPts - 1]), true);
                return "{\"ok\":false,\"error\":\"inject_up_failed\"}";
            }
            markMutated();
            return "{\"ok\":true,\"method\":\"daemon_inject\",\"elapsed_ms\":" + (SystemClock.uptimeMillis() - t0) + "}";
        } catch (Throwable t) {
            return "{\"ok\":false,\"error\":\"inject_exception\"}";
        }
    }

    private String handleMulti(String[] parts) {
        String tracksRaw = null;
        int durationMs = 350;
        int steps = 20;
        for (int i = 2; i < parts.length; i++) {
            String arg = parts[i];
            if (arg.startsWith("tracks=")) {
                tracksRaw = arg.substring(7);
            } else if (arg.startsWith("duration_ms=")) {
                durationMs = Math.max(20, Math.min(10000, parseInt(arg.substring(12), 350)));
            } else if (arg.startsWith("duration=")) {
                durationMs = Math.max(20, Math.min(10000, parseInt(arg.substring(9), 350)));
            } else if (arg.startsWith("steps=")) {
                steps = Math.max(2, Math.min(120, parseInt(arg.substring(6), 20)));
            }
        }
        if (tracksRaw == null || tracksRaw.isEmpty()) {
            return "{\"ok\":false,\"error\":\"invalid_tracks\"}";
        }
        String[] trackSpecs = tracksRaw.split("\\|", -1);
        int fingers = trackSpecs.length;
        if (fingers < 1 || fingers > 10) {
            return "{\"ok\":false,\"error\":\"invalid_tracks\"}";
        }
        float[][] xs = new float[fingers][];
        float[][] ys = new float[fingers][];
        int maxSegments = 1;
        for (int f = 0; f < fingers; f++) {
            if (trackSpecs[f].isEmpty()) {
                return "{\"ok\":false,\"error\":\"invalid_tracks\"}";
            }
            String[] ptSpecs = trackSpecs[f].split(";", -1);
            if (ptSpecs.length < 2 || ptSpecs.length > 64) {
                return "{\"ok\":false,\"error\":\"invalid_tracks\"}";
            }
            if (ptSpecs.length - 1 > maxSegments) {
                maxSegments = ptSpecs.length - 1;
            }
            xs[f] = new float[ptSpecs.length];
            ys[f] = new float[ptSpecs.length];
            for (int p = 0; p < ptSpecs.length; p++) {
                String[] pair = ptSpecs[p].split(",", -1);
                if (pair.length != 2) {
                    return "{\"ok\":false,\"error\":\"invalid_tracks\"}";
                }
                try {
                    float px = Float.parseFloat(pair[0]);
                    float py = Float.parseFloat(pair[1]);
                    if (!Float.isFinite(px) || !Float.isFinite(py) || px < 0f || py < 0f) {
                        return "{\"ok\":false,\"error\":\"invalid_tracks\"}";
                    }
                    xs[f][p] = px;
                    ys[f][p] = py;
                } catch (NumberFormatException e) {
                    return "{\"ok\":false,\"error\":\"invalid_tracks\"}";
                }
            }
        }
        UiAutomation ua = this.automation;
        if (ua == null) {
            return "{\"ok\":false,\"error\":\"no_automation\"}";
        }
        MotionEvent.PointerProperties[] props = new MotionEvent.PointerProperties[fingers];
        MotionEvent.PointerCoords[] coords = new MotionEvent.PointerCoords[fingers];
        for (int f = 0; f < fingers; f++) {
            props[f] = new MotionEvent.PointerProperties();
            props[f].id = f;
            props[f].toolType = MotionEvent.TOOL_TYPE_FINGER;
            coords[f] = new MotionEvent.PointerCoords();
            coords[f].pressure = 1.0f;
            coords[f].size = 1.0f;
            coords[f].x = xs[f][0];
            coords[f].y = ys[f][0];
        }
        long t0 = SystemClock.uptimeMillis();
        try {
            long downTime = SystemClock.uptimeMillis();
            if (!injectMotion(ua, multiFingerEvent(downTime, downTime, MotionEvent.ACTION_DOWN, props, coords, 1), true)) {
                return "{\"ok\":false,\"error\":\"inject_down_failed\"}";
            }
            int activePointers = 1;
            for (int f = 1; f < fingers; f++) {
                int action = MotionEvent.ACTION_POINTER_DOWN | (f << MotionEvent.ACTION_POINTER_INDEX_SHIFT);
                if (!injectMotion(ua, multiFingerEvent(downTime, SystemClock.uptimeMillis(), action, props, coords, f + 1), true)) {
                    injectMotion(ua, multiFingerEvent(downTime, SystemClock.uptimeMillis(), MotionEvent.ACTION_CANCEL, props, coords, activePointers), true);
                    return "{\"ok\":false,\"error\":\"inject_pointer_down_failed\"}";
                }
                activePointers = f + 1;
            }
            int totalSteps = Math.max(maxSegments, steps);
            int syncStride = Math.max(2, totalSteps / 4);
            long moveStart = SystemClock.uptimeMillis();
            for (int step = 1; step <= totalSteps; step++) {
                double progress = (double) step / (double) totalSteps;
                for (int f = 0; f < fingers; f++) {
                    int segs = xs[f].length - 1;
                    double segPos = progress * segs;
                    int idx = Math.min(segs - 1, (int) Math.floor(segPos));
                    double local = segPos - idx;
                    coords[f].x = (float) (xs[f][idx] + (xs[f][idx + 1] - xs[f][idx]) * local);
                    coords[f].y = (float) (ys[f][idx] + (ys[f][idx + 1] - ys[f][idx]) * local);
                }
                long target = moveStart + Math.round(durationMs * progress);
                long now = SystemClock.uptimeMillis();
                if (target > now) {
                    SystemClock.sleep(target - now);
                }
                boolean syncMove = (step == 1 || step == totalSteps || (step % syncStride) == 0);
                boolean moveOk = injectMotion(ua, multiFingerEvent(downTime, SystemClock.uptimeMillis(), MotionEvent.ACTION_MOVE, props, coords, fingers), syncMove);
                if (!moveOk && !syncMove) {
                    moveOk = injectMotion(ua, multiFingerEvent(downTime, SystemClock.uptimeMillis(), MotionEvent.ACTION_MOVE, props, coords, fingers), true);
                }
                if (!moveOk) {
                    injectMotion(ua, multiFingerEvent(downTime, SystemClock.uptimeMillis(), MotionEvent.ACTION_CANCEL, props, coords, fingers), true);
                    return "{\"ok\":false,\"error\":\"inject_move_failed\"}";
                }
            }
            for (int f = 0; f < fingers; f++) {
                coords[f].x = xs[f][xs[f].length - 1];
                coords[f].y = ys[f][ys[f].length - 1];
            }
            for (int f = fingers - 1; f >= 1; f--) {
                int action = MotionEvent.ACTION_POINTER_UP | (f << MotionEvent.ACTION_POINTER_INDEX_SHIFT);
                if (!injectMotion(ua, multiFingerEvent(downTime, SystemClock.uptimeMillis(), action, props, coords, f + 1), true)) {
                    injectMotion(ua, multiFingerEvent(downTime, SystemClock.uptimeMillis(), MotionEvent.ACTION_CANCEL, props, coords, f + 1), true);
                    return "{\"ok\":false,\"error\":\"inject_pointer_up_failed\"}";
                }
            }
            if (!injectMotion(ua, multiFingerEvent(downTime, SystemClock.uptimeMillis(), MotionEvent.ACTION_UP, props, coords, 1), true)) {
                injectMotion(ua, multiFingerEvent(downTime, SystemClock.uptimeMillis(), MotionEvent.ACTION_CANCEL, props, coords, 1), true);
                return "{\"ok\":false,\"error\":\"inject_up_failed\"}";
            }
            markMutated();
            return "{\"ok\":true,\"method\":\"daemon_inject\",\"fingers\":" + fingers
                    + ",\"elapsed_ms\":" + (SystemClock.uptimeMillis() - t0) + "}";
        } catch (Throwable t) {
            return "{\"ok\":false,\"error\":\"inject_exception\"}";
        }
    }

    static MotionEvent multiFingerEvent(
            long downTime,
            long eventTime,
            int action,
            MotionEvent.PointerProperties[] props,
            MotionEvent.PointerCoords[] coords,
            int pointerCount) {
        return MotionEvent.obtain(downTime, eventTime, action, pointerCount, props, coords, 0, 0, 1.0f, 1.0f, 0, 0,
                InputDevice.SOURCE_TOUCHSCREEN, 0);
    }

    /**
     * A single-finger touchscreen event. The short MotionEvent.obtain(downTime, eventTime, action, x, y, meta) leaves the
     * pointer's tool type as TOOL_TYPE_UNKNOWN; views that route input by tool type (DocumentsUI and other apps using
     * the RecyclerView selection library) silently drop such taps. adb's `input tap` and TouchInjector report a finger.
     */
    static MotionEvent fingerEvent(long downTime, long eventTime, int action, float x, float y) {
        MotionEvent.PointerProperties[] props = { new MotionEvent.PointerProperties() };
        props[0].id = 0;
        props[0].toolType = MotionEvent.TOOL_TYPE_FINGER;
        MotionEvent.PointerCoords[] coords = { new MotionEvent.PointerCoords() };
        coords[0].x = x;
        coords[0].y = y;
        coords[0].pressure = 1.0f;
        coords[0].size = 1.0f;
        return MotionEvent.obtain(downTime, eventTime, action, 1, props, coords, 0, 0, 1.0f, 1.0f, 0, 0,
                InputDevice.SOURCE_TOUCHSCREEN, 0);
    }

    private static int modifierMetaMask(int keyCode) {
        if (keyCode == KeyEvent.KEYCODE_CTRL_LEFT || keyCode == KeyEvent.KEYCODE_CTRL_RIGHT) {
            return KeyEvent.META_CTRL_ON | (keyCode == KeyEvent.KEYCODE_CTRL_LEFT ? KeyEvent.META_CTRL_LEFT_ON : KeyEvent.META_CTRL_RIGHT_ON);
        }
        if (keyCode == KeyEvent.KEYCODE_ALT_LEFT || keyCode == KeyEvent.KEYCODE_ALT_RIGHT) {
            return KeyEvent.META_ALT_ON | (keyCode == KeyEvent.KEYCODE_ALT_LEFT ? KeyEvent.META_ALT_LEFT_ON : KeyEvent.META_ALT_RIGHT_ON);
        }
        if (keyCode == KeyEvent.KEYCODE_SHIFT_LEFT || keyCode == KeyEvent.KEYCODE_SHIFT_RIGHT) {
            return KeyEvent.META_SHIFT_ON | (keyCode == KeyEvent.KEYCODE_SHIFT_LEFT ? KeyEvent.META_SHIFT_LEFT_ON : KeyEvent.META_SHIFT_RIGHT_ON);
        }
        if (keyCode == KeyEvent.KEYCODE_META_LEFT || keyCode == KeyEvent.KEYCODE_META_RIGHT) {
            return KeyEvent.META_META_ON | (keyCode == KeyEvent.KEYCODE_META_LEFT ? KeyEvent.META_META_LEFT_ON : KeyEvent.META_META_RIGHT_ON);
        }
        return 0;
    }

    private String handleKey(String[] parts) {
        String keyName = null;
        int meta = 0;
        String modsRaw = null;
        for (int i = 2; i < parts.length; i++) {
            String arg = parts[i];
            if (arg.startsWith("name=")) {
                keyName = arg.substring(5);
            } else if (arg.startsWith("meta=")) {
                meta = parseInt(arg.substring(5), 0);
            } else if (arg.startsWith("mods=")) {
                modsRaw = arg.substring(5);
            }
        }
        if (keyName == null || keyName.isEmpty()) {
            return "{\"ok\":false,\"error\":\"invalid_key\"}";
        }
        int code = KeyEvent.keyCodeFromString(keyName);
        if (code == KeyEvent.KEYCODE_UNKNOWN && !keyName.startsWith("KEYCODE_")) {
            code = KeyEvent.keyCodeFromString("KEYCODE_" + keyName.toUpperCase(Locale.US));
        }
        if (code == KeyEvent.KEYCODE_UNKNOWN) {
            return "{\"ok\":false,\"error\":\"unknown_key\"}";
        }
        List<Integer> modCodes = new ArrayList<Integer>();
        if (modsRaw != null && !modsRaw.isEmpty()) {
            String[] tokens = modsRaw.split(",");
            for (String tok : tokens) {
                if (tok.isEmpty()) continue;
                int mc = KeyEvent.keyCodeFromString(tok);
                if (mc == KeyEvent.KEYCODE_UNKNOWN) {
                    return "{\"ok\":false,\"error\":\"unknown_modifier\"}";
                }
                modCodes.add(mc);
            }
        }
        long t0 = SystemClock.uptimeMillis();
        try {
            long now = SystemClock.uptimeMillis();
            int activeMeta = meta;
            List<Integer> pressedMods = new ArrayList<Integer>();
            boolean ok = true;
            try {
                for (int mc : modCodes) {
                    activeMeta |= modifierMetaMask(mc);
                    KeyEvent mDown = new KeyEvent(now, now, KeyEvent.ACTION_DOWN, mc, 0, activeMeta,
                            -1, 0, 0, InputDevice.SOURCE_KEYBOARD);
                    if (!automation.injectInputEvent(mDown, true)) {
                        ok = false;
                        break;
                    }
                    pressedMods.add(mc);
                    now = SystemClock.uptimeMillis();
                }
                if (ok) {
                    KeyEvent down = new KeyEvent(now, now, KeyEvent.ACTION_DOWN, code, 0, activeMeta,
                            -1, 0, 0, InputDevice.SOURCE_KEYBOARD);
                    KeyEvent up = new KeyEvent(now, now + 5, KeyEvent.ACTION_UP, code, 0, activeMeta,
                            -1, 0, 0, InputDevice.SOURCE_KEYBOARD);
                    ok = automation.injectInputEvent(down, true) && automation.injectInputEvent(up, true);
                }
            } finally {
                for (int i = pressedMods.size() - 1; i >= 0; i--) {
                    int mc = pressedMods.get(i);
                    activeMeta &= ~modifierMetaMask(mc);
                    long tUp = SystemClock.uptimeMillis();
                    KeyEvent mUp = new KeyEvent(tUp, tUp, KeyEvent.ACTION_UP, mc, 0, activeMeta,
                            -1, 0, 0, InputDevice.SOURCE_KEYBOARD);
                    try {
                        automation.injectInputEvent(mUp, true);
                    } catch (Throwable ignored) {
                    }
                }
            }
            if (!ok) {
                return "{\"ok\":false,\"error\":\"inject_key_failed\"}";
            }
            markMutated();
            return "{\"ok\":true,\"method\":\"daemon_inject\",\"elapsed_ms\":" + (SystemClock.uptimeMillis() - t0) + "}";
        } catch (Throwable t) {
            return "{\"ok\":false,\"error\":\"inject_exception\"}";
        }
    }

    private String handleWindows() {
        long t0 = SystemClock.uptimeMillis();
        List<WindowEntry> windows = collectWindows();
        try {
            StringBuilder sb = new StringBuilder(Math.max(512, windows.size() * 200));
            sb.append("{\"ok\":true,\"windows\":[");
            appendWindowsJson(sb, windows);
            sb.append("],\"total_ms\":").append(SystemClock.uptimeMillis() - t0).append('}');
            return sb.toString();
        } finally {
            if (Build.VERSION.SDK_INT < 33) {
                for (WindowEntry win : windows) {
                    if (win.root != null) {
                        recycleQuietly(win.root);
                    }
                }
            }
        }
    }

    private static void appendWindowsJson(StringBuilder sb, List<WindowEntry> windows) {
        for (int i = 0; i < windows.size(); i++) {
            if (i > 0) sb.append(',');
            WindowEntry w = windows.get(i);
            sb.append("{\"id\":");
            appendJsonString(sb, w.id);
            sb.append(",\"title\":");
            appendJsonString(sb, w.title);
            sb.append(",\"owner_app\":");
            appendJsonString(sb, w.ownerApp);
            sb.append(",\"type\":");
            appendJsonString(sb, w.type);
            sb.append(",\"z_order\":").append(w.layer)
                    .append(",\"active\":").append(w.active)
                    .append(",\"focused\":").append(w.focused)
                    .append(",\"modal\":").append(w.modal)
                    .append(",\"dismissible\":").append(w.modal || "system_ui".equals(w.type) || "dialog".equals(w.type));
            if (w.bounds != null && w.bounds.width() > 0 && w.bounds.height() > 0) {
                sb.append(",\"bounds\":{\"x\":").append(w.bounds.left)
                        .append(",\"y\":").append(w.bounds.top)
                        .append(",\"width\":").append(w.bounds.width())
                        .append(",\"height\":").append(w.bounds.height()).append('}');
            } else {
                sb.append(",\"bounds\":null");
            }
            sb.append('}');
        }
    }

    private String captureSnapshotJson(
            boolean forceRefresh, boolean includeHidden, boolean activeOnly,
            int waitIdleMs, int waitQuietMs, int maxDepth) {
        long t0 = SystemClock.uptimeMillis();
        if (waitIdleMs > 0) {
            try {
                automation.waitForIdle(Math.min(waitQuietMs, waitIdleMs), waitIdleMs);
            } catch (TimeoutException ignored) {
            } catch (Throwable ignored) {
            }
        }
        long seqBefore = eventSeq.get();
        if (!forceRefresh && includeHidden && maxDepth == MAX_DEPTH
                && cachedBodyJson != null && cachedSeq == seqBefore
                && cachedActiveOnly == activeOnly
                && (t0 - cachedAtUptimeMs) <= CACHE_MAX_AGE_MS) {
            long elapsed = SystemClock.uptimeMillis() - t0;
            return "{\"ok\":true,\"cache_hit\":true,\"cache_invalidated\":" + cachedInvalidated
                    + ",\"event_seq\":" + seqBefore
                    + ",\"extract_ms\":" + cachedExtractMs
                    + ",\"total_ms\":" + elapsed
                    + cachedBodyJson;
        }

        if (forceRefresh) {
            cachedSeq = -1L;
            cachedAtUptimeMs = 0L;
            cachedBodyJson = null;
        }
        boolean cacheInvalidated = false;
        if (forceRefresh || cachedSeq != seqBefore) {
            cacheInvalidated = clearAccessibilityCache(automation);
        }

        List<WindowEntry> windows = collectWindows();
        long tExtract = SystemClock.uptimeMillis();
        List<CapturedNode> nodes = new ArrayList<CapturedNode>(256);
        int[] counter = new int[] {0};

        boolean anyActiveWin = false;
        if (activeOnly) {
            for (WindowEntry w : windows) {
                if (w.root != null && (w.active || w.focused || w.modal)) {
                    anyActiveWin = true;
                    break;
                }
            }
        }

        for (WindowEntry win : windows) {
            if (activeOnly && anyActiveWin && !win.active && !win.focused && !win.modal) {
                continue;
            }
            if (win.root != null && counter[0] < MAX_NODES) {
                int startIdx = nodes.size();
                traverseNode(win.root, null, win.id, 0, maxDepth, includeHidden, win.active || win.focused, nodes, counter);
                // On Android API 35/36, Compose AlertDialog / ModalBottomSheet windows can report
                // isVisibleToUser()==false on every node in the active dialog window despite valid
                // positive screen bounds. If an active/focused window has ZERO nodes reporting
                // visibleToUser (including when includeHidden==false filtered them all out),
                // recover visibility for nodes with positive bounds inside the window.
                if (win.active || win.focused) {
                    boolean anyVisToUser = false;
                    for (int k = startIdx; k < nodes.size(); k++) {
                        if (nodes.get(k).visibleToUser && nodes.get(k).width > 0 && nodes.get(k).height > 0) {
                            anyVisToUser = true;
                            break;
                        }
                    }
                    if (!anyVisToUser && !includeHidden && nodes.size() == startIdx) {
                        traverseNode(win.root, null, win.id, 0, maxDepth, true, true, nodes, counter);
                    }
                    if (!anyVisToUser && nodes.size() > startIdx) {
                        boolean hasWinBounds = win.bounds != null && win.bounds.width() > 0 && win.bounds.height() > 0;
                        for (int k = startIdx; k < nodes.size(); k++) {
                            CapturedNode cn = nodes.get(k);
                            if (cn.width > 0 && cn.height > 0) {
                                if (!hasWinBounds || Rect.intersects(
                                        new Rect(cn.left, cn.top, cn.left + cn.width, cn.top + cn.height),
                                        win.bounds)) {
                                    cn.visible = true;
                                }
                            }
                        }
                        if (!includeHidden) {
                            for (int k = nodes.size() - 1; k >= startIdx; k--) {
                                if (!nodes.get(k).visible) {
                                    nodes.remove(k);
                                }
                            }
                        }
                    }
                }
            }
        }
        long tTraverse = SystemClock.uptimeMillis();

        // Recycle roots on API < 33
        if (Build.VERSION.SDK_INT < 33) {
            for (WindowEntry win : windows) {
                if (win.root != null) {
                    try {
                        win.root.recycle();
                    } catch (Throwable ignored) {
                    }
                }
            }
        }

        StringBuilder sb = new StringBuilder(Math.max(4096, nodes.size() * 240));
        sb.append(",\"windows\":[");
        appendWindowsJson(sb, windows);
        sb.append("],\"nodes\":[");
        for (int i = 0; i < nodes.size(); i++) {
            if (i > 0) sb.append(',');
            CapturedNode n = nodes.get(i);
            sb.append("{\"id\":");
            appendJsonString(sb, n.id);
            sb.append(",\"parent_id\":");
            if (n.parentId == null) sb.append("null");
            else appendJsonString(sb, n.parentId);
            sb.append(",\"window_id\":");
            appendJsonString(sb, n.windowId);
            sb.append(",\"class\":");
            appendJsonString(sb, n.className);
            sb.append(",\"package\":");
            appendJsonString(sb, n.packageName);
            sb.append(",\"resource_id\":");
            appendJsonString(sb, n.resourceId);
            sb.append(",\"text\":");
            appendJsonString(sb, n.text);
            sb.append(",\"content_desc\":");
            appendJsonString(sb, n.contentDesc);
            sb.append(",\"hint\":");
            appendJsonString(sb, n.hint);
            sb.append(",\"visible\":").append(n.visible)
                    .append(",\"enabled\":").append(n.enabled)
                    .append(",\"clickable\":").append(n.clickable)
                    .append(",\"long_clickable\":").append(n.longClickable)
                    .append(",\"scrollable\":").append(n.scrollable)
                    .append(",\"focusable\":").append(n.focusable)
                    .append(",\"focused\":").append(n.focused)
                    .append(",\"checkable\":").append(n.checkable)
                    .append(",\"checked\":").append(n.checked)
                    .append(",\"selected\":").append(n.selected)
                    .append(",\"editable\":").append(n.editable)
                    .append(",\"password\":").append(n.password)
                    .append(",\"bounds\":{\"x\":").append(n.left)
                    .append(",\"y\":").append(n.top)
                    .append(",\"width\":").append(n.width)
                    .append(",\"height\":").append(n.height).append('}');
            if (n.hasRange) {
                sb.append(",\"range\":{\"min\":").append(n.rangeMin)
                        .append(",\"max\":").append(n.rangeMax)
                        .append(",\"current\":").append(n.rangeCur).append('}');
            }
            sb.append('}');
        }
        long tDone = SystemClock.uptimeMillis();
        long extractMs = tTraverse - tExtract;
        sb.append("],\"serialize_ms\":").append(tDone - tTraverse).append('}');
        String bodyJson = sb.toString();
        long seqAfter = eventSeq.get();
        // Only cache when no accessibility event arrived mid-traversal; stamping seqAfter onto
        // a pre-transition tree would poison subsequent polls until the next unrelated event.
        if (includeHidden && maxDepth == MAX_DEPTH && seqAfter == seqBefore) {
            cachedSeq = seqBefore;
            cachedAtUptimeMs = tDone;
            cachedBodyJson = bodyJson;
            cachedInvalidated = cacheInvalidated;
            cachedExtractMs = extractMs;
            cachedActiveOnly = activeOnly;
        } else {
            cachedSeq = -1L;
            cachedAtUptimeMs = 0L;
            cachedBodyJson = null;
        }
        return "{\"ok\":true,\"cache_hit\":false,\"cache_invalidated\":" + cacheInvalidated
                + ",\"event_seq\":" + seqAfter
                + ",\"extract_ms\":" + extractMs
                + ",\"total_ms\":" + (tDone - t0)
                + bodyJson;
    }

    private List<WindowEntry> collectWindows() {
        List<WindowEntry> result = new ArrayList<WindowEntry>();
        List<AccessibilityWindowInfo> rawWindows = null;
        try {
            rawWindows = automation.getWindows();
        } catch (Throwable ignored) {
        }
        boolean hasActiveRoot = false;
        if (rawWindows != null && !rawWindows.isEmpty()) {
            for (AccessibilityWindowInfo w : rawWindows) {
                if (w == null) continue;
                AccessibilityNodeInfo root = null;
                try {
                    root = w.getRoot();
                    if (root != null) {
                        try {
                            root.refresh();
                        } catch (Throwable ignored) {
                        }
                    }
                } catch (Throwable ignored) {
                }
                Rect b = new Rect();
                try {
                    w.getBoundsInScreen(b);
                } catch (Throwable ignored) {
                }
                String pkg = "";
                if (root != null && root.getPackageName() != null) {
                    pkg = root.getPackageName().toString();
                }
                String title = "";
                if (Build.VERSION.SDK_INT >= 24 && w.getTitle() != null) {
                    title = w.getTitle().toString();
                }
                String wtype = classifyWindowType(w.getType(), pkg);
                boolean active = w.isActive();
                boolean focused = w.isFocused();
                if (active && root != null) {
                    hasActiveRoot = true;
                }
                boolean modal = "dialog".equals(wtype) || (active && pkg.contains("permissioncontroller"));
                result.add(new WindowEntry(
                        "android:win:" + w.getId(),
                        title.isEmpty() ? pkg : title,
                        pkg,
                        wtype,
                        b,
                        w.getLayer(),
                        active,
                        focused,
                        modal,
                        root));
                if (Build.VERSION.SDK_INT < 33) {
                    try {
                        w.recycle();
                    } catch (Throwable ignored) {
                    }
                }
            }
        }
        // Always check getRootInActiveWindow() so newly presented Compose Dialog / AlertDialog windows
        // not yet populated with a non-null root in getWindows() are never missed.
        AccessibilityNodeInfo activeRoot = null;
        try {
            activeRoot = automation.getRootInActiveWindow();
            if (activeRoot != null) {
                try {
                    activeRoot.refresh();
                } catch (Throwable ignored) {
                }
            }
        } catch (Throwable ignored) {
        }
        if (activeRoot != null) {
            int activeWinId = activeRoot.getWindowId();
            String winKey = activeWinId >= 0 ? ("android:win:" + activeWinId) : "android:win:active";
            WindowEntry existing = null;
            for (WindowEntry entry : result) {
                if (winKey.equals(entry.id) || (entry.root != null && activeRoot.equals(entry.root))) {
                    existing = entry;
                    break;
                }
            }
            if (existing == null && activeWinId < 0 && hasActiveRoot) {
                if (Build.VERSION.SDK_INT < 33) {
                    recycleQuietly(activeRoot);
                }
            } else if (existing != null) {
                existing.active = true;
                existing.focused = true;
                if (existing.root == null) {
                    existing.root = activeRoot;
                    if (existing.ownerApp.isEmpty() && activeRoot.getPackageName() != null) {
                        existing.ownerApp = activeRoot.getPackageName().toString();
                        if (existing.title.isEmpty()) {
                            existing.title = existing.ownerApp;
                        }
                    }
                } else if (Build.VERSION.SDK_INT < 33) {
                    recycleQuietly(activeRoot);
                }
            } else {
                Rect b = new Rect();
                activeRoot.getBoundsInScreen(b);
                String pkg = activeRoot.getPackageName() != null ? activeRoot.getPackageName().toString() : "";
                result.add(new WindowEntry(
                        winKey, pkg, pkg, classifyWindowType(AccessibilityWindowInfo.TYPE_APPLICATION, pkg),
                        b, result.size() + 1, true, true, false, activeRoot));
            }
        }
        return result;
    }

    private static String classifyWindowType(int type, String pkg) {
        if (type == AccessibilityWindowInfo.TYPE_INPUT_METHOD) return "keyboard";
        if (type == AccessibilityWindowInfo.TYPE_SYSTEM) {
            if ("com.android.systemui".equals(pkg)) return "system_ui";
            return "system_ui";
        }
        if (pkg != null && (pkg.contains("documentsui") || pkg.contains("permissioncontroller")
                || pkg.contains("providers.media.module") || pkg.contains("intentresolver"))) {
            return "system_ui";
        }
        return "application";
    }

    private void traverseNode(
            AccessibilityNodeInfo node,
            String parentId,
            String windowId,
            int depth,
            int maxDepth,
            boolean includeHidden,
            boolean activeWindow,
            List<CapturedNode> out,
            int[] counter) {
        if (node == null || depth > maxDepth || counter[0] >= MAX_NODES) {
            return;
        }
        Rect r = new Rect();
        node.getBoundsInScreen(r);
        boolean visToUser = true;
        try {
            visToUser = node.isVisibleToUser();
        } catch (Throwable ignored) {
        }
        boolean visible = visToUser && r.width() > 0 && r.height() > 0;
        boolean emit = includeHidden || visible;
        boolean password = node.isPassword();
        String effectiveParentId = parentId;
        String className = safeStr(node.getClassName(), 256);

        if (emit) {
            String id = String.valueOf(++counter[0]);
            effectiveParentId = id;
            CapturedNode cn = new CapturedNode();
            cn.id = id;
            cn.parentId = parentId;
            cn.windowId = windowId;
            cn.className = className;
            cn.packageName = safeStr(node.getPackageName(), 256);
            cn.resourceId = safeStr(node.getViewIdResourceName(), 512);
            cn.text = password ? "" : safeStr(node.getText(), 4096);
            cn.contentDesc = password ? "" : safeStr(node.getContentDescription(), 1024);
            if (!password && Build.VERSION.SDK_INT >= 26) {
                cn.hint = safeStr(node.getHintText(), 512);
            } else {
                cn.hint = "";
            }
            cn.visibleToUser = visToUser;
            cn.visible = visible;
            cn.enabled = node.isEnabled();
            cn.clickable = node.isClickable();
            cn.longClickable = node.isLongClickable();
            cn.scrollable = node.isScrollable();
            cn.focusable = node.isFocusable();
            cn.focused = node.isFocused();
            cn.checkable = node.isCheckable();
            cn.checked = node.isChecked();
            cn.selected = node.isSelected();
            cn.editable = node.isEditable();
            cn.password = password;
            cn.left = r.left;
            cn.top = r.top;
            cn.width = Math.max(0, r.width());
            cn.height = Math.max(0, r.height());

            if (!password) {
                AccessibilityNodeInfo.RangeInfo range = node.getRangeInfo();
                if (range != null
                        && Float.isFinite(range.getMin())
                        && Float.isFinite(range.getMax())
                        && Float.isFinite(range.getCurrent())) {
                    cn.hasRange = true;
                    cn.rangeMin = range.getMin();
                    cn.rangeMax = range.getMax();
                    cn.rangeCur = range.getCurrent();
                }
            }
            out.add(cn);
        }

        if (password) return;

        // Traverse children even when an ancestor container reports !visible (e.g. Compose
        // AlertDialog / DialogLayout / AndroidComposeView wrappers whose descendants are visible).
        int childCount = node.getChildCount();
        if (childCount <= 0 && activeWindow && depth <= 6
                && (className.contains("Compose") || className.contains("Dialog") || className.endsWith("FrameLayout"))) {
            try {
                if (node.refresh()) {
                    childCount = node.getChildCount();
                }
            } catch (Throwable ignored) {
            }
        }
        if (childCount <= 0 || depth >= maxDepth || counter[0] >= MAX_NODES) {
            return;
        }

        List<AccessibilityNodeInfo> children = readChildren(node, childCount);
        for (AccessibilityNodeInfo child : children) {
            if (child == null) continue;
            if (counter[0] < MAX_NODES) {
                traverseNode(child, effectiveParentId, windowId, depth + 1, maxDepth, includeHidden, activeWindow, out, counter);
            }
            if (Build.VERSION.SDK_INT < 33) {
                try {
                    child.recycle();
                } catch (Throwable ignored) {
                }
            }
        }
    }

    private List<AccessibilityNodeInfo> readChildren(final AccessibilityNodeInfo parent, int count) {
        // Sequential child reads avoid 8-thread pool overhead, AccessibilityCache lock contention,
        // and leaked AccessibilityNodeInfo instances on Future timeouts.
        List<AccessibilityNodeInfo> list = new ArrayList<AccessibilityNodeInfo>(count);
        for (int i = 0; i < count; i++) {
            try {
                list.add(parent.getChild(i));
            } catch (Throwable ignored) {
                list.add(null);
            }
        }
        return list;
    }

    private static String safeStr(CharSequence cs, int maxLen) {
        if (cs == null) return "";
        String s = cs.toString();
        return s.length() > maxLen ? s.substring(0, maxLen) : s;
    }

    private static void appendJsonString(StringBuilder sb, String s) {
        sb.append('"');
        if (s != null) {
            for (int i = 0; i < s.length(); i++) {
                char c = s.charAt(i);
                switch (c) {
                    case '"': sb.append("\\\""); break;
                    case '\\': sb.append("\\\\"); break;
                    case '\b': sb.append("\\b"); break;
                    case '\f': sb.append("\\f"); break;
                    case '\n': sb.append("\\n"); break;
                    case '\r': sb.append("\\r"); break;
                    case '\t': sb.append("\\t"); break;
                    default:
                        if (c < 0x20) {
                            sb.append(String.format("\\u%04x", (int) c));
                        } else {
                            sb.append(c);
                        }
                }
            }
        }
        sb.append('"');
    }

    private static final class WindowEntry {
        final String id;
        String title;
        String ownerApp;
        final String type;
        final Rect bounds;
        final int layer;
        boolean active;
        boolean focused;
        final boolean modal;
        AccessibilityNodeInfo root;

        WindowEntry(String id, String title, String ownerApp, String type, Rect bounds,
                    int layer, boolean active, boolean focused, boolean modal, AccessibilityNodeInfo root) {
            this.id = id;
            this.title = title;
            this.ownerApp = ownerApp;
            this.type = type;
            this.bounds = bounds;
            this.layer = layer;
            this.active = active;
            this.focused = focused;
            this.modal = modal;
            this.root = root;
        }
    }

    private static final class CapturedNode {
        String id;
        String parentId;
        String windowId;
        String className;
        String packageName;
        String resourceId;
        String text;
        String contentDesc;
        String hint;
        boolean visibleToUser;
        boolean visible;
        boolean enabled;
        boolean clickable;
        boolean longClickable;
        boolean scrollable;
        boolean focusable;
        boolean focused;
        boolean checkable;
        boolean checked;
        boolean selected;
        boolean editable;
        boolean password;
        int left;
        int top;
        int width;
        int height;
        boolean hasRange;
        float rangeMin;
        float rangeMax;
        float rangeCur;
    }
}
