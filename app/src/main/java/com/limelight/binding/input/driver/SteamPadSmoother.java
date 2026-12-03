package com.limelight.binding.input.driver;

import java.util.ArrayDeque;
import java.util.Iterator;

/**
 * Paces the trackpad packets of a slow link (Bluetooth LE) so the host's virtual controller hands
 * Steam reports whose pad travel matches the time between them.
 *
 * What the host does with a pad packet (libvirtualgamepad's Steam Controller profile, and the
 * hosts that share its design): it builds a state report the moment the packet arrives, stamped
 * with the arrival time, and when 4 ms pass without a packet it repeats the last state on its
 * own. A button or stick packet becomes a report of its own in the same way. Steam reads a pad's
 * speed from the change between two reports over the time between them, so the timing of the
 * packets is the timing Steam sees. A pad step that arrives half a millisecond after another
 * report is a whole step of travel over half a millisecond: many times the finger's speed, and
 * the speed a trackball keeps when the finger lifts. Three things put a step there:
 * <ul>
 * <li>the host's own repeat. A link that samples every 15 ms lands behind it every few samples by
 * chance, and steps sent 3.5 ms apart (20.6.1) left half a millisecond before it and lost that
 * race whenever a packet was a little late;</li>
 * <li>a button or stick packet sent just ahead of a pad step, which is every sample while a stick
 * moves;</li>
 * <li>this thread waking late and then sending what it missed in one step.</li>
 * </ul>
 *
 * The rules here:
 * <ul>
 * <li>The change between two samples is played back over the following interval, so the output
 * trails the input by about one interval. Each packet carries the position on that path for the
 * time that has passed since the previous packet, whatever that time turned out to be: travel
 * over time is the finger's speed in every report.</li>
 * <li>While a pad moves, one pad packet leaves per slot of {@link #SLOT_NS} (2.5 ms). A step
 * reads too fast when the network delivers it too soon after the packet before it, or so late
 * that the host has repeated on its own in between. A shorter slot leaves more room before the
 * host's repeat and less behind the previous packet, and it sends more packets that can go
 * wrong. On a model of the host with network jitter, 2.5 ms gave the fewest fast reports of the
 * lengths from 2 to 3 ms. The last two slots of a path are spread (1.4 to 2.9 ms) so that one
 * falls on its end: the last step before a release is then a whole one like the others.</li>
 * <li>When {@link #LATE_NS} (3.3 ms) pass without a pad packet the host is about to repeat, or
 * has. The next packet then repeats the position the host already has, which is harmless
 * wherever it lands, and movement resumes one slot behind it. That covers a touched pad at rest,
 * a path that ran dry because a sample was late, and this thread having been held up.</li>
 * <li>Playback that fell behind closes the distance by degrees, never in one step: each packet
 * carries the travel of the time since the previous one, plus that travel times the delay over
 * {@link #CATCH_UP_TAU_NS} (80 ms). A delay of 5 ms, which is what one late wake-up of this
 * thread costs, is played 6 % faster than the finger moved and is gone again after a quarter of
 * a second. (Up to 20.6.3 every delay was taken back at 1.25 times the pace. A device that is
 * late for one packet in fifty then read a quarter too fast for about a fifth of the time, and
 * a trackball released in such a stretch kept that speed.) Only a delay of 20 ms or more is
 * taken back at 1.25 times the pace, so that the pad cannot fall behind without bound.</li>
 * <li>A device that is late again and again cannot hold this pace. After
 * {@link #MAX_RESYNCS} such packets the movement is sent as it comes, until a packet leaves on
 * time again: a pad that reads too fast is better than one that stops following.</li>
 * <li>With both pads moving they take turns.</li>
 * </ul>
 * The owner sends button and stick packets right behind a pad packet while packets are flowing
 * ({@link #holdsInput}): a report without pad movement directly behind a step costs nothing, one
 * directly ahead of a step shortens the time that step is measured over.
 *
 * What a client cannot do: a packet the network delays by more than about a millisecond against
 * its neighbours still reaches the host that way and is read too fast or too slow, and with both
 * pads moving at once each pad's travel arrives in every other report.
 *
 * Pure planning, no threads and no clock: the owner passes the time in and serializes every call.
 */
final class SteamPadSmoother {
    static final byte DOWN = 0, MOVE = 1, UP = 2;

