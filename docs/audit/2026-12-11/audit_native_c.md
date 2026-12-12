# Native (C/C++) security audit — moonlight-android

Date: 2026-12-11
Auditor: Claude (read-only static analysis; no NDK on this machine, no dynamic testing)
Repo: /home/jlobue/GitHub/moonlight-android, branch `moonlight-noir`, HEAD 06419ae0, v20.6.4 (fork of Artemis)
Submodule: app/src/main/jni/moonlight-core/moonlight-common-c — user fork jlobue10/moonlight-common-c, branch `pyrowave`, detached at bad7f99 (merge base with upstream/master: 94c65fd). Nested: enet @ dc2b340, nanors @ a9b1636.

Scope: everything under app/src/main/jni/ — moonlight-core (JNI bridge), its moonlight-common-c submodule (the fork's custom codec/protocol work), pyrowave-renderer (vendored Pyrowave codec + Vulkan renderer), evdev_reader (root flavor), ptenc (passthrough encoder). Java/Kotlin is covered by the sibling report audit_security_java.md (NJ-series) and this report uses NC-ids to avoid collision.

Attacker model: primary = malicious or compromised gamestream host (crafted RTSP responses, SDP, RTP/control packets over ENet or TCP); secondary = malicious local app reaching JNI entry points or the evdev reader; tertiary = on-path network attacker for unencrypted UDP.

Tags: VERIFIED (traced end to end) / CONFIRMED (clear from code) / SUSPECTED (needs device/fuzz). Severity: Critical / High / Medium / Low / Info.

## Headline

No Critical or High runtime memory-safety finding was found in the native code as it ships today. The hostile-host surface (RTSP handshake, SDP parsing, RTP depacketization incl. Reed-Solomon FEC, control channel, PyroWave frame submission) is well bounded in the fork, and the old audit's S1 (RTSP hardening) is FIXED. The most important items are:

1. **A real protocol-value collision** between the fork's PyroWave wire values and the upstream commits that are currently unmerged (MPEG-2 / H.263+ took the fork's values; upstream's PyroWave re-reservation targets values that overlap the fork's SCM space). This is a merge-hazard / interop-governance issue (NC1), not a current runtime vulnerability — but it must be resolved deliberately before any of those commits are ported.
2. A batch of **missing upstream robustness commits** (see the porting table): several are cheap and worth porting (partial-send, 32-bit jumbo wrap, format specifiers, audio zero-length), a few are API/feature decisions (Limelog callback move, pairing APIs, legacy-GFE removal), and three are TSAN-class data races on session-lifecycle variables.
3. **Low/Info hardening items** around the JNI boundary, evdev device names, and defense-in-depth in SDP parsing.

---

## 1. Upstream gap analysis — 32-commit porting table

The fork is 193 ahead / 32 behind upstream/master (merge base 94c65fd). Each of the 32 missing commits was checked **by content** (grep for the fix's key symbols, then read of the fork's diverged equivalent), not by `git cherry`. Classifications:

- **PRESENT** — fork already has an equivalent or superior fix
- **CLEAN** — applies cleanly (identical context in the fork; mechanical)
- **PORT** — needs porting: manual adaptation, partial overlap, or feature not in fork
- **CONFLICT** — do not merge as-is; semantic/wire-protocol conflict with the fork's PyroWave work or legacy-GFE support
- **N/A** — not applicable to the fork's Android build (other platform, or backend not compiled)

