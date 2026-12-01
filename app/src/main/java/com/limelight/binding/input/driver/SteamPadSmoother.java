package com.limelight.binding.input.driver;

import java.util.ArrayDeque;
import java.util.ArrayList;
import java.util.Collections;
import java.util.List;

/**
 * Re-times the trackpad samples of a slow link (Bluetooth LE) to a wired controller's cadence.
 *
 * A wired 2026 Steam Controller reports its pads every 4 ms; over Bluetooth LE a sample arrives
 * once per connection interval (11 to 15 ms on Android). The host writes each sample into the
 * virtual wired controller as soon as it arrives and repeats it every 4 ms in between, so Steam
 * sees the pad stand still for three reports and then jump by a whole interval's travel in one.
 * Everything Steam derives from the change per report (the speed a trackball keeps when the finger
 * lifts, its own acceleration, the size of each mouse move Windows' pointer ballistics act on)
 * is then computed from steps several times larger than the same swipe gives on a cable.
 *
 * This class plans the same path in equal steps at most {@link #MAX_STEP_NS} apart: the change
 * between two samples is played back over the following interval, so the output trails the input
 * by just under one interval and every step carries a new position. A link that already delivers
 * at the wired cadence passes through unchanged.
 *
 * Pure planning, no threads and no clock: the owner passes the time in, serializes every call and
 * hands the events it takes to the host in order.
 */
final class SteamPadSmoother {
    static final byte DOWN = 0, MOVE = 1, UP = 2;

    /** Sample intervals up to this are the wired cadence already (4 ms): one event per sample. */
    static final long PASS_THROUGH_NS = 6_000_000L;
    /**
     * Longest gap between two planned steps. Below the host driver's 4 ms repeat timer with room
     * for jitter, so a repeated (unchanged) report does not slip in between two steps.
     */
    static final long MAX_STEP_NS = 3_500_000L;
    /** A longer gap between samples is a stall, not a cadence: the path is not stretched over it. */
    static final long MAX_INTERVAL_NS = 40_000_000L;
    static final int MAX_STEPS = 12;

    static final class Event {
        final int pad;
        final byte type;
        final float x, y, pressure;
        final long dueNs;

        Event(int pad, byte type, float x, float y, float pressure, long dueNs) {
            this.pad = pad;
            this.type = type;
            this.x = x;
            this.y = y;
            this.pressure = pressure;
            this.dueNs = dueNs;
        }
    }

    @SuppressWarnings("unchecked")
    private final ArrayDeque<Event>[] pending = new ArrayDeque[]{new ArrayDeque<Event>(), new ArrayDeque<Event>()};
    /** Touch state as of the last sample planned. */
    private final boolean[] sampledDown = new boolean[2];
    /** Touch state as of the last event taken, which is what the host has been told. */
    private final boolean[] hostDown = new boolean[2];
    /** Where the planned path of each pad ends. */
    private final float[] endX = new float[2], endY = new float[2], endPressure = new float[2];
    /** Due time of the last event planned for the current touch, and the step of its last segment. */
    private final long[] lastDueNs = new long[2], lastStepNs = new long[2];

    /** Steps a movement is divided into for a link that delivers one sample per intervalNs. */
    static int stepsFor(long intervalNs) {
        if (intervalNs <= PASS_THROUGH_NS) {
            return 1;
        }
        long span = Math.min(intervalNs, MAX_INTERVAL_NS);
        return (int) Math.min(MAX_STEPS, (span + MAX_STEP_NS - 1) / MAX_STEP_NS);
    }