    /** Time between two pad packets while a pad moves. */
    static final long SLOT_NS = 2_500_000L;
    /**
     * Without a pad packet for this long, the next one carries no movement: the host repeats the
     * state by itself 4 ms after its last report, and the margin is for the network.
     */
    static final long LATE_NS = 3_300_000L;
    /** A longer gap between samples is a stall, not a cadence: the path is not stretched over it. */
    static final long MAX_INTERVAL_NS = 40_000_000L;
    /** Until the link's interval is measured, a sample is played back over this. */
    static final long DEFAULT_INTERVAL_NS = 15_000_000L;
    /** How long packets keep flowing after the last change of a touched pad. */
    static final long ACTIVE_HOLD_NS = 40_000_000L;
    /**
     * How fast a delay is taken back: playback that is behind by d runs 1 + d / this times as
     * fast as the finger moved (see the class comment).
     */
    static final long CATCH_UP_TAU_NS = 80_000_000L;
    /** The delay that counts at most: a quarter of {@link #CATCH_UP_TAU_NS}, so 1.25 times the pace. */
    static final long CATCH_UP_MAX_LAG_NS = CATCH_UP_TAU_NS / 4;
    /** Packets that may be spent on restoring the timing before movement is sent late anyway. */
    static final int MAX_RESYNCS = 2;
    /** Path left for which the slots are spread to end on it: one more packet, or two. */
    private static final long END_ONE_NS = SLOT_NS * 23 / 20, END_TWO_NS = SLOT_NS * 43 / 20;
    /** With nothing to send in a slot, look again after this. */
    private static final long RECHECK_NS = SLOT_NS / 4;

    static final class Event {
        final int pad;
        final byte type;
        final float x, y, pressure;
        /** A MOVE that repeats the position the host already has. */
        final boolean repeat;

        Event(int pad, byte type, float x, float y, float pressure, boolean repeat) {
            this.pad = pad;
            this.type = type;
            this.x = x;
            this.y = y;
            this.pressure = pressure;
            this.repeat = repeat;
        }
    }

    /** One entry of a pad's plan: a touch going down, a point of its path (MOVE), or its release. */
    private static final class Item {
        final byte type;
        final long t;
        final float x, y, pressure;

        Item(byte type, long t, float x, float y, float pressure) {
            this.type = type;
            this.t = t;
            this.x = x;
            this.y = y;
            this.pressure = pressure;
        }
    }

    @SuppressWarnings("unchecked")
    private final ArrayDeque<Item>[] plan = new ArrayDeque[]{new ArrayDeque<Item>(), new ArrayDeque<Item>()};
    /** Path points waiting in each plan. */
    private final int[] knots = new int[2];
    /** Touch state as of the last sample planned. */
    private final boolean[] sampledDown = new boolean[2];
    /** Touch state the host has been told. */
    private final boolean[] hostDown = new boolean[2];
    /** Where and when the planned path of each pad ends. */
    private final long[] endT = new long[2];
    private final float[] endX = new float[2], endY = new float[2], endPressure = new float[2];
    /** Playback: the path point last passed, the time played up to, and the position last sent. */
    private final long[] fromT = new long[2], playNs = new long[2];
    private final float[] fromX = new float[2], fromY = new float[2], fromPressure = new float[2];
    private final float[] sentX = new float[2], sentY = new float[2], sentPressure = new float[2];
    /** Scratch result of {@link #evaluate}. */
    private float evalX, evalY, evalPressure;

    private boolean anyPacket;
    private long lastPacketNs, slotNs, activeUntilNs;
    private int lastPad = 1;
    /** Packets spent on restoring the timing since one last left on time. */
    private int resyncStreak;
    /**
     * Near the end of a path: how far the next step of a pad may advance playback, so that the
     * last steps share what is left (see {@link #sent}). Long.MAX_VALUE otherwise.
     */
    private final long[] endStepNs = {Long.MAX_VALUE, Long.MAX_VALUE};

    /**
     * Diagnostics since the last {@link #resetStats}: packets that repeated a position because
     * nothing had moved, and those that did so to restore the timing ahead of a movement.
     */
    int statRepeats, statResyncs;
    /**
     * Movement packets since the last {@link #resetStats}, and how far playback was behind its
     * plan when each was due: the sum over those packets and the largest value.
     */
    int statSteps;
    long statBehindNs, statWorstBehindNs;

