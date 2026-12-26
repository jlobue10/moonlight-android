package com.limelight.binding.input.driver;

import android.content.Context;
import android.content.SharedPreferences;
import android.os.SystemClock;
import com.limelight.LimeLog;
import com.limelight.nvstream.input.ControllerPacket;
import com.limelight.nvstream.input.SteamControllerAttributes;
import com.limelight.nvstream.jni.MoonBridge;
import java.util.ArrayDeque;
import java.util.List;
import java.util.Locale;
import java.util.concurrent.TimeUnit;
import java.util.concurrent.locks.LockSupport;
import java.util.concurrent.locks.ReentrantLock;

/** Shared SC2026 input mapping for the BLE and USB/puck transports. */
public abstract class SteamControllerInput extends AbstractController {
    public static final int GRIPS_PADDLES = 0;
    public static final int GRIPS_DS4 = 1;
    public static final int GRIPS_OFF = 2;
    /**
     * How long an ordinary rumble (the host's low and high motor values) is kept going without
     * another word from the host when no hold limit is chosen. Hosts send it only when the value
     * changes, so it has to last until their zero; a host that falls silent never sends that
     * zero. 60 s is what ControllerHandler gives every other controller's vibration.
     */
    public static final int RUMBLE_LIMIT_MS = 60_000;
    /**
     * The same for one of Steam's own 0x80 rumble reports (LI_CCAP_STEAM_HAPTIC). Steam sends
     * those again every 40 to 50 ms for as long as its rumble lasts, so a short hold loses
     * nothing and a lost zero is over quickly.
     */
    public static final int STEAM_RUMBLE_HOLD_MS = 500;
    protected final boolean motionEnabled;
    protected final boolean splitPads;
    private final int gripsMode;
    private final boolean stickRim;
    private final Context inputContext;
    private final String calibrationKey;
    private final String transportName;
    // The real unit's firmware attributes read on the current link (null until read / after link
    // loss). A Vibepollo host echoes them to Steam so its firmware-update notice follows the real
    // controller instead of the host's captured defaults.
    private volatile SteamControllerAttributes steamAttributes;
    /**
     * Logged once per link with the attributes: a firmware update started from Steam while
     * streaming targets the host's virtual controller, not the real one.
     */
    public static final String FIRMWARE_UPDATE_WARNING = "NEVER start a controller firmware update from Steam while streaming."
            + " The update would target the virtual controller on the host, not the real controller; it cannot succeed"
            + " and may leave Steam confused. Update firmware with the controller connected directly to a PC running Steam.";

    // Button bit indices inside the 32-bit field at report bytes 2..5 (bit = (byte - 2) * 8 + n)
    private static final int BTN_A = 0, BTN_B = 1, BTN_X = 2, BTN_Y = 3, BTN_QUICK_ACCESS = 4,
            BTN_RSTICK_CLICK = 5, BTN_MENU = 6, BTN_GRIP_R_TOP = 7,
            BTN_GRIP_R_BOTTOM = 8, BTN_RB = 9, BTN_DPAD_DOWN = 10, BTN_DPAD_RIGHT = 11,
            BTN_DPAD_LEFT = 12, BTN_DPAD_UP = 13, BTN_VIEW = 14, BTN_LSTICK_CLICK = 15,
            BTN_STEAM = 16, BTN_GRIP_L_TOP = 17, BTN_GRIP_L_BOTTOM = 18, BTN_LB = 19,
            BTN_RSTICK_TOUCH = 20, BTN_RPAD_TOUCH = 21, BTN_RPAD_CLICK = 22, BTN_RT_FULL = 23,
            BTN_LSTICK_TOUCH = 24, BTN_LPAD_TOUCH = 25, BTN_LPAD_CLICK = 26, BTN_LT_FULL = 27,
            BTN_GRIP_R_TOUCH = 28, BTN_GRIP_L_TOUCH = 29;   // capacitive grip sensors

    private static final int SUPPORTED_BUTTONS =
            ControllerPacket.A_FLAG | ControllerPacket.B_FLAG | ControllerPacket.X_FLAG | ControllerPacket.Y_FLAG |
            ControllerPacket.UP_FLAG | ControllerPacket.DOWN_FLAG | ControllerPacket.LEFT_FLAG | ControllerPacket.RIGHT_FLAG |
            ControllerPacket.LB_FLAG | ControllerPacket.RB_FLAG | ControllerPacket.PLAY_FLAG | ControllerPacket.BACK_FLAG |
            ControllerPacket.LS_CLK_FLAG | ControllerPacket.RS_CLK_FLAG | ControllerPacket.SPECIAL_BUTTON_FLAG |
            ControllerPacket.PADDLE1_FLAG | ControllerPacket.PADDLE2_FLAG | ControllerPacket.PADDLE3_FLAG | ControllerPacket.PADDLE4_FLAG |
            ControllerPacket.TOUCHPAD_FLAG | ControllerPacket.MISC_FLAG |
            ControllerPacket.LEFT_GRIP_TOUCH_FLAG | ControllerPacket.RIGHT_GRIP_TOUCH_FLAG |
            ControllerPacket.LEFT_STICK_TOUCH_FLAG | ControllerPacket.RIGHT_STICK_TOUCH_FLAG |
            ControllerPacket.LEFT_PAD_CLICK_FLAG | ControllerPacket.RIGHT_PAD_CLICK_FLAG |
            ControllerPacket.LEFT_TRIGGER_CLICK_FLAG | ControllerPacket.RIGHT_TRIGGER_CLICK_FLAG;

    // Last state handed to the listener (handleState dedup); invalid until the first report
    // after each announcement so a reconnected controller always resends its state.
    protected boolean reportedStateValid;
    private int reportedButtonFlags;
    private float reportedLeftTrigger, reportedRightTrigger;
    private float reportedLeftStickX, reportedLeftStickY, reportedRightStickX, reportedRightStickY;

