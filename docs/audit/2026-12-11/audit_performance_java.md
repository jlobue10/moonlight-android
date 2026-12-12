# Performance Audit — Java/App Layer (2026-12-11)

**Repo:** `/home/jlobue/GitHub/moonlight-android` (fork of Artemis / ClassicOldSong moonlight-android)
**Branch:** `moonlight-noir` · **HEAD:** `06419ae0` · **Version:** v20.6.4 (merged upstream moonlight-stream v12.2, Nov 2026)
**common-c submodule:** HEAD `bad7f99` ("fix(input): Keep ENet from discarding unreliable input packets")
**Scope:** Java app layer — render loop, decoder, JNI boundaries, threading, input, fork features (Steam Controller USB+BLE, XR stereo, Pyrowave, desktop touchpad, per-app profiles, surround passthrough, frametime graph, host capture-latency display), startup, battery/radio, dead code.
**Method:** Static analysis only (no Android SDK/NDK/JDK on the audit machine). Every finding carries `file:line`; cost is quantified where the code permits, otherwise tagged SUSPECTED. Tags: **VERIFIED** (traced end-to-end), **CONFIRMED** (clear from code), **SUSPECTED** (needs a device to quantify).

## Executive summary

The fork's render/decode path is now essentially upstream-quality: the old busy-polling render loop, the dead frame-pacing setting, the dual presentation path, the decode-latency map and the eager OpenCV load are all **gone** (§ Old findings). The JNI layer is exemplary — reusable global buffers, one upcall per frame, no local-ref leaks found. The 3D-depth and Steam-pad subsystems were rewritten with real care (PBO async readback, 250 Hz state dedup, packet pacing with bounded catch-up).

What remains is a short list of **no High-severity runtime hotspots**; the one High is a carry-forward configuration bug that disables a platform integration (game mode) that the app already ships resources for. The most interesting new findings are: (1) the Steam-pad worker deliberately busy-spins up to ~40 % of a core at `Thread.MAX_PRIORITY` while a pad moves, (2) the surround-passthrough FFmpeg library is `dlopen`ed on the UI thread at **every** stream start even for stereo-PCM users, and (3) the perf overlay still burns three binder IPCs per second on the video submit thread — including one literally redundant call.

Ranked findings: NP1 (High, config), NP2–NP3 (Medium), NP4–NP10 (Low), NP11 (Info).

---

## NP1 — Manifest never declares game category; `setGameState` is inert — **HIGH** — CONFIRMED (carry-forward of old H5)

**Where:** `app/src/main/AndroidManifest.xml:53-67` (`<application>`), `:93-95` (meta-data), `app/src/main/res/xml/game_mode_config.xml`.

**Code:** The `<application>` element has neither `android:isGame="true"` nor `android:appCategory="game"`. The app ships `game_mode_config` meta-data pointing at `res/xml/game_mode_config.xml`, and `UiHelper.setGameModeStatus` calls `GameManager.setGameState(...)` — both are inert without the manifest attribute: `setGameState` requires `appCategory="game"` and silently does nothing otherwise, and Game Mode / sustained-performance preferences set through the GameManager path never reach the platform scheduler.

**Cost:** Not a runtime CPU cost; it is a whole-platform feature (thermal/scheduling boost from Game Mode, vendor game boosts) silently disabled on every session. The `game_mode_config` meta-data is dead weight.

**Recommendation:** Add `android:appCategory="game"` (and optionally `android:isGame="true"`) to `<application>`. Test that Game Mode surfaces in the platform picker afterwards.

---

## NP2 — Steam-pad worker busy-spins ≤1 ms of every 2.5 ms slot at `Thread.MAX_PRIORITY` — **MEDIUM** — CONFIRMED

**Where:** `app/src/main/java/com/limelight/binding/input/driver/SteamControllerInput.java:626-702` (`padWorker`), `:148` (`PAD_SPIN_NS = 1_000_000`), `:140` (`PAD_WORKER_IDLE_NS = 2s`), `:292` (thread priority); `SteamPadSmoother.java:71` (`SLOT_NS = 2_500_000`).