    /**
     * Over how long a sample's change is played back: the interval, shortened when the path
     * already reaches further ahead than it should, so playback cannot fall behind without
     * bound. A quarter of an interval ahead is left alone (samples do not arrive evenly). Beyond
     * that an eighth of the excess is taken back per sample: two samples the link delivered
     * together after a missed one then read at most 1.1 times too fast, instead of all at once
     * (a quarter of the excess, up to 20.6.3, made that 1.23 times). Only a path more than two
     * intervals ahead (samples arriving much faster than the measured interval) is played at
     * four times the pace.
     */
    static long playbackNs(long intervalNs, long aheadNs) {
        long span = intervalNs <= 0 ? DEFAULT_INTERVAL_NS : Math.min(intervalNs, MAX_INTERVAL_NS);
        if (span < 2 * SLOT_NS) {
            return 0;       // nothing to divide: the position is taken as sampled
        }
        if (aheadNs > 2 * span) {
            return span / 4;
        }
        if (aheadNs > span / 4) {
            return Math.max(span / 2, span - (aheadNs - span / 4) / 8);
        }
        return span;
    }

    /**
     * Plans one pad sample.
     *
     * @param nowNs      arrival time of the sample (monotonic)
     * @param intervalNs the link's current sample interval, 0 while it is not measured
     * @param touched    the pad's touch bit; the position is ignored when false
     */
    void sample(int pad, long nowNs, long intervalNs, boolean touched, float x, float y, float pressure) {
        if (touched) {
            if (!sampledDown[pad]) {
                sampledDown[pad] = true;
                plan[pad].addLast(new Item(DOWN, nowNs, x, y, pressure));
                endT[pad] = nowNs;
            } else if (x != endX[pad] || y != endY[pad] || pressure != endPressure[pad]) {
                if (hostDown[pad] && plan[pad].isEmpty() && playNs[pad] < nowNs) {
                    // Nothing was being played: the playback clock rested with the pad.
                    playNs[pad] = nowNs;
                }
                long start = Math.max(nowNs, endT[pad]);
                long duration = playbackNs(intervalNs, endT[pad] - nowNs);
                if (start > endT[pad]) {
                    // The pad rested until this sample arrived.
                    addKnot(pad, start, endX[pad], endY[pad], endPressure[pad]);
                }
                addKnot(pad, start + duration, x, y, pressure);
                endT[pad] = start + duration;
            } else {
                return;
            }
            endX[pad] = x;
            endY[pad] = y;
            endPressure[pad] = pressure;
            activeUntilNs = nowNs + ACTIVE_HOLD_NS;
        } else if (sampledDown[pad]) {
            sampledDown[pad] = false;
            plan[pad].addLast(new Item(UP, nowNs, 0, 0, 0));
            activeUntilNs = nowNs + ACTIVE_HOLD_NS;
        }
    }

    private void addKnot(int pad, long t, float x, float y, float pressure) {
        plan[pad].addLast(new Item(MOVE, t, x, y, pressure));
        knots[pad]++;
        endStepNs[pad] = Long.MAX_VALUE;    // the path goes on: its end is no longer near
    }

    /** True while packets are due: something is planned, or a touched pad changed lately. */
    private boolean hasWork(long nowNs) {
        return !plan[0].isEmpty() || !plan[1].isEmpty()
                || (nowNs < activeUntilNs && (hostDown[0] || hostDown[1]));
    }

    /**
     * True while pad packets are flowing. The owner then sends its button and stick packets right
     * behind the next pad packet instead of at once (see the class comment).
     */
    boolean holdsInput(long nowNs) {
        return hasWork(nowNs);
    }

    /** When to call {@link #poll} next, or Long.MAX_VALUE while there is nothing to send. */
    long nextPollNs(long nowNs) {
        return hasWork(nowNs) ? slotNs : Long.MAX_VALUE;
    }