    // Stick extent diagnostics (stream log, every 10 s while a stick is away from centre).
    // All of it is measured on the raw controller values, before the rim calibration below.
    private float stickLogLeftMax, stickLogRightMax;
    private float stickLogLeftAxisX, stickLogLeftAxisY, stickLogRightAxisX, stickLogRightAxisY;
    private final float[] stickLogLeftSectorPeak = new float[16], stickLogRightSectorPeak = new float[16];
    private int stickLogLeftSectors, stickLogRightSectors;
    private long stickLogDueMs;
    /** OR of every raw 32-bit button word seen since the last extents line: shows which bits this firmware sends. */
    private int stickLogButtonsSeen;
    // IMU diagnostics (stream log, every 10 s while motion is enabled): the last raw words, the
    // mapped vectors, the report format, how many reports arrived and how many repeated the
    // previous IMU words. A block that stays frozen while the controller moves means the
    // firmware dropped the IMU mode (fork.119: the cable-connected unit's gyro did not follow
    // Steam's glyph while the BLE and puck paths did; the three paths can now be compared).
    private long imuLogDueMs;
    private int imuLogReports, imuLogRepeated, imuLogPeakGyro;
    private boolean imuSeen;
    private short imuLastAx, imuLastAy, imuLastAz, imuLastGx, imuLastGy, imuLastGz;
    // Pad diagnostics (stream log, every 10 s in which a pad was touched): how many state
    // reports the firmware delivered, and per pad the touch packets sent to the host and the
    // size of the step each MOVE carried, in raw pad units (the int16 the pad reports; 65536
    // is the pad's full width). The host writes these absolute positions into the virtual
    // controller's reports and Steam turns each report's change into one mouse move, so the
    // step per packet, not the packet rate, decides how far the host pointer travels per mouse
    // event and how much of Windows' pointer acceleration applies to it. A BLE link delivers a
    // state every connection interval (about 15 ms), the wired unit every 4 ms, so the same
    // finger speed gives steps 3-4 times larger over Bluetooth (20.5.4).
    private long padLogDueMs;
    private int padLogStateReports;
    private final int[] padLogDowns = new int[2], padLogUps = new int[2], padLogMoves = new int[2], padLogRepeats = new int[2];
    private final double[] padLogPath = new double[2];
    private final double[] padLogMaxStep = new double[2];
    private final short[] padLastRawX = new short[2], padLastRawY = new short[2];
    // Stick stretch (off by default since fork.23): each axis is divided by the largest
    // deflection seen on it and the result is clamped to the unit circle. Extents start at a
    // floor and only grow, and persist per controller. Added in fork.21 because the BLE stick
    // passed a magnitude of 1.18 on diagonals; retired as a default on 2026-10-08 when the host
    // probe showed that Steam's "full circle" step accepts the wired unit's rounded square
    // (each axis parked at full deflection, per-axis clip) and stalls on a perfect circle
    // delivered at 250 reports/s, which is exactly what this stretch produced over a stream.
    private static final float STICK_EXTENT_FLOOR = 0.75f;
    private static final String STICK_EXTENT_PREFS = "steam_controller_ble_sticks";
    private float leftExtentX = STICK_EXTENT_FLOOR, leftExtentY = STICK_EXTENT_FLOOR;
    private float rightExtentX = STICK_EXTENT_FLOOR, rightExtentY = STICK_EXTENT_FLOOR;
    private boolean extentsDirty;
    protected boolean leftPadTouched, rightPadTouched;
    // Last forwarded pad position per pad, to skip MOVE packets that carry no change.
    private final float[] lastTouchX = new float[2], lastTouchY = new float[2], lastTouchPressure = new float[2];
    // Pad pacing for a slow link (see SteamPadSmoother): null forwards every pad sample as it
    // arrives. The planner is guarded by its own monitor. A worker thread asks it for the pad
    // packet of each slot and is the only caller that forwards them, so they reach the host in
    // order; it holds padEmitLock from the take to the last packet forwarded, which lets the
    // link-loss path wait for a packet in flight before it settles the touches itself.
    // While pad packets are flowing, button and stick states are queued here and leave right
    // behind one (the host turns each into a report of its own, and a report just ahead of a pad
    // step would shorten the time that step is measured over). An input sent directly takes
    // padEmitLock too, so it cannot overtake one the worker is still sending.
    private final SteamPadSmoother padSmoother;
    private final ReentrantLock padEmitLock = new ReentrantLock();
    private Thread padWorker;                       // guarded by padSmoother
    private final ArrayDeque<InputState> pendingInputs = new ArrayDeque<>();   // guarded by padSmoother
    // Diagnostics for the 10 s pad line, all guarded by padSmoother: steps sent per pad, how
    // often the worker woke more than a millisecond after its slot, and the worst such delay.
    private final int[] padLogSmoothedMoves = new int[2];
    private int padLogLateWakes;
    private long padLogWorstLateNs;
    // The same for the link (link thread only): state reports that arrived more than half an
    // interval late, and the longest time between two of them.
    private int padLogLateSamples;
    private long padLogWorstSampleGapNs;
    private static final long PAD_WORKER_IDLE_NS = 2_000_000_000L;
    private static final long PAD_EMIT_WAIT_MS = 50;
    private static final long PAD_LATE_LOG_NS = 1_000_000L;
    // The worker sleeps until this long before a slot and watches the clock for the rest. The
    // tester's 20.6.3 log showed a tablet waking more than 1 ms late for 2 % of its slots (worst
    // 4.4 ms), and every such slot costs a packet without movement and a delay to take back. A
    // wake-up that is late by less than this now costs nothing. The price is a thread that is
    // busy for up to 1 ms of every 2.5 ms while a pad moves, and only then.
    private static final long PAD_SPIN_NS = 1_000_000L;

    /** A button and stick state as it was when the link thread decided to send it. */
    private static final class InputState {
        final int buttonFlags;
        final float leftStickX, leftStickY, rightStickX, rightStickY, leftTrigger, rightTrigger;

        InputState(int buttonFlags, float leftStickX, float leftStickY, float rightStickX, float rightStickY,
                   float leftTrigger, float rightTrigger) {
            this.buttonFlags = buttonFlags;
            this.leftStickX = leftStickX;
            this.leftStickY = leftStickY;
            this.rightStickX = rightStickX;
            this.rightStickY = rightStickY;
            this.leftTrigger = leftTrigger;
            this.rightTrigger = rightTrigger;
        }
    }
    // The link's state-report interval, smoothed (reports arrive whether or not anything moved).
    private long stateIntervalNs, lastStateNs;
    // Set by the listener when the stream regains input focus (any thread), taken by the link
    // thread with its next state report: see requestInputReplay().
    private volatile boolean inputReplayRequested;

    protected SteamControllerInput(int deviceId, UsbDriverListener listener, int productId,
                                   Context context, String calibrationKey, String transportName,
                                   boolean motionEnabled, boolean splitPads, int gripsMode, boolean stickRim) {
        this(deviceId, listener, productId, context, calibrationKey, transportName,
                motionEnabled, splitPads, gripsMode, stickRim, false);
    }

    protected SteamControllerInput(int deviceId, UsbDriverListener listener, int productId,
                                   Context context, String calibrationKey, String transportName,
                                   boolean motionEnabled, boolean splitPads, int gripsMode, boolean stickRim,
                                   boolean padSmoothing) {
        super(deviceId, listener, 0x28DE, productId);
        this.padSmoother = padSmoothing ? new SteamPadSmoother() : null;
        this.inputContext = context.getApplicationContext();
        this.calibrationKey = calibrationKey;
        this.transportName = transportName;
        this.motionEnabled = motionEnabled;
        this.splitPads = splitPads;
        this.gripsMode = gripsMode;
        this.stickRim = stickRim;
        loadStickExtents();
        type = MoonBridge.LI_CTYPE_STEAM;
        capabilities = (short) (MoonBridge.LI_CCAP_ANALOG_TRIGGERS | MoonBridge.LI_CCAP_RUMBLE
                | MoonBridge.LI_CCAP_TOUCHPAD | (splitPads ? 0 : MoonBridge.LI_CCAP_DUAL_TOUCHPAD)
                | MoonBridge.LI_CCAP_BATTERY_STATE | MoonBridge.LI_CCAP_GRIP_SENSE | MoonBridge.LI_CCAP_STICK_TOUCH
                | MoonBridge.LI_CCAP_STEAM_HAPTIC | MoonBridge.LI_CCAP_SC26_BUTTONS | MoonBridge.LI_CCAP_STEAM_ATTRIBUTES
                | (motionEnabled ? (MoonBridge.LI_CCAP_GYRO | MoonBridge.LI_CCAP_ACCEL) : 0));
        supportedButtonFlags = SUPPORTED_BUTTONS;
    }