**Code:** While any Steam pad is actively emitting paced packets, the "SteamPadSmoother" worker thread waits for the next 2.5 ms slot with `parkNanos`, but the final ≤1 ms is an explicit spin:

```java
if (remainingNs > PAD_SPIN_NS)
    lock.parkNanos(remainingNs - PAD_SPIN_NS);
while (System.nanoTime() < nextNs) { }   // SteamControllerInput.java:693-695
```

The thread runs at `Thread.MAX_PRIORITY` (`:292`) — the same priority class as the video render thread (`URGENT_DISPLAY` maps below it, but MAX_PRIORITY Java threads outrank it on CFS weight in practice when cores are contended). The spin exits after 2 s of idle (`:656-662`), and the code comment at `:143-147` openly acknowledges "busy for up to 1 ms of every 2.5 ms".

**Cost:** Up to ~40 % of one core burned while the pad is moving (analog stick held, gyro active, touch input), 400 wakeups/s avoided but spin cycles not. On big.LITTLE this lands on whatever core the scheduler picks at MAX_PRIORITY, potentially stealing cycles from the decoder. The spin is a deliberate latency/pacing tradeoff (removes `parkNanos` jitter from the send cadence), so this is a **cost to be aware of**, not necessarily a bug.

**Recommendation:** Options, in order of preference: (a) shrink `PAD_SPIN_NS` (0.5 ms, or 0 with a single `LockSupport.parkNanos` and measure the resulting jitter on a real device); (b) drop to `Thread.NORM_PRIORITY + 2` once the pad is known-steady; (c) at minimum, gate the spin on the device being hot/performant. Measure with a `sched` trace before/after — the pacing design (tau=80 ms catch-up, resync budget) has enough slack to tolerate slightly worse jitter.

---

## NP3 — `libmoonlight-ptenc.so` (FFmpeg) loaded on the UI thread at **every** stream start, even for PCM-only users — **MEDIUM** — CONFIRMED

**Where:** `app/src/main/java/com/limelight/binding/audio/PassthroughEncoder.java:20-31` (static block `System.loadLibrary("moonlight-ptenc")`); `app/src/main/java/com/limelight/Game.java:1079-1081` (`onSurfaceAvailable` passes `PassthroughEncoder.FACTORY` into the `AndroidAudioRenderer` constructor); `AndroidAudioRenderer.java:108-122` (only *uses* it when `passthroughCodec != null && channelCount == 6`).

**Code:** Referencing `PassthroughEncoder.FACTORY` in `Game.java` touches the class, firing the static initializer that `dlopen`s the FFmpeg-based passthrough encoder library — unconditionally, on the main thread, during stream startup. The library is a minimal static FFmpeg build (`--disable-everything ... --enable-encoder=ac3,dca,truehd`, `app/src/main/jni/ptenc/build-ffmpeg.sh:111-114`), but prebuilts are not checked in so its size is unmeasurable here.

**Cost:** One `dlopen` + relocation pass of an FFmpeg avcodec/avutil library on the UI thread per stream launch; users who never enable passthrough pay the full cost and the code path is never used. Startup latency contribution SUSPECTED (depends on .so size; likely low-tens of ms on modern flash, but it is pure waste for the 95 %+ PCM case). It also inflates the app's resident set for everyone.

**Recommendation:** Make the factory lazy: pass a `Supplier`/lambda or `null` when `prefConfig.passthroughCodec == null`, and load `PassthroughEncoder` inside `AndroidAudioRenderer.setup` only when the 5.1-encoded path is actually selected (`AndroidAudioRenderer.java:108-122` already has the exact guard).

---

## NP4 — Perf overlay: 3 binder IPCs/s on the video submit thread, one of them literally redundant — **LOW** — CONFIRMED (old L2 persists)