    /**
     * The pad packet to send now, or null when none is due. What is returned counts as told to
     * the host.
     */
    Event poll(long nowNs) {
        if (nowNs < slotNs || !hasWork(nowNs)) {
            return null;
        }
        // A touch going down or up first; the pad that did not go last is asked first.
        for (int k = 0; k < 2; k++) {
            int pad = (lastPad + 1 + k) & 1;
            Item head = plan[pad].peekFirst();
            if (head == null) {
                continue;
            }
            if (!hostDown[pad]) {
                if (head.type != DOWN) {
                    // Not reachable while every plan starts with its DOWN; never wait on it.
                    plan[pad].clear();
                    knots[pad] = 0;
                    continue;
                }
                plan[pad].pollFirst();
                hostDown[pad] = true;
                // Playback starts at the time the touch was sampled: a DOWN that waited (behind
                // the previous release) is caught up like any other delay, without a jump.
                playNs[pad] = fromT[pad] = head.t;
                fromX[pad] = sentX[pad] = head.x;
                fromY[pad] = sentY[pad] = head.y;
                fromPressure[pad] = sentPressure[pad] = head.pressure;
                return sent(nowNs, new Event(pad, DOWN, head.x, head.y, head.pressure, false), false);
            }
            if (head.type == UP) {
                plan[pad].pollFirst();
                hostDown[pad] = false;
                return sent(nowNs, new Event(pad, UP, 0, 0, 0, false), false);
            }
        }
        // Then one step of movement, covering the time since the previous packet.
        long gapNs = anyPacket ? nowNs - lastPacketNs : Long.MAX_VALUE / 8;
        boolean late = gapNs >= LATE_NS;
        boolean resync = late && resyncStreak < MAX_RESYNCS;
        int moving = (hostDown[0] && knots[0] > 0 ? 1 : 0) + (hostDown[1] && knots[1] > 0 ? 1 : 0);
        // With both pads moving each is served every other packet.
        long turnNs = gapNs * Math.max(1, moving);
        for (int k = 0; k < 2; k++) {
            int pad = (lastPad + 1 + k) & 1;
            if (!hostDown[pad] || knots[pad] == 0) {
                continue;
            }
            // The real time since this pad's previous packet, and a share of what playback is
            // behind by; near the end of a path, no more than this step's share of what is
            // left. (When this packet is to restore the timing, the limit only decides whether
            // a movement is due at all.)
            long behindNs = Math.max(0, nowNs - playNs[pad] - turnNs);
            long maxAdvanceNs = Long.MAX_VALUE / 8;
            if (!resync) {
                maxAdvanceNs = turnNs + Math.min(turnNs, MAX_INTERVAL_NS)
                        * Math.min(behindNs, CATCH_UP_MAX_LAG_NS) / CATCH_UP_TAU_NS;
                maxAdvanceNs = Math.min(maxAdvanceNs, endStepNs[pad]);
            }
            long target = Math.min(nowNs, playNs[pad] + maxAdvanceNs);
            if (target <= playNs[pad]) {
                continue;
            }
            evaluate(pad, target, false);
            boolean changes = evalX != sentX[pad] || evalY != sentY[pad] || evalPressure != sentPressure[pad];
            if (changes && resync) {
                // The host has repeated the state by itself since our last packet, or is about
                // to. Movement right behind that repeat would be read as a flick: this packet
                // moves nothing, and the movement resumes one slot behind it.
                statResyncs++;
                return sent(nowNs, new Event(pad, MOVE, sentX[pad], sentY[pad], sentPressure[pad], true), true);
            }
            evaluate(pad, target, true);
            playNs[pad] = target;
            if (evalX == sentX[pad] && evalY == sentY[pad] && evalPressure == sentPressure[pad]) {
                // A stretch of the path where the pad rests: passed without a packet of its own.
                continue;
            }
            sentX[pad] = evalX;
            sentY[pad] = evalY;
            sentPressure[pad] = evalPressure;
            statSteps++;
            statBehindNs += behindNs;
            statWorstBehindNs = Math.max(statWorstBehindNs, behindNs);
            return sent(nowNs, new Event(pad, MOVE, evalX, evalY, evalPressure, false), false);
        }
        // Nothing moved. Keep the host from repeating on its own while packets are flowing.
        int pad = hostDown[lastPad] ? lastPad : hostDown[lastPad ^ 1] ? (lastPad ^ 1) : -1;
        if (pad < 0) {
            activeUntilNs = 0;
            return null;
        }
        if (!late) {
            slotNs = Math.min(nowNs + RECHECK_NS, lastPacketNs + LATE_NS);
            return null;
        }
        statRepeats++;
        return sent(nowNs, new Event(pad, MOVE, sentX[pad], sentY[pad], sentPressure[pad], true), false);
    }

