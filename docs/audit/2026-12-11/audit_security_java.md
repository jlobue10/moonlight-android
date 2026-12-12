# Security audit — Java/Kotlin app layer, deep follow-up

Date: 2026-12-11. Baseline: `06419ae0` on branch `moonlight-noir` (versionName 20.6.4, versionCode 192).
Scope: the Java/Kotlin app layer (`app/src/main/java`, flavor manifests/sources, `app/build.gradle`, JNI glue as far as it passes host data), verifying the 2026-10-04 findings S1–S7 and auditing everything added since: the upstream v12.2 merge (Nov 2026), Steam Controller (SC2026 BLE/USB/puck) support, Pyrowave codec client, XR stereo, desktop touchpad mode, per-app profile binding, host power action ("put PC to sleep"), surround passthrough, stream-log sharing, depth-model download, and the frametime graph. The native common-c submodule is checked only where the old findings pointed at it (RTSP hardening, dead packet entries); a full native audit — especially the vendored Pyrowave decoder — is out of scope here (see NJ12).

Tags: **VERIFIED** = traced end to end in the source; **CONFIRMED** = clear from code; **SUSPECTED** = needs a device test.

---

## (A) Executive summary

The app's core trust model is still sound and is now measurably harder than at the October audit: server-certificate pinning by DER equality with no accept-all path, HTTP redirects disabled on every host client, all host-supplied integer fields parsed through checked exceptions, the polling threads catching `RuntimeException`, certificate-mismatch fallbacks explicitly marked untrusted and refused as identity, path components built from host strings sanitized, the `.art` parser bounded, the accessibility service focus-gated, the exported poster provider validating its UUID, the root flavor's evdev socket bound to loopback, and the URI-supplied PIN/passphrase auto-pair removed (deep-link values only pre-fill a dialog the user must confirm). Every old S1–S7 item is fixed, partially fixed, or an accepted upstream-parity trade-off — the status table at the end has the evidence.

No Critical or High findings. The new-fork features that cross a trust boundary (Steam Controller BLE/USB, power action, depth-model download, stream-log share, per-app profile binding) are all implemented conservatively: bonded-device-only Bluetooth with name gating, bounds-checked report parsing, paired-HTTPS-only power action behind a confirmation dialog with a one-time token, SHA-256-and-size-pinned model downloads, user-initiated scoped share intents, and private-storage JSON/prefs with validation.

The residual issues are small: one launch-confirmation bypass that is shared with upstream Moonlight (NJ1), one pre-auth unbounded-read DoS that completes the old S4 attack class (NJ2), an exported-activity pairing-dialog chain with no host identity shown (NJ3), and the known accepted trade-offs (OTP over cleartext, backup includes the client key, debug-only secret logging).

---

## (B) Findings, ranked

### Critical / High

None found.

### Medium