**Where:** `app/src/main/java/com/limelight/binding/video/MediaCodecDecoderRenderer.java:1563-1706` (`flipStatsWindowIfDue`), called from the frame-submit path once per second whenever the overlay or stream logging is on.

**Code:** Per flip: `MoonBridge.getEstimatedRttInfo()` JNI (`:1588`, cheap now — native side is a trylock + cached atomics), then `TrafficStats.getPackageRxBytes()` is called **twice in adjacent lines** — once as an "available?" check at `:1591` and once for the value at `:1592` (plus Tx) — i.e. 3 binder IPCs to `netd` per second in the lite branch, and the same again in the full branch (`:1655-1656`). `MoonBridge.takeHostCaptureLatency()` (`:1670`) is another JNI call (mutex + atomics natively, `callbacks.c:87-115`). Plus ~10 `getString`/`String.format` allocations/s and reads of `Stereo3DRenderer` statics (`:1615-1640`).

**Cost:** 3 `TrafficStats` binder transactions/s + 2 JNI calls/s + ~10 small allocations/s on the thread that submits decoded frames (receive thread under direct submit, or the "Video - Renderer" thread). Binder calls are ~tens of µs each; total is well under 1 ms/s, so impact is small — but it is on the wrong thread and one call is pure duplication.

**Recommendation:** (1) Delete the redundant check at `:1591` (the value call returns −1 on failure already); (2) move the whole flip onto `controllerHandler`-style background thread or the existing `PerformanceDataTracker` executor — the data is all thread-safe (atomics + `synchronized` ring buffer in `FrameTimeGraph`).

---

## NP5 — Keepalive: 50 main-looper wakeups + 50 JNI calls/s per session when "Prevent packet loss" is on — **LOW** — CONFIRMED (old M5 partial)

**Where:** `app/src/main/java/com/limelight/Game.java:411-416` (the `backgroundPing` runnable: `timerHandler.postDelayed(this, 20); MoonBridge.sendEmptyPayload();` — `timerHandler` is the main looper, `:424`), armed at `:4325-4327` after connect, gated on `prefConfig.preventPacketLoss`; removed in `connectionTerminated`/`onDestroy`. Native side: `moonlight-common-c/ControlStream.c:2756+` — `LiSendEmptyPayload` now early-returns unless the peer is a Sunshine host (`IS_SUNSHINE()`), but the ENet packet is still flagged RELIABLE when it does send.

**Cost:** While connected with the option on: 50 `postDelayed` wakeups/s on the **UI thread** + 50 JNI calls/s. Against any non-Sunshine host (the common case: Apollo, GeForce Experience, PS3/etc.), every tick is a JNI crossing + ENet bookkeeping that the native side immediately discards — ~0 wasted UI-thread wakeups matter only if they delay input/touch dispatch, which they can under jank.

**Recommendation:** Move the ping to a background `HandlerThread` and/or gate the Java timer on host type once known (the handshake already reports the host app), or ask common-c for a `LiIsSunshine()` accessor. The old "50 reliable packets/s" complaint is fixed natively; what remains is purely the Java-side churn.

---

## NP6 — JoyCon-fix setting is dead: UI key and reader key don't match — **LOW** — VERIFIED (end-to-end)

**Where:** `app/src/main/res/xml/preferences.xml:523` (checkbox key `checkbox_enable_joyconfix`) vs `app/src/main/java/com/limelight/preferences/PreferenceConfiguration.java:1082` (`prefs.getBoolean("checkbox_joycon_fix", false)`). Consumers: `ControllerHandler.java:1512, :1536` (`enableJoyConFix`).

**Code:** The UI writes `checkbox_enable_joyconfix`; the loader reads `checkbox_joycon_fix` (extra underscore). Cross-checked every literal key read in Java against `preferences.xml`: this is the **only** mismatch in the whole settings surface — everything else lines up (the other "unread" keys are self-handling custom preference classes, not dead).

**Cost:** `enableJoyConFix` is permanently `false` regardless of what the user toggles; the feature it guards never activates. Zero perf cost; it's a correctness bug found while sweeping for dead options.