    /**
     * How long a rumble is re-sent to the controller after the host's last word on it.
     *
     * @param holdLimitMs the "Rumble hold limit" setting; 0 = until the host stops it
     * @param ordinary    the host's plain rumble, not one of Steam's own 0x80 reports
     */
    protected static int rumbleHoldMs(int holdLimitMs, boolean ordinary) {
        if (holdLimitMs > 0) {
            return holdLimitMs;
        }
        return ordinary ? RUMBLE_LIMIT_MS : STEAM_RUMBLE_HOLD_MS;
    }

    /** Sends an UP for every pad touch the host still thinks is down; both transports call this on link loss. */
    protected void releaseTouches() {
        if (padSmoother != null) {
            // What the host holds down is what the worker has forwarded, not what was sampled.
            boolean exclusive = lockPadEmit();
            try {
                int held;
                InputState[] inputs;
                synchronized (padSmoother) {
                    held = padSmoother.clear();
                    inputs = takePendingInputs();
                }
                sendInputs(inputs);
                if ((held & 1) != 0) forwardPad(0, MoonBridge.LI_TOUCH_EVENT_UP, 0, 0, 0);
                if ((held & 2) != 0) forwardPad(1, MoonBridge.LI_TOUCH_EVENT_UP, 0, 0, 0);
            } finally {
                if (exclusive) padEmitLock.unlock();
            }
            leftPadTouched = rightPadTouched = false;
            return;
        }
        if (leftPadTouched) forwardPad(0, MoonBridge.LI_TOUCH_EVENT_UP, 0, 0, 0);
        if (rightPadTouched) forwardPad(1, MoonBridge.LI_TOUCH_EVENT_UP, 0, 0, 0);
        leftPadTouched = rightPadTouched = false;
    }

    /**
     * Split mode: both pads are fingers 0/1 on touchpad 0, each confined to its half.
     * Dual mode: pad 0/1 with finger 0 each (needs a host that knows LI_CCAP_DUAL_TOUCHPAD;
     * common-c drops touchpad 1 on hosts without the feature).
     */
    private void forwardPad(int pad, byte eventType, float x, float y, float pressure) {
        reportTouch(splitPads ? (byte) 0 : (byte) pad, eventType, splitPads ? pad : 0, x, y, pressure);
    }

    /**
     * Button and stick states. Without pad pacing, or while its cadence rests, the state goes out
     * at once. While the cadence runs it is queued for the worker, which sends it right behind
     * the next pad packet (at most one slot later); see the comment on padSmoother.
     */
    @Override
    protected void reportInput() {
        if (padSmoother == null) {
            super.reportInput();
            return;
        }
        synchronized (padSmoother) {
            if (!pendingInputs.isEmpty() || padSmoother.holdsInput(System.nanoTime())) {
                pendingInputs.addLast(new InputState(buttonFlags, leftStickX, leftStickY, rightStickX, rightStickY,
                        leftTrigger, rightTrigger));
                wakePadWorker();
                return;
            }
        }
        // Nothing is queued and only this thread queues, but the worker may still be sending
        // what it took: wait for it so this state cannot arrive ahead of an older one.
        boolean exclusive = lockPadEmit();
        try {
            super.reportInput();
        } finally {
            if (exclusive) padEmitLock.unlock();
        }
    }

    /** The queued input states, oldest first, or null. Call with the padSmoother monitor held. */
    private InputState[] takePendingInputs() {
        if (pendingInputs.isEmpty()) {
            return null;
        }
        InputState[] inputs = pendingInputs.toArray(new InputState[0]);
        pendingInputs.clear();
        return inputs;
    }

    private void sendInputs(InputState[] inputs) {
        if (inputs == null) {
            return;
        }
        for (InputState state : inputs) {
            try {
                reportInput(state.buttonFlags, state.leftStickX, state.leftStickY, state.rightStickX, state.rightStickY,
                        state.leftTrigger, state.rightTrigger);
            } catch (RuntimeException e) {
                LimeLog.warning("Steam Controller " + transportName + ": input state not forwarded: " + e);
            }
        }
    }

    /** Starts the worker or wakes it. Call with the padSmoother monitor held. */
    private void wakePadWorker() {
        if (padWorker == null) {
            padWorker = new Thread(this::runPadWorker, "SteamPadSmoother");
            padWorker.setDaemon(true);
            padWorker.setPriority(Thread.MAX_PRIORITY);
            padWorker.start();
        } else {
            LockSupport.unpark(padWorker);
        }
    }

    /**
     * Waits for the worker to finish forwarding what it took. Bounded: the caller may hold a lock
     * the listener wants, in which case the worker cannot finish and the caller goes ahead.
     */
    private boolean lockPadEmit() {
        try {
            return padEmitLock.tryLock(PAD_EMIT_WAIT_MS, TimeUnit.MILLISECONDS);
        } catch (InterruptedException e) {
            Thread.currentThread().interrupt();
            return false;
        }
    }

    @Override
    public SteamControllerAttributes getSteamAttributes() {
        return steamAttributes;
    }

    /** Link lost or a new controller behind the same slot: the next link reads again. */
    protected void clearSteamAttributes() {
        steamAttributes = null;
    }

    /**
     * A transport finished its attribute reads for the current link: keep the result for the
     * arrival event, log what the host will see, and send it now if the controller was announced
     * already (the host applies a late packet). Nothing is sent when no query answered.
     */
    protected void publishSteamAttributes(SteamControllerAttributes attributes) {
        cacheSteamAttributes(attributes);
        announceSteamAttributes(attributes);
    }

    /**
     * The cache half of publishSteamAttributes(): safe under the transport's own lock because it
     * calls nothing outside this object. A transport whose link lifetime is guarded by that lock
     * caches here while it still holds it (so a concurrent link loss cannot be undone by a late
     * completion) and calls announceSteamAttributes() after releasing it: the listener takes
     * ControllerHandler's controller lock, which already orders before this driver's lock on the
     * removal path (destroy() -> rumble(0, 0)), so calling it under the driver lock would deadlock.
     */
    protected void cacheSteamAttributes(SteamControllerAttributes attributes) {
        if (attributes == null || attributes.isEmpty()) {
            return;
        }
        steamAttributes = attributes;
    }

    /** The log-and-send half of publishSteamAttributes(); never call it while holding a lock. */
    protected void announceSteamAttributes(SteamControllerAttributes attributes) {
        if (attributes == null) {
            return;
        }
        LimeLog.info("Steam Controller " + transportName + ": " + attributes.describe());
        if (attributes.isEmpty()) {
            return;
        }
        LimeLog.warning("Steam Controller " + transportName + ": " + FIRMWARE_UPDATE_WARNING);
        reportSteamAttributes(attributes);
    }

    /** Replay input for a new listener without discarding the current physical link's identity. */
    protected void resetInputState() {
        reportedStateValid = false;
        imuSeen = false;
        if (calibrationKey == null) {
            leftExtentX = leftExtentY = rightExtentX = rightExtentY = STICK_EXTENT_FLOOR;
        }
        forgetTouches();
    }

