# Audit: jlobue10/moonlight-android — performance, security, and upstream status

Date: 2026-12-11. Audited commit: `06419ae0` on branch `moonlight-noir` (versionName 20.6.4, versionCode 192).
common-c submodule: `jlobue10/moonlight-common-c` @ `bad7f99` (branch `pyrowave`; synced through upstream-20261129 `d69948d`), nested enet `dc2b340`, nanors `a9b1636`.

Method: three parallel deep-dives (security/Java, performance/Java, native C/common-c), with every headline finding re-verified by hand against the source by the coordinating reviewer. Findings are tagged **VERIFIED** (re-read and traced end-to-end by the reviewer), **CONFIRMED** (established by an auditor reading the code), or **SUSPECTED** (needs a device test). Detailed per-area reports with all file:line references:

- `audit_security_java.md` — Java/app-layer security (manifest, deep links, accessibility, crypto, networking, new fork features) + old S1–S7 status.
- `audit_performance_java.md` — render loop, decoder, JNI, threading, input path, fork feature hot paths + old P1–P11/Q1–Q2 status.
- `audit_native_c.md` — pyrowave-renderer, moonlight-core, evdev_reader, ptenc, common-c fork; the 32-commit upstream porting table; build config.

---

## TL;DR — the headline

**No Critical, High, or Medium live vulnerability was found in any layer of the code as it ships today.** The one "High" item (NC1) is a *future porting hazard*, not an exploitable defect. This is a genuinely clean result, and it is earned: since the October audit this fork has been heavily self-audited (commit history shows Round-21…33 and A28–A33 fix rounds), and nearly every Medium/High from the October audit is now fixed — including the render-loop busy-poll (old P1), the dead frame-pacing setting, the accessibility key-forwarding hole (old S2), the `art://` auto-pair (old S3), the serverinfo parse-kill (old S4), the cert-mismatch host overwrite (old S5), and the EOL OpenSSL (old S6 — now 4.0.2).

What to do, in order:

1. **Decide the PyroWave protocol-value governance (NC1)** before any future common-c sync. The fork's PyroWave wire values (`VIDEO_FORMAT_PYROWAVE 0x10000`, `SCM_PYROWAVE 0x00800000`, `SCM_PYROWAVE_HDR10 0x02000000`) collide exactly with the values upstream assigned to MPEG-2 / H.263+ (`b4ee1ce`), and upstream's PyroWave re-reservation (`7a4d01a`, `0x01000000`–`0x08000000`) overlaps the fork's own `SCM_PYROWAVE_444`/`HDR10_444`. Not exploitable today (the fork and its PyroWave hosts agree), but merging either upstream commit as-is causes mis-negotiation. Either keep the fork's values and never merge those two commits, or coordinate a host-side migration. Document the reserved ranges in `Limelight.h`.
2. **Port the 5 clean common-c hardening commits** (sendMtuSafe partial-send `73002da`, 32-bit jumbo wrap `e397ca7`, RtspParser length checks `4caba5a`, zero-length-audio reject `49c361a`, `%d`/size_t log formats `05e54a0`), then the 6 small manual ports (termination race `268247a`, stopping/disconnect atomics `6071963`, lastSeenFrame atomic `7cc5281`, PltGenerateRandomData failure propagation `cf08bb1`, LiGetStageName/LiGetHdrMetadata bounds `cfcf9ff`, RTSP TYPE_RESPONSE check `18a63ab`). See the porting table in `audit_native_c.md`.
3. **Two cheap, real fixes**: the dead JoyCon-fix setting (NP6 — a one-word preference-key drift) and the eager FFmpeg passthrough load (NP3 — make `PassthroughEncoder.FACTORY` lazy so stereo-PCM users don't pay for `libmoonlight-ptenc.so` at every stream start).
4. **Three Low security residuals worth a look**: cap the `serverinfo`/`applist` HTTP reads (NJ2 — rogue-host OOM), show host identity in the OTP pair dialog (NJ3 — social-engineering chain), and decide whether the extras-only shortcut-launch confirmation bypass (NJ1) should stay a deliberate product choice.
5. **Optional**: adopt upstream's two December CI/build commits (GitHub Actions parity is already exceeded by the fork's own `pr-build.yml`/`release.yml`; the Gradle-fetched-prebuilt-deps change would drop the bundled OpenSSL `.a` files and shrink the repo).

---

## 1. Upstream status (the explicit question)