**Recommendation:** One-character-class fix in `PreferenceConfiguration.java:1082` (or the XML key). Add a key-consistency unit test if this class of bug keeps appearing.

---

## NP7 — `setFixedSize` hack retained despite the PiP comment — **LOW** — CONFIRMED (old L4, improved)

**Where:** `app/src/main/java/com/limelight/Game.java:1095-1112` (try/catch `setDisplayFixedSize` with swapped portrait dims) vs `:1872` (comment in `prepareDisplayForRendering`: "Don't do setFixedSize...").

**Code:** The fork still forces a fixed display size on some devices to work around vendor surface-size bugs. It now uses the portrait-swapped `displayWidth/Height` (an improvement over the old landscape-only version) and is wrapped in try/catch, but it directly contradicts the PiP reasoning kept upstream in `prepareDisplayForRendering`.

**Cost:** Per-session, one-way: the surface can't resize with PiP/fold-state changes; no steady-state cost. SUSPECTED device-dependent benefit (it exists to fix real vendor breakage).

**Recommendation:** Keep if a specific device list justifies it; ideally gate on the same device whitelist used for other vendor workarounds and document which devices need it.

---

## NP8 — Startup still does heavy work on the main thread — **LOW** — CONFIRMED (old L7, unchanged)

**Where:** `Game.java:435-439` (`ProfilesManager.beginSession`), `:690` (`MediaCodecHelper.initialize`), `:749-767` (`MediaCodecDecoderRenderer` constructor); `MediaCodecHelper.java:492-519` (`decoderSupportsKnownVendorLowLatencyOption` **creates a real MediaCodec instance** to probe vendor params, per decoder name, S+); `ArtemisApplication.onCreate` → `ProfilesManager` synchronous Gson+FileReader load (small file, `ProfilesManager.java:1-150`).