    /**
     * The listener dropped this controller's reports while the stream was unfocused, after
     * sending the host a neutral state and cancelling every pad contact. The next state report
     * resends the state and a DOWN for every finger still resting on a pad (held across the
     * change or put down meanwhile); the motion sample goes out with every report anyway.
     * Lock-free, like the desktop client's requestInputReset(): the listener calls this under
     * its own lock, which this driver's link thread may be waiting for.
     */
    @Override
    public void requestInputReplay() {
        inputReplayRequested = true;
    }

    /**
     * Forgets the pad touches without sending an UP: for touches the host never saw go down
     * (reports decoded before the controller was announced), so the next report sends a DOWN.
     */
    protected void forgetTouches() {
        if (padSmoother != null) {
            boolean exclusive = lockPadEmit();
            try {
                InputState[] inputs;
                synchronized (padSmoother) {
                    padSmoother.clear();
                    inputs = takePendingInputs();
                }
                sendInputs(inputs);
            } finally {
                if (exclusive) padEmitLock.unlock();
            }
        }
        leftPadTouched = rightPadTouched = false;
        for (int pad = 0; pad < 2; pad++) {
            lastTouchX[pad] = lastTouchY[pad] = lastTouchPressure[pad] = 0;
        }
    }

    // ----- report parsing -----

    /**
     * @param p the 0x45 state report without its report-id byte: p[0] is the sequence counter and
     *          every USB offset documented for the report is one less here.
     */
    protected void handleState(byte[] p) {
        handleState(p, 0, false);
    }