    /**
     * The path position of a pad at playback time tNs, into evalX/evalY/evalPressure. With consume
     * the path points passed are removed and become the start of the stretch being played.
     */
    private void evaluate(int pad, long tNs, boolean consume) {
        long t0 = fromT[pad];
        float x0 = fromX[pad], y0 = fromY[pad], p0 = fromPressure[pad];
        boolean between = false;
        for (Iterator<Item> it = plan[pad].iterator(); it.hasNext(); ) {
            Item item = it.next();
            if (item.type != MOVE) {
                break;
            }
            if (tNs >= item.t || item.t <= t0) {
                t0 = item.t;
                x0 = item.x;
                y0 = item.y;
                p0 = item.pressure;
                if (consume) {
                    it.remove();
                    knots[pad]--;
                }
                continue;
            }
            float f = (float) (tNs - t0) / (float) (item.t - t0);
            evalX = x0 + (item.x - x0) * f;
            evalY = y0 + (item.y - y0) * f;
            evalPressure = p0 + (item.pressure - p0) * f;
            between = true;
            break;
        }
        if (!between) {
            evalX = x0;
            evalY = y0;
            evalPressure = p0;
        }
        if (consume) {
            fromT[pad] = t0;
            fromX[pad] = x0;
            fromY[pad] = y0;
            fromPressure[pad] = p0;
        }
    }

    private Event sent(long nowNs, Event event, boolean resync) {
        // Keep the slots where they were while this one was served on time; after a delay, and
        // behind a packet that restores the timing, they restart here, so the next packet is a
        // full slot behind this one. (Up to 20.6.3 a packet that restored the timing less than
        // half a slot late kept the old slots, and the movement resumed as little as 1.3 ms
        // behind it: a short time for the host to measure a step over.)
        boolean onTime = anyPacket && !resync && nowNs - slotNs < SLOT_NS / 2;
        long nextNs = onTime ? slotNs + SLOT_NS : nowNs + SLOT_NS;
        // A packet that left on time ends a run of late ones.
        resyncStreak = resync ? resyncStreak + 1 : onTime ? 0 : resyncStreak;
        // Near the end of a path the slots are spread so that one falls on the end. Otherwise the
        // last step would be whatever was left, sent a full slot after the one before it: the
        // last report before a release would read anything from nothing to the finger's speed.
        // The path left is measured from where playback is, not from the clock: playback that
        // is a little behind (see CATCH_UP_TAU_NS) ends its path in whole steps as well. The
        // same is planned behind a packet that restores the timing, a full slot behind it:
        // without that, the step after it took a slot's worth and could leave a sliver as the
        // last step of the path.
        int moving = hostDown[0] && knots[0] > 0 ? (hostDown[1] && knots[1] > 0 ? -1 : 0)
                : hostDown[1] && knots[1] > 0 ? 1 : -1;
        endStepNs[0] = endStepNs[1] = Long.MAX_VALUE;
        if (moving >= 0) {
            long remainingNs = endT[moving] - playNs[moving];
            if (remainingNs > 0 && remainingNs < END_TWO_NS) {
                // One more packet for up to 1.15 slots of path, two for up to 2.15: the gaps stay
                // between 0.575 and 1.15 slots, clear of LATE_NS and of the packet behind. Each
                // of them carries its share of the path and no more, also while playback is
                // being caught up.
                long packets = remainingNs < END_ONE_NS ? 1 : 2;
                endStepNs[moving] = remainingNs - remainingNs / 2 * (packets - 1);
                nextNs = nowNs + Math.max(remainingNs / packets, resync ? SLOT_NS : SLOT_NS / 2);
            }
        }
        slotNs = nextNs;
        anyPacket = true;
        lastPacketNs = nowNs;
        lastPad = event.pad;
        for (int pad = 0; pad < 2; pad++) {
            if (knots[pad] == 0 && hostDown[pad] && playNs[pad] < nowNs) {
                playNs[pad] = nowNs;
            }
        }
        return event;
    }

    void resetStats() {
        statRepeats = statResyncs = statSteps = 0;
        statBehindNs = statWorstBehindNs = 0;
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
            plan[pad].clear();
            knots[pad] = 0;
            sampledDown[pad] = hostDown[pad] = false;
        }
        activeUntilNs = 0;
        return mask;
    }
}