    /**
     * Plans the events for one pad sample.
     *
     * @param nowNs      arrival time of the sample (monotonic)
     * @param intervalNs the link's current sample interval
     * @param touched    the pad's touch bit; the position is ignored when false
     */
    void sample(int pad, long nowNs, long intervalNs, boolean touched, float x, float y, float pressure) {
        if (touched) {
            if (!sampledDown[pad]) {
                sampledDown[pad] = true;
                // A new touch waits behind the release of the previous one, never ahead of it.
                Event last = pending[pad].peekLast();
                plan(pad, DOWN, x, y, pressure, last == null ? nowNs : Math.max(nowNs, last.dueNs));
                lastStepNs[pad] = 0;
            } else if (x != endX[pad] || y != endY[pad] || pressure != endPressure[pad]) {
                int steps = stepsFor(intervalNs);
                long span = Math.min(intervalNs, MAX_INTERVAL_NS);
                long step = steps == 1 ? 0 : span / steps;
                // One step after the previous one: a sample that arrives early does not bunch
                // its steps against the last ones, and a late one starts at once.
                long start = Math.max(nowNs, lastDueNs[pad] + step);
                if (start - nowNs > span) {
                    // More than a whole interval behind (samples arriving faster than the
                    // measured cadence): skip what is still waiting rather than fall further back.
                    dropPendingMoves(pad);
                    start = nowNs;
                }
                float fromX = endX[pad], fromY = endY[pad], fromPressure = endPressure[pad];
                for (int k = 1; k < steps; k++) {
                    float t = (float) k / steps;
                    plan(pad, MOVE, fromX + (x - fromX) * t, fromY + (y - fromY) * t,
                            fromPressure + (pressure - fromPressure) * t, start + (k - 1) * step);
                }
                plan(pad, MOVE, x, y, pressure, start + (steps - 1) * step);
                lastStepNs[pad] = step;
            }
            endX[pad] = x;
            endY[pad] = y;
            endPressure[pad] = pressure;
        } else if (sampledDown[pad]) {
            sampledDown[pad] = false;
            // The release follows the last step at the same pace: a wired controller's report
            // after the last position is the one that clears the touch bit.
            plan(pad, UP, 0, 0, 0, Math.max(nowNs, lastDueNs[pad] + lastStepNs[pad]));
        }
    }

    private void plan(int pad, byte type, float x, float y, float pressure, long dueNs) {
        pending[pad].addLast(new Event(pad, type, x, y, pressure, dueNs));
        lastDueNs[pad] = dueNs;
    }

    /** Removes the steps still waiting at the end of a pad's plan; a DOWN or UP stays. */
    private void dropPendingMoves(int pad) {
        ArrayDeque<Event> queue = pending[pad];
        while (!queue.isEmpty() && queue.peekLast().type == MOVE) {
            queue.pollLast();
        }
    }

    /**
     * Removes and returns the events due by nowNs, in order. Steps of one pad that came due
     * together (the caller woke late) collapse into the newest, so they do not reach the host as a
     * burst; a DOWN or an UP is never dropped. What is returned counts as told to the host.
     */
    List<Event> take(long nowNs) {
        List<Event> due = null;
        for (;;) {
            Event left = pending[0].peekFirst(), right = pending[1].peekFirst();
            Event next = left == null ? right : right == null ? left : (right.dueNs < left.dueNs ? right : left);
            if (next == null || next.dueNs > nowNs) {
                break;
            }
            pending[next.pad].pollFirst();
            if (due == null) {
                due = new ArrayList<>();
            }
            if (next.type == DOWN) {
                hostDown[next.pad] = true;
            } else if (next.type == UP) {
                hostDown[next.pad] = false;
            } else {
                int previous = lastIndexOf(due, next.pad);
                if (previous >= 0 && due.get(previous).type == MOVE) {
                    due.set(previous, next);
                    continue;
                }
            }
            due.add(next);
        }
        return due == null ? Collections.<Event>emptyList() : due;
    }

    private static int lastIndexOf(List<Event> events, int pad) {
        for (int i = events.size() - 1; i >= 0; i--) {
            if (events.get(i).pad == pad) {
                return i;
            }
        }
        return -1;
    }

    /** Due time of the next waiting event, or Long.MAX_VALUE when nothing waits. */
    long nextDueNs() {
        Event left = pending[0].peekFirst(), right = pending[1].peekFirst();
        if (left == null) {
            return right == null ? Long.MAX_VALUE : right.dueNs;
        }
        return right == null ? left.dueNs : Math.min(left.dueNs, right.dueNs);
    }

    boolean hasPending() {
        return !pending[0].isEmpty() || !pending[1].isEmpty();
    }

    /**
     * Drops everything planned and forgets both touches.
     *
     * @return the pads the host still holds down (bit 0 left, bit 1 right): the caller sends
     *         their UP, or nothing when the host never saw them.
     */
    int clear() {
        int mask = (hostDown[0] ? 1 : 0) | (hostDown[1] ? 2 : 0);
        for (int pad = 0; pad < 2; pad++) {
            pending[pad].clear();
            sampledDown[pad] = hostDown[pad] = false;
            lastStepNs[pad] = 0;
        }
        return mask;
    }
}