    /** USB includes a report ID; 0x47 inserts a 16-bit timestamp before the pads. */
    protected void handleState(byte[] p, int offset, boolean timestampedPads) {
        if (p.length - offset < 45) {
            return;
        }
        if (inputReplayRequested) {
            // Focus is back: the host holds a neutral state and no contact, whatever this
            // driver last reported. Forget both, so this report sends them again.
            inputReplayRequested = false;
            reportedStateValid = false;
            forgetTouches();
        }
        int buttons = u32(p, offset + 1);
        stickLogButtonsSeen |= buttons;
        int flags = 0;
        if (bit(buttons, BTN_A)) flags |= ControllerPacket.A_FLAG;
        if (bit(buttons, BTN_B)) flags |= ControllerPacket.B_FLAG;
        if (bit(buttons, BTN_X)) flags |= ControllerPacket.X_FLAG;
        if (bit(buttons, BTN_Y)) flags |= ControllerPacket.Y_FLAG;
        if (bit(buttons, BTN_DPAD_UP)) flags |= ControllerPacket.UP_FLAG;
        if (bit(buttons, BTN_DPAD_DOWN)) flags |= ControllerPacket.DOWN_FLAG;
        if (bit(buttons, BTN_DPAD_LEFT)) flags |= ControllerPacket.LEFT_FLAG;
        if (bit(buttons, BTN_DPAD_RIGHT)) flags |= ControllerPacket.RIGHT_FLAG;
        if (bit(buttons, BTN_LB)) flags |= ControllerPacket.LB_FLAG;
        if (bit(buttons, BTN_RB)) flags |= ControllerPacket.RB_FLAG;
        if (bit(buttons, BTN_MENU)) flags |= ControllerPacket.PLAY_FLAG;
        if (bit(buttons, BTN_VIEW)) flags |= ControllerPacket.BACK_FLAG;
        if (bit(buttons, BTN_LSTICK_CLICK)) flags |= ControllerPacket.LS_CLK_FLAG;
        if (bit(buttons, BTN_RSTICK_CLICK)) flags |= ControllerPacket.RS_CLK_FLAG;
        if (bit(buttons, BTN_STEAM)) flags |= ControllerPacket.SPECIAL_BUTTON_FLAG;
        if (bit(buttons, BTN_QUICK_ACCESS)) flags |= ControllerPacket.MISC_FLAG;
        switch (gripsMode) {
            case GRIPS_PADDLES:
                // Xbox Elite paddle order: P1 upper right, P2 upper left, P3 lower right, P4 lower left
                if (bit(buttons, BTN_GRIP_R_TOP)) flags |= ControllerPacket.PADDLE1_FLAG;
                if (bit(buttons, BTN_GRIP_L_TOP)) flags |= ControllerPacket.PADDLE2_FLAG;
                if (bit(buttons, BTN_GRIP_R_BOTTOM)) flags |= ControllerPacket.PADDLE3_FLAG;
                if (bit(buttons, BTN_GRIP_L_BOTTOM)) flags |= ControllerPacket.PADDLE4_FLAG;
                break;
            case GRIPS_DS4:
                // A DualShock 4 has no paddles; give the grips inputs the host can actually emulate
                if (bit(buttons, BTN_GRIP_L_TOP)) flags |= ControllerPacket.MISC_FLAG;       // Share
                if (bit(buttons, BTN_GRIP_R_TOP)) flags |= ControllerPacket.TOUCHPAD_FLAG;   // touchpad click
                if (bit(buttons, BTN_GRIP_L_BOTTOM)) flags |= ControllerPacket.LS_CLK_FLAG;  // L3
                if (bit(buttons, BTN_GRIP_R_BOTTOM)) flags |= ControllerPacket.RS_CLK_FLAG;  // R3
                break;
            default:
                break;
        }
        if (bit(buttons, BTN_LPAD_CLICK) || bit(buttons, BTN_RPAD_CLICK)) flags |= ControllerPacket.TOUCHPAD_FLAG;
        if (bit(buttons, BTN_LPAD_CLICK)) flags |= ControllerPacket.LEFT_PAD_CLICK_FLAG;
        if (bit(buttons, BTN_RPAD_CLICK)) flags |= ControllerPacket.RIGHT_PAD_CLICK_FLAG;
        if (bit(buttons, BTN_LT_FULL)) flags |= ControllerPacket.LEFT_TRIGGER_CLICK_FLAG;
        if (bit(buttons, BTN_RT_FULL)) flags |= ControllerPacket.RIGHT_TRIGGER_CLICK_FLAG;
        // Grip sense (held, not pressed): a Vibepollo host with the Steam Controller profile
        // puts these back on the virtual device so Steam's "gyro on grip" works; other hosts
        // ignore the two extension bits.
        if (bit(buttons, BTN_GRIP_L_TOUCH)) flags |= ControllerPacket.LEFT_GRIP_TOUCH_FLAG;
        if (bit(buttons, BTN_GRIP_R_TOUCH)) flags |= ControllerPacket.RIGHT_GRIP_TOUCH_FLAG;
        // Stick touch (capacitive, held not pressed) goes the same way; the host driver
        // otherwise guesses it from deflection and misses a thumb resting on the stick.
        if (bit(buttons, BTN_LSTICK_TOUCH)) flags |= ControllerPacket.LEFT_STICK_TOUCH_FLAG;
        if (bit(buttons, BTN_RSTICK_TOUCH)) flags |= ControllerPacket.RIGHT_STICK_TOUCH_FLAG;
        buttonFlags = flags;

        // Triggers: 0..32767 (SDL maps value*2-32768 onto the full axis)
        leftTrigger = clamp01(s16(p, offset + 5) / 32767f);
        rightTrigger = clamp01(s16(p, offset + 7) / 32767f);
        // Sticks: signed. The controller reports Y up-positive while ControllerHandler expects the
        // Android/Linux down-positive convention (it negates on the way out), so flip Y here.
        // Confirmed on hardware: without the flip both sticks were vertically inverted.
        leftStickX = s16(p, offset + 9) / 32767f;
        leftStickY = -s16(p, offset + 11) / 32767f;
        rightStickX = s16(p, offset + 13) / 32767f;
        rightStickY = -s16(p, offset + 15) / 32767f;
        trackStickExtents();
        if (stickRim) {
            calibrateSticks();
        }
        // The firmware streams at 250 Hz whether or not anything moved. An unchanged
        // state would still cost the handler's aggregation pass, a JNI call and a reliable
        // ENet packet (plus its ACK) each time; the host keeps the last state on its own.
        boolean stateChanged = !(reportedStateValid && buttonFlags == reportedButtonFlags
                && leftTrigger == reportedLeftTrigger && rightTrigger == reportedRightTrigger
                && leftStickX == reportedLeftStickX && leftStickY == reportedLeftStickY
                && rightStickX == reportedRightStickX && rightStickY == reportedRightStickY);
        if (stateChanged) {
            reportedStateValid = true;
            reportedButtonFlags = buttonFlags;
            reportedLeftTrigger = leftTrigger;
            reportedRightTrigger = rightTrigger;
            reportedLeftStickX = leftStickX;
            reportedLeftStickY = leftStickY;
            reportedRightStickX = rightStickX;
            reportedRightStickY = rightStickY;
            // With pad pacing the state leaves here: reportInput() queues it behind the worker's
            // pad packets by itself. Without pacing it leaves between the pads, further down.
            if (padSmoother != null) {
                reportInput();
            }
        }

        // Touchpads: normalised 0..1 with (0,0) top-left, as SDL does; pressure 0..1
        boolean lTouch = bit(buttons, BTN_LPAD_TOUCH);
        boolean rTouch = bit(buttons, BTN_RPAD_TOUCH);
        long nowNs = System.nanoTime();
        if (lastStateNs != 0) {
            long sinceLast = nowNs - lastStateNs;
            // A gap this long is a stall or a reconnect, not the link's cadence.
            if (sinceLast > 0 && sinceLast < 100_000_000L) {
                if (stateIntervalNs != 0 && sinceLast > stateIntervalNs + stateIntervalNs / 2) {
                    padLogLateSamples++;
                }
                padLogWorstSampleGapNs = Math.max(padLogWorstSampleGapNs, sinceLast);
                stateIntervalNs = stateIntervalNs == 0 ? sinceLast : stateIntervalNs + (sinceLast - stateIntervalNs) / 8;
            }
        }
        lastStateNs = nowNs;
        // Samples forwarded as they arrive (cable, puck, Bluetooth without pad pacing): the host
        // turns every packet into a report of its own, so a state sent ahead of this sample's pad
        // MOVE or UP gives a report with the new buttons and the old pad position, and the whole
        // pad step follows some tens of microseconds later, which Steam reads as a huge speed.
        // A pad's MOVE or UP therefore goes ahead of the state. A first touch (DOWN) goes behind
        // it, and the pad only counts as touched once that DOWN is sent. (The rule is Nightjar's,
        // AbstractSteamController2026Driver.handleInputPayload.) With pad pacing the worker
        // orders the packets and the state has left above.
        int padAt = offset + 17 + (timestampedPads ? 2 : 0);
        short lX = s16(p, padAt), lY = s16(p, padAt + 2), rX = s16(p, padAt + 6), rY = s16(p, padAt + 8);
        int lPressure = u16(p, padAt + 4), rPressure = u16(p, padAt + 10);
        boolean padsAroundState = padSmoother == null;
        boolean lDown = padsAroundState && lTouch && !leftPadTouched;
        boolean rDown = padsAroundState && rTouch && !rightPadTouched;
        if (!lDown) leftPadTouched = updatePad((byte) 0, leftPadTouched, lTouch, lX, lY, lPressure, nowNs);
        if (!rDown) rightPadTouched = updatePad((byte) 1, rightPadTouched, rTouch, rX, rY, rPressure, nowNs);
        if (padsAroundState && stateChanged) {
            reportInput();
        }
        if (lDown) leftPadTouched = updatePad((byte) 0, false, true, lX, lY, lPressure, nowNs);
        if (rDown) rightPadTouched = updatePad((byte) 1, false, true, rX, rY, rPressure, nowNs);
        trackPads();

        if (motionEnabled) {
            // Raw IMU: gyro full scale 2000 deg/s, accel 2 g. Axis order follows SDL's Triton driver.
            // The six words sit at the same place in the wired 0x42 report, the 0x45 frame and the
            // timestamped 0x47 frame (libvirtualgamepad sc26_usb.h: accel at 34, gyro at 40 of the
            // report with its id; 0x47 shortens the IMU timestamp before them, not this block).
            // The real unit's wired capture and the BLE capture agree on the frame (right-handed,
            // aligned with the accelerometer, 1 g on +Z at rest), and the wired words integrate
            // to the gravity tilt at this full scale (fork.119).
            final float gyroScale = 2000f / 32768f;
            final float accelScale = 2f * 9.80665f / 32768f;
            short gx = s16(p, offset + 39), gy = s16(p, offset + 41), gz = s16(p, offset + 43);
            short ax = s16(p, offset + 33), ay = s16(p, offset + 35), az = s16(p, offset + 37);
            gyroX = gx * gyroScale;
            gyroY = gz * gyroScale;
            gyroZ = -gy * gyroScale;
            accelX = ax * accelScale;
            accelY = az * accelScale;
            accelZ = -ay * accelScale;
            reportMotion();
            trackImu(p, offset, timestampedPads, ax, ay, az, gx, gy, gz);
        }
    }

    /** IMU diagnostics: see the field comment on imuLogDueMs. */
    private void trackImu(byte[] p, int offset, boolean timestampedPads,
                          short ax, short ay, short az, short gx, short gy, short gz) {
        imuLogReports++;
        if (imuSeen && ax == imuLastAx && ay == imuLastAy && az == imuLastAz
                && gx == imuLastGx && gy == imuLastGy && gz == imuLastGz) {
            imuLogRepeated++;
        }
        imuSeen = true;
        imuLastAx = ax; imuLastAy = ay; imuLastAz = az;
        imuLastGx = gx; imuLastGy = gy; imuLastGz = gz;
        imuLogPeakGyro = Math.max(imuLogPeakGyro, Math.max(Math.abs(gx), Math.max(Math.abs(gy), Math.abs(gz))));
        long now = SystemClock.uptimeMillis();
        if (now < imuLogDueMs) {
            return;
        }
        // BLE notifications carry no report id; the USB transport passes the report with it.
        String format = offset == 0 ? (timestampedPads ? "0x47 notification" : "0x45 notification")
                : String.format(Locale.ROOT, "report 0x%02x", p[0] & 0xFF);
        LimeLog.info(String.format(Locale.ROOT,
                "Steam Controller %s: IMU (raw, %s): accel %d %d %d gyro %d %d %d -> gyro x %.1f y %.1f z %.1f deg/s,"
                        + " accel x %.2f y %.2f z %.2f m/s2; %d reports in window, %d repeated the previous IMU words,"
                        + " peak |gyro| %d (%.0f deg/s)",
                transportName, format, ax, ay, az, gx, gy, gz, gyroX, gyroY, gyroZ, accelX, accelY, accelZ,
                imuLogReports, imuLogRepeated, imuLogPeakGyro, imuLogPeakGyro * (2000f / 32768f)));
        imuLogDueMs = now + 10_000;
        imuLogReports = imuLogRepeated = imuLogPeakGyro = 0;
    }