None found. (NJ1 is the closest; it is rated Low because it requires a malicious app already installed on the phone, the launch is foreground-visible and cancelable, no client data reaches the attacker, and the behavior is byte-identical to upstream Moonlight's exported trampoline.)

### Low

#### NJ1 — Launcher-shortcut-style (extras-only) intents still start a stream with no confirmation from any installed app — Low — CONFIRMED — residual of old S3

- Files: `app/src/main/java/com/limelight/ShortcutTrampoline.java:259-263` (`confirmLaunch` returns immediately when `!fromDeepLink`), `:453-459` (`fromDeepLink = dataUri != null || EXTRA_FROM_DEEP_LINK`), `:479-498` (host/app read from plain extras), `:109-237` (poll → `launchIntentStack()` when ONLINE+PAIRED), `:117-132` (WoL retried up to 10× when the host is offline); `app/src/main/AndroidManifest.xml:120-139` (`ShortcutTrampoline` `exported="true"`); `app/src/main/java/com/limelight/utils/ServerHelper.java:47-65` (the launcher-shortcut intents this mirrors: explicit component + `NAME_EXTRA`/`UUID_EXTRA`/`EXTRA_APP_*` extras, no data URI).
- The deep-link fix is real: `art://launch?...` is forwarded with `EXTRA_FROM_DEEP_LINK=true` (`AddComputerManually.java:316-328`) and `.art` files carry a data URI, so both now hit `confirmLaunch` (`ShortcutTrampoline.java:259-288`). But the confirmation keys off "does the intent carry a data URI", not off the sender. Any installed app can send the exact extras-only intent a pinned launcher shortcut carries and get an immediate stream start.
- Attack scenario: a malicious app (no permissions needed) on the phone fires the extras intent with a victim PC's UUID (advertised in cleartext `serverinfo` to anyone on the LAN) and an attacker-chosen `app_id`. If the PC is online and paired, the stream starts with no user interaction; if offline, the phone broadcasts up to 10 WoL frames. The Game activity does come to the foreground (the user can notice and quit), and the stream's audio/video stays on the user's screen — the attacker app cannot read it.
- Impact: unattended stream launch / PC wake (harassment, battery/network drain, unwanted app launch on the host). No client-data exposure. Upstream Moonlight has the identical behavior for its launcher shortcuts.
- Fix: distinguish origin — confirm unless `getCallingPackage()`/`getReferrer()` is the system launcher or the app itself (or require a signature-level permission on an exported alias used only by the app's own shortcut-creation path). At minimum, log the calling package for extras-only launches.

#### NJ2 — `serverinfo`/`applist` responses are still read unbounded: pre-auth OOM DoS by a rogue LAN host — Low — CONFIRMED — residual of the old Info note; completes the old S4 attack class

- Files: `app/src/main/java/com/limelight/nvstream/http/NvHTTP.java:576-586` (`openHttpConnectionToString` → `resp.string()`, no cap), `:374-432` (`getServerInfo`: HTTPS for pinned hosts, plain HTTP for unpaired ones), `:1024-1026` (`getAppListRaw`), `:953-1022` (`getAppListByReader`: no cap on the number of `<App>` entries); `app/src/main/java/com/limelight/computers/ComputerManagerService.java:570-623` (`tryPollIp`), `:396-450` (mDNS advertisement → `addComputerBlocking` → poll, no pairing), `:167-197` (poll every 1.5 s while the PC list is open). Contrast the now-capped clipboard: `NvHTTP.java:75-76, 1202-1213` (64 KiB via `source().request()`).
- Attack scenario: a rogue `_nvstream._tcp` advertiser (or any host owning an IP in the user's PC list, paired or not) answers `GET /serverinfo` with a multi-hundred-MB body. The poll thread buffers it with `ResponseBody.string()` (UTF-16 doubles the heap cost) and the process is OOM-killed before the transfer finishes; it repeats on every relaunch while the attacker is present. Reachable pre-pairing, no user action beyond having the PC list open.
- Impact: persistent client DoS on that network. Same attacker class and impact class as old S4 (Medium, parse-kill) — rated Low here only because triggering it requires streaming far more data than the one-attribute kill of S4, and the old audit already classified unbounded reads as Info.
- Fix: cap the `serverinfo`/`applist` reads the same way as the clipboard (`source().request(N+1)` with N ≈ 1 MiB for serverinfo, a few MiB for applist), and bound the app count in `getAppListByReader`.

#### NJ3 — Exported `PcView` accepts pairing extras from any app, and the OTP dialog shows no host identity — Low — CONFIRMED — residual chain of old S3

- Files: `app/src/main/AndroidManifest.xml:100-118` (`PcView` `exported="true"`, LAUNCHER filter); `app/src/main/java/com/limelight/PcView.java:256-272` (reads `hostname`/`port`/`pin`/`passphrase` extras from any incoming intent), `:312-331` (when a polled computer's `activeAddress` equals the supplied address and is ONLINE, opens the OTP dialog), `:616-648` (the dialog: title `pcview_menu_pair_pc_otp`, two EditTexts, **no host name or address anywhere**); `app/src/main/java/com/limelight/preferences/AddComputerManually.java:207-223` (the deep-link path that supplies these extras).
- The silent auto-pair is gone — the user must press Pair (`PcView.java:651-664`, PIN exactly 4 digits, passphrase ≥ 4 chars). But because `PcView` is exported and the dialog carries no host identity, a malicious app can: (1) let the client discover a rogue mDNS host (auto-tracked, cap 16 unpaired — `ComputerManagerService.java:55, 407-418`), (2) start `PcView` with `hostname`/`port`/`pin`/`passphrase` extras matching it, (3) wait for the user to be in the PC list, where the OTP dialog pops unprompted with attacker-chosen values pre-filled. A user who taps Pair pairs the device to the rogue host. The same chain works from a web page via `art://host:port?name=…&pin=…&passphrase=…` (one browser prompt + one "Proceed" + one "Pair"; the Proceed dialog does show the attacker-chosen name and address).
- Impact: social-engineering vector toward pairing with a rogue host; requires the user to press a button on a dialog they did not summon. Low because the old audit's own recommended fix ("at most prefill the OTP dialog and require the user to press Pair") is implemented.
- Fix: show the host name + address in the OTP dialog; only accept the pairing extras when the calling package is the app itself or the intent came through the `art://` flow (e.g. a private extra set only by `AddComputerManually`, or `getCallingPackage()` check).

#### NJ4 — OTP pairing: `sha256(pin+salt+passphrase)` over cleartext HTTP, passphrase floor still 4 — Low — CONFIRMED — residual of old S7/L3 (protocol-inherent)

- Files: `app/src/main/java/com/limelight/nvstream/http/PairingManager.java:212-227` (OTP hash built from `pin + saltStr + passphrase`, appended as `otpauth=`), `app/src/main/java/com/limelight/nvstream/http/NvHTTP.java:1040-1043` (`executePairingCommand` always uses `baseUrlHttp`, port 47989, plaintext — by protocol design), `app/src/main/java/com/limelight/PcView.java:654-661` (PIN length 4, `passphrase.length() < 4` rejected).
- A passive LAN sniffer captures `salt` + `otpauth` and brute-forces 10⁴ PINs × a short-passphrase dictionary offline; a 4-char passphrase is seconds. The old audit's ≥ 12-char recommendation was not taken. SUSPECTED practical impact (depends on the Vibepollo/Apollo host's OTP validity window and single-use semantics, which are host-side).
- Fix: raise the dialog floor (≥ 12 chars, warn on short ones), or move the OTP exchange to HTTPS once the server cert is known.

#### NJ5 — Auto Backup / device-to-device transfer still includes the client identity and all paired-server certs — Low — CONFIRMED — residual of old S7/L1 (deliberate, upstream parity)

- Files: `app/src/main/AndroidManifest.xml:54-56` (`allowBackup="true"`, `fullBackupContent=@xml/backup_rules`, `dataExtractionRules=@xml/backup_rules_s`); `app/src/main/res/xml/backup_rules.xml` and `backup_rules_s.xml` (exclude only `sharedpref`); identity/key at `app/src/main/java/com/limelight/binding/crypto/AndroidCryptoProvider.java:49-52` (`files/client.crt`, `files/client.key`), `app/src/main/java/com/limelight/computers/IdentityManager.java:15-16` (`files/uniqueid`), paired host certs + addresses + MACs in `databases/computers4.db` (`ComputerDatabaseManager.java:26`).
- Whoever can restore the Google backup (or a D2D transfer) onto another device obtains a client already paired to every host in the list — no PIN needed; the host cannot distinguish clone from original. Cloud backup is end-to-end encrypted with the lock screen on Android 9+ and `disableIfNoEncryptionCapabilities="true"` is set, so this is a conscious usability trade-off, unchanged from upstream.
- Fix (if one-device-one-identity is wanted): add `<exclude domain="file" path="client.key"/>` (+ `client.crt`, `uniqueid`) to both rule files; a restored install then re-pairs.

### Info

#### NJ6 — Debug builds still log full pairing/launch URLs including `rikey` and the OTP hash — Info — CONFIRMED — residual of old L8 (debug-only)

- `NvHTTP.java:79` (`verbose = BuildConfig.DEBUG`), `:582-591` (logs URL + response body of every non-`serverinfo` request — pairing URLs carry `salt`/`otpauth`/challenges/`clientpairingsecret`; the launch query carries `rikey=` and `rikeyid=` at `:1155-1157`). Release builds are clean: the fork added `describeFailure()` (`:1084-1098`) and bracketed launch timing logs that never print the URL (`:1139-1173`), and `openHttpConnectionToString` skips `serverinfo` bodies. Release `logcat`/stream-log exposure of secrets: none found (see NJ9).
- Fix (optional): redact `rikey`/`otpauth`/pairing params even in debug.

#### NJ7 — Housekeeping: unused `CAPTURE_KEYBOARD` permission, dead `app/src/game` source set, dead unguarded parsers — Info — CONFIRMED

- `app/src/main/AndroidManifest.xml:14`: `android.permission.CAPTURE_KEYBOARD` is declared but referenced nowhere in `app/src` (the upstream native-keyboard-capture feature is not present); harmless dead permission.
- `app/src/game/` holds a flavor manifest (`isGame`/`appCategory="game"`) but `app/build.gradle:30-66` defines only the `root` and `nonRoot_game` flavors, so the directory is never merged. Game-Mode metadata still ships via `app/src/nonRoot_game/AndroidManifest.xml`. Delete the dead source set or the flavor.
- `NvHTTP.java:788-806`: `getMaxLumaPixelsH264`/`getMaxLumaPixelsHEVC` still do an unguarded `Long.parseLong` (the only two parse sites left unwrapped) — but they have **zero callers** in `app/src`, so it is unreachable today. Wrap them before anything wires them up, or the old S4 class reopens.

#### NJ8 — Per-install tracking ID is `java.util.Random`-generated and logged at INFO in release — Info — CONFIRMED

- `IdentityManager.java:58-64` (`new Random().nextLong()`), `:26` (`LimeLog.info("UID is now: "+uniqueId)`); the ID is sent in cleartext to every polled host, paired or not (`NvHTTP.java:526-534`). It is a tracking identifier, not a secret — pairing security does not depend on it — but `java.util.Random` is predictable from observed outputs, and the log line puts it in release `logcat`/shared stream logs. Upstream parity class (upstream uses a constant instead). Fix: `SecureRandom` for generation; drop the UID from the log.

#### NJ9 — Shared stream log contains host names/addresses, app names, device model — Info — CONFIRMED (by design; user-initiated)

- `app/src/main/java/com/limelight/utils/StreamLog.java:24-63` (`files/logs/stream.log`, 2 MB cap, LimeLog output of the current/last stream), `:83-113` (own-process `logcat -d` dump, 6 MB cap — readable without `READ_LOGS` only for the app's own UID since JB, so no cross-app leakage); shared only from a user-tapped preference via `ACTION_SEND_MULTIPLE` + `createChooser` + `FLAG_GRANT_READ_URI_PERMISSION` (`StreamSettings.java:310-336`), FileProvider `exported="false"` (`AndroidManifest.xml:267-275`).
- Content in release builds: device model/Android version, host name + `host:port` of launch/resume requests (`NvHTTP.java:1144-1145, 1168-1173` log at INFO), app names/IDs, Steam-Controller stick/pad/IMU diagnostics, depth-model download results. No keys, PINs, salts or tokens (NJ6 covers debug-only). The old "performance logs" share (`artemistics_logs.txt`, `StreamSettings.java:973-1022`) is likewise user-initiated via email chooser with a scoped grant.
- Note for users: a stream log shared publicly reveals which PCs the user streams to and their LAN addresses.

#### NJ10 — Dialogs still lack `filterTouchesWhenObscured` (tapjacking hardening not taken) — Info — CONFIRMED

- `app/src/main/java/com/limelight/utils/Dialog.java:66-100`, `PcView.java:641-648` (OTP dialog), `UiHelper.displayConfirmationDialog` (sleep/delete confirmations). Unchanged from the old Info note. Practical exposure remains nil-ish: the normal pairing flow only *displays* a PIN (typed on the PC), and overlay apps cannot read the OTP EditTexts. Optional hardening.

#### NJ11 — Two intent-redirection / WebView primitives kept safe solely by `exported="false"` — Info — CONFIRMED

- `app/src/main/java/com/limelight/utils/ExternalDisplayControlActivity.java:121-139`: blindly `startActivity()`s the nested `EXTRA_LAUNCH_INTENT` parcelable (an intent-redirection primitive if ever exported). Manifest `:167-173` keeps it `exported="false"`. Same for `HelpActivity.java:65, 90` (JS-enabled `WebView` loading `getIntent().getData()`) — not exported (`AndroidManifest.xml:238-245`), launched only by the app with fixed URLs (`HelpLauncher`). Both match upstream; flagged so a future manifest change does not silently arm them. A defensive `getCallingPackage()`/class-pin check on the nested intent would be cheap.

#### NJ12 — Scope note: Pyrowave is a new host-fed native decode surface; Java side verified pass-through only — Info

- The vendored Pyrowave decoder (`app/src/main/jni/pyrowave-renderer/`, built by `build.gradle:155-210`, 64-bit ABIs) parses host-supplied bitstream. The Java side passes buffers/lengths through unchanged (`MoonBridge.java:274-286` `bridgeDrSubmitPyroWaveFrame`; `MediaCodecDecoderRenderer.java:2126-2180` `decodePyroWaveFrame`, incl. the `packets[i*2+1]` loss-count loop which trusts the native-side `packetCount`/array-length pairing) and treats a dead renderer as a codec crash. `moonlight-common-c` is synced through upstream 2026-11-13 (submodule `bad7f99`); the old RTSP hardening is present and verified (`src/RtspConnection.c:9` `MAX_RTSP_RESPONSE_SIZE` 1 MiB enforced at `:338, 365, 482, 534`; NULL/empty `strtok_r` token check at `:1461-1467`), OpenSSL is 4.0.2 with `libssl` dropped (`openssl/include/openssl/opensslv.h:90, 110`), and the dead `0x3001/0x3002` async-callback entries are gone (`src/ControlStream.c:1457-1466`; unknown types now fall through to a silent drop at `:1972`).
- Recommendation: a dedicated native audit of `pyrowave-renderer` (Granite/Vulkan, vendored at "the host's exact revision") and of the fork's common-c deltas (`LI_CTYPE_STEAM`, Steam haptic/settings packet parsing at `ControlStream.c:1660-1695` looks carefully bounded — fixed-size wire format, drop-on-short, queue limits — but deserves the same scrutiny as upstream code). Not covered by this Java-layer pass.

#### NJ13 — Steam BLE receiver registered `RECEIVER_EXPORTED` for system broadcasts — Info — CONFIRMED (no action needed)

- `app/src/main/java/com/limelight/binding/input/driver/SteamControllerBleManager.java:188-194`: on API 33+ the `ACTION_ACL_CONNECTED`/`ACTION_STATE_CHANGED` receiver is registered `RECEIVER_EXPORTED`. Both are system-protected broadcasts (only the platform can send them), and a driver only starts for a device that is **bonded** and name-matches "steam controller" hints (`:129-149, 175-186, 224-239`), with `BLUETOOTH_CONNECT` checked before any GATT work (`:152-156`). A forged broadcast would need a system-level position and still could not attach GATT to a non-bonded device. No practical path; noted for completeness. (The USB receiver correctly uses `RECEIVER_NOT_EXPORTED` — `UsbDriverService.java:400-403`.)

---

## (C) Old findings status (S1–S7, 2026-10-04 audit)

| ID | Old finding | Status | One-line evidence (file:line) |
|----|-------------|--------|-------------------------------|
| S1 | Native RTSP parser lacked upstream hardening (NULL `strdup`, unbounded responses) | **FIXED** | common-c synced through upstream 2026-11-13 (`bad7f99`): `MAX_RTSP_RESPONSE_SIZE` 1 MiB enforced (`RtspConnection.c:9, 338, 365, 482, 534`); NULL/empty token check before `strdup` (`:1461-1467`). OpenSSL now 4.0.2, `libssl` dropped (old L7). |
| S2 | Accessibility service forwarded every hardware key system-wide | **FIXED** | `KeyboardAccessibilityService.java:31, 59-71`: gated on `Game.connected && streamHasFocus()` (window focus, or ExternalDisplayControlActivity focus for dual-display) and excluded in PiP; `keyboard_accessibility_service.xml` no longer declares `canRetrieveWindowContent`/`flagRetrieveInteractiveWindows`; `onAccessibilityEvent` empty (`:86-88`). |
| S3 | `art://` deep links: unconfirmed stream launch + URI PIN/passphrase auto-pair + port −1 crash | **PARTIAL (mostly fixed)** | Auto-pair removed — URI values only pre-fill the OTP dialog, user must press Pair (`PcView.java:312-331, 614-664`); deep-link/.art launches now confirmed (`ShortcutTrampoline.java:259-288, 459`; `AddComputerManually.java:324`); port −1 defaulted (`AddComputerManually.java:142-144, 213-216`; `PcView.java:259-263`); manifest `pathPattern` escaped (`AndroidManifest.xml:137`); `.art` parser bounded with duplicate-key rejection (`ShortcutTrampoline.java:359-421`). **Residual:** extras-only launch from any app still unconfirmed (NJ1, upstream parity); OTP dialog shows no host identity (NJ3); pairing-thread crash from malformed host hex now caught (`PcView.java:576-583`). |
| S4 | Unchecked integer parsing of `serverinfo` kills the app (any LAN host) | **FIXED** | `verifyResponseStatus` throws checked `XmlPullParserException` on missing/non-numeric `status_code` (`NvHTTP.java:340-368`); `HttpsPort`/`ExternalPort` range- and `NumberFormatException`-guarded (`:868-912`); `currentgame` guarded (`:850-866`); version quad guarded (`:1063-1082`); `ServerCodecModeSupport` guarded (`:816-828`); `NvApp` string parses guarded (`NvApp.java:36-51`); host `uniqueid` validated as `[A-Za-z0-9-]{1,64}` before use as a path component (`NvHTTP.java:444-461`); `tryPollIp` catches `RuntimeException` (`ComputerManagerService.java:616-622`); ApplistPoller catches it too (`:998-1002`); mDNS SRV port validated 1–65535 (`:402-405`); unpaired discovered PCs capped at 16 (`:55, 407-418`). **Residual:** dead `getMaxLumaPixels*` parsers unguarded but uncalled (NJ7); response *sizes* still unbounded pre-auth (NJ2). |
| S5 | Cert-mismatch HTTPS failure fell back to plain-HTTP `serverinfo` that overwrote the stored host | **FIXED** | `NvHTTP` flags the fallback (`:85-87, 370-372, 411-419`); `tryPollIp` forces `NOT_PAIRED` + `fromInsecureFallback` for a pinned host (`ComputerManagerService.java:598-608`); `ComputerDetails.update()` copies only state/pairState/activeAddress from untrusted details (`ComputerDetails.java:95-97, 130-144`); sleep menu gated on `!fromInsecureFallback` (`PcView.java:470-472`). |
| S6 | Dependency/toolchain hygiene | **FIXED** | BC 1.85.2/1.85, OkHttp 5.5.0 + `fastFallback(false)` + `followRedirects(false)`/`followSslRedirects(false)` (`NvHTTP.java:190-198`), jmDNS 3.6.3 + core desugaring, OpenSSL 4.0.2 libcrypto-only, targetSdk 36 / compileSdk 37 / NDK 29 / Java 17 + desugaring, minSdk 24, MPAndroidChart removed, debug build now minified with `proguard-android-optimize.txt` (`app/build.gradle:6, 12-13, 148-150, 247-271`). Operational note from the old audit stands: test jmDNS discovery on an API 24–33 device/emulator. |
| S7a | Clipboard sync: unbounded host→device fetch | **FIXED** | 64 KiB cap via `source().request(MAX+1)` (`NvHTTP.java:75-76, 1202-1213`); host clips marked `IS_SENSITIVE` by default (`Game.java:2925-2928`; default true, `PreferenceConfiguration.java:233`). |
| S7b | Clipboard sync: host overwrites device clipboard on focus loss | **OPEN (accepted, opt-in)** | Still auto-fetches on focus loss (`Game.java:2791-2801`) and on disconnect (`:4909-4913`); feature is off by default (`PreferenceConfiguration.java:231`) and only the pinned host can trigger it. Old fix suggestion not taken. |
| S7c | OTP pairing hash over cleartext HTTP, brute-forceable | **OPEN (protocol-inherent)** | Unchanged: `sha256(pin+salt+passphrase)` on port 47989 (`PairingManager.java:212-227`; `NvHTTP.java:1040-1043`); dialog floor still 4 chars (`PcView.java:658-661`). See NJ4. The silent deep-link auto-pair that made this worse is gone (S3). |
| S7d | Root flavor: evdev socket bound on all interfaces | **FIXED** | `new ServerSocket(0, 1, InetAddress.getLoopbackAddress())` (`EvdevCaptureProvider.java:45-49`); post-`accept()` loopback verification (`:96-101`); `evdev_reader.c:331` `argc < 2` check added. (Root flavor is `maxSdk 25`.) |
| S7e | Auto Backup includes `client.key` etc. | **OPEN (deliberate, upstream parity)** | Rules still exclude only `sharedpref` (`backup_rules.xml`, `backup_rules_s.xml`). See NJ5. |
| S7f | `PosterContentProvider`: unvalidated `uuid` segment | **FIXED** | `UUID.fromString(uuid)` + numeric app-id → `FileNotFoundException` instead of exception-to-caller; read-only mode enforced (`PosterContentProvider.java:46-76`); cache paths additionally sanitized via `CacheHelper.safeComponent` (`CacheHelper.java:19-26`). |
| S7g | Debug builds log pairing params and the stream AES key | **OPEN (debug-only)** | `verbose = BuildConfig.DEBUG` path still logs full URLs incl. `rikey` (`NvHTTP.java:79, 582-591, 1155-1157`). Release logging deliberately avoids messages/URLs (`describeFailure`, `:1084-1098`). See NJ6. |
| S7h | Dead `0x3001/0x3002` async-callback entries (debug-build `LC_ASSERT` abort from a host packet) | **FIXED** | `needsAsyncCallback` no longer lists them (`ControlStream.c:1457-1466`); unknown control packet types fall through to a silent drop (`:1950-1972`). |

Also fixed from the old Info section, worth recording: crafted-SPS crash now routed through the diagnosed decoder-failure path (`MediaCodecDecoderRenderer.java:1815-1821`) and the SPS level/ref-frame patching gated to `SDK < O && !refFrameInvalidationActive` (upstream `68adf9ec` parity, `:1829-1850`); redirects disabled on all host clients; server-command lists bounded to 64 × 256 chars (`NvHTTP.java:750-776`); box art capped at 5 MB with 2048 px decode bound (`DiskAssetLoader.java:22, 26, 87`); applist cache writes staged + atomically renamed (`CacheHelper.java:67-79`; `ComputerManagerService.java:967-972`); asset downloads time-budgeted (`CacheHelper.java:85-101`); `GameMenu` NPE on null `serverCommands` fixed (`GameMenu.java:303-315`); per-device USB permission prompts with dedup (`UsbDriverService.java:225-262`); mDNS discovery bounded (`ComputerManagerService.java:53-56, 407-418`; commits `25a457bd`, `824dab9c`, `858f073c`); profile JSON validated with quarantine-on-reject and atomic save (`ProfilesManager.java:91-138, 140-184`).

---

## (D) New fork features — what was checked and how they hold up

- **Steam Controller (SC2026) BLE** (`binding/input/driver/ble/`): bonded devices only, name-hint gating, `BLUETOOTH_CONNECT` checked before GATT and requested at runtime only when the feature is enabled (`SteamControllerBleManager.java:117-126, 152-156`; `StreamSettings.java:498-503`; `Game.java:2093-2109`). All receive-path parsing is bounds-checked: state reports require ≥ 45 bytes (`SteamControllerInput.java:405-408`), attribute replies clamp the length byte to the actual buffer (`SteamControllerBle.java:460-475`), firmware strings are sanitized to ≤ 15 printable ASCII (`SteamControllerAttributes.java:174-185`), battery needs ≥ 2 bytes (`SteamControllerInput.java:793-798`). Input is forwarded to the host as ordinary gamepad data — that is the feature; a malicious *bonded* peripheral could inject gamepad input into the session, which is the same trust position as any paired controller. Watchdogs/reconnect logic reviewed for the link-lifetime races noted in the fork's own audit rounds; nothing security-relevant found.
- **Steam Controller USB/puck** (`SteamControllerUsb.java`): claims only VID `0x28DE` PID `0x1302/0x1304` (`:57-60`), exact report sizes enforced (`:461-467`), zero-length reads guarded (`:392`), system USB permission via explicit `setPackage` PendingIntent (mutable flag is framework-required and documented, `UsbDriverService.java:237-254`), `RECEIVER_NOT_EXPORTED` on 33+ (`:400-403`).
- **Host power action ("put PC to sleep")** (`NvHTTP.java:602-730`; `PcView.java:468-473, 700-739, 832-843`; `UiHelper.java:284-294`): paired-HTTPS only (throws without a pinned cert, `:701-703`), strict XML parser (root-only, duplicate-field refusal, `:611-667`), one-time 64-hex token fetched and spent in the same flow (`:684-694`), idle-only policy enforced, menu gated on `sleepSupported && runningGameId == 0 && !fromInsecureFallback`, confirmation dialog, and an `isUserAMonkey()` guard. Client→host direction only; the host cannot trigger it. Sound. (Minor: the confirmation dialog's title is the host-supplied name — a spoofed name could mislead, but the host is already paired.)
- **Stream-log sharing**: see NJ9. User-initiated, chooser, scoped read grants, app-private files, own-UID logcat only. Sound.
- **Per-app stream-profile binding** (`profiles/ProfilesManager.java:217-267`; `Game.java:437-439`): binding key `hostUuid:appUuid` in `MODE_PRIVATE` SharedPreferences, UUID-validated lookups, unknown ids resolve to "no binding"; profiles themselves are Gson POJOs (no polymorphic typing) in app-private `files/profiles/profiles.json` with identity validation, quarantine-on-corrupt and atomic rename-save. No path/SQL surface. Sound.
- **Desktop touchpad mode** (`PreferenceConfiguration.java:385-394`; `Game.java:2486-2520`; `TrackpadGestureDetector`): local gesture→input-packet mapping plus an input-grab toggle (Ctrl+Shift+I); modifier state cleared and gestures reset on focus loss (`Game.java:1641-1656`). No new remote surface. Sound.
- **XR stereo** (`xr/`): Jetpack XR `uses-library ... required="false"`, no new permissions, no camera; the presenter renders the decoded stream — sensor data still flows only through the existing controller path. Sound.
- **Surround passthrough** (`binding/audio/Passthrough*`, `jni/ptenc/`): local FFmpeg *encoders* (AC-3/DTS/TrueHD) fed by already-decoded PCM for HDMI bitstream-out; the prebuilt FFmpeg is not checked in (built by `build-ffmpeg.sh`, skipped if missing → PCM fallback). No host-data parsing added on the Java side. Sound.
- **Depth-model download** (`utils/DepthModelDownloader.java`, `DepthModel.java:28-38`): hardcoded HTTPS GitHub release URLs, SHA-256 **and** exact size pinned in the APK, 512 MB hard ceiling, streamed to a private `.part` then atomically renamed, stale parts swept, cancel-safe. Sound (trust anchor is the APK + GitHub).
- **DebugInfoActivity**: not exported (no filter/attribute; targetSdk 36 default), shows device/kernel/gamepad/vibrator info only, launched from Settings. Sound.
- **Frametime graph / perf overlay / grip-sense**: local rendering and button-flag plumbing (`FrameTimeGraph.java`, `SteamControllerInput.java:451-459` grip bits → existing `ControllerPacket` flags). No new parsing. Sound.

---

## (E) Manifest / build review (all flavors)

- **Exported components** (main manifest; flavor manifests add labels/metadata only): `PcView` (LAUNCHER — required; see NJ3), `ShortcutTrampoline` (content/file `*.art`, BROWSABLE; see NJ1), `AddComputerManually` (scheme `art`, BROWSABLE; confirmation dialog for host add, `:397-419`), `PosterContentProvider` (TV channel posters — required; now UUID-validated). Everything else (`Game`, `AppView`, `ExternalDisplayControlActivity`, `HelpActivity`, `DebugInfoActivity`, `ProfilesActivity`, `EditProfileActivity`, `StreamSettings`, the three services, `KeyboardAccessibilityService`, `StartExternalDisplayControlReceiver`, FileProvider) is not exported: no intent-filter + no attribute ⇒ default false at targetSdk 36, and the accessibility service additionally carries `BIND_ACCESSIBILITY_SERVICE` with `exported="false"`. `app/src/game/AndroidManifest.xml` is dead (no `game` flavor exists — NJ7).
- **Permissions**: all requested permissions are used except `CAPTURE_KEYBOARD` (NJ7). `BLUETOOTH_CONNECT` is runtime-requested only when the Steam-Controller BLE feature is on. No storage, camera, location, or `QUERY_ALL_PACKAGES`. `CHANGE_WIFI_MULTICAST_STATE` correctly `maxSdkVersion="33"` (NsdManager from 34). `READ/WRITE_EPG_DATA` are for the TV-channel feature.
- **Backup**: see NJ5. **Cleartext**: `network_security_config.xml` permits cleartext globally with system trust anchors only, no user CAs, no debug overrides — protocol-inherent for port 47989 (pairing/serverinfo to arbitrary IPs); unchanged from upstream. **debuggable**: not set; the debug build type carries `applicationIdSuffix ".noirdebug"` and minification. **`extractNativeLibs="true"`**: root flavor only (needed to exec `libevdev_reader.so`). **Hardening present**: `gwpAsanMode="always"`, 16 KB page support, `targetSdk 36`/`compileSdk 37`.
- **Signing**: no keystore or `signingConfig` in the repo — release builds are unsigned here; nothing sensitive committed.

---

## (F) What's sound (so the report can say so)

- Server-certificate pinning by DER equality on every HTTPS request, no accept-all trust path, HTTPS mandatory for all post-pairing operations; `HostnameVerifier` accepts any name only for the pinned cert (`NvHTTP.java:138-182`).
- **New since October:** redirects disabled on every host-derived OkHttp client with an explicit comment explaining the redirect-steering threat (`NvHTTP.java:193-198`); `fastFallback(false)` for the polling interrupt pattern (`:190-192`).
- Pairing protocol implemented faithfully: `SecureRandom` salt/challenge/client-secret, SHA-256 (Gen ≥ 7) salted-PIN derivation, server-signature verification, PIN-bound challenge check before releasing the client secret (`PairingManager.java:187-316`); pairing-thread crashes from malformed host hex/short slices now caught (`PcView.java:576-583`).
- RSA-2048 identity in app-private storage (`files/`, 0600), `SecureRandom` serial, SHA256withRSA (`AndroidCryptoProvider.java:110-160`).
- All SQLite access parameterized; DDL built from constants (`ComputerDatabaseManager.java:64-67, 84-86, 202-234`).
- Host-supplied strings are never executed, used as paths, URLs, intents or shell commands: server commands run by index only and are length/count-bounded; UUIDs are validated before becoming cache-path components; `CacheHelper.safeComponent` rejects `.`/`..`/separators/NUL/colon in every host-named path component (`CacheHelper.java:16-43`).
- The `.art` parser is byte/line/entry-bounded with duplicate-key rejection and char-by-char reads (`ShortcutTrampoline.java:359-421`); host/app UUIDs and app IDs validated (`:290-357`).
- `PosterContentProvider`: read-only, UUID-validated, non-numeric ids → `FileNotFoundException` (`PosterContentProvider.java:46-76`).
- Accessibility service: focus-gated, PiP-excluded, external-display-aware, no window-content capability (`KeyboardAccessibilityService.java:31, 55-71`; XML).
- Root flavor: loopback-only evdev socket with post-accept verification; `argc` check in the native reader (`EvdevCaptureProvider.java:45-49, 96-101`; `evdev_reader.c:331`).
- Rogue-advertiser containment: unpaired discovered PCs capped at 16, mDNS SRV ports validated before `AddressTuple`, discovery resources bounded (commits `25a457bd`, `824dab9c`, `858f073c`).
- Steam Controller paths (BLE + USB): bonded/VID-PID gated, permission-checked, every receive-path length bounds-checked, firmware strings sanitized, link-lifetime races addressed by the fork's own audit rounds.
- Power action: paired-HTTPS only, strict parsing, one-time token, idle-only policy, user confirmation, monkey guard.
- Depth models: HTTPS + SHA-256 + size pinned in the APK, bounded, atomic, private.
- Process/exec hygiene: the only `ProcessBuilder` uses are `su -c <fixed libevdev path + port>` (root flavor), `logcat -d` with fixed args (own UID), and the fixed `/system/bin/cat /proc/cpuinfo` (`DeviceUtils.java:382-386`); no `Runtime.exec` with host or user data; no `ObjectInputStream`/`Serializable`/`DexClassLoader`; reflection confined to the Samsung/Shield/evdev shims and the keep-ruled `KeyMapper`.
- No secrets in SharedPreferences; no world-readable storage writes; release builds log no keys/PINs/salts (debug-only URL logging noted at NJ6).
- ML model bundled in assets; downloaded models pinned; no WebView exposed to external input (HelpActivity not exported, fixed URLs).
- The fork's internal audit rounds (commits referencing A28–A33, "Round-21…33") are visible in the code as real hardening: staged+atomic cache writes, download time budgets, box-art decode bounds, per-device USB prompts, redirect bans, profile-import bounds.

---

## (G) Suggested order of work

1. NJ2 — cap `serverinfo`/`applist` reads (small, closes the last pre-auth kill vector from the S4 class).
2. NJ1 — origin-check or confirm extras-only `ShortcutTrampoline` launches (closes the last unconfirmed-launch path; diverges from upstream, so gate carefully).
3. NJ3 — show host name/address in the OTP dialog and restrict pairing extras to the app's own flow (two small UI/guard changes).
4. NJ4/NJ5/NJ6 — policy decisions: passphrase floor, backup exclusions, debug-log redaction.
5. NJ12 — schedule the dedicated native audit of the Pyrowave renderer and the fork's common-c deltas.
6. NJ7/NJ8/NJ10/NJ11/NJ13 — housekeeping when touched.