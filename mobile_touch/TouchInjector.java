package dev.uitest.touch;

import android.os.SystemClock;
import android.view.InputDevice;
import android.view.InputEvent;
import android.view.MotionEvent;
import java.lang.reflect.Method;

public final class TouchInjector {
    private static final int INJECT_INPUT_EVENT_MODE_WAIT_FOR_FINISH = 2;

    private static Object inputManager;
    private static Method injectMethod;

    private static void init() throws Exception {
        Class<?> cls;
        try {
            cls = Class.forName("android.hardware.input.InputManagerGlobal");
        } catch (ClassNotFoundException ignored) {
            cls = Class.forName("android.hardware.input.InputManager");
        }
        Method getInstance = cls.getMethod("getInstance");
        inputManager = getInstance.invoke(null);
        injectMethod = cls.getMethod("injectInputEvent", InputEvent.class, int.class);
    }

    private static void inject(MotionEvent event) throws Exception {
        try {
            if (!Boolean.TRUE.equals(injectMethod.invoke(inputManager, event, INJECT_INPUT_EVENT_MODE_WAIT_FOR_FINISH))) {
                throw new IllegalStateException("Android rejected the touch event");
            }
        } finally {
            event.recycle();
        }
    }

    private static MotionEvent singleEvent(long downTime, long eventTime, int action, float x, float y) {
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

    private static void sleepMs(long ms) throws InterruptedException {
        if (ms > 0) {
            Thread.sleep(ms);
        }
    }

    private static void runTap(String[] args) throws Exception {
        float x = Float.parseFloat(args[1]);
        float y = Float.parseFloat(args[2]);
        int count = args.length > 3 ? Integer.parseInt(args[3]) : 1;
        long intervalMs = args.length > 4 ? Long.parseLong(args[4]) : 80L;
        long holdMs = args.length > 5 ? Long.parseLong(args[5]) : 40L;
        for (int i = 0; i < count; i++) {
            long down = SystemClock.uptimeMillis();
            inject(singleEvent(down, down, MotionEvent.ACTION_DOWN, x, y));
            sleepMs(holdMs);
            long up = SystemClock.uptimeMillis();
            inject(singleEvent(down, up, MotionEvent.ACTION_UP, x, y));
            if (i + 1 < count) {
                sleepMs(intervalMs);
            }
        }
    }

    private static void runPath(String[] args) throws Exception {
        long durationMs = Math.max(20L, Long.parseLong(args[1]));
        int steps = Math.max(1, Integer.parseInt(args[2]));
        long holdMs = Math.max(0L, Long.parseLong(args[3]));
        long endHoldMs = Math.max(0L, Long.parseLong(args[4]));
        int nPts = args.length - 5;
        if (nPts < 2) {
            throw new IllegalArgumentException("path requires at least 2 points");
        }
        float[] xs = new float[nPts];
        float[] ys = new float[nPts];
        for (int i = 0; i < nPts; i++) {
            String[] pair = args[5 + i].split(",");
            xs[i] = Float.parseFloat(pair[0]);
            ys[i] = Float.parseFloat(pair[1]);
        }
        long down = SystemClock.uptimeMillis();
        inject(singleEvent(down, down, MotionEvent.ACTION_DOWN, xs[0], ys[0]));
        if (holdMs > 0) {
            sleepMs(holdMs);
        }
        int segments = nPts - 1;
        int totalSteps = Math.max(segments, steps);
        long startMove = SystemClock.uptimeMillis();
        for (int s = 1; s <= totalSteps; s++) {
            double progress = (double) s / (double) totalSteps;
            double segPos = progress * segments;
            int idx = Math.min(segments - 1, (int) Math.floor(segPos));
            double local = segPos - idx;
            float cx = (float) (xs[idx] + (xs[idx + 1] - xs[idx]) * local);
            float cy = (float) (ys[idx] + (ys[idx + 1] - ys[idx]) * local);
            long targetTime = startMove + Math.round(durationMs * progress);
            long now = SystemClock.uptimeMillis();
            if (targetTime > now) {
                sleepMs(targetTime - now);
            }
            inject(singleEvent(down, SystemClock.uptimeMillis(), MotionEvent.ACTION_MOVE, cx, cy));
        }
        if (endHoldMs > 0) {
            sleepMs(endHoldMs);
            inject(singleEvent(down, SystemClock.uptimeMillis(), MotionEvent.ACTION_MOVE, xs[nPts - 1], ys[nPts - 1]));
        }
        inject(singleEvent(down, SystemClock.uptimeMillis(), MotionEvent.ACTION_UP, xs[nPts - 1], ys[nPts - 1]));
    }

    private static MotionEvent multiEvent(long downTime, long eventTime, int action,
                                          MotionEvent.PointerProperties[] props,
                                          MotionEvent.PointerCoords[] coords, int count) {
        return MotionEvent.obtain(
            downTime, eventTime, action, count, props, coords,
            0, 0, 1.0f, 1.0f, 0, 0, InputDevice.SOURCE_TOUCHSCREEN, 0
        );
    }

    private static void runMulti(String[] args) throws Exception {
        // Format: multi durationMs steps track0 track1 ...
        // Each track: x0,y0;x1,y1;...
        long durationMs = Math.max(50L, Long.parseLong(args[1]));
        int steps = Math.max(2, Integer.parseInt(args[2]));
        int fingers = args.length - 3;
        if (fingers < 1 || fingers > 5) {
            throw new IllegalArgumentException("multi requires 1..5 tracks");
        }
        float[][] xs = new float[fingers][];
        float[][] ys = new float[fingers][];
        int pointCount = -1;
        for (int f = 0; f < fingers; f++) {
            String[] pts = args[3 + f].split(";");
            if (pointCount < 0) {
                pointCount = pts.length;
            } else if (pts.length != pointCount) {
                throw new IllegalArgumentException("tracks must share point count");
            }
            xs[f] = new float[pts.length];
            ys[f] = new float[pts.length];
            for (int p = 0; p < pts.length; p++) {
                String[] pair = pts[p].split(",");
                xs[f][p] = Float.parseFloat(pair[0]);
                ys[f][p] = Float.parseFloat(pair[1]);
            }
        }
        if (pointCount < 2) {
            throw new IllegalArgumentException("tracks require at least 2 points");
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
        long down = SystemClock.uptimeMillis();
        inject(multiEvent(down, down, MotionEvent.ACTION_DOWN, props, coords, 1));
        for (int f = 1; f < fingers; f++) {
            int action = MotionEvent.ACTION_POINTER_DOWN | (f << MotionEvent.ACTION_POINTER_INDEX_SHIFT);
            inject(multiEvent(down, SystemClock.uptimeMillis(), action, props, coords, f + 1));
        }
        int segments = pointCount - 1;
        long startMove = SystemClock.uptimeMillis();
        for (int s = 1; s <= steps; s++) {
            double progress = (double) s / (double) steps;
            double segPos = progress * segments;
            int idx = Math.min(segments - 1, (int) Math.floor(segPos));
            double local = segPos - idx;
            for (int f = 0; f < fingers; f++) {
                coords[f].x = (float) (xs[f][idx] + (xs[f][idx + 1] - xs[f][idx]) * local);
                coords[f].y = (float) (ys[f][idx] + (ys[f][idx + 1] - ys[f][idx]) * local);
            }
            long targetTime = startMove + Math.round(durationMs * progress);
            long now = SystemClock.uptimeMillis();
            if (targetTime > now) {
                sleepMs(targetTime - now);
            }
            inject(multiEvent(down, SystemClock.uptimeMillis(), MotionEvent.ACTION_MOVE, props, coords, fingers));
        }
        for (int f = fingers - 1; f >= 1; f--) {
            int action = MotionEvent.ACTION_POINTER_UP | (f << MotionEvent.ACTION_POINTER_INDEX_SHIFT);
            inject(multiEvent(down, SystemClock.uptimeMillis(), action, props, coords, f + 1));
        }
        inject(multiEvent(down, SystemClock.uptimeMillis(), MotionEvent.ACTION_UP, props, coords, 1));
    }

    public static void main(String[] args) throws Exception {
        if (args.length < 1) {
            System.exit(2);
        }
        init();
        if ("tap".equals(args[0])) {
            runTap(args);
        } else if ("path".equals(args[0])) {
            runPath(args);
        } else if ("multi".equals(args[0])) {
            runMulti(args);
        } else {
            System.exit(2);
        }
    }
}