    private boolean updatePad(byte pad, boolean wasTouched, boolean touched, short rawX, short rawY, int rawPressure, long nowNs) {
        if (touched) {
            float x = rawX / 65536f + 0.5f;
            float y = -rawY / 65536f + 0.5f;
            if (splitPads) {
                x = pad == 0 ? x * 0.5f : 0.5f + x * 0.5f;
            }
            float pressure = clamp01(rawPressure / 32768f);
            if (wasTouched && x == lastTouchX[pad] && y == lastTouchY[pad] && pressure == lastTouchPressure[pad]) {
                // A resting finger produced 250 identical MOVE packets per second per pad.
                padLogRepeats[pad]++;
                return true;
            }
            if (wasTouched) {
                double step = Math.hypot(rawX - padLastRawX[pad], rawY - padLastRawY[pad]);
                padLogMoves[pad]++;
                padLogPath[pad] += step;
                if (step > padLogMaxStep[pad]) padLogMaxStep[pad] = step;
            } else {
                padLogDowns[pad]++;
            }
            padLastRawX[pad] = rawX;
            padLastRawY[pad] = rawY;
            lastTouchX[pad] = x;
            lastTouchY[pad] = y;
            lastTouchPressure[pad] = pressure;
            if (padSmoother != null) {
                planPad(pad, nowNs, true, x, y, pressure);
            } else {
                forwardPad(pad, wasTouched ? MoonBridge.LI_TOUCH_EVENT_MOVE : MoonBridge.LI_TOUCH_EVENT_DOWN, x, y, pressure);
            }
        } else if (wasTouched) {
            padLogUps[pad]++;
            if (padSmoother != null) {
                planPad(pad, nowNs, false, 0, 0, 0);
            } else {
                forwardPad(pad, MoonBridge.LI_TOUCH_EVENT_UP, 0, 0, 0);
            }
        }
        return touched;
    }

    /** Hands a pad sample to the planner and makes sure the worker is there to forward its packets. */
    private void planPad(int pad, long nowNs, boolean touched, float x, float y, float pressure) {
        synchronized (padSmoother) {
            padSmoother.sample(pad, nowNs, stateIntervalNs, touched, x, y, pressure);
            if (padSmoother.nextPollNs(nowNs) == Long.MAX_VALUE) {
                return;
            }
            wakePadWorker();
        }
    }

    /**
     * Forwards one pad packet per slot while the planner's cadence runs, and the queued input
     * states right behind it. Started on demand and gone again after PAD_WORKER_IDLE_NS without
     * work, so there is nothing to stop when the link or the stream ends.
     */
    private void runPadWorker() {
        long idleSinceNs = System.nanoTime();
        long sleptForNs = Long.MAX_VALUE;   // the slot this thread last went to sleep for
        try {
            for (;;) {
                long nextNs;
                boolean slot;
                padEmitLock.lock();
                try {
                    SteamPadSmoother.Event event;
                    InputState[] inputs = null;
                    synchronized (padSmoother) {
                        long nowNs = System.nanoTime();
                        event = padSmoother.poll(nowNs);
                        if (event != null) {
                            idleSinceNs = nowNs;
                            if (event.type == SteamPadSmoother.MOVE && !event.repeat) padLogSmoothedMoves[event.pad]++;
                            if (sleptForNs != Long.MAX_VALUE && nowNs - sleptForNs > PAD_LATE_LOG_NS) {
                                padLogLateWakes++;
                                padLogWorstLateNs = Math.max(padLogWorstLateNs, nowNs - sleptForNs);
                            }
                            sleptForNs = Long.MAX_VALUE;
                        }
                        // Behind a pad packet, or at once when the cadence has come to rest.
                        if (event != null || !padSmoother.holdsInput(nowNs)) {
                            inputs = takePendingInputs();
                            if (inputs != null) idleSinceNs = nowNs;
                        }
                        nextNs = padSmoother.nextPollNs(nowNs);
                        slot = nextNs != Long.MAX_VALUE;
                        if (!slot) {
                            if (nowNs - idleSinceNs >= PAD_WORKER_IDLE_NS) {
                                padWorker = null;
                                return;
                            }
                            nextNs = idleSinceNs + PAD_WORKER_IDLE_NS;
                        }
                    }
                    if (event != null) {
                        byte type = event.type == SteamPadSmoother.DOWN ? MoonBridge.LI_TOUCH_EVENT_DOWN
                                : event.type == SteamPadSmoother.UP ? MoonBridge.LI_TOUCH_EVENT_UP
                                : MoonBridge.LI_TOUCH_EVENT_MOVE;
                        try {
                            forwardPad(event.pad, type, event.x, event.y, event.pressure);
                        } catch (RuntimeException e) {
                            LimeLog.warning("Steam Controller " + transportName + ": pad event not forwarded: " + e);
                        }
                    }
                    sendInputs(inputs);
                } finally {
                    padEmitLock.unlock();
                }
                // The planner sizes each step by the time that really passed, so waking a little
                // late costs nothing; only a delay past its LATE_NS makes it spend a packet on
                // restoring the timing. Woken early (a new sample), the next round parks again.
                // For a slot the sleep ends PAD_SPIN_NS early and the clock is watched for the
                // rest (no lock is held here), so a late wake-up of up to that long is on time.
                sleptForNs = slot ? nextNs : Long.MAX_VALUE;
                long remainingNs = nextNs - System.nanoTime();
                if (!slot) {
                    if (remainingNs > 0) {
                        LockSupport.parkNanos(padSmoother, remainingNs);
                    }
                } else if (remainingNs > PAD_SPIN_NS) {
                    LockSupport.parkNanos(padSmoother, remainingNs - PAD_SPIN_NS);
                } else {
                    while (System.nanoTime() < nextNs) {
                        // a slot is at most PAD_SPIN_NS away
                    }
                }
            }
        } finally {
            synchronized (padSmoother) {
                if (padWorker == Thread.currentThread()) padWorker = null;
            }
        }
    }