**Cost:** Cold-start to first frame includes: profile file parse (ms), decoder enumeration, 1..N real-codec constructions for vendor low-latency probing (tens of ms each on some SoCs), renderer object construction. Upstream parity for the codec probing (it's one-time and cached per name), but the fork could move all of it off the critical path. SUSPECTED exact totals without a device trace.

**Recommendation:** Prefetch `ProfilesManager` on a background thread in `Application.onCreate` (it's already just a file read), and warm the codec-probe cache asynchronously before the user hits Connect.

---

## NP9 — Touch-path per-event allocations (sensitivity-map string keys, float[] temporaries) — **LOW** — CONFIRMED (old L5, mostly upstream parity)

**Where:** `Game.java:3012` (`HashMap<String, SensitivityBean> sensitivityMap`), `:3025, :3049` (`String.valueOf(pointerId)` per pointer MOVE event), `:3016, :3087, :3097, :3140, :3191` (several `float[]` allocations per event in `handleMotionEvent`); `ControllerHandler.java:2038-2048` (`Vector2d` alloc in `convertRawStickAxisToPixelMovement` — mouse-emulation paths only).

**Cost:** At 60–240 Hz multi-touch, that's a handful of tiny (16–64 B) allocations per event — GC-noise level, not a stall source. Upstream does most of the `float[]` work; the fork adds the string-keyed sensitivity map.

**Recommendation:** Key `sensitivityMap` by `(int) pointerId` (or reuse one scratch `float[]` per call site). Cosmetic; do it the next time the file is touched anyway.

---

## NP10 — `handleButtonUp` sleeps up to 25 ms on the UI thread — **LOW** — CONFIRMED (old L9, upstream parity)

**Where:** `ControllerHandler.java:2594-2612`.

**Cost:** Upstream keyboard repeat-tuning sleep, executed on the caller (UI) thread when a key-up arrives within the repeat window. Bounded at 25 ms, rare (only during held-key repeat). Upstream parity — listed for completeness, not worth diverging.

---

## NP11 — Info-level observations — **INFO** — CONFIRMED

- **PyroWave per-frame JNI upcall:** `MediaCodecDecoderRenderer.java:1710-1717` calls `MoonBridge.getSkippedVideoFrames()` (JNI) from `recordFrameStats` on every decoded frame. It's a tiny native read; negligible, but could be folded into the 1 Hz stats flip like everything else.
- **Dead code:** `isMTKDecoderName` (`MediaCodecDecoderRenderer.java:2403-2407`) still has no callers (old L3 partially addressed — the C2 watchdog and `forceTightThresholds` reflection were removed; this survived).
- **Warp x2/x4 now scales bitrate too** (`Game.java:887-905`, capped at `MAX_WARP_BITRATE_KBPS`, skipped for Apollo hosts) — a genuine improvement over the old audit's note that warp only multiplied framerate; the 2–4× extra decode/present load remains opt-in.
- **Direct submit + PyroWave:** `getCapabilities` (`MediaCodecDecoderRenderer.java:2194-2219`) correctly withholds `CAPABILITY_DIRECT_SUBMIT` when PyroWave is offered, and `fetchNextInputBuffer`'s bounded 100 ms wait + 5 s hung-decoder watchdog (`:1277-1347`) is a well-documented fork improvement over upstream's unbounded wait — no action.

---

## Threading & locking snapshot (during a stream)

**Threads:** main/UI; native common-c connection/receive (+decoder if no direct submit)/audio/control threads; "Video - Renderer (MediaCodec)" (URGENT_DISPLAY, `MCDR:1174`); "Video - Choreographer" HandlerThread (BALANCED only, `MCDR:1148-1166`); "ControllerHandler" background thread (battery recheck 120 s, LED, sensors); "SteamControllerBle" HandlerThread (URGENT_DISPLAY, `SteamControllerBle:193-194`); "SteamControllerUsb" output HandlerThread + per-interface blocking reader threads (USB driver enabled); "SteamPadSmoother" on-demand MAX_PRIORITY worker (NP2); 3D mode: GL thread (`GLSurfaceView` or "XrStereoGl") + DepthSession inference/result executors; PyroWave adds **no** threads (decode+present synchronous on the common-c thread by design).

**Locks held across blocking/JNI work (checked, all acceptable):**
- `ControllerHandler` monitor (synchronized `handleRumble`/`handleSteamHaptic`/`handleSteamSettings`): runs on the control-stream thread (upstream parity); rumble does binder calls under the monitor — bounded, and now prefers `VibratorManager` amplitude rumble. LED and sensor work was moved **off** to the background handler (old M4 fix, verified `ControllerHandler:2555-2572, :3497+, :3546-3556`).
- USB `Slot` monitor: haptics **enqueue only** — the blocking `bulkTransfer` runs on the output HandlerThread with the monitor **not** held (`SteamControllerUsb:532-564`: `drain` releases the lock around `writeOutput`). Verified this session; not a finding.
- `pyroWaveStateLock`: HDR mode uses `tryLock` specifically to avoid queueing behind a blocked `submitFrame` (`PyroWaveDecoderRenderer:160-172`) — good.
- `MoonBridge.class` monitor around connection start/stop (`NvConnection:613-654`) — lifecycle only.
- `controllerMaskLock` held across JNI enqueue only (`ControllerHandler:3113-3162`), with per-device scratch `Vector2d`s so no per-report allocation.
- Stereo `frameLock`/`depthReady`: movie-mode depth wait bounded at 100 ms via `wait()` (`Stereo3DRenderer:579-601`), no sleep-spin.

No lock inversions or UI-thread waits on native work found. No `Handler` churn beyond the intentional keepalive (NP5) and pad worker.

---

## Old findings status

| ID | Old finding | Status | Evidence (current code) |
|----|-------------|--------|--------------------------|
| P1 | Frame pacing setting dead; busy-polling render loop; dual presentation path (old H1+H2) | **FIXED** | `Game.java:769-776` no longer overwrites framePacing (only forces MIN_LATENCY for the LFR toggle); `MCDR:1176-1181` single `BufferInfo` + blocking `dequeueOutputBuffer(50ms)` ("MediaCodec wakes us the moment output is ready"); Choreographer only in BALANCED (`MCDR:1149`); one present path per pacing mode |
| P2 | `applySurfaceFrameRate` double frame-rate writes (old H3) | **FIXED** | Gone; single `setFrameRate` in `surfaceCreated` (`Game.java:4474-4513`) |
| P3 | No producer throttling control (old H4) | **FIXED** | `Game.java:4509-4512` `setProducerThrottlingEnabled(false)` under CINNAMON_BUN (API 37); compileSdk 37 (`build.gradle:6`) |
| P4 | OpenCV loaded eagerly; 2D mode triggered stereo class-init (old H6) | **FIXED** | `ensureOpenCvLoaded()` only from `Stereo3DRenderer` ctor (`:174-187`); `StreamContainer:100-103` writes `isMovieMode` only in the 3D branch |
| P5 | Scalar Reed-Solomon; no input batching; RTT read under mutex (old M3) | **FIXED** | nanors FEC in tree + `Android.mk:31-33`; `LiGetEstimatedRttInfo` trylock+cached atomics (`ControlStream.c:2342+`); batching tests present (`tests/controller_batching.c` etc.) |
| P6 | LED update ANR risk; deprecated Vibrator (old M4) | **FIXED** | LED posted to background handler with `removeCallbacks` coalescing (`ControllerHandler:2555-2572, :3497+`), guarded close (`:3546-3556`); rumble prefers `VibratorManager` amplitude control (`:2264-2274`) |
| P7 | SPS level/constraint rewrite on all APIs (old M1) | **FIXED** | Both hunks gated `< O` (`MCDR:1552`, `:1828`) |
| P8 | Decode-latency `LongSparseArray` map (old M2) | **FIXED** | Map gone; upstream `uptimeMillis - pts/1000` computation (`MCDR:1239`) |
| P9 | Keepalive: 50 reliable packets/s from UI thread (old M5) | **PARTIAL** | Native side now Sunshine-only (`ControlStream.c:2756+` `IS_SUNSHINE` gate); Java 20 ms main-looper self-repost + JNI per tick remains → **NP5** |
| P10 | 3D: sync `glReadPixels`, sleep-spin, continuous render, per-frame logs (old M6) | **FIXED** | PBO async readback (`Stereo3DRenderer:834-869`), 100 ms-bounded `depthReady.wait` (`:579-601`), `RENDERMODE_WHEN_DIRTY`, debug-gated logs, scene-change skip (`:1029-1063`), direct-buffer pools, reused scratch Mats |
| P11 | Misc batch (old L1-L11) | **MIXED** | L1 proguard FIXED (`build.gradle:110,149`); L8 `DisplayListener` leak FIXED (`Game:1189-1223` + onDestroy unregister); L2 overlay → **NP4** open; L4 setFixedSize → **NP7** open; L5 touch allocs → **NP9** open; L7 startup → **NP8** open; L9 button-up sleep → **NP10** open (parity); L10 warp improved (bitrate-scaled, `Game:887-905`); L3 dead code partial (`isMTKDecoderName` still dead, `MCDR:2403-2407`; C2 watchdog + `forceTightThresholds` reflection removed) |
| H5 | Manifest lacks game-category attributes (old HIGH) | **OPEN** | See **NP1** — `AndroidManifest.xml:53-67` |
| Q1 | Dual render path could present out-of-order | **FIXED** | Single presentation path per pacing mode (see P1) |
| Q2 | AV1 never selectable in "Auto" decoder mode | **FIXED** | `isDecoderEligibleForAv1Auto` allows AV1 in Auto on `FEATURE_LowLatency` or media performance class 13+ (`MediaCodecHelper:908-931`); applied in `findAv1Decoder` (`MCDR:271-320`) |

---

## What's already efficient (verified)

- **JNI boundary (`callbacks.c`)** — one global reusable `DecodedFrameBuffer` byte[] grown once (`:45, :348-357`), one `SetByteArrayRegion` per NALU and **one upcall per frame** (`:373-399`); PyroWave reuses a global `jintArray` + C staging buffer (`:276-339`); audio uses `GetPrimitiveArrayCritical` into a preallocated `short[]` (`:483-504`); all Java methodIDs cached at init (`:154-181`); `DeleteLocalRef` discipline checked on HDR/haptics paths (`:579-583, :629-667`); UTF strings released at connection start (`:792-799`). **No local-ref leaks or per-frame JNI copies found.**
- **Decode submit path** — `submitDecodeUnit` (`MCDR:1771-2078`) is allocation-free on the happy path; CSD `byte[]` copies only on IDR; timestamp normalization reuses `baseTimestampUs`.
- **Buffer pacing** — BALANCED mode: one frame per vsync gate via Choreographer, output queue capped at 2 with poll-oldest (`MCDR:1227-1235`); non-BALANCED drains to latest with non-blocking dequeues (`:1191-1198`); input-buffer wait bounded at 100 ms with a 5 s hung-decoder watchdog (`:1277-1347`).
- **Steam Controller state dedup** — unchanged 250 Hz reports are dropped before planning (`SteamControllerInput:479-494`); diagnostics log at most every 10 s (`:705-782`).
- **ENet reliability fix** — `bad7f99` zeroes `packetThrottleDeceleration` and pins throttle to the limit post-connect, with a unit test (`tests/test_enet_throttle.c`); no more discarded unreliable input packets.
- **USB haptics are async and coalesced** — `steamHaptic` copies + enqueues with latest-rumble-wins dedup and a bounded queue; the blocking `bulkTransfer` runs on the output HandlerThread with the Slot monitor released (`SteamControllerUsb:496-564`, verified this session). BLE haptics `handler.post` async with rumble-chain dedup against Steam's 40-50 ms re-sends (`SteamControllerBle:1922+`).
- **Audio** — 4-step low-latency buffer ladder, 40 ms pending cap (`AndroidAudioRenderer:308`), blocking write deliberately **outside** `trackLock` (`:324-326`); passthrough encoder reuses its outBuffer; the FFmpeg build is minimal (AC-3/DTS/TrueHD only).
- **3D depth pipeline** — PBO double-buffered async readback, on-demand rendering, scene-change fast-skip (1/32 sampling), buffer pools, scratch Mats, GPU→NNAPI→CPU delegate fallback, OpenCV lazy (see P10).
- **Input dispatch** — `requestUnbufferedDispatch` on both views (`Game:589-607`), captured-pointer handling (`:619-628`); touch history processed in-batch (`:3743-3776`); TouchpadGate/TrackpadGestureDetector allocation-light; desktop-touchpad mode wires cleanly (`:974-1015`).
- **IME text input** — paced chunking: 512-byte UTF-8 chunks, 16 keys/step, 15 ms flush pacing (`Game:4986-5081`) — no input-flood risk from fast typing.
- **Lifecycle & battery** — Wi-Fi locks acquired once, released in `onDestroy` (non-refcounted but symmetric); external-display listener unregistered (old L8 fix); sensors unregistered; BLE/USB drivers stopped; `ProfilesManager.endSession` called; battery recheck on a background thread at 120 s; keepalive correctly disarmed on terminate.
- **PyroWave** — zero extra threads (decode+present on the common-c thread), direct submit withheld when offered, HDR mode uses `tryLock` to never queue behind a blocked submit, 30-error recreate guard.
- **SurfaceGlThread (XR)** — clean lock/wait event loop, on-demand draws, swap-failure latch, debug-only pixel probe, 5 s progress reporting.

## Notes

- Static analysis only: NP2's spin cost, NP3's dlopen latency and NP8's startup totals should be confirmed with a device trace (`simpleperf`, `am start -S` + logcat timing, or Perfetto) before/after any change.
- No code was modified for this audit.