| # | Commit | Title (short) | Class | Evidence / notes |
|---|--------|---------------|-------|------------------|
| 1 | 268247a | Prevent race between async termination thread and LiStartConnection | **PORT** | Fork keeps global `terminationCallbackThread` / `terminationCallbackErrorCode` (Connection.c:12-13). Fork has partial mitigation (CAS on `terminationErrorCode` Connection.c:180-190; `return` on thread-create failure :202) but a stale-code race remains on session restart. Adapt upstream's per-call context pattern to the fork's Connection.c. |
| 2 | e2ccfa6 | (WiiU) thread detach fix | **N/A** | `__WIIU__` code paths only; Android build unaffected. |
| 3 | 6071963 | Make `stopping` / `disconnectPending` atomic | **PORT** | Fork has plain bools ControlStream.c:128-129. Mechanical conversion, but fork's ControlStream.c has diverged (+~870 lines) so patch context won't apply — map by hand (~9 sites). |
| 4 | 2876d8d | Fix `psa_crypto_init` race | **N/A** | PSA backend only. No Android.mk defines `-DUSE_PSA_CRYPTO`; the fork builds the OpenSSL path (PlatformCrypto.c). Port only if the crypto backend is ever switched to PSA. |
| 5 | 7cc5281 | Make `lastSeenFrame` atomic | **PORT** | Fork: plain `uint32_t lastSeenFrame` ControlStream.c:127, read host-influenced at :2112-2118 (capture-timing RFI path) and :2078 (loss stats). Mechanical + one fork-specific read site to convert. |
| 6 | 0b9e5cd | Remove unused `lastGoodFrame` | **CONFLICT** | Fork still uses `lastGoodFrame` (ControlStream.c:126, 592, 713) in the legacy-GFE loss-stats path (:2078 BbPut64). Removing it alone breaks that path; only viable after a cd0f2f6-style legacy removal. |
| 7 | a464bd2 | Fix motion-batching race in LiSendControllerMotionEvent | **PRESENT** | Fork has its own superior fix: dirty-flag lifecycle entirely under `batchedInputMutex`, both failure paths unlock, motionType validated 1..MAX_MOTION_EVENTS, controllerNumber %= MAX_GAMEPADS (InputStream.c:1642-1712). VERIFIED. |
| 8 | 73002da | Fix `sendMtuSafe` partial-send desync | **CLEAN** | Fork still has the old loop (PlatformSockets.c:689-704: `if (send(...) < 0)` then `bytesSent += bytesToSend`). Context identical; applies cleanly. Impact: TCP RTSP handshake to legacy GFE can desync on partial send (see NC7). |
| 9 | cf08bb1 | Propagate `PltGenerateRandomData` failures | **PORT** (partial) | Fork: still `void` (PlatformCrypto.c:651, PlatformCrypto.h:70); SimpleStun.c:211 ignores failure. Pairing.c portion is N/A (no Pairing.c in fork). OpenSSL `RAND_bytes` path is the one used on Android. |
| 10 | 05c59a1 | Validate packetSize against MIN_VIDEO_PACKET_SIZE | **PRESENT** (equivalent) | Fork checks `packetSize <= 0` after rounding (Connection.c:338-348), which catches the crash-relevant negative/zero case. Upstream's additional lower bound (header room) is optional hardening; packetSize is client-set (Java), not host-set. |
| 11 | 4985dec | Replace frame-number asserts with wrap-safe comparisons | **PRESENT** (effectively) | Fork: `LC_ASSERT_VT(isBefore32(...))` already at RtpVideoQueue.c:1009; `skipToNextNal` assert removed (fork rewrote it, VideoDepacketizer.c:493-495); `notifyFrameLost` clears `decodingFrame` itself (:1346-1351). Residual: plain `LC_ASSERT(startFrame <= endFrame)` at ControlStream.c:665, 2153 — debug-only (release forces NDEBUG), cosmetic. |
| 12 | e397ca7 | Fix 32-bit overflow in jumbo control decryption | **CLEAN** | Fork still has `(size_t)encPacket->length + ...` + LC_ASSERT (ControlStream.c:1001-1003); non-jumbo path :947-950 similar. Context identical, applies cleanly. 32-bit ABIs ship (openssl dir has armeabi-v7a), so port it — though tracing shows the wrap leads to a failed malloc, not OOB (NC4). |
| 13 | 7e101c2 | Reject RTP packets with too many FEC shards | **PRESENT** (equivalent) | Fork's own check RtpVideoQueue.c:1045-1056: same condition (`bufferParityPackets != 0 && data+parity > RS8_DATA_SHARDS_MAX`) but degrades the block to unprotected (parity=0, adjusts highest seq) instead of rejecting the packet — functionally equivalent protection. RS8_DATA_SHARDS_MAX=255 in nanors/rs.h:8; `reed_solomon_new` independently enforces ds,ps ≤ 255 (nanors/rs.c:134-137) and the fork handles NULL (RtpVideoQueue.c:353-357). VERIFIED. |
| 14 | 4caba5a | Defensive checks in RtspParser length math | **CLEAN** | Fork lacks the negative check in `getMessageLength` (RtspParser.c:73) and has `>` instead of `< 0 \|\| >=` in `serializeRtspMessage` (:523). Context matches; applies cleanly. Defense-in-depth only: parse always yields payloadLength ≥ 0 and serialize is only called on client-built requests (NC6/§2). |
| 15 | 2cee504 | Add missing `return` in LiStartConnection | **PRESENT** | Fork already has the `return` on thread-create failure (Connection.c:202). VERIFIED. |
| 16 | cfcf9ff | Validate LiGetStageName / LiGetHdrMetadata inputs | **PORT** | Fork lacks both: `LiGetStageName` has no bounds check (Connection.c:65-67) and is reachable from JNI with a Java-supplied jint (simplejni.c:219-221 → NC3). `LiGetHdrMetadata` differs in the fork (lockHdrState restructure) — adapt the NULL/length checks by hand. |
| 17 | 3195d34 | Call psa_cipher_abort on finish failure | **N/A** | PSA-only (USE_PSA_CRYPTO not defined on Android). Same condition as #4. |
| 18 | 32c0ada | Harden LiStringifyPortFlags | **PRESENT** (equivalent) | Fork's own version: outputBufferLength ≤ 0 check (ConnectionTester.c:85-87) + VALID_PORT_FLAG_MASK (:91); old-style offset accounting traced safe. Only missing `outputBuffer == NULL` check (optional). VERIFIED. |
| 19 | 7c77a2d | Validate LiSendUtf8TextEvent / LiSendKeyboardEvent2 | **PRESENT** (mostly) | Fork has its own `text == NULL \|\| length > INT_MAX/2` check (InputStream.c:1035-1065, :1042) — utf8 part effectively present. Missing piece: keyboard `magic` (keyAction) is not validated DOWN/UP (send-side, Java-trusted, Low — optional port). Controller bounds handled by fork's `%= MAX_GAMEPADS`. |
| 20 | 49c361a | Reject zero-length audio packets | **CLEAN** | Fork still uses `<` (RtpAudioQueue.c:211, 249); upstream changed to `<=`. Trivial, applies cleanly. Impact traced benign (12-byte packets accepted with blockSize=0, handled downstream) — hardening. |
| 21 | 18a63ab | Validate RTSP message type on parse | **PORT** (partial) | Leak part effectively present: fork's restructured handshake frees the message on all error paths (RtspConnection.c:1310-1650, VERIFIED). Type part missing: `unsealRtspMessage` (:239-245) and the ENet parse (:384) accept either message type as a response (`enetReplyCarriesPayload` :261-262 does check). Port the `TYPE_RESPONSE` checks (NC8). |
| 22 | 7a4d01a | Reserve protocol values for PyroWave | **CONFLICT** | Upstream re-reserves PyroWave at VIDEO_FORMAT 0x01000000-0x08000000 + SCM bits 27-30 *because* b4ee1ce assigned those values to MPEG-2/H.263+. The fork implements PyroWave on the ORIGINAL values (Limelight.h:281-290, 629-632). Merging 7a4d01a redefines the fork's PyroWave macros and breaks wire compatibility with the fork's PyroWave hosts unless hosts migrate in lockstep. Protocol-governance decision — see NC1. |
| 23 | cd0f2f6 | Remove support for GFE < 7.1.431 | **PORT** (large, optional) | Fork still supports legacy GFE (Gen3/4/5 SDP options, legacy loss stats, AppVersionQuad branches throughout RtspConnection.c/ControlStream.c, TCP RTSP path). Removing legacy would shrink the attack surface (incl. the TCP RTSP + unseal paths) but is a compatibility decision and conflicts with #6. |
| 24 | 91a754b | Pairing: PIN generation API | **PORT** (optional feature) | New Pairing.c + Limelight.h additions; fork has no pairing. Additive; minor conflicts with fork's diverged Limelight.h/PlatformCrypto.c. Only if the fork wants the feature. |
| 25 | 81cdfa0 | Pairing: host pairing API | **PORT** (optional feature) | Same shape as #24 (large new Pairing.c). Additive. |
| 26 | be02376 | Pairing: crypto functions | **PORT** (prereq for #24/25) | +536 lines to PlatformCrypto.c (OpenSSL section) + PlatformCrypto.h; fork's PlatformCrypto.c diverged slightly (+11 lines) — hunks should apply with fuzz. |
| 27 | ec96ea0 | Move log callback out of connection listener | **PORT** (API change) | Fork uses the old API (`logMessage` in ListenerCallbacks, Platform.h:92-94; BridgeClLogMessage in callbacks.c). Upstream adds LiSetLoggingCallback + stdout fallback, enabling pre-startup logging. Requires JNI + Java coordination; not security-critical. |
| 28 | 05e54a0 | Fix format specifiers for size_t | **CLEAN** | Fork still has `%d` for size_t dataLength (ControlStream.c:1837, 1852, 1865, 1877, 1890). Applies cleanly; practically benign on arm64/x86-64 but trivially correct to port. |
| 29 | f007641 | nanors: bump to 5438d0e | **PORT** (optional) | Fork at a9b1636 already contains nanors' security fixes (b50735a integer-overflow validation, f3dc50c API-bounds enforcement — both ancestors). The bump adds SIMD sync + a compile-time cauchy-generator switch (perf/feature). Not security-urgent. |
| 30 | ff76040 | enet: tolerate transient WSAENOBUFS | **PRESENT** | Fork's enet is already at dc2b340 ("Allow transient WSAENOBUFS errors") == upstream's target commit. No fork-specific enet changes. VERIFIED. |
| 31 | b618ef2 | C23 const-correctness pass | **PRESENT** | Fork already has the const signatures (e.g. `parseSdpAttributeToUInt(const char*)`, const strrchr in Connection.c). VERIFIED. |
| 32 | b4ee1ce | Negotiate MPEG-2 / H.263+ video formats | **CONFLICT** | Direct wire-value collision with the fork's PyroWave (details below). Also adds VideoFormats.c/h (new files, no conflict) and restructures `performRtspHandshake` (fork heavily diverged — manual). Do not merge as-is; see NC1. |

**Counts: PRESENT 9 · CLEAN 5 · PORT 12 · CONFLICT 3 · N/A 3 = 32.**

Recommended porting order if the fork wants to close the gap:
1. Cheap, no-conflict: #8 (73002da), #12 (e397ca7), #14 (4caba5a), #20 (49c361a), #28 (05e54a0).
2. Manual but small: #1 (268247a), #3 (6071963), #5 (7cc5281), #9 (cf08bb1), #16 (cfcf9ff), #21 (18a63ab type-check part).
3. Decisions: #22/#32 value collision (NC1), #23 legacy removal, #24-26 pairing, #27 Limelog API, #29 nanors.

### The PyroWave protocol-value collision (special note on #22/#32) — NC1

Current fork values (app/src/main/jni/moonlight-core/moonlight-common-c/src/Limelight.h):

| Constant | Fork value | Upstream meaning after b4ee1ce |
|----------|-----------|-------------------------------|
| VIDEO_FORMAT_PYROWAVE | 0x00010000 (:281-290) | VIDEO_FORMAT_MPEG2 = 0x00010000 |
| VIDEO_FORMAT_PYROWAVE_HDR10 | 0x00040000 | VIDEO_FORMAT_H263P = 0x00040000 |
| VIDEO_FORMAT_PYROWAVE_444 | 0x00020000 | (unassigned upstream) |
| VIDEO_FORMAT_PYROWAVE_HDR10_444 | 0x00080000 | (unassigned upstream) |
| SCM_PYROWAVE | 0x00800000 (:629-632) | SCM_MPEG2 = 0x00800000 |
| SCM_PYROWAVE_HDR10 | 0x02000000 | SCM_H263P = 0x02000000 |
| SCM_PYROWAVE_444 | 0x01000000 | (unassigned) |
| SCM_PYROWAVE_HDR10_444 | 0x04000000 | (unassigned) |
| x-nv-vqos bitStreamFormat "3" | SdpGenerator.c:458 | upstream assigns 3 = MPEG-2, 4 = H.263+ |

Upstream's 7a4d01a then re-reserves PyroWave at VIDEO_FORMAT 0x01000000-0x08000000 and SCM bits 27-30 — values that sit above the fork's SCM space but overlap none of the fork's current values *by luck of the renumbering*; the macro redefinition itself (VIDEO_FORMAT_PYROWAVE moving from 0x10000 to 0x01000000) is what breaks the fork's wire compatibility with its own PyroWave hosts (Vibepollo/Amaterasu ecosystem), which expect the old values.

Consequences if merged as-is:
- Macro redefinitions (same names, new values) → fork silently negotiates PyroWave with values its hosts don't recognize → negotiation falls back to conventional codecs, or fails.
- If instead only b4ee1ce is merged (without the fork's PyroWave renamed), a host advertising MPEG-2 (SCM bit 0x00800000) is read by the fork as SCM_PYROWAVE → fork selects PyroWave → host sends MPEG-2 → the vendored Pyrowave decoder rejects it at the sequence-header stage (dims/chroma/bitstream-ID checks, pyrowave_decoder.cpp:174-207) → session stalls. Denial-of-service-class interop failure, not memory corruption (the decoder's validation holds — VERIFIED).
- The fork's `negotiateVideoFormat` (RtspConnection.c:1090-1200) is fork-specific and does not use upstream's `chooseVideoFormat`, so the code merge itself won't auto-wire MPEG-2 in; the danger is the shared *value space*.

Fix: treat as protocol governance. If the fork ever wants MPEG-2/H.263+, assign the fork different values (or coordinate a host-side migration to upstream's re-reserved PyroWave values). Add a comment block in Limelight.h documenting the reserved ranges on both sides so future syncs don't reintroduce the overlap. VERIFIED (value comparison across Limelight.h, SdpGenerator.c, VideoFormat.h, upstream patches /tmp/p22.patch, /tmp/p32.patch).

---

## 2. Findings (ranked)

No Critical/High runtime findings. NC1 is High as a porting hazard. Everything else is Low/Info.

### NC1 — PyroWave vs upstream MPEG-2/H.263+ wire-value collision — **High (porting/interop hazard), VERIFIED**
- Where: Limelight.h:281-290, 629-632 (fork); upstream b4ee1ce + 7a4d01a.
- Scenario: merging either upstream commit as-is (or syncing a future common-c that contains them) redefines or collides the video-format/SCM value space used on the wire. A host that adopts upstream's assignments (MPEG-2 at SCM 0x00800000) would be misread as PyroWave by the fork.
- Impact today: none (fork and its hosts agree on the fork's values). Impact on porting: broken negotiation / stalled sessions / silent fallback.
- Fix: see §1 collision subsection. Do not merge #22/#32 without a value-space decision.

### NC2 — Async termination race on session restart — **Low, CONFIRMED** (upstream gap #1)
- Where: Connection.c:12-13 (globals `terminationCallbackThread`, `terminationCallbackErrorCode`); fork's partial mitigation :180-190, :202.
- Scenario: host-triggered termination → AsyncTerm thread queued; user immediately starts a new connection which fails and overwrites the global error code/thread before the first AsyncTerm runs → Java receives the wrong termination code (or none) for the first session.
- Impact: wrong error surfaced to Java; potential double-callback. No memory unsafety.
- Fix: port 268247a's per-call context pattern.

### NC3 — LiGetStageName indexes stage table without bounds (JNI-reachable) — **Low, CONFIRMED** (upstream gap #16)
- Where: Connection.c:65-67 (`LiGetStageName`: `stageNames[stage]` unchecked); reached from simplejni.c:219-221 (`getStageName` passes a Java jint straight through).
- Scenario: a buggy or malicious in-app caller passes stage = 1000 → OOB read of the stage-name pointer array → `NewStringUTF(garbage)` → SIGSEGV or leak of adjacent pointer bytes as a string. Not host-reachable (stage values are generated internally by the Java layer).
- Fix: port cfcf9ff's bounds check; add a NULL check in the JNI wrapper.

### NC4 — 32-bit size_t wrap in jumbo control decryption — **Low, VERIFIED (effectively safe), CONFIRMED code gap** (upstream gap #12)
- Where: ControlStream.c:1001-1003 (`expectedEncLength = (size_t)encPacket->length + ...`), :947-950 (non-jumbo analog).
- Scenario: malicious host on a 32-bit ABI sends an encrypted jumbo control packet with `encPacket->length` near UINT32_MAX → `length + 8` wraps → the `size < expectedEncLength` bound check passes → `plaintextLength = (int)(length - 20)` is negative → `malloc((size_t)negative)` fails → function returns false. Traced: no OOB read/write results; the bug is masked by malloc failure. (64-bit ABIs cannot wrap.)
- Impact: robustness only; but the wrap also defeats the LC_ASSERT-based sanity check in debug builds, and upstream's fix removes the negative-cast hole properly.
- Fix: port e397ca7 (applies cleanly).

### NC5 — RTSP response type not validated on parse — **Low, CONFIRMED** (upstream gap #21 partial)
- Where: RtspConnection.c:239-245 (`unsealRtspMessage`), :384 (ENet transaction parse). `enetReplyCarriesPayload` (:261-262) does check the type.
- Scenario: malicious/compromised host (or MITM on unencrypted ENet RTSP) sends a message that parses as TYPE_REQUEST where a response is expected → caller reads union fields (`statusCode`) as a request field → the subsequent status-code validation (100..999, RtspParser.c:225) rejects garbage → clean handshake failure. No memory unsafety found: payload/options parsing is type-independent and bounded.
- Impact: protocol-confusion robustness only.
- Fix: port the TYPE_RESPONSE checks from 18a63ab (the leak-fix part of that commit is already effectively present — freeMessage on all handshake error paths, :1310-1650).

### NC6 — sendMtuSafe partial-send desync — **Low, CONFIRMED** (upstream gap #8)
- Where: PlatformSockets.c:689-704.
- Scenario: legacy GFE TCP RTSP handshake; `send()` returns a partial count → loop treats it as complete/failure incorrectly → subsequent RTSP messages are misframed on the wire → handshake failure or parse of attacker-influenced stream boundaries. No memory corruption (buffer lengths still bounded by MAX_RTSP_RESPONSE_SIZE 1 MiB, RtspConnection.c:9,338,365,482,534).
- Fix: port 73002da (applies cleanly).

### NC7 — RtspParser length-math defensive checks missing — **Low/Info, CONFIRMED** (upstream gap #14)
- Where: RtspParser.c:73 (`count += msg->payloadLength` with no negative check), :523 (`>` instead of `< 0 || >=` in serializeRtspMessage).
- Scenario: traced — `parseRtspMessage` always yields payloadLength ≥ 0 (the length field is parsed as unsigned-ish and validated at :178), and `serializeRtspMessage` is only called on client-built requests. No reachable path with a negative length today.
- Fix: port 4caba5a (applies cleanly) as defense-in-depth against future refactors.

### NC8 — evdev_reader device-name buffer overflow potential — **Low, CONFIRMED** (hardening)
- Where: evdev_reader.c:216 (`sprintf(fullPath[256], "/dev/input/%s", d_name)`), :232 (`strcpy(devName[128], d_name)`). `d_name` from readdir can be up to 255 chars.
- Scenario: requires a /dev/input entry whose name exceeds 127/245 chars. Device node names are created by the kernel/drivers (root-only), not by unprivileged local apps → not reachable by the secondary attacker. The root reader would overflow its 128/256-byte stack buffers.
- Impact: latent; old audit noted the same (L5) and it remains.
- Fix: use `snprintf` and skip names that don't fit; also validate the port argv (currently taken from argv — the Java side binds loopback per the Java audit).

### NC9 — ptenc_jni integer multiplication on sampleCount*channels — **Low, CONFIRMED** (hardening)
- Where: ptenc_jni.c:90 (`GetArrayLength(pcm) < sampleCount * j->channels`), :96, :113 (same product).
- Scenario: Java-controlled `sampleCount` (decoded PCM chunk size — small in practice); a huge value could wrap the int product → negative/huge length passed to GetShortArrayRegion. Not host-reachable; the Java layer (PassthroughEncoder.java:85,117,123,139,161) guards handle==0 and sizes chunks from the decoder.
- Also: native-side entry points deref the handle without NULL checks (Java guards them) — defense-in-depth only.
- Fix: compute in `size_t`/jlong and bound-check against GetArrayLength.

### NC10 — Session-lifecycle data races (stopping / disconnectPending / lastSeenFrame) — **Low, CONFIRMED** (upstream gaps #3, #5)
- Where: ControlStream.c:127 (lastSeenFrame), :128-129 (stopping, disconnectPending); readers at :2078, :2112-2118, :2243, :2259 etc.
- Scenario: loss-stats/capture-timing threads and the control thread read/write these without atomics — TSAN-class UB, torn reads on uint32 are benign in practice; the `stopping` bool race can delay a disconnect or double-run a cleanup path that is itself mutex-guarded. No memory unsafety traced.
- Fix: port 6071963 + 7cc5281 (mechanical).

### NC11 — Zero-length audio packets accepted — **Low/Info, CONFIRMED** (upstream gap #20)
- Where: RtpAudioQueue.c:211, 249 (`length < sizeof(RTP_PACKET)` instead of `<=`).
- Scenario: host sends a 12-byte RTP header-only audio packet → accepted, blockSize=0 → traced benign downstream (no OOB; queue accounting handles it). Hardening.
- Fix: port 49c361a (trivial).

### NC12 — recvUdpSocketWithTimeout busy-spin on empty datagrams — **Low/Info, CONFIRMED**
- Where: PlatformSockets.c:239+ (`err == 0 → continue` without deadline accounting; the timeout is only consulted on EWOULDBLOCK).
- Scenario: malicious host (or on-path attacker — this recv happens before decryption, so it works even with encryption enabled) floods zero-length UDP datagrams → video receive thread spins on immediate returns, burning a core indefinitely. A flooding attacker can DoS regardless; this just makes empty-datagram flooding slightly cheaper for them. Dedicated thread, so no other session impact.
- Fix (optional): count empty datagrams and re-check the deadline after N.

### NC13 — Opus surround mapping not clamped client-side — **Info, VERIFIED (library backstop holds)**
- Where: RtspConnection.c:724-768 (`parseOpusConfigFromParamString`): streams/coupled/mapping parsed as single digits; streams≠0 and coupled≤streams checked; **mapping digits are not checked against streams+coupled_streams**.
- Scenario: malicious host sends Opus surround params with a mapping value ≥ streams+coupled_streams → the bundled libopus (verified: `nm libopus.a` shows `T validate_layout`, `T get_left_channel`; xiph/opus source confirms validate_layout rejects mapping ≥ nb_streams+nb_coupled_streams unless 255, returning OPUS_BAD_ARG at decoder init) rejects it → decoder create fails → BridgeArInit returns -1 → clean session abort. No OOB today; the safety depends on the bundled libopus version staying current.
- Fix (optional, 1 line): clamp/reject mapping values in the parser so the invariant doesn't depend on the library.

### NC14 — Non-atomic stats increments in fork's FEC-ahead code — **Info, CONFIRMED**
- Where: RtpVideoQueue.c ~:320 (`queue->stats.packetCountFecInvalid++`) while neighboring code uses `atomic_fetch_add_explicit`.
- Impact: torn counter in diagnostics only.
- Fix: use the same relaxed atomics.

### NC15 — Dead packet-type table entries 0x3001/0x3002 — **Info, VERIFIED (harmless)**
- Where: ControlStream.c:270-271 (IDX defines), :376-377 (packetTypesGen7Enc entries); `needsAsyncCallback` (:1457-1466) excludes them; unknown types are silently dropped at :1972.
- Status: old audit's "dead entries" observation confirmed — they are table data only, never sent, never dispatched. No action needed; remove if tidying.

### NC16 — Unchecked NewByteArray in BridgeClSetHdrMode — **Info, CONFIRMED (OOM-only)**
- Where: callbacks.c:574-575: if `NewByteArray` returns NULL under OOM, `SetByteArrayRegion(NULL, ...)` is undefined/crash. Every other JNI allocation in callbacks.c is checked; this one isn't.
- Fix: one NULL check.

### NC17 — SDP attribute substring matching not line-anchored — **Info, CONFIRMED**
- Where: RtspConnection.c:958-978 (`parseSdpAttributeToToken` uses `strstr`, not anchored to `a=` line starts). Contrast: `captureTimingSupportedBySdp` (:1022-1045) and VideoFormat.h's `hasCompatiblePyroWaveSdp` (:10-48) ARE line-anchored and strict.
- Scenario: a host SDP with a crafted attribute substring could steer a lenient parse; the values extracted feed single-digit/bounded parsers and the strict PyroWave checks dominate. Low practical impact; note for consistency.
- Fix (optional): anchor the strstr helpers to line starts.

### NC18 — GetPrimitiveArrayCritical result unchecked in audio decode — **Info, CONFIRMED (OOM-only)**
- Where: callbacks.c:480-505 (`BridgeArDecodeAndPlaySample`): NULL from GetPrimitiveArrayCritical (OOM) is used → crash. Same pattern class as NC16; Java-side buffers are small.

### NC19 — Format-specifier mismatches in control-channel logging — **Info, CONFIRMED** (upstream gap #28)
- Where: ControlStream.c:1837, 1852, 1865, 1877, 1890 (`%d` for size_t dataLength). Benign on arm64/x86-64 varargs; port 05e54a0 for correctness.

### Old-audit S1 status (RTSP hardening) — **FIXED, VERIFIED**
- `MAX_RTSP_RESPONSE_SIZE` (1 MiB) defined RtspConnection.c:9 and enforced at :338, :365, :482, :534 (both ENet and TCP transact paths, with `extendBuffer` growth).
- `strtok_r` + NULL/empty check at :1461-1467 before `strdup` at :1469.
- Additional fork hardening found while verifying: status-code range validation (RtspParser.c:225), CSeq strtol bounds (:320), duplicate-header insert fix (:390-435), `messageEnded` required (:308), `parseServerPortFromTransport` range-checked (:772-798), deadline+poll slicing in the TCP transact path (:411+).

---

## 3. Build-config findings

- **BC1 — OpenSSL is current; old audit note stale.** Prebuilt static `libcrypto.a` only (libssl dropped), version **OpenSSL 4.0.2 (25 Aug 2026)** — openssl/include/openssl/opensslv.h:110. The old audit's "1.1.1q EOL / libssl.a linked but unused" is no longer accurate. Linked via LOCAL_STATIC_LIBRARIES in moonlight-core/Android.mk with `-Wl,--exclude-libs,ALL`.
- **BC2 — Release asserts are no-ops (correct).** Platform.h:96-127 forces NDEBUG unless LC_DEBUG; LC_DEBUG only with NDK_DEBUG=1. Host-influenced asserts in the fork are LC_ASSERT_VT (compiled out of release); the few remaining plain LC_ASSERTs on host paths (ControlStream.c:665, 2153) are debug-only. No release abort-on-host-data path found.
- **BC3 — Packet path compiled optimized.** Application.mk sets `APP_OPTIM := release` (forces -O2 even for debug ndk-builds) and `APP_PLATFORM android-21`, `APP_STL c++_static`.
- **BC4 — 16 KB page alignment handled.** Application.mk `APP_SUPPORT_FLEXIBLE_PAGE_SIZES := true`; pyrowave-renderer/Android.mk:27 and the vendored pyrowave CMakeLists both pass `-Wl,-z,max-page-size=16384` (verified in pyrowave-shared LINK_FLAGS).
- **BC5 — BTI only on moonlight-core.** `LOCAL_BRANCH_PROTECTION := standard` at moonlight-core/Android.mk:64 (real NDK variable, from upstream Artemis 01507d99). pyrowave-renderer/Android.mk, evdev_reader and ptenc do not set it — NDK default applies (likely fine for r29, but worth aligning if BTI is wanted everywhere).
- **BC6 — No CFI, no explicit stack-protector/FORTIFY flags** in any Android.mk; the build relies on NDK r29 (ndkVersion 29.0.14206865) clang defaults. Consider explicit hardening flags if the threat model demands them; nothing here is a regression.
- **BC7 — Pyrowave supply chain is source-built, not checked-in.** app/build.gradle:155-215 (`buildPyroWave`) configures CMake from the vendored tree (pyrowave + Granite via checkout_granite.sh, FFmpeg renderer/tools off, HIDDEN symbol visibility, volk namespaced) with `CMAKE_BUILD_TYPE=Release` (-O3/NDEBUG) and builds `pyrowave-shared` per 64-bit ABI. The three Punktfunk security patches (pyrowave-patches/0001-0003: encoder buffer pool, 4:4:4 payload sizing, decoder reject-short-block infinite-loop fix) are part of that build. Reproducibility depends on the vendored tree + checkout script — keep them in sync when bumping.
- **BC8 — pyrowave-renderer is 64-bit-only** (arm64-v8a/x86_64 in its Android.mk); 32-bit builds ship moonlight-core without the Pyrowave renderer. This is why NC4 (32-bit wrap) matters for the 32-bit artifacts.
- **BC9 — enet/win32.c is in the Android source list** — harmless (`#ifdef` platform guards) but noise; upstream has the same shape.
- **BC10 — evdev_reader root flavor**: root-owned executable extracting input devices; the Java side (EvdevCaptureProvider.java) binds a loopback ServerSocket(0,1,loopback) with post-accept loopback verification (old S7d/L5 FIXED, confirmed by the Java audit). The native-side residual is NC8.
- **BC11 — Regression tests exist**: common-c tests/ has 34 regression files + run-regressions.sh (rtp_admission, rtp_staging, depacketizer_flags, rtsp_parser, rtsp_transact, stun_padding, steam_haptic/settings/attributes, enet_throttle...). Good coverage to extend when porting the CLEAN commits.

---

## 4. What's sound (verified areas)

Host-facing parsing and packet paths — the core of the threat model — held up under tracing:

- **RTSP**: response-size caps on both transports; strtok hardening; port/URL range checks; Opus param parsing (single-digit, streams≠0, coupled≤streams) with the libopus validate_layout backstop (NC13); SDP capture-timing capability check is line-anchored and exact-value (RtspConnection.c:1022-1045).
- **RTP video queue / FEC** (RtpVideoQueue.c): admission window rejects stale seqs (C29-01), minimum-length check :845, frame-advance plausibility :875-879; FEC shard overflow degrades the block (equivalent of upstream 7e101c2); receivedBitmap bounds-checked (:210-211) and sized 454 B ≫ max block span (RtpVideoQueue.h:70); `reed_solomon_new` NULL handled (:353-357) and nanors itself enforces ds,ps ≤ 255 (rs.c:134-137); `completeBlockWithLostPackets` traced safe (present[] indexing guaranteed by the parity classification at :1080; calloc(0) guarded by reference==NULL early-out :647; synthesized lost-entry length geometry matches real packets); FEC recovery indices bounded, memset padding within receiveSize; PyroWave silence deadlines (:1120-1151) with u64 arithmetic.
- **Depacketizer** (VideoDepacketizer.c): 32 MB reassembled-frame cap + 65536 fragment cap with signed-overflow-safe math (:13-20); corrupt-frame detection and SOF invariants enforced **in release** (:910-930); frame-header parsing bounds-checked (:990-1111); capture-timing header bounds-checked (:1113-1124); PyroWave critical-packets length ≥ 8 checked (:1050-1058); zero-length fragments skipped (:686-690); queue-overflow chain free fixed.
- **PyroWave SDP negotiation** (VideoFormat.h): strict line-anchored parsing, exactly-one revision, exact bitstream-ID match ("186f0393"), payloadType ≤ 127, exact media name; SCM base + per-profile bit requirements — sound.
- **Control channel** (ControlStream.c): jumbo path traced (NC4); async-callback queue has ByteBuffer valid-flag gating, Steam haptic length bounds (2..STEAM_HAPTIC_REPORT_MAX), settings count/command validation, displaced-free correctness (:1584-1699); haptics/speaker-PCM validated by MlHapticsValidate / MlSpeakerPcmValidate (version, format, controller < 16, frames bounds, exact sizes) before callbacks; termination error parse bounds-checked (:1528-1582); capture-clock reply requires exact 24-byte length (:502-515); loss-stats and capture-timing RFI paths mutex-guarded.
- **Capture clock** (CaptureClock.h, 223 lines): sample validation (nonzero, ordering, INT64 bounds, RTT bound, elapsed monotonicity), interval drift math with overflow guards, disjoint-interval detection with confirmation, 8-sample history — sound.
- **SimpleStun.c**: fork's own hardened attribute walker (RFC 5389 padding stride, bounds checks, length==8 + family==1 validation).
- **LinkedBlockingQueue.c**: NULL-head checks before deref; priority/reserved/displaced logic traced sound.
- **VideoStream.c receive thread**: receiveSize = packetSize+16(+ENC header) allocations; pre-decrypt frame-number drop with security comment (:254-277); decrypt bounds OK; PyroWave uses recvUdpSocketWithTimeout with an 8192-packet buffer.
- **InputStream.c (send side)**: fork's superior motion-batching fix (a464bd2 equivalent); controllerNumber `%= MAX_GAMEPADS` everywhere; speaker-PCM gated on LI_CTYPE_PS; attribute strings bounded.
- **ConnectionTester.c**: LiStringifyPortFlags equivalent hardened.
- **pyrowave-renderer** (pyrowave_renderer.cpp, 2399 lines): JNI surface validated (nativeCreate: surface/non-null, dims > 0 and even for 4:2:0; nativeSubmitPacketFrame: null checks, packetCount > 0, criticalPackets ≥ 0, length ≤ GetArrayLength, packetCount*2 ≤ array length, per-packet length vs remaining, **segments must tile exactly** — :2291-2399); parseRecordFrame (:1537-1726) word-aligned, packet-map tiling, first-packet-not-lost, padding multiply pre-checked with 32-bit size_t care (:1616-1620), COMPRESSED_DETAIL_MAGIC rejected, sequence header accepted once with dims/chroma match and totalBlocks ≤ maxBlocks, payload_words ≥ 2, record within frame, blockIndex < maxBlocks, sequence-counter match, blockRecords == announcedBlocks for non-partial; PacketMap helpers bounds-safe (:416-495); GPU path (:1860-1979) has careful fence/swapchain error recovery (restoreUnsubmittedFence on OOM, renderFailed on device loss, swapchain recreate on OUT_OF_DATE, ACQUIRE_TIMEOUT skip); thread_local staging buffers.
- **Vendored pyrowave decoder** (pyrowave/pyrowave_decoder.cpp): push_packet validates sequence-header dims/chroma (:174-207), Punktfunk 0003 short-block rejection (:217-225), packet_size vs size (:227-231), block_index < block_count (:255-259), complete consumption (:268-272); upload_payload dynamically resizes (max(64 KB, required*2)) — no overflow path; decode_is_ready null-mask safe via block_is_missing. (The one unvalidated quantity — total_blocks from the sequence header — is capped by the renderer's maxBlocks check; worst case is a large allocation, DoS-class.)
- **JNI bridge** (callbacks.c, simplejni.c, minisdl.c): GlobalRef publish discipline (create-then-publish after both allocs); BridgeDrSubmitPyroWaveFrame staging realloc is size_t-safe, zero-length entries skipped with criticalPackets shrink, SetByteArrayRegion offsets bounded because fullLength == nalChainDataLength == sum of entries (traced consistent); BridgeDrSubmitDecodeUnit grows to fullLength; sendMultiControllerInput rejects controllerNumber outside 0..UINT8_MAX; copyAttributeString memset+strncpy bounded; sendUtf8Text NULL/length-checked with JNI_ABORT release. Remaining gaps are the OOM-only NULL checks (NC16, NC18) and the unchecked stage index (NC3).
- **ptenc** (what it is: an *optional* passthrough encoder wrapping already-decoded PCM — Dolby Digital/DTS/TrueHD — via minimal static FFmpeg encoders built by build-ffmpeg.sh, skipped with PCM fallback if missing; it does NOT touch host bitstreams): convert_input bounded by frame_size/fill; flush_frame pending buffer sized max_unit_bytes*units_per_write with per-packet size check (:333-336); iec61937_pack checks used ≤ burst_bytes and writes exactly burst_bytes — sound apart from NC9.
- **evdev_reader** (beyond NC8): output packet buffer (28 B) fits the ≤ 24+4 input; requestId validated; device-list mutex discipline traced safe (cleanup unlinks under lock before free); grabbing global benign.
- **Platform.c**: PltSafeStrcpy pre-checks `strlen(src) >= dest_size` before strcpy — sound; no other unsafe string calls in common-c src (grep-verified); thread-priority and mutex/cond error handling fine.
- **Old-audit items confirmed fixed**: S1 (RTSP, §2), evdev loopback bind (Java audit), enet WSAENOBUFS (dc2b340), nanors integer-overflow + API-bounds fixes (ancestors of a9b1636).

## 5. Method notes

- Static analysis only (no NDK/device). Findings marked VERIFIED were traced end-to-end through the code; CONFIRMED items are clear from the code but were not fuzzed. SUSPECTED: none outstanding — the two areas that would benefit from fuzzing are the RTSP parser (already regression-tested) and the Pyrowave record-frame parser (already heavily validated in-code).
- Upstream patches were compared by content against the fork's diverged tree (merge base 94c65fd), using the dumped patches in /tmp/p1..p32.patch (mapping in the resume memory file) and targeted greps.
- The bundled libopus was verified to contain the multistream `validate_layout` rejection (symbol table + xiph/opus source), which is the backstop for NC13.