    /** Pad diagnostics: see the field comment on padLogDueMs. Called once per state report. */
    private void trackPads() {
        padLogStateReports++;
        long now = SystemClock.uptimeMillis();
        if (now < padLogDueMs) {
            return;
        }
        long windowMs = padLogDueMs == 0 ? 0 : 10_000 + (now - padLogDueMs);
        boolean touched = false;
        for (int pad = 0; pad < 2; pad++) {
            touched |= padLogDowns[pad] + padLogMoves[pad] + padLogUps[pad] + padLogRepeats[pad] > 0;
        }
        if (touched && windowMs > 0) {
            StringBuilder sb = new StringBuilder();
            sb.append(String.format(Locale.ROOT, "Steam Controller %s: pads over %.1f s: %d state reports (%.0f/s)",
                    transportName, windowMs / 1000f, padLogStateReports, padLogStateReports * 1000f / windowMs));
            for (int pad = 0; pad < 2; pad++) {
                sb.append(pad == 0 ? "; left pad: " : "; right pad: ");
                if (padLogDowns[pad] + padLogMoves[pad] + padLogUps[pad] + padLogRepeats[pad] == 0) {
                    sb.append("untouched");
                    continue;
                }
                // 65536 raw units = the pad's full width, so path / 65536 is the distance in pad widths.
                sb.append(String.format(Locale.ROOT,
                        "%d down, %d up, %d moves sent (%.0f/s), %d unchanged skipped, step mean %.0f max %.0f raw (%.1f%% / %.1f%% of the pad), path %.2f pad widths",
                        padLogDowns[pad], padLogUps[pad], padLogMoves[pad], padLogMoves[pad] * 1000f / windowMs, padLogRepeats[pad],
                        padLogMoves[pad] > 0 ? padLogPath[pad] / padLogMoves[pad] : 0d, padLogMaxStep[pad],
                        padLogMoves[pad] > 0 ? padLogPath[pad] / padLogMoves[pad] / 655.36 : 0d, padLogMaxStep[pad] / 655.36,
                        padLogPath[pad] / 65536d));
            }
            if (padSmoother != null) {
                int leftSent, rightSent, repeats, resyncs, lateWakes, steps;
                long worstLateNs, behindNs, worstBehindNs;
                synchronized (padSmoother) {
                    leftSent = padLogSmoothedMoves[0];
                    rightSent = padLogSmoothedMoves[1];
                    repeats = padSmoother.statRepeats;
                    resyncs = padSmoother.statResyncs;
                    lateWakes = padLogLateWakes;
                    worstLateNs = padLogWorstLateNs;
                    steps = padSmoother.statSteps;
                    behindNs = padSmoother.statBehindNs;
                    worstBehindNs = padSmoother.statWorstBehindNs;
                }
                // Repeats keep the cadence while a touched pad has nothing new; a re-sync is the
                // packet without movement that restarts it after a gap. Late wake-ups are this
                // thread's own delays past a slot (more than 1 ms): many of them, or a large
                // worst value, mean the device cannot hold the cadence. Late state reports are
                // the link's (more than half an interval behind the previous one). "Behind" is
                // how far playback trailed its plan when a step was due: what the late wake-ups
                // and late reports left to take back.
                sb.append(String.format(Locale.ROOT,
                        "; pad pacing on: link interval %.1f ms (%d state reports late, longest gap %.1f ms), one packet per %.1f ms while a pad moves, steps sent left %d right %d,"
                                + " %d repeats to keep the cadence, %d re-syncs after a gap, %d late wake-ups (worst %.1f ms),"
                                + " playback behind %.1f ms on average (worst %.1f ms)",
                        stateIntervalNs / 1e6, padLogLateSamples, padLogWorstSampleGapNs / 1e6,
                        SteamPadSmoother.SLOT_NS / 1e6, leftSent, rightSent,
                        repeats, resyncs, lateWakes, worstLateNs / 1e6,
                        steps > 0 ? behindNs / 1e6 / steps : 0d, worstBehindNs / 1e6));
            }
            LimeLog.info(sb.toString());
        }
        if (padSmoother != null) {
            synchronized (padSmoother) {
                padLogSmoothedMoves[0] = padLogSmoothedMoves[1] = 0;
                padLogLateWakes = 0;
                padLogWorstLateNs = 0;
                padSmoother.resetStats();
            }
        }
        padLogDueMs = now + 10_000;
        padLogStateReports = 0;
        padLogLateSamples = 0;
        padLogWorstSampleGapNs = 0;
        for (int pad = 0; pad < 2; pad++) {
            padLogDowns[pad] = padLogUps[pad] = padLogMoves[pad] = padLogRepeats[pad] = 0;
            padLogPath[pad] = padLogMaxStep[pad] = 0;
        }
    }

    /**
     * Battery characteristic / report 0x43 without the id: [0] charge state, [1] percent.
     * The charge state follows the firmware's EChargeState (libvirtualgamepad sc26_usb.h):
     * 0 reset (not measured yet), 1 discharging, 2 charging, 3 source validate, 4 done.
     */
    protected void handleBattery(byte[] data) {
        handleBattery(data, 0);
    }

    protected void handleBattery(byte[] data, int offset) {
        if (data == null || data.length - offset < 2) {
            return;
        }
        int chargeState = data[offset] & 0xFF;
        int percent = Math.min(100, data[offset + 1] & 0xFF);
        byte state;
        switch (chargeState) {
            case 1:
                state = MoonBridge.LI_BATTERY_STATE_DISCHARGING;
                break;
            case 2:
            case 3:
                state = MoonBridge.LI_BATTERY_STATE_CHARGING;
                break;
            case 4:
                state = MoonBridge.LI_BATTERY_STATE_FULL;
                break;
            default:
                state = MoonBridge.LI_BATTERY_STATE_UNKNOWN;
                break;
        }
        reportBattery(state, (byte) percent);
    }

    // ----- helpers -----