**Android repo vs moonlight-stream/moonlight-android — essentially up to date.** The fork is **2 commits behind** `upstream/master`, both from 2026-12-10 and both CI/build-only:
- `b33c5453` "Switch to GitHub Actions CI" (upstream dropped AppVeyor for a `ci.yml`).
- `2b66f01c` "Fetch pre-built dependencies via Gradle" (drops the committed OpenSSL `.a` files, ~18 MB, in favour of a Gradle fetch).

No missing code, no missing security fixes. The fork is 1141 commits ahead. The toolchain is already fully on the upstream v12.2 stack: Gradle 9.7.1, AGP 9.4.0, NDK r29 (`29.0.14206865`), compileSdk 37, targetSdk 36, minSdk 24, Java 17, `proguard-android-optimize.txt`, 16 KB pages. On CI the fork is actually *ahead* of upstream: it has its own `pr-build.yml` and a well-constructed `release.yml` (split read-only build / write publish permissions, `persist-credentials: false`, refuses to publish a throwaway signing key, ships SHA256SUMS + a signing note, enforces versionCode monotonicity). Minor hygiene note only: GitHub Actions are pinned by major tag (`@v4`), not full SHA.

**vs Artemis (ClassicOldSong/moonlight-android) — fully diverged, nothing left to port.** Artemis is stalled at `c5cf27f4` (2026-09-09) — the exact commit this fork was based on at the October audit. It has not moved in three months. The fork carries 641 fork-specific commits on top. There is no upstream Artemis work to merge.

**common-c submodule vs moonlight-stream/moonlight-common-c — the real gap.** The fork's common-c is **193 ahead / 32 behind** upstream. The 32 behind include ~16 security/validation commits (RTSP parser hardening, FEC shard overflow, 32-bit jumbo wrap, `sendMtuSafe` partial send, input validation on several `LiSend*`/`LiGet*` APIs, zero-byte-audio reject, a format-string fix, and three termination/batching data-race fixes). **But** the native audit found the fork has *independently reimplemented equivalent-or-better fixes for 9 of the 32* — the divergence is mostly deliberate hardening, not drift. Full per-commit classification (9 already present / 5 apply cleanly / 12 need porting / 3 conflict / 3 N-A) with evidence is in `audit_native_c.md`. The headline blocker is the PyroWave value collision (NC1).

