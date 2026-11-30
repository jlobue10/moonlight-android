package com.limelight.binding.video;

/**
 * Recent frame arrival intervals drawn as one line of block characters for the text
 * performance overlay. A frame arriving at the stream's nominal interval is drawn at half
 * height, so a late frame stands out above its neighbours and one that took twice the
 * nominal interval or more fills the line.
 */
public final class FrameTimeGraph {
    static final int CAPACITY = 48;
    // Gaps longer than this are a pause in the stream (a static desktop, a reconnect), not a frame time
    static final long MAX_INTERVAL_US = 1000000;
    private static final char[] BARS = {'▁', '▂', '▃', '▄', '▅', '▆', '▇', '█'};

    private final int[] intervalsUs = new int[CAPACITY];
    private int count;
    private int next;
    private long lastReceiveUs = -1;

    /** Record a frame by the time its first packet arrived, in microseconds on any monotonic clock. */
    public synchronized void onFrame(long receiveTimeUs) {
        long last = lastReceiveUs;
        lastReceiveUs = receiveTimeUs;
        if (last < 0) {
            return;
        }
        long interval = receiveTimeUs - last;
        if (interval <= 0 || interval > MAX_INTERVAL_US) {
            return;
        }
        intervalsUs[next] = (int) interval;
        next = (next + 1) % CAPACITY;
        if (count < CAPACITY) {
            count++;
        }
    }

    public synchronized void reset() {
        count = 0;
        next = 0;
        lastReceiveUs = -1;
    }

    /** The longest interval currently on the graph, in microseconds (0 when empty). */
    public synchronized int worstUs() {
        int worst = 0;
        for (int i = 0; i < count; i++) {
            worst = Math.max(worst, intervalsUs[i]);
        }
        return worst;
    }

    /** Oldest interval first; empty until two frames have arrived. */
    public synchronized String render(float nominalFps) {
        if (count == 0 || !(nominalFps > 0)) {
            return "";
        }
        float nominalUs = 1000000f / nominalFps;
        StringBuilder sb = new StringBuilder(count);
        int start = count < CAPACITY ? 0 : next;
        for (int i = 0; i < count; i++) {
            float ratio = intervalsUs[(start + i) % CAPACITY] / nominalUs;
            int bar = Math.round(ratio * 4f) - 1;
            sb.append(BARS[Math.max(0, Math.min(BARS.length - 1, bar))]);
        }
        return sb.toString();
    }
}