    /**
     * Diagnostics for Steam's "move the stick in a full circle" calibration step, which stalled on
     * the virtual Steam Controller: logs each stick's peak magnitude and how many of 16 angular
     * sectors it visited, so the raw BLE range can be compared with what the host device reports.
     */
    private void trackStickExtents() {
        float lm = (float) Math.hypot(leftStickX, leftStickY);
        float rm = (float) Math.hypot(rightStickX, rightStickY);
        if (lm > 0.5f) {
            stickLogLeftMax = Math.max(stickLogLeftMax, lm);
            stickLogLeftAxisX = Math.max(stickLogLeftAxisX, Math.abs(leftStickX));
            stickLogLeftAxisY = Math.max(stickLogLeftAxisY, Math.abs(leftStickY));
            int sec = sector(leftStickX, leftStickY);
            stickLogLeftSectors |= 1 << sec;
            stickLogLeftSectorPeak[sec] = Math.max(stickLogLeftSectorPeak[sec], lm);
        }
        if (rm > 0.5f) {
            stickLogRightMax = Math.max(stickLogRightMax, rm);
            stickLogRightAxisX = Math.max(stickLogRightAxisX, Math.abs(rightStickX));
            stickLogRightAxisY = Math.max(stickLogRightAxisY, Math.abs(rightStickY));
            int sec = sector(rightStickX, rightStickY);
            stickLogRightSectors |= 1 << sec;
            stickLogRightSectorPeak[sec] = Math.max(stickLogRightSectorPeak[sec], rm);
        }
        int gripBits = (1 << BTN_GRIP_L_TOUCH) | (1 << BTN_GRIP_R_TOUCH);
        if ((stickLogLeftSectors | stickLogRightSectors) == 0 && (stickLogButtonsSeen & gripBits) == 0) {
            return;
        }
        long now = SystemClock.uptimeMillis();
        if (now < stickLogDueMs) {
            return;
        }
        LimeLog.info("Steam Controller " + transportName + ": stick extents (raw): left "
                + describeStick(stickLogLeftMax, stickLogLeftAxisX, stickLogLeftAxisY, stickLogLeftSectors, stickLogLeftSectorPeak)
                + ", right "
                + describeStick(stickLogRightMax, stickLogRightAxisX, stickLogRightAxisY, stickLogRightSectors, stickLogRightSectorPeak)
                + String.format(Locale.ROOT, "; rim calibration %s, extents left %.3f/%.3f right %.3f/%.3f",
                        stickRim ? "on" : "off", leftExtentX, leftExtentY, rightExtentX, rightExtentY)
                + String.format(Locale.ROOT, "; raw buttons seen 0x%08x (grip touch L %s R %s, stick touch L %s R %s, pad touch L %s R %s)", stickLogButtonsSeen,
                        bit(stickLogButtonsSeen, BTN_GRIP_L_TOUCH) ? "yes" : "no",
                        bit(stickLogButtonsSeen, BTN_GRIP_R_TOUCH) ? "yes" : "no",
                        bit(stickLogButtonsSeen, BTN_LSTICK_TOUCH) ? "yes" : "no",
                        bit(stickLogButtonsSeen, BTN_RSTICK_TOUCH) ? "yes" : "no",
                        bit(stickLogButtonsSeen, BTN_LPAD_TOUCH) ? "yes" : "no",
                        bit(stickLogButtonsSeen, BTN_RPAD_TOUCH) ? "yes" : "no"));
        stickLogDueMs = now + 10_000;
        stickLogButtonsSeen = 0;
        stickLogLeftMax = stickLogRightMax = 0;
        stickLogLeftAxisX = stickLogLeftAxisY = stickLogRightAxisX = stickLogRightAxisY = 0;
        stickLogLeftSectors = stickLogRightSectors = 0;
        java.util.Arrays.fill(stickLogLeftSectorPeak, 0);
        java.util.Arrays.fill(stickLogRightSectorPeak, 0);
    }

    /** "max 1.167 (|x| 0.83 |y| 0.84) in 16/16 sectors, sector peaks E 0.83 NE 1.17 N 0.84 ..." */
    private static String describeStick(float max, float axisX, float axisY, int sectors, float[] sectorPeak) {
        StringBuilder sb = new StringBuilder(String.format(Locale.ROOT, "max %.3f (|x| %.2f |y| %.2f) in %d/16 sectors",
                max, axisX, axisY, Integer.bitCount(sectors)));
        if (sectors != 0) {
            // Sectors are 22.5 deg wide starting at -180 deg (atan2 of the down-positive Y used here);
            // report the eight compass points as the peak of the two sectors around each.
            final String[] names = {"W", "NW", "N", "NE", "E", "SE", "S", "SW"};
            sb.append(", peaks");
            for (int i = 0; i < 8; i++) {
                int a = (2 * i + 15) % 16, b = (2 * i) % 16;
                float peak = Math.max(sectorPeak[a], sectorPeak[b]);
                sb.append(' ').append(names[i]).append(' ').append(String.format(Locale.ROOT, "%.2f", peak));
            }
        }
        return sb.toString();
    }

    /** Rescales both sticks to the rim: see the field comment on STICK_EXTENT_FLOOR. */
    private void calibrateSticks() {
        float lx = Math.abs(leftStickX), ly = Math.abs(leftStickY);
        float rx = Math.abs(rightStickX), ry = Math.abs(rightStickY);
        if (lx > leftExtentX) { leftExtentX = lx; extentsDirty = true; }
        if (ly > leftExtentY) { leftExtentY = ly; extentsDirty = true; }
        if (rx > rightExtentX) { rightExtentX = rx; extentsDirty = true; }
        if (ry > rightExtentY) { rightExtentY = ry; extentsDirty = true; }
        float x = leftStickX / leftExtentX, y = leftStickY / leftExtentY;
        float m = (float) Math.hypot(x, y);
        if (m > 1f) { x /= m; y /= m; }
        leftStickX = x; leftStickY = y;
        x = rightStickX / rightExtentX; y = rightStickY / rightExtentY;
        m = (float) Math.hypot(x, y);
        if (m > 1f) { x /= m; y /= m; }
        rightStickX = x; rightStickY = y;
    }

    private void loadStickExtents() {
        if (calibrationKey == null) return;
        try {
            SharedPreferences prefs = inputContext.getSharedPreferences(STICK_EXTENT_PREFS, Context.MODE_PRIVATE);
            String key = calibrationKey;
            leftExtentX = Math.max(STICK_EXTENT_FLOOR, Math.min(1f, prefs.getFloat(key + ".lx", STICK_EXTENT_FLOOR)));
            leftExtentY = Math.max(STICK_EXTENT_FLOOR, Math.min(1f, prefs.getFloat(key + ".ly", STICK_EXTENT_FLOOR)));
            rightExtentX = Math.max(STICK_EXTENT_FLOOR, Math.min(1f, prefs.getFloat(key + ".rx", STICK_EXTENT_FLOOR)));
            rightExtentY = Math.max(STICK_EXTENT_FLOOR, Math.min(1f, prefs.getFloat(key + ".ry", STICK_EXTENT_FLOOR)));
        } catch (RuntimeException e) {
            LimeLog.warning("Steam Controller " + transportName + ": stick extents not loaded: " + e);
        }
    }

    protected void saveStickExtents() {
        if (!extentsDirty || calibrationKey == null) {
            return;
        }
        extentsDirty = false;
        try {
            String key = calibrationKey;
            inputContext.getSharedPreferences(STICK_EXTENT_PREFS, Context.MODE_PRIVATE).edit()
                    .putFloat(key + ".lx", leftExtentX).putFloat(key + ".ly", leftExtentY)
                    .putFloat(key + ".rx", rightExtentX).putFloat(key + ".ry", rightExtentY)
                    .apply();
            LimeLog.info(String.format(Locale.ROOT, "Steam Controller " + transportName + ": stick extents saved: left %.3f/%.3f right %.3f/%.3f",
                    leftExtentX, leftExtentY, rightExtentX, rightExtentY));
        } catch (RuntimeException e) {
            LimeLog.warning("Steam Controller " + transportName + ": stick extents not saved: " + e);
        }
    }

    private static int sector(float x, float y) {
        double a = Math.atan2(y, x);   // -pi..pi
        int sector = (int) Math.floor((a + Math.PI) / (2 * Math.PI) * 16);
        return Math.min(15, Math.max(0, sector));
    }

    private static boolean bit(int field, int index) {
        return (field & (1 << index)) != 0;
    }

    private static short s16(byte[] p, int i) {
        return (short) ((p[i] & 0xFF) | (p[i + 1] << 8));
    }

    protected static int u16(byte[] p, int i) {
        return (p[i] & 0xFF) | ((p[i + 1] & 0xFF) << 8);
    }

    private static int u32(byte[] p, int i) {
        return (p[i] & 0xFF) | ((p[i + 1] & 0xFF) << 8) | ((p[i + 2] & 0xFF) << 16) | ((p[i + 3] & 0xFF) << 24);
    }

    private static float clamp01(float v) {
        return v < 0 ? 0 : (v > 1 ? 1 : v);
    }

}