**Dependency versions — current.** BouncyCastle 1.85.2 / bcpkix 1.85, OkHttp 5.5.0 (+ `fastFallback(false)`, redirects disabled), jmDNS 3.6.3 (+ desugaring), Gson 2.13.1, OpenCV 4.12.0 (Maven), LiteRT 1.4.0, **OpenSSL 4.0.2** (libcrypto-only, libssl dropped — the October audit's 1.1.1q/EOL note is stale), MPAndroidChart removed. The only non-stable versions are the `androidx.xr.*` 1.0.0-rc01 release candidates (scenecore/runtime/arcore).

---

## 2. Security findings

**No Critical/High/Medium.** 5 Low + 8 Info, all with file:line and attack scenarios in `audit_security_java.md`. The core trust model is sound and unchanged from upstream: DER-equality cert pinning with no accept-all path, correct pairing protocol with `SecureRandom`, RSA-2048 identity in app-private storage, parameterized SQLite, and nothing the host sends is executed or used as a path/URL/intent/shell command.

The five Low (reviewer-verified where noted):

- **NJ1 (Low, VERIFIED)** — Extras-only `ShortcutTrampoline` launches still skip confirmation. `confirmLaunch` short-circuits on `!fromDeepLink` (`ShortcutTrampoline.java:259-263`), so any installed app can send the launcher-shortcut intent shape (UUID extras, no data URI) and start a stream unattended, or fire up to 10 WoL wakes. The code comment shows this is **deliberate** ("pinned launcher shortcuts … start immediately as before") — a product decision to revisit, not an oversight. Fix: origin check (`getCallingPackage`/referrer) or confirm extras-only launches.
- **NJ2 (Low, VERIFIED)** — `serverinfo`/`applist` HTTP bodies are read unbounded (`resp.string()`, `NvHTTP.java:576-586`); a rogue mDNS advertiser or any listed host can OOM-kill the client pre-pairing, repeatedly. This completes the old S4 kill class (the parse-kill is fixed; the size-kill remains). The clipboard got a 64 KiB cap; these didn't. Fix: `source().request(cap)` like the clipboard.
- **NJ3 (Low, CONFIRMED)** — Exported `PcView` accepts `hostname/port/pin/passphrase` extras from any app (`PcView.java:256-272`), and the OTP dialog it can pop shows **no host identity** (`:616-648`). A malicious app (or web page via `art://`) can surface a pre-filled Pair dialog for a rogue host; the silent auto-pair is gone, but pressing Pair pairs the device. Fix: show host name/address in the dialog; restrict the extras to the app's own flow.
- **NJ4 (Low, CONFIRMED, protocol-inherent)** — OTP pairing: `sha256(pin+salt+passphrase)` over cleartext port 47989; passphrase floor still 4 chars (`PairingManager.java:212-227`; `PcView.java:658-661`). Offline brute-force by a passive LAN sniffer; impact SUSPECTED (depends on host-side OTP window/single-use semantics).
- **NJ5 (Low, CONFIRMED, deliberate)** — Auto Backup still includes `client.key`/`client.crt`/`uniqueid`/`computers4.db` (only `sharedpref` excluded); a restored backup is a cloned paired identity. Upstream-parity trade-off (old S7e). Exclude `files/client.key` etc. if you want one-device-one-identity.

Info-level (NJ6–NJ13) in the report: debug-only logging still prints `rikey`/`otpauth` URLs (release logging is clean by design); `uniqueid` from `java.util.Random` (predictable tracking ID, not a secret); the shared stream log contains host/app names but no release secrets; dialogs still lack `filterTouchesWhenObscured` (tapjacking hardening not taken); two redirection/WebView primitives are safe solely via `exported=false`; `CAPTURE_KEYBOARD` declared but unused; `app/src/game/` is a dead source set.

**Old S1–S7 status** (full table in `audit_security_java.md`): S1 RTSP hardening **FIXED**; S2 accessibility keys **FIXED** (focus gate + PiP exclusion, `canRetrieveWindowContent` removed); S3 deep links/auto-pair **PARTIAL** (auto-pair removed, deep-link launches now confirmed, port −1 defaulted — residuals NJ1/NJ3/NJ4); S4 unchecked parsing **FIXED** (all parse sites checked-exception, `tryPollIp`/`ApplistPoller` catch `RuntimeException` — residual NJ2); S5 cert-mismatch merge **FIXED** (fallback flagged untrusted, `NOT_PAIRED` forced); S6 dependencies **FIXED**; S7 clipboard fetch **FIXED** (64 KiB cap), clipboard focus-loss overwrite **OPEN (accepted, opt-in default off)**, OTP cleartext **OPEN (protocol-inherent)**, root evdev bind **FIXED** (loopback + post-accept verification), backup client.key **OPEN (deliberate)**, PosterContentProvider **FIXED** (`UUID.fromString` + numeric appid + path sanitization), debug rikey logging **OPEN (debug-only)**, dead 0x3001/0x3002 **FIXED**.

---

## 3. Performance findings

**No High-severity runtime finding.** The render loop fully adopted upstream v12.2's model: blocking 50 ms `dequeueOutputBuffer`, a single `BufferInfo`, one presentation path per pacing mode — the October audit's top High (old P1 busy-poll + dual-path out-of-order present) is **gone and verified**. Old P2 (applySurfaceFrameRate), P3 (producer throttling), P4 (eager OpenCV), P5 (scalar RS / RTT mutex), P6 (LED ANR / deprecated Vibrator), P7 (SPS rewrite), P8 (decode-latency map), P10 (3D readback/spin), Q1 (dual path), Q2 (AV1-in-Auto) are all **FIXED**. Full table in `audit_performance_java.md`.

> **Reviewer correction — NP1 is a FALSE POSITIVE.** The performance auditor's only "High" — "manifest never declares game category → Game Mode silently disabled" — is **wrong**, and it is the *exact* mistake the October audit documented and explicitly dropped ("an auditor initially flagged this; rechecked and dropped"). The shipped `nonRoot_game` flavor (applicationId `com.limelight`, what CI builds and Obtainium distributes) declares `android:isGame="true"` + `android:appCategory="game"` in its **flavor** manifest (`app/src/nonRoot_game/AndroidManifest.xml:8-9`), which the manifest merger folds into the build. The auditor read only the main manifest (`app/src/main/AndroidManifest.xml:52-65`) and missed the flavor merge. The `root` flavor lacks it, but `root` is maxSdk 25, where Game Mode / API-26 attributes don't apply anyway. (`app/src/game/` is a dead source set — there is no `game` flavor.) **No action needed; do not "fix" NP1.**

The genuine findings (Medium/Low), reviewer-verified where noted:

- **NP2 (Medium, CONFIRMED)** — Steam-pad worker busy-spins ≤1 ms of every 2.5 ms slot at `Thread.MAX_PRIORITY` while a pad moves (up to ~40% of a core, same priority class as the video render thread; `SteamControllerInput.java:626-702,148,292`; `SteamPadSmoother:71`). A **deliberate, self-documented** latency tradeoff (the code comment says "busy for up to 1 ms of every 2.5 ms"); exits after 2 s idle. Shrink `PAD_SPIN_NS` or lower priority after measurement.
- **NP3 (Medium, VERIFIED)** — `libmoonlight-ptenc.so` (minimal FFmpeg avcodec/avutil) is `dlopen`'d at **every** stream start via the `PassthroughEncoder.FACTORY` static touch (`Game.java:1081`), even for stereo-PCM users who never pass through. `PassthroughEncoder` has a static block calling `System.loadLibrary("moonlight-ptenc")`. Make the factory lazy / load only when `passthroughCodec != null`.
- **NP4 (Low, CONFIRMED)** — Perf overlay on the video submit thread: 3 TrafficStats binder IPCs/s with a redundant double `getPackageRxBytes` (`MediaCodecDecoderRenderer:1591-1592` lite, `:1655-1656` full) + RTT JNI + capture-latency JNI + ~10 `String.format`/s. Move the flip off-thread.
- **NP5 (Low, CONFIRMED)** — Keepalive when `preventPacketLoss` is on: 50 main-looper wakeups + 50 JNI calls/s per session (`Game.java:411-416`); the native side is now Sunshine-only, so most ticks are wasted JNI against Apollo/GFE hosts.
- **NP6 (Low, VERIFIED)** — JoyCon-fix setting is dead: UI key `checkbox_enable_joyconfix` (`preferences.xml:523`) vs read key `checkbox_joycon_fix` (`PreferenceConfiguration.java:1082`) → `enableJoyConFix` permanently false. The only literal-key mismatch in the entire prefs surface. One-word fix.
- **NP7–NP11 (Low/Info)** — `setFixedSize` hack retained contradicting the PiP comment; startup main-thread work unchanged (ProfilesManager sync Gson load, decoder enumeration + vendor probes); touch-path per-event allocations; `handleButtonUp` `Thread.sleep` ≤25 ms on UI thread (upstream parity); PyroWave per-frame `getSkippedVideoFrames` JNI (negligible); dead `isMTKDecoderName`. Warp x2/x4 now also scales bitrate (capped) — an improvement.

The JNI layer is genuinely leak-free and allocation-free per frame (verified end-to-end through `callbacks.c`), and USB Steam Controller haptics do **not** block the control-stream thread (`bulkTransfer` runs on the output HandlerThread with the Slot monitor released, latest-rumble-wins coalescing, bounded queue).

---

## 4. Native / common-c findings

**No Critical/High runtime memory-safety finding in the code as it ships.** Host-facing parsing (RTSP, SDP, RTP/FEC depacketization, control channel, PyroWave record framing) held up under tracing. Old S1 (RTSP hardening) is FIXED and verified (1 MiB `MAX_RTSP_RESPONSE_SIZE` + NULL-token check). Full findings NC1–NC19 + build config BC1–BC11 + the porting table are in `audit_native_c.md`.

- **NC1 (High — porting hazard, VERIFIED)** — The PyroWave protocol-value collision described in the TL;DR. Fork `VIDEO_FORMAT_PYROWAVE 0x10000` == upstream `VIDEO_FORMAT_MPEG2 0x00010000`; fork `SCM_PYROWAVE 0x00800000` == upstream `SCM_MPEG2 0x00800000`; fork `SCM_PYROWAVE_HDR10 0x02000000` == upstream `SCM_H263P 0x02000000`; the fork sends `x-nv-vqos` `bitStreamFormat "3"` for PyroWave where upstream assigns 3 = MPEG-2; and upstream's re-reserved PyroWave space (`0x01000000`–`0x08000000`) overlaps the fork's `SCM_PYROWAVE_444`/`HDR10_444`. Not exploitable today (fork + its hosts agree); the vendored Pyrowave decoder's sequence-header validation fails clean, not corrupt. **This is a protocol-governance decision, not a code bug.**
- **NC2–NC12 (Low)** — termination-thread race on session restart (wrong error code to Java, `Connection.c:12-13`); `LiGetStageName` JNI OOB (in-app caller, not host-reachable); 32-bit jumbo decrypt wrap (traced to malloc failure, not OOB); RTSP response type unvalidated (rejected cleanly); `sendMtuSafe` partial send (legacy GFE desync, no corruption); RtspParser length-math gaps (unreachable today, defense-in-depth); evdev device-name overflow potential (kernel-controlled names only); ptenc sampleCount int-mult (Java-controlled, not host-reachable); stopping/lastSeenFrame data races (TSAN-class, no memory unsafety traced); zero-length audio accepted (benign); empty-datagram busy-spin (a host/on-path attacker flooding 0-byte UDP can spin the video thread without deadline — worth a bounded wait).
- **NC13–NC19 (Info)** — Opus mapping not clamped client-side (bundled libopus rejects at init — one-line clamp would remove the library-version dependency); non-atomic stats increment in fork FEC-ahead code; dead 0x3001/0x3002 (harmless, table-only); unchecked `NewByteArray` (OOM-only); SDP `strstr` not line-anchored (the PyroWave/capture-timing checkers *are* anchored); `GetPrimitiveArrayCritical` NULL unchecked (OOM-only); `%d` vs size_t log formats.

Build posture is good: NDK r29, 16 KB pages everywhere, NDEBUG-forced release asserts, BTI on moonlight-core (missing on pyrowave-renderer/evdev/ptenc), `APP_OPTIM=release` on the packet path, no CFI. 34 regression tests exist in common-c `tests/` — a good place to hang tests for the clean ports.

---

## 5. Verification notes (coordinating reviewer)

Hand-re-verified against the source this session:

- **NP1 — FALSE POSITIVE (corrected).** `app/src/nonRoot_game/AndroidManifest.xml:8-9` declares `isGame="true"` + `appCategory="game"`; the main manifest alone does not, but the merger folds the flavor manifest in. Confirmed `nonRoot_game` is the shipped flavor (build.gradle:51-65, applicationId `com.limelight`; release.yml builds `assembleNonRoot_gameRelease`). The `root` flavor lacks it but is maxSdk 25. `app/src/game/` is a dead source set (no `game` flavor). **The performance audit has no High-severity finding.**
- **NJ1 — VERIFIED.** `ShortcutTrampoline.java:259-263` `confirmLaunch` returns early on `!fromDeepLink`; the deliberate-bypass comment is present.
- **NJ2 — VERIFIED.** `NvHTTP.java:576-586` `openHttpConnectionToString` calls `resp.string()` with no cap.
- **NP3 — VERIFIED.** `PassthroughEncoder` static block `System.loadLibrary("moonlight-ptenc")`; `Game.java:1081` touches `PassthroughEncoder.FACTORY`.
- **NP6 — VERIFIED.** `preferences.xml:523` `checkbox_enable_joyconfix` vs `PreferenceConfiguration.java:1082` `checkbox_joycon_fix`.
- **NC1 — VERIFIED.** Fork `Limelight.h:281` `VIDEO_FORMAT_PYROWAVE 0x10000` == upstream `Limelight.h:250` `VIDEO_FORMAT_MPEG2 0x00010000`; fork `Limelight.h:629,631` `SCM_PYROWAVE 0x00800000` / `SCM_PYROWAVE_HDR10 0x02000000` == upstream `SCM_MPEG2 0x00800000` / `SCM_H263P 0x02000000`.
- **OpenSSL — VERIFIED 4.0.2** (`opensslv.h`: "OpenSSL 4.0.2 25 Aug 2026"), libcrypto-only; the old 1.1.1q/EOL note is stale.

One recurring process note: the October audit's "game category" flag was raised, rechecked, and dropped — and the December performance auditor re-raised it without checking the flavor manifest. Worth a one-line note in the audit handoff so it isn't re-litigated a third time.

---

## 6. Appendix — detailed reports

- `audit_security_java.md` — all Java-layer security findings (NJ1–NJ13) with scenarios and fixes; old S1–S7 status table; "what's sound".
- `audit_performance_java.md` — all performance findings (NP1–NP11) with cost analysis; old P1–P11/Q1–Q2 status table; "what's efficient".
- `audit_native_c.md` — the 32-commit common-c porting table with per-commit evidence; native findings NC1–NC19; build config BC1–BC11; sound-areas list.