/*
 * The "timed to the display" frame pacing mode. The idea and the policy behind it come from
 * Clue, https://github.com/DanielD2G/Clue (Copyright (C) the Clue contributors, GPL-3.0):
 * this class does the work of Clue's CluePresenter (the direct-output path only) and
 * ClueVsyncSource, ClueClient/app/src/main/java/com/clue/video/, rewritten for this fork
 * without Clue's front buffer, tracing and Rubylight phase lock reports.
 */
package com.limelight.binding.video.pacing;

import android.annotation.TargetApi;
import android.media.MediaCodec;
import android.os.Build;
import android.view.Choreographer;

/**
 * Releases each decoded frame for a specific display refresh instead of "as soon as possible".
 *
 * The refresh is chosen by {@link PresentPolicy} from the frame's host timestamp and the
 * display's own frame timelines (Choreographer, Android 13 and newer), so frames near a vsync
 * deadline do not alternate between two refreshes. A frame is never queued more than one
 * refresh ahead, and the stream's frame rate is not changed: with a stream faster than the
 * panel, several frames get the same refresh and the display shows the newest of them.
 *
 * The decoder renderer calls this at three points:
 * <ol>
 *   <li>{@link #rememberHostTime} when it queues a frame into the decoder;</li>
 *   <li>{@link #release} for the output buffer it shows;</li>
 *   <li>{@link #startVsync} and {@link #stopVsync} on its Choreographer thread.</li>
 * </ol>
 * Nothing allocates per frame.
 */
public final class DisplayTimedPresenter {
    /** The first Android version with Choreographer frame timelines (13). */
    public static final int MIN_SDK = Build.VERSION_CODES.TIRAMISU;

    private final PresentPolicy policy = PresentPolicy.createDefault();
    private final HostTimeMap hostTimes = new HostTimeMap();
    private VsyncSource vsync;

    // Submit-thread state: the last host timestamp seen, to notice a host that sends none
    private long lastHostTimeUs = Long.MIN_VALUE;

    private volatile long timedReleases;
    private volatile long untimedReleases;

    public static boolean isSupported() {
        return Build.VERSION.SDK_INT >= MIN_SDK;
    }

    /**
     * The submit thread queued the frame with this decoder PTS. hostTimeUs is the frame's
     * timestamp on the host's clock (any epoch). A timestamp that did not move since the
     * previous frame means the host sends none, and such a frame is released without a target.
     */
    public void rememberHostTime(long codecPtsUs, long hostTimeUs) {
        boolean known = hostTimeUs >= 0 && hostTimeUs != lastHostTimeUs;
        lastHostTimeUs = hostTimeUs;
        hostTimes.put(codecPtsUs, known ? hostTimeUs : -1);
    }

    /** A new or restarted decoder starts without a relation to the host clock. */
    public void reset() {
        policy.reset();
    }

    /**
     * Releases an output buffer for the refresh the policy picks. Before the first vsync
     * callback, or when the frame's host time is unknown, the frame is released for the
     * earliest refresh, as the lowest latency pacing mode does.
     *
     * @throws IllegalStateException from MediaCodec, for the renderer's recovery
     */
    public void release(MediaCodec codec, int index, long codecPtsUs) {
        long hostNs = hostTimes.hostTimeNs(codecPtsUs);
        long readyNs = System.nanoTime();
        long targetNs = hostNs < 0 ? 0 : policy.targetFor(readyNs, hostNs);
        if (targetNs != 0) {
            codec.releaseOutputBuffer(index, targetNs);
            timedReleases++;
        }
        else {
            codec.releaseOutputBuffer(index, System.nanoTime());
            untimedReleases++;
        }
    }

    /**
     * Starts feeding the display's frame timelines to the policy. Must run on the looper thread
     * that owns the callbacks; afterVsync runs after every update (the renderer's codec recovery
     * handshake).
     */
    @TargetApi(Build.VERSION_CODES.TIRAMISU)
    public void startVsync(Runnable afterVsync) {
        vsync = new VsyncSource(policy, afterVsync);
        vsync.start();
    }

    /** Stops the vsync callbacks, if started. Must run on the same looper thread as startVsync. */
    @TargetApi(Build.VERSION_CODES.TIRAMISU)
    public void stopVsync() {
        if (vsync != null) {
            vsync.stop();
            vsync = null;
        }
    }

    /** One line for the log at the end of a stream. */
    public String summary() {
        return "Display-timed pacing: " + timedReleases + " frames released for a chosen refresh, " +
                untimedReleases + " without one, " + policy.remaps() + " remaps, margin " +
                policy.marginNs() / 1000 + " us";
    }

    @TargetApi(Build.VERSION_CODES.TIRAMISU)
    private static final class VsyncSource implements Choreographer.VsyncCallback {
        private final PresentPolicy policy;
        private final Runnable afterVsync;
        private Choreographer choreographer;
        private boolean running;

        VsyncSource(PresentPolicy policy, Runnable afterVsync) {
            this.policy = policy;
            this.afterVsync = afterVsync;
        }

        void start() {
            choreographer = Choreographer.getInstance();
            running = true;
            choreographer.postVsyncCallback(this);
        }

        void stop() {
            running = false;
            if (choreographer != null) {
                choreographer.removeVsyncCallback(this);
            }
        }

        @Override
        public void onVsync(Choreographer.FrameData data) {
            if (!running) {
                return;
            }

            Choreographer.FrameTimeline[] timelines = data.getFrameTimelines();
            long periodNs = 0;
            if (timelines.length >= 2) {
                periodNs = timelines[1].getExpectedPresentationTimeNanos() -
                        timelines[0].getExpectedPresentationTimeNanos();
            }
            // The preferred timeline budgets for app rendering and can be a refresh later than
            // the earliest (Clue saw that on a POCO Pad). A decoded buffer goes straight to the
            // compositor, so the earliest timeline is the real floor; the policy extrapolates
            // forward from it.
            Choreographer.FrameTimeline earliest = timelines.length > 0 ?
                    timelines[0] : data.getPreferredFrameTimeline();
            policy.onVsync(earliest.getDeadlineNanos(), earliest.getExpectedPresentationTimeNanos(), periodNs);

            afterVsync.run();
            choreographer.postVsyncCallback(this);
        }
    }
}
