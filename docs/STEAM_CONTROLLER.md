# 2026 Steam Controller

The built-in driver now also supports the **USB puck on the Android client**, and direct USB.
See [puck setup, feature coverage and hardware validation](SC2026_USB_PUCK.md). The Bluetooth
transport described below shares its input decoder and settings with USB.

## Why Android does not see it

The 2026 Steam Controller (Valve "Ibex"/"Triton", VID `0x28DE`, PID `0x1303` over Bluetooth LE,
`0x1302` wired, `0x1304` puck) is designed for Steam Input. Without Steam it exposes **no standard
HID gamepad**: all game input travels in a vendor-defined HID collection (usage page `0xFF00`), and
the firmware's default "lizard mode" only emulates a keyboard and a mouse. Android therefore pairs
it as a keyboard/mouse and never creates an `InputDevice` with gamepad sources, so Moonlight's
normal controller handling cannot see it. Apps also cannot read the HID service over GATT, because
the OS claims it.

Valve's vendor GATT service (`100f6c32-1735-4313-b402-38567131e5f3`) is not claimed by the OS, so an
app with `BLUETOOTH_CONNECT` can subscribe to the controller's state notifications and write its
commands directly. That is what the in-app driver does; no root, Shizuku or virtual gamepad is
needed, because the parsed state goes straight into Moonlight's own controller path.

## What the driver does

`binding/input/driver/ble/SteamControllerBleManager` runs while a stream is active (setting *Steam
Controller (2026) over Bluetooth*, default on). It looks through bonded devices whose name contains
"Steam Controller", starts a `SteamControllerBle` for each, and also catches controllers that connect
later (ACL connected broadcast). Each driver:

1. connects GATT (`TRANSPORT_LE`, high connection priority, MTU 100), discovers the Valve service,
   uses feature characteristic `0x100f6c34` for commands, and decodes state from characteristic
   `0x100f6c7c` (report 0x47) or `0x100f6c7a` (report 0x45), plus battery `0x100f6c78` when available.
   Report 0x47 is preferred when both exist. Only what the driver reads is subscribed: the
   selected state characteristic, battery, and the haptic acknowledgement `0x100f6c79` (builds up
   to 20.7.0 subscribed every notify characteristic in `0x100f6c75..7c`; see "After 20.7.0:
   Bluetooth notification hygiene"). Setup requires a successful state subscription; battery success
   alone does not announce a controller. The HID output reports 0x80..0x89 each have their own
   writable characteristic at `0x100f6cb5` + (id − 0x80) (B5 = 0x80 rumble, B6 = 0x81 pulse,
   B7 = 0x82 haptic command, ...), mirroring the input reports on `0x100f6c75` + (id − 0x40)
   (78 = 0x43 battery, 79 = 0x44 haptic acknowledgement); none of them is a feature-command
   endpoint. The driver logs which output characteristics the firmware offers, with their
   properties. Firmware that does not expose these endpoints gets the earlier behaviour (logged
   as a warning): the first writable characteristic in `0x100f6cb5..be` takes commands and any
   45-byte report on the notify range is decoded as 0x45;
2. sends `ID_CLEAR_DIGITAL_MAPPINGS` (0x81) and `ID_SET_SETTINGS_VALUES` (0x87) with
   `SETTING_LIZARD_MODE = 0` and `SETTING_STEAM_WATCHDOG_ENABLE = 0`, then `SETTING_IMU_MODE =
   RAW_ACCEL | RAW_GYRO` (0x18) when motion is enabled; re-sends lizard-off once a second;
3. parses the selected 0x45 or 0x47 state report (BLE delivers it without the report-id byte).
   Both payloads are 45 bytes: 0x47 adds a two-byte timestamp before the pads and shortens the
   IMU timestamp by two bytes. Only the selected state characteristic is decoded into Moonlight's `ControllerPacket` flags, triggers, sticks, two
   touchpads (`LiSendControllerTouchEvent2`, pads 0 and 1), gyro/accel and battery;
4. announces itself as `LI_CTYPE_STEAM` with `ANALOG_TRIGGERS | RUMBLE | TOUCHPAD | DUAL_TOUCHPAD |
   BATTERY_STATE | GRIP_SENSE | STICK_TOUCH | STEAM_HAPTIC` (+ `GYRO | ACCEL`). A Vibepollo host
   presenting the Steam Controller profile sends Steam's own haptic output reports
   (`LI_CCAP_STEAM_HAPTIC`, control packet 0x5504): 0x80 rumble, 0x81 pulse, 0x82 command, 0x83
   LFO tone, 0x84 log sweep, 0x85 script. Since fork.97 each is written as-is, minus its report
   id, to that report's own output characteristic (B5 = 0x80, B6 = 0x81, ...), the way the USB
   transport writes it to the wired unit; Steam's trackpad clicks are 0x81 pulse pairs and 0x82
   commands. A 0x80 is re-sent every 40 ms against the firmware's ~50 ms safety timeout until the
   host's zero or the hold limit. Plain host rumble becomes a 0x80 report (or, with the "Rumble
   method" setting, 0x81 pulse trains at ~160 Hz with the magnitude as duty cycle; side 1 = left/low,
   0 = right/high, re-issued every 100 ms). Fork.27/28 instead converted the reports into the
   firmware's feature messages on the command characteristic (0x80 → `ID_TRIGGER_RUMBLE_CMD`
   0xEB, 0x81 → `ID_TRIGGER_HAPTIC_PULSE` 0x8F framed as hid-steam does, 0x82 →
   `ID_TRIGGER_HAPTIC_CMD` 0xEA); the Ibex firmware refuses 0x8F and 0xEA over BLE (see the
   follow-up section), so that conversion is now only the fallback for a link without the output
   characteristics, or whose output characteristics refuse the report (first retried once with
   the report id, then the feature form for the rest of the link; each switch is logged). Writes
   go one at a time (the stack takes one GATT operation);
   a refused write is retried after 50 ms, a completion that never comes is cleared after 2 s,
   haptic commands go without response, a stall never evicts a motors-off, the keep-alive
   re-sends the whole settings triple, and `stop()` restores lizard mode through the same queue
   before closing the link (fork.28);
5. on stop restores the default digital mappings and settings so the controller works as a
   keyboard/mouse for the rest of the system again, then turns the notifications of the whole
   `0x100f6c75..7c` range off on the controller.

### Button mapping

| Controller | Moonlight flag |
|---|---|
| A B X Y | A B X Y |
| left pad d-pad directions (firmware bits) | UP DOWN LEFT RIGHT |
| LB RB | LB RB |
| Menu / View | PLAY / BACK |
| stick clicks | LS_CLK / RS_CLK |
| Steam | SPECIAL_BUTTON |
| Quick access (…) | MISC |
| R4 / L4 / R5 / L5 grips | PADDLE1 / PADDLE2 / PADDLE3 / PADDLE4 |
| pad clicks | TOUCHPAD |

Triggers: 0..32767 → 0..1. Sticks: signed, up positive (same as the XInput drivers). Pads: x =
raw/65536 + 0.5, y = −raw/65536 + 0.5, pressure/32768. IMU: gyro ±2000 °/s, accel ±2 g, axis order
(x, z, −y) as in SDL's Triton driver.

## Host side

The host decides what it emulates from the arrival event. In the Sunshine family's default
`gamepad = auto` mode a client that reports touchpad or motion capabilities gets a **DualShock 4**,
which is why Vibepollo shows the controller as a PS4 pad: that is the only emulated pad with a
touchpad and gyro, and Steam Input handles it well. Consequences, and the settings that address them:

- A DualShock 4 has one touchpad, which Steam Input splits into left and right halves. *Trackpads as
  DualShock touchpad halves* (default on) therefore sends the left pad as finger 0 in the left half
  and the right pad as finger 1 in the right half of touchpad 0, so Steam sees "left pad"/"right pad".
  Turn it off only for a host that understands `LI_CCAP_DUAL_TOUCHPAD` (common-c drops touchpad 1
  otherwise).
- A DualShock 4 has no paddles, so the host drops the grips. *Grip buttons* lets you choose
  "DualShock extras" (L4 Share, R4 touchpad click, L5 L3, R5 R3), which Steam Input can rebind, or
  keep paddles for hosts that emulate a pad with them.
- The Steam button arrives as the PS button and opens Big Picture.
- To get an Xbox pad instead, set `gamepad = x360` on the host; touchpads and gyro are then dropped.
- A Vibepollo host with the Steam Controller profile answers Steam's firmware-attribute queries for the
  virtual controller with what this client read from the real one (fork.120), so Steam's "firmware
  update available" notice there refers to your controller. NEVER start a controller firmware update from Steam while streaming. The update would target the virtual controller on the host, not the real controller; it cannot succeed and may leave Steam confused. Update firmware with the controller connected directly to a PC running Steam.

## Sources

Protocol: Linux `drivers/hid/hid-steam.c` (Ibex report table, command and setting ids), SDL3
`SDL_hidapi_steam_triton.c` and `steam/controller_constants.h` (settings numbering, IMU scales,
pad normalisation). GATT characteristic ranges and the Android-specific handling (OS claims the HID
service, state notifications lack the report id, MTU 100): the SteamController-Android project
(MIT), which uses Shizuku to create a system-wide virtual gamepad instead. All code here is
original; these were used as documentation.

## Seen on the headset (fork.6)

- Connects, announces as `LI_CTYPE_STEAM`, host (Vibepollo, `gamepad=auto`) emulates a DualShock 4;
  Steam button and rumble work; sticks were vertically inverted (fixed in fork.7).
- GATT MTU negotiates to 67 on the Galaxy XR (the state report fits).
- A second bonded controller that is off or out of range fails `connectGatt` with status 133 after
  about 30 s; the driver now stops retrying such a device and waits for the system's
  ACL-connected broadcast instead.

## Unverified until tried on the headset

- That the Galaxy XR's Bluetooth stack exposes the vendor service to apps (it does on phones).
- Lizard-mode disable via 0x81 + settings (the Android project sends 0x85 instead; the kernel and
  SDL use the sequence implemented here). A user report of a right pad that moved the host pointer
  far too fast over Bluetooth LE fits keyboard/mouse events still arriving while streaming; since
  fork.125 the keep-alive re-sends 0x81 and the stream drops the controller's own keyboard/mouse
  events (see below), and the log says when any arrive.
- Battery charge-state values on a real unit (byte 0 of the battery characteristic is mapped per
  the firmware's EChargeState: 1 discharging, 2/3 charging, 4 full, 0 unknown; not yet observed
  on battery).
- Rumble feel of the 0xEB rumble command and the 0xEA click/tick replay over BLE (fork.27; the
  constants are documented for the Deck's haptic engine, which the Triton's output reports mirror
  field for field). If nothing is felt, switch "Rumble method" to pulse trains and report.
- Rumble hold limit (fork.14): Vibepollo 2.0.0 presenting the controller as a DualSense forwards
  Steam's menu haptics as rumble but was observed never to send the matching "motors off" (stream
  log: `Rumble on gamepad 0: 6600 6600`, `7300 8000`, ... and no `0000 0000`), which with an
  unbounded pulse train left the pads buzzing until the next event. Settings → Input → "Rumble hold
  limit" (default 0.5 s, or "Until the host says stop" for the old behaviour) bounds how long one
  host event may rumble. (The default is "Until the host stops it" since the change after 20.7.0,
  see "an ordinary rumble lasts until the host stops it" below.) The host-side cause is still open (driver `apply_ds5_output` ignores
  `HAPTICS_SELECT`-only reports? Steam's stop path?); narrowing test = compare `vhf_ds4` and `ds4`.
- Whether the IMU setting takes effect over BLE (otherwise motion stays at zero; turn the motion
  setting off).

## Grip sense (fork.19)

The controller's capacitive grip sensors arrive as bits 28 (right) and 29 (left) of the
button word. Moonlight has no event for "held", so this fork carries them as two extension
button flags, `LEFT_GRIP_TOUCH_FLAG` 0x400000 and `RIGHT_GRIP_TOUCH_FLAG` 0x800000, and
announces them with `LI_CCAP_GRIP_SENSE` (0x200). Sunshine-family hosts receive the upper
16 flag bits (`buttonFlags2`) and ignore ones they do not know; Vibepollo with the Steam
Controller profile forwards them to the virtual device, where Steam reads them as the real
grip sensors ("gyro on grip"). Hosts without the extension fall back to the driver's own
guess (grips held while motion is streaming).

## Stick extent diagnostics (fork.20)

Steam's "move the left stick in a full circle" calibration step stalls on the virtual
controller (beta.104). The client passes the raw stick through (`s16 / 32767`, a 5 % centre
dead zone, no rescaling), so to see what the controller itself delivers over BLE the driver
now logs, every 10 s while a stick is away from centre, each stick's peak magnitude and how
many of 16 angular sectors it visited: `Steam Controller BLE: stick extents: left max 0.98 in
16/16 sectors, ...`. A peak well under 1.0 or missing sectors means the BLE report never
reaches the rim and Steam's step cannot complete through any host.

## Stick rim calibration (fork.21)

The fork.20 diagnostics settled where the stall is. Steam's whole controller test passes
against the virtual device alone (`probe_sc26_usb --hold` drives every step, 2026-10-07), the
host forwards the four stick values untouched, and the client only applies a centre dead
zone, so the only thing that differs over the stream is the stick data the controller sends
over BLE. On hardware it peaked at a magnitude of 1.18 across all 16 sectors: the BLE stick is
not shaped like the wired report (it overshoots the unit circle on diagonals, so it cannot
reach the rim evenly in every direction), and Steam's "full circle" step waits for a rim it
never sees.

`Scale sticks to the rim` (on by default, under the Steam Controller settings) divides each
axis by the largest deflection seen on it (floor 0.75, so a full push reaches the rim in every
direction after the first circle), clamps the result to the unit circle, and remembers the
learned extents per controller address. The 10 s diagnostics line now reports the raw values
per axis and per compass point, plus the learned extents, so the BLE stick's real shape is
visible in the stream log:

```
Steam Controller BLE: stick extents (raw): left max 1.167 (|x| 0.83 |y| 0.84) in 16/16 sectors,
  peaks W 0.83 NW 1.17 N 0.84 ..., right ...; rim calibration on, extents left 0.830/0.840 right ...
```

## After 20.7.0: an ordinary rumble lasts until the host stops it (not tested on hardware)

An ordinary rumble is the host's plain command for the two motors (low and high frequency), as
opposed to Steam's own haptic reports (0x80 to 0x85, `LI_CCAP_STEAM_HAPTIC`). A host sends it
only when the value changes: one command starts a rumble, a zero ends it, and nothing is sent
in between, however long the rumble lasts.

Two timers act on it in this driver:

- The controller's firmware stops a rumble by itself after about 50 ms, so the driver sends the
  command again every 40 ms, on the cable, the puck and Bluetooth. This is unchanged.
- The "Rumble hold limit" (fork.14) ends that re-sending some time after the host's last
  command, with a motors-off of the driver's own. It exists because a Vibepollo 2.0.0 host
  presenting a DualSense forwarded Steam's menu haptics as rumble and never sent the zero, so
  the pads buzzed until the next event. Its default was 0.5 s, and that also cut every rumble a
  game held for longer than half a second (the setting's summary said so).

The default is now "Until the host stops it": the command is sent again until the host's zero,
and for 60 s at most when the host falls silent (`SteamControllerInput.RUMBLE_LIMIT_MS`).
60 s is what `ControllerHandler` gives every other controller's vibration for the same reason,
and what Nightjar uses on Android. As before, the rumble ends at once on the host's zero, at
the end of the stream and when the controller is removed (`destroy()` sends a zero, `stop()`
writes motors off), and with the link.

One of Steam's own 0x80 rumble reports keeps a short hold, 0.5 s after the last one
(`STEAM_RUMBLE_HOLD_MS`): Steam sends it again every 40 to 50 ms while its rumble lasts, so
nothing is cut, and a zero that is lost is made up for in half a second.

The setting stays, for hosts that never send the zero. A chosen limit applies to both kinds,
as it did:

| "Rumble hold limit" | ordinary rumble, after the host's last command | Steam's 0x80 report, after the last one |
|---|---|---|
| Until the host stops it (default) | 60 s (was: no limit) | 0.5 s (was: no limit) |
| 0.25 s, 0.5 s, 1 s or 2 s | the limit | the limit |

The setting is stored under a new key, `steam_controller_rumble_limit` (it was
`steam_controller_rumble_hold`). The old default was written into the stored settings
(`PcView` calls `PreferenceManager.setDefaultValues` on a first launch, and the settings screen
stores a list's default when it is shown), so a stored 0.5 s cannot be told from a choice, and
under the old key the new default would have reached almost nobody who already has the app.
The price: a limit someone had chosen is not carried over and has to be chosen again.

What this can make worse: on a host that never sends the zero (the DualSense case above, whose
cause on the host was never found) the pads now buzz for up to 60 s after such an event, until
a limit is chosen in Settings again.

The behaviour follows Nightjar (RamazanKara's client in the Rubylight repository,
GPL-3.0-only: `SteamControllerBleDriver.rumble`, `SteamController2026Driver.RUMBLE_LIMIT_MS`,
Rubylight commits 6e6d8f0166, 89f6fbbf20, 5d38481031 and ae700b45ac). Nightjar has no setting
for it; the limit setting here is this fork's.

Harnesses: `test_steam_usb.py` (114 checks) and `test_steam_ble.py` (226), each with the hold
limit a fresh install runs with (read from `preferences.xml`, which must agree with
`PreferenceConfiguration`): one ordinary rumble command is still sent again after 2 s, the
host's zero stops it at once, a silent host is cut off at 60 s, the end of the stream stops a
rumble that is running, one of Steam's 0x80 reports is still held 0.5 s and is never
interrupted while Steam keeps sending it, and a chosen limit of 2 s ends both kinds. The pulse
train method ("Bluetooth rumble method") shares the same deadline and has no case of its own.
No controller and no host were used. To check on hardware: a game that holds a steady rumble
for some seconds (it used to stop after half a second), on each of the three links, and that
it stops when the game stops it and when the stream ends.

## Bluetooth hardware regression follow-up

The fork.92 Galaxy XR test recorded successful MTU negotiation and notifications, but setup
writes to `100f6cb5` failed with GATT status 7. Fork.93 added diagnostics and a write-type
fallback; it still selected the rumble-output endpoint for feature commands. The endpoint
and report mappings above follow SDL's Android Steam Controller implementation:
[HIDDeviceBLESteamController.java](https://github.com/libsdl-org/SDL/blob/f6ffa69890a21921ad5199505fbd7dc4333cb6d0/android-project/app/src/main/java/org/libsdl/app/HIDDeviceBLESteamController.java).
Feature writes start with command and payload-length bytes (including zero length for
clear/restore commands), without a HID report ID or the older controller's `0xC0` prefix.

Regression tests exercise the production BLE driver with a realistic service map, both state
layouts, timestamped pad coordinates, failed state subscriptions, and unrelated reports.
They cannot establish physical Bluetooth compatibility. Retest on the affected device:

1. Confirm the log selects command characteristic `100f6c34` and state `100f6c7a` or `100f6c7c`.
2. Confirm setup/keepalive writes complete without repeated errors, then test buttons,
   sticks, triggers, both pads and motion in a stream.
3. Disconnect/reconnect during streaming and verify input resumes; stop streaming and verify
   default controller behavior returns.
4. Test rumble/haptics separately. Existing feature-command haptic conversion remains in place;
   physical haptic behavior is not established by the input-path fix.

### After 20.7.0: Bluetooth notification hygiene (not tested on hardware)

Up to 20.7.0 the driver subscribed to every notify characteristic in `0x100f6c75..7c` and never
turned a subscription off. A bonded Bluetooth LE device keeps its subscription settings (the
client configuration descriptors) across connections, so after the first stream the controller
had all eight switched on for this device for good, including the two that Nightjar names as
the lizard mode mouse (`75`, report 0x40 by the id mapping above) and keyboard (`76`, report
0x41) reports. Nightjar (RamazanKara, GPL-3.0-only, `SteamControllerBleDriver`) subscribes to
state and battery only, turns its subscriptions off when it stops, and reports that this fixed
a controller that lost lizard mode after a disconnect and reconnect (Rubylight 141f621455;
their finding, not reproduced here).

What changed, in `SteamControllerBle`:

- **Subscriptions.** With a 0x45/0x47 state characteristic present, only what the driver reads
  is subscribed, in this order: the selected state characteristic (`7c`, else `7a`), battery
  (`78`) and the 0x44 haptic acknowledgement (`79`, counted in the 10 s haptic summary). Not
  subscribed any more: `75`, `76`, `77` (report 0x42), `7b` (report 0x46) and the state layout
  that was not selected; the driver never decoded any of them. The connect log line is now
  `subscribing to 3 of 8 notify characteristics`. Firmware with neither `7a` nor `7c` (the
  "legacy range" of the first hardware test) is unchanged: which characteristic carries state
  there is unknown, so the whole range is still subscribed.
- **Fallback.** The announcement is unchanged (as soon as the subscriptions and the setup are
  done). If no full-size state report has arrived by then and none arrives within 1 s
  (`FIRST_STATE_REPORT_MS`), the rest of the range is subscribed as well, which is what 20.7.0
  did from the start, with the warning `no state report within 1000 ms of setup; subscribing to
  the other 5 notify characteristics as well`. That line in a stream log means the narrowed list
  did not deliver on that controller: report it.
- **Stop.** Behind the motors-off and the two restore commands, in the same queue, `stop()`
  writes "notifications off" for every characteristic the link subscribed (state, battery,
  acknowledgement, plus the fallback's), then for the rest of the range, which clears what
  earlier builds left switched on. The link closes from the last completion; the forced close
  comes 600 ms after `stop()` instead of 400 ms when there are such writes (`stop()` itself
  returns at once, as before). On a link that drops instead of being stopped nothing can be
  written; the next orderly stop clears the range.
- **Subscription writes are optional work.** After setup they go through the write queue, one
  GATT operation at a time. One the stack refuses is retried for 250 ms and then dropped with
  the others queued behind it; one that completes with an error is logged and skipped. Neither
  recycles the link.
- **Self-repair.** Since `stop()` now turns subscriptions off on the controller, a driver of an
  earlier stream that stops late (Android destroys the old activity after the next stream has
  started) would silence the new stream's link, the same way its restore commands already
  bring lizard mode back until the next keep-alive. The keep-alive therefore also watches the
  state reports: after two keep-alives (2 s) without one it writes the link's subscriptions
  again, with the same values, and repeats while the link stays silent (`no state report for
  2000 ms; writing this link's 3 subscriptions again`, logged once per link). Over Bluetooth
  the controller sends a state report every connection interval, so this should not run in
  normal use.

Left alone on purpose: the firmware watchdog (setting 71) and the lizard on/off writes, where
Nightjar and this driver chose differently and only hardware can settle it; and Nightjar's
"announce only after the first state report, then retry on the other state characteristic and
recycle the link". Here the controller is announced as before, because the existing checks pin
that order and a link that is silent for a moment must not be recycled into a reconnect loop.

Regression checks (`tools/regression/test_steam_ble.py`, `subscriptionHygiene`): the
subscription list and its order with both state layouts offered, the legacy range, the fallback
(armed only without a state report, one write at a time behind the setup writes, once per link,
link and announcement kept), the stop sequence and its order (restores first, own subscriptions,
then the rest of the range; close from the last completion; 600 ms and 400 ms forced close),
a stop during setup, refused and failed subscription writes during a stream and during stop,
and the keep-alive rewrite. None of this says anything about the firmware: what to look for on
hardware is (1) `subscribing to 3 of 8`, no fallback or rewrite warning, and input, battery
and haptics working as before; (2) after a stream, the controller working as keyboard/mouse
again, also after switching it off and on; (3) a second stream connecting as fast as the first.

### fork.97: haptics over the output characteristics

The fork.96 Galaxy XR test (stream_18, 2026-10-13) had every input working but no haptics at
all: no trackpad clicks and nothing during Steam's controller test. The stream log shows why.
Every replayed Steam haptic report was refused by the controller on the feature characteristic:

```
Steam Controller BLE: write failed, status 4 (cmd 0x8f, 10 bytes) (with response)
Steam Controller BLE: write failed, status 4 (cmd 0xea, 21 bytes) (with response)
```

GATT status 4 is the ATT "invalid PDU" error from the peer: the Ibex firmware does not accept
`ID_TRIGGER_HAPTIC_PULSE` (0x8F) or `ID_TRIGGER_HAPTIC_CMD` (0xEA) as feature commands over
BLE (they are Deck-era haptic-engine messages; the setup commands 0x81/0x87 on the same
characteristic are accepted). Steam's trackpad click is exactly those two reports (an 0x81
pulse pair plus an 0x82 command, `libvirtualgamepad/docs/SC26_USB_COMPATIBILITY.md`), so the
conversion could never have produced a click.

The wired unit takes Steam's reports as HID output reports, and the Valve service has one
writable characteristic per output report id, `0x100f6cb5` + (id − 0x80), just as it has one
notify characteristic per input report id, `0x100f6c75` + (id − 0x40) (7A = 0x45, 7C = 0x47,
78 = 0x43 battery, 79 = 0x44 haptic acknowledgement). Fork.97 therefore writes each report to
its own characteristic, without the report id (the notifications omit theirs, and SDL's BLE
driver for the first controller strips it the same way), and keeps the feature conversion only
as a fallback. What to look for on the next device test:

1. At connect: `Steam Controller BLE: output report characteristics (properties): 0x80 (0x..),
   0x81 (0x..), ...`. Properties 0xc = write and write-without-response, 0x8 = write only.
2. Touching a pad in Steam's UI should click, and the log should stay free of `write failed`
   lines. A `output report refused without its id; retrying with the report id` line means the
   firmware wants the id byte on the air (the driver switches for the rest of the link; report
   it, and the default can change); a second refusal falls back to the feature commands, which
   we know do not work, so haptics would stay silent. (Superseded in fork.116: the retry with
   the id and the feature fallback are gone; a refusal is retried id-less once, then dropped,
   and the 10 s summary shows each report's verdict.)
3. 0x44 acknowledgements now show as "n-byte report on 0x100f6c79" only when the short-report log
   is still within its first five lines; they are expected after each zero-repeat pulse.

### fork.98: haptic diagnostics and per-report fallback

fork.97 on the headset (stream_19, 2026-10-13): all ten output characteristics are offered
(`0x80..0x89`, properties 0xe = read, write, write-without-response), no write fails, and
something is felt, but weakly, and nothing while a finger slides over a pad. The USB capture of
the wired unit (`libvirtualgamepad/captures/sc26-steam-interrupt.tsv`) shows what Steam sends for
those two things: a finger sliding over a pad in Steam's UI produces bursts of single 400 µs pulses
`81 <side> 90 01 00 00 01 00` (20 to 200 ms apart), and a pad click produces `82 <side> 02 f2`
(click, −14 dB) runs; the firmware answers each zero-repeat `81 <side> 00..` stop with a
`44 <actuator> 02 ..` report (actuator 4 = right pad, 3 = left pad). Haptic writes go without
response, so a refused report could not show in the fork.97 log. fork.98 adds, per link:

- the first write of each output report id goes with a response and its verdict is logged
  (`output report 0x81 accepted by the controller without its report id`, or `refused (status n)`);
  later writes of that id go without response as before;
- the refusal ladder (retry with the report id, then the feature-command form; replaced in
  fork.116 by one id-less retry) is per report id, so a refused 0x82 cannot take 0x81 or 0x80
  down with it;
- the first 24 host haptic reports are logged one by one (`host haptic report #n at +t ms: ..`),
  and every 10 s a summary: `haptics, last 10 s: host 0x81 x12 (4 stops, 0 ignored); written
  0x81 x12; evicted 0; acks 4 (last 04 02 00 00 00)`. "host" counts what Steam sent through
  the stream, "written" what completed on the link, "acks" the 0x44 reports on `0x100f6c79`.

How to read the next log: no `host 0x81` entries while sliding a finger means Steam is not
generating the detent pulses for the streamed controller (a host/Steam-side question: the pad
data the virtual device reports, or Steam's per-controller haptic settings, which are keyed by
serial and start at defaults for the virtual unit); `host 0x81` present but `written` short or
`evicted` non-zero means the link cannot keep up; `written` matching `host` with no acks and
nothing felt means the firmware takes the report but does not act on it over BLE, and the
report-id framing or the gain path is the next suspect.

### fork.111: haptic framing and gain knobs

fork.110 on the headset (stream_21, 2026-10-14) carried Steam's settings writes through
(`host settings 0x87: 7=7 8=7 82=3 ...`, every block the USB capture shows), and the haptics
felt no different, so the settings were never the lever. The remaining difference between the
wired capture and the stream is one byte: Steam's 0x82 commands reach the wired unit as
`82 <side> 01 FD` (tick, −3 dB) and `82 <side> 02 F2` (click, −14 dB), but the stream_20 log
shows `82 01 01 00`. Every hop copies the report verbatim (driver, Vibepollo, common-c, this
client), so that 0 comes from Steam itself, and Steam never reads settings back from the device,
so it is Steam-side state (its per-controller haptics intensity is the likely source). The other
unverified piece is the id-less framing on the output characteristics, which only a lack of GATT
errors has validated so far. fork.111 adds two diagnostic preferences and better logging:

- **Bluetooth haptic report framing**: `output` (default, without the report id) or `with_id`
  (every output report carries its id from the first write; a refusal with the id falls back to
  the feature commands, which the firmware refuses, so haptics would go silent for that id).
- **Bluetooth haptic gain**: `host` (default, as sent), `usb` (ticks −3 dB, clicks −14 dB, as the
  wired capture) or `plus6` (+6 dB). Only the gain byte of a 0x82 tick or click is rewritten;
  0x82 stops, 0x81 pulses and 0x80 rumble are untouched. The 10 s summary counts the rewrites
  (`0x82 gain overridden x59`).
- Host haptic samples are logged per report id (12 each) instead of 24 in total, so the 0x82
  commands always show (`host haptic report #n at +t ms: 82 01 01 00`), and the link logs its
  configuration at setup (`haptic path: output reports without their id; 0x82 gain: ...`).

How to use it: run Steam's controller test once per setting and compare feel. If `usb` or `plus6`
changes the pads, the gain byte is the lever and the question moves to why Steam sends 0 for the
streamed controller (open Steam's controller settings for it and change its haptics intensity
while streaming: the sampled 0x82 bytes show whether that is the knob). If `with_id` changes the
feel, the default framing was wrong. If nothing changes, the firmware acts on these reports the
same way over BLE and the remaining difference is the round trip each tick takes.

### fork.112: what fork.111 showed, and three haptic knobs

fork.111 on the headset (stream_22, 2026-10-15), gain forced to +6 dB: the clicks Steam sent
through the stream were `82 00 02 f2`, byte for byte what the wired unit gets, and the ticks
`82 01 01 00` (the wired unit gets -3 dB), so the host is not the difference. But +6 dB on both
was *noticeably stronger*, so the firmware's gain byte works over BLE and the baseline is simply
too low for this transport. With the report id on the output characteristics nothing was felt at
all (the writes were accepted): the id-less framing is right, and that knob is gone.

fork.112 replaces the two diagnostics with three knobs, all under the Steam Controller settings:

- **Bluetooth pad click boost** (`steam_controller_haptic_boost`: 0, 6, 12, 20 dB): added to the
  signed gain byte of Steam's 0x82 tick and click commands, clamped to the firmware's +6 dB
  ceiling (hid-steam documents -24..+6). +6 keeps Steam's click/tick balance (-8 / +6), +20 puts
  both at the ceiling, which is what fork.111's "+6 dB" setting did. Stops are untouched.
- **Bluetooth pad slide pulse length** (`steam_controller_haptic_pulse_scale`: 100, 150, 200,
  300 %): Steam's slide texture is single 400 µs 0x81 pulses with no gain field, so the only way
  to make them stronger is to lengthen the on-time. Zero-repeat and zero-duration stops stay.
- **Bluetooth haptic master gain** (`steam_controller_haptic_master_gain`: off, 6, 12 dB): writes
  `SETTING_HAPTIC_MASTER_GAIN_DB` (76) in the link's own setup command (and so after every host
  reset and keep-alive). Steam never writes it; if the firmware honours it over BLE, everything
  including the slide pulses gets stronger and the two knobs above become unnecessary.

The link logs its configuration at setup (`haptics: 0x82 gain boost +6 dB (ceiling +6 dB), 0x81
pulse on-time x2.0, master gain setting 76=+6 dB`) and the 10 s summary counts the rewritten
reports (`boosted x52`). Suggested order on the headset: master gain +12 alone (if it works,
done); otherwise boost +6 with pulse 2x, then adjust each to taste.

### After 20.7.0: a pad move leaves ahead of the button state of the same sample (not tested on hardware)

This is about the links that forward every sample as it arrives: the USB cable, the puck, and
Bluetooth with pad pacing switched off. Bluetooth with pad pacing (the default) is unchanged;
there the worker already sends a state right behind a pad packet (20.6.2).

One controller sample carries the buttons, sticks and triggers and both pads. It used to leave
as the state first and the pad packets after it. The host makes a virtual-controller report of
every packet. When a button, a stick or a trigger changed in the same sample in which a pad
moved or was lifted, the host therefore wrote a report with the new buttons and the old pad
position and, some tens of microseconds later, a second one with the new pad position: the
pad's whole step over a tiny time step. Steam's trackball mode divides the one by the other and
reads a very high speed. (The harness has had the same mechanism on its host model since
20.6.2: "the same state sent just ahead of a step makes that step read N times too fast".)
A stick that is being moved or a trigger that is travelling changes the state on nearly every
sample, so this is not a rare case.

The order within a sample is now the one Nightjar uses (RamazanKara's client in the Rubylight
repository, `AbstractSteamController2026Driver.handleInputPayload`, Rubylight commits
7327a4ca98 and bcd2710919, GPL-3.0-only):

1. the MOVE or UP of each pad that was already touched;
2. the state, when it changed (an unchanged state is still not sent);
3. the DOWN of each pad that is touched for the first time, and only then does the pad count as
   touched, so a link loss in between cannot release a touch the host never saw.

A first touch has no previous position on the host, so it gives no step either way; it stays
behind the state as before. Nothing else changes: the same packets are sent, a resting finger
and an unchanged state are still skipped, and the release on link loss is as it was.

What carries the order to the host: both packet kinds use the controller's own ENet channel,
the vendored ENet sends its queue in the order it was filled (reliable and unreliable alike),
and a Vibepollo host (`src/input.cpp`) joins only neighbouring packets of the same kind in its
input queue, so it does not move a state past a pad packet. One limit remains, only while the
client's send queue is backed up: common-c folds a later state with the same buttons into one
that is still waiting, which may sit ahead of a pad packet queued in between. A pad MOVE is an
unreliable packet as before; one that is lost is replaced by the next.

Harnesses: `test_steam_pad_smoothing.py` (88 checks; the input class without pacing: a button
change with a move, with a lift, with a first touch, a pad-only and a state-only sample, both
pads at once, split pads), `test_steam_usb.py` (113; the same through the cable's 0x42 report
and the puck's timestamped 0x47 frame) and `test_steam_ble.py` (221; a Bluetooth notification
with pad pacing off). No host and no controller were used: whether a pad that read fast on the
cable or the puck reads normally now has to be tried on hardware (trackball mode, a pad swipe
while a stick is held or a trigger is pulled).

### After 20.7.0: input is released when the stream loses focus (not tried on hardware)

Android stops delivering an ordinary gamepad's events to a window that lost focus. The two in-app
Steam Controller drivers (Bluetooth, and the puck or cable) read the controller themselves, so
nothing stopped them: with the game menu, a system dialog, the notification shade or another app
in front, buttons, sticks, pads and gyro kept reaching the host, a button held across the change
stayed held, and the host's rumble kept playing.

`ControllerHandler.setStreamFocus()` now does what the desktop client's
`SteamControllerHost::notifyWindowFocus()` does. It is called from `Game.onWindowFocusChanged()`.

- **Focus lost**, for every controller fed by one of the two drivers: a neutral state, a
  `LI_TOUCH_EVENT_CANCEL_ALL` for touchpad 0 and for touchpad 1, a zero gyro sample when the host
  has gyro enabled (it keeps the last sample alive, so an always-on gyro mapping would keep
  turning), and `rumble(0, 0)` to the driver, the same motors-off the stream end uses. A
  controller the host has not been told about yet gets no packets.
- **While unfocused** the handler drops the drivers' state, touch and motion reports, and does not
  pass the host's rumble or Steam haptic reports on to them. Battery, firmware attributes and the
  host's settings writes still pass. The check sits under the same lock as the reports, so a
  report already being sent finishes before the neutral state and none can land behind it.
- **Focus back**: the handler asks each driver to replay (`requestInputReplay()`, a flag, like the
  desktop's `requestInputReset()`). The driver's next state report forgets what it last sent and
  so resends the state and a DOWN for every finger resting on a pad, whether it was held across
  the change or put down meanwhile. The motion sample goes out with every report anyway.

What counts as focus: the stream window's own focus, or the external display control activity's
while the stream is driven from there (that activity holds the focus and forwards its input to
the stream, so the stream window itself is unfocused for the whole session). On the Android XR
stereo screen (`StreamContainer.isXrStereoInUse()`, from the request for Full Space on) the
stream always counts as focused: the app window is hidden there by default and what its focus
does in that mode has not been established on a headset (docs/XR_STEREO.md), so in that mode
the drivers behave as before this change, the game menu included. The app has no
"keep controller input in the background" setting, and this change adds none, so a Steam
Controller now also stops in picture-in-picture and in split screen while the other app is
focused, as an ordinary gamepad always did.

Left as it was: ordinary Android gamepads, and the other driver-fed controllers (USB Xbox, Switch
Pro), which have no replay. Rumble is not resumed when focus returns; it restarts with the host's
next rumble update (a replay could buzz for a rumble the host never stopped, which is what the
rumble hold limit exists for). No extra stop is written for the pad haptic reports (0x81 pulses,
0x82 commands, 0x83 to 0x85): what Steam sends there are short effects, and one already written
plays out.

Stopping rumble and haptics on focus loss follows RamazanKara's Nightjar (GPL-3.0-only), which
gates its controller input and pauses rumble while its stream is unfocused.

To check on hardware: hold a button and a pad, open the game menu, and confirm in Steam's
controller test that both release and nothing moves; close the menu with the finger still on the
pad and confirm the pad and the button are back without lifting; rumble stops when the menu opens;
on the Galaxy XR, confirm the flat stream panel keeps focus in normal play (if it does not, the
Steam Controller now goes quiet there, as an ordinary gamepad does; the stereo screen is exempt,
see above). The stream
log has a line for each change: `Steam Controller input released: the stream lost focus` and
`Steam Controller input resumed: the stream has focus again`. Harness:
`tools/regression/test_controller_focus.py`, plus the replay checks in `test_steam_usb.py` and
`test_steam_pad_smoothing.py`.

### 20.6.4: a late packet no longer makes the pad read fast (not yet confirmed on hardware)

Hardware result for 20.6.3 (PR #173, 2026-12-03, the same Galaxy Tab, this time on the local
Wi-Fi): "even better", but the pointer "can still have added acceleration, especially with a
long fast drag". The stream log of that session, four 10 s windows of right-pad swipes:

| | window 1 | window 2 | window 3 | window 4 |
|---|---|---|---|---|
| link interval | 15.2 ms | 15.2 ms | 15.2 ms | 15.0 ms |
| touches | 19 | 23 | 19 | 12 |
| largest step between two samples | 12.6 % of the pad | 15.1 % | 28.9 % | 26.5 % |
| steps sent | 2029 | 1895 | 1937 | 556 |
| late wake-ups (worst) | 30 (3.9 ms) | 41 (3.7 ms) | 36 (4.4 ms) | 16 (3.5 ms) |
| re-syncs after a gap | 35 | 47 | 39 | 17 |

The share of late slots is the same as through the VPN (about 2 in 100). What 20.6.2 and 20.6.3
did with a late slot is the part of the remaining fault that is the client's own:

- A slot that leaves more than 0.8 ms late costs one packet without movement (so that the step
  does not land behind the host's own repeat) and leaves playback 3.3 to 7 ms behind. That
  delay was taken back at 1.25 times the finger's speed, which takes about 15 to 30 ms. With about two
  late slots per touch, the pad read a quarter too fast for roughly a fifth of the time, and a
  trackball released in such a stretch kept that speed. A long fast drag has more late slots in
  it and more speed to exaggerate.
- While playback was behind, the last step of a path was whatever was left: the report just
  before a release read anything from nothing to 1.25 times the finger's speed.
- Two samples the link delivered together after a missed one were taken back at up to 1.23
  times the speed.

The change (client only, `SteamPadSmoother` and the worker in `SteamControllerInput`):

1. A delay is taken back in proportion to its size: each packet carries the travel of the time
   since the previous one, plus that travel times the delay over 80 ms. One late slot (5 ms) is
   6 % faster than the finger and gone after a quarter of a second. Only a delay of 20 ms or
   more is taken back at 1.25 times, so the pad cannot trail without bound.
2. The last two slots of a path are spread to end on it also while playback is behind, and
   behind a packet that restores the timing; each carries its share of what is left.
3. The movement always resumes a full slot behind a packet that restores the timing (it could
   be as little as 1.3 ms when that packet was less than half a slot late).
4. Samples delivered together are taken back an eighth of the excess per sample instead of a
   quarter: 1.1 times the finger's speed at most.
5. The worker sleeps until 1 ms before a slot and watches the clock for the rest, so a wake-up
   that is up to 1 ms late is on time. The late wake-ups in the log fit a tail in which this
   would leave about a third of them; that is an estimate, and the next log shows the count.
   The price is one thread busy for up to 1 ms of every 2.5 ms while a pad moves.

Model figures (20 000 swipes at a 15 ms link, 2 % of slots late as in the log, 2 % of samples
delivered together with the next; the host model of the harness; the network figures are
assumptions, nothing here is measured on a host). "Reads fast" is the mean speed of the host's
reports in the last 25 ms before the release being more than 10 % above the finger's:

| network | 20.6.3 | this change | this change, a third of the late slots |
|---|---|---|---|
| no jitter: swipes that read fast | 11.8 % | 1.6 % | 0.3 % |
| no jitter: swipes with a report above 1.2 times | 30.8 % | 0.3 % | 0.0 % |
| jitter with a mean of 0.2 ms: swipes that read fast | 14.1 % | 5.3 % | 2.9 % |
| jitter with a mean of 0.5 ms: swipes that read fast | 46.8 % | 46.7 % | not run |

The cost: the release reaches the host 2 to 3 ms later on average (8 ms after the lift instead
of 5), because a delay now lasts longer.

What this does not fix, and the last row shows it. Once the packets themselves arrive unevenly
(by half a millisecond on average), the client's own share no longer matters: a step that
arrives late lands behind the host's repeat, and nothing the client sends can prevent that. A
Wi-Fi link that also carries the video stream may well be in that range; the client has no way
to measure how its packets arrive. The hosts on which the same controller is reported to feel
normal (Steam Link, a virtual Steam Deck served every 4 ms) hand Steam their reports on a clock of
their own, as far as their sources show. The matching fix for this host is in its driver: reports on a fixed 4 ms
tick, with the newest pad position in each.

How to check: the same swipe-and-lift test, trackball mode, long fast drags included. The 10 s
pad line now reads `pad pacing on: link interval 15.0 ms (0 state reports late, longest gap
16.1 ms), one packet per 2.5 ms while a pad moves, steps sent left 0 right 380, 12 repeats to
keep the cadence, 2 re-syncs after a gap, 2 late wake-ups (worst 1.6 ms), playback behind 0.4 ms
on average (worst 4.1 ms)`. Fewer late wake-ups than in the table above mean the worker change
works on that device. If the pad still reads fast with few late wake-ups and playback behind by
a millisecond or less, the rest is the arrival of the packets at the host.

Harness: `tools/regression/test_steam_pad_smoothing.py` (78 checks). New cases: one late
wake-up in the middle of a swipe (at most 1.08 times the speed afterwards), a late wake-up at
every point of the last 60 ms before a lift at links of 13, 14 and 15 ms (the last steps stay
whole; the movement resumes a full slot behind the packet that moved nothing), a 40 ms stall
(1.25 times, never more), samples that arrive just before a path ends, and the new figures in
the log line.

### 20.6.3: pad packets are no longer discarded before they are sent (on hardware: better, not solved)

First hardware result for 20.6.2 (PR #173, 2026-12-02, a Galaxy Tab on Wi-Fi 6 reaching the
host through a VPN): "much closer", less added acceleration, still some depending on the
release. The stream log of that session, two 10 s windows of right-pad flicks:

| | window 1 | window 2 |
|---|---|---|
| link interval | 14.9 ms | 14.9 ms |
| touches | 11 | 11 |
| steps sent | 1655 | 1103 |
| late wake-ups (worst) | 20 (3.6 ms) | 14 (5.0 ms) |
| re-syncs after a gap | 21 | 17 |

So the tablet holds the pace: about 99 slots in 100 leave on time, and a late one costs a packet
without movement and a short catch-up, not a jump. The log says nothing about how the packets
arrived; a client cannot see that.

What reading the sending path turned up. A pad MOVE packet is sent as an unreliable ENet packet
(`LiSendControllerTouchEvent2`; only DOWN and UP are reliable). ENet has a throttle for those:
whenever a round trip takes longer than the best mean of the last 5 seconds plus twice the
variance, it discards a share of the unreliable packets it is asked to send, 1 in 32 after one
such round trip and more with each further one (22 % after four), until as many round trips come
back at or below that best. moonlight-common-c never changed ENet's defaults, and a reliable
ping every 100 ms feeds the throttle ten round trips a second. On Wi-Fi and through a VPN round
trips vary all the time, so the client was discarding some of its own pad packets.

Why one missing packet matters at this pace: packets are 2.5 ms apart, so the next one arrives
5 ms after the last. The host has repeated the old position by itself at 4 ms, and the packet
that follows carries two slots of travel 1 ms behind that repeat: five times the finger's speed
in one report. The pacing of 20.6.2 assumed every packet it sent would leave.

The change (client only): the control stream now keeps ENet's throttle fully open on its own
side (`keepUnreliableEnetPackets` in common-c's `ControlStream.c`, applied once the connection
is verified, because ENet compares both sides' throttle settings during the handshake). This
covers every unreliable input packet: controller touchpad, motion, screen touch and pen
movement. These are a few dozen bytes each, so nothing is gained by sending fewer of them.
Reliable packets were never discarded. The host is not changed.

Model figures, all with assumed network numbers and nothing measured on a host. ENet's throttle
rules fed with round trips that vary by a few ms, with an occasional slow one, around a steady
base of 3 ms or 30 ms discard 0.2 to 1.1 % of the unreliable packets; with a 30 ms base that
drifts by 4 ms over tens of seconds (a VPN path) about 10 %. On the host model, packets sent
exactly every 2.5 ms with 1 % of them missing and no jitter: 11 % of swipes have a report above
four times the finger's speed in the 30 ms before the lift. With none missing and jitter with a
mean of 0.2 ms: 0.3 %.

What this does not fix. A packet the network itself loses has the same effect, and so does one
that arrives more than 1.5 ms late against the packet before it. A shorter slot would survive a
single missing packet (two slots of 1.75 ms stay under the host's 4 ms), but on the model it
reads worse with jitter alone (10 % of swipes with a report above twice the speed, against 1 %),
so the slot stays at 2.5 ms until a test on a local network says otherwise.

How to check: the same flick-and-lift test as for 20.6.2, first on the local network, then
remote. The pad line in the log does not change.

Harness: common-c `tests/test_enet_throttle.c` runs ENet's own throttle update on a peer set up
as the control stream leaves it (ENet's defaults discard 700 of 3200 packets after four slow
round trips; the control stream's peer discards none after 1000).

### 20.6.2: pad packet pacing (on hardware: much closer, not solved)

20.6.1 was reported as still throwing the pointer too far when the right pad is flicked in
trackball mode (PR #173, 2026-12-01). The same report says the controller behaves normally when a
host presents it through a virtual device that reports on a fixed 4 ms period, and throws on a
host that uses the report scheme of this fork's host driver. That points at the timing of the
reports, not at the positions in them.

What the host does: every pad packet and every button or stick packet becomes a state report the
moment it arrives, stamped with the arrival time, and 4 ms after the last report the host repeats
the state by itself. Steam reads a pad's speed from the change between two reports over the time
between them. A pad step that arrives a fraction of a millisecond after any other report is a
whole step over almost no time. Not measured inside Steam; inferred from the comparison above and
from the report timing. Three things in 20.6.1 put a step there:

- Steps were 3 to 3.5 ms apart, half a millisecond ahead of the host's repeat. A packet that
  arrived a little late came just behind that repeat.
- Buttons and sticks were sent as they arrived. With a stick moving, a report of its own landed
  just ahead of a pad step on every sample.
- A worker that woke late sent what it had missed in one step.

`SteamPadSmoother` was rewritten around the time between packets (client only, the host is not
changed):

- The change between two samples is still played back over the following interval. Each packet
  now carries the position on that path for the time that really passed since the previous
  packet, so travel over time is the finger's speed whatever the spacing turned out to be.
- While a pad moves one pad packet leaves every 2.5 ms. The last two of a path are spread (1.4 to
  2.9 ms) so that one falls on its end and the last step before a release is a whole one.
- After 3.3 ms without a pad packet (a touched pad at rest, a late sample, a held-up worker) the
  next packet repeats the position the host already has, and movement resumes one slot behind it.
  What was missed is caught up at 1.25 times the real pace, never in one step. A touched pad that
  has not changed for 40 ms sends nothing; the host repeats on its own then.
- While pad packets are flowing, button and stick states are queued and leave right behind a pad
  packet (`SteamControllerInput.reportInput`). A report without pad movement behind a step costs
  nothing; ahead of a step it shortens the time that step is measured over.
- A device that is late for slot after slot gets two packets to restore the timing and then
  sends movement as it comes, so the pad cannot stop following.
- Two samples the link delivers together (one was missed) are played one after the other, and
  the delay is taken back at no more than 1.2 times the pace.

Cost: pad positions reach the host about one Bluetooth interval later, as in 20.6.1. Buttons,
sticks and triggers wait up to 3.3 ms while a pad is touched and moving (not otherwise). Motion is
not delayed. About 400 pad packets per second while a pad moves (20.6.1: about 330). The USB
cable and the puck are not touched.

What this does not fix. The client decides when a packet leaves, not when it arrives. A packet the
network delays by more than about a millisecond against its neighbours is read too fast or too
slow, and two packets delivered together still make the second read as a flick. With both pads
moving at once each pad's travel arrives in every other report. The complete remedy remains the
host building its reports on a fixed tick.

Model figures (the harness's host model, 2000 swipes on a 15 ms link, half with a stick moving,
a worker that wakes up to 0.3 ms late and 1 to 4 ms late once in a hundred; the network figures
are assumptions, not measurements). Share of swipes with a report above twice the finger's top
speed in the 30 ms before the lift:

| Network | samples as they arrive | 20.6.1 | 20.6.2 |
|---|---|---|---|
| no jitter | 99.6 % | 42.5 % | 0.0 % |
| jitter with a mean of 0.2 ms | 99.6 % | 42.2 % | 0.6 % |
| jitter with a mean of 0.5 ms, 2 % of packets 2 to 6 ms late | 99.0 % | 68.7 % | 44.3 % |

Slots from 2 to 3 ms were compared on the same model; 2.5 ms gave the fewest fast reports
(2 ms: 3.4 % and 67 % in the two jitter rows).

How to check on hardware, with the right pad as a mouse and trackball mode on:

1. Setting on (default): flick and lift, with and without a stick held over. The pointer should
   coast as it does with the controller connected to the PC.
2. The 10 s pad line ends with `pad pacing on: link interval 15.0 ms, one packet per 2.5 ms while
   a pad moves, steps sent left 0 right 380, 12 repeats to keep the cadence, 2 re-syncs after a
   gap, 0 late wake-ups (worst 0.0 ms)`. Many late wake-ups, or a worst value of several
   milliseconds, mean the device does not hold the pace.
3. If it still throws with few late wake-ups, the remaining cause is on the way to the host or in
   it; send the stream log with the pad lines.

Harness: `tools/regression/test_steam_pad_smoothing.py` (67 checks). The planner runs in virtual
time against a model of the host (a report per packet, a repeat 4.3 ms after the last report) and
the checks read each report's travel over the time since the previous one: a steady swipe, a
late worker, a 12 ms stall, a worker that is always late, rest and resume, a late sample, two
samples delivered together, buttons on every sample, a backlog, re-touch, two pads. Then the
production input class with its worker: order of pad events, button states in order and behind a
pad packet, link loss with a state waiting, the announcement path, the log line.

### 20.6.1: Bluetooth pad re-timing (not yet confirmed on hardware)

Two reports describe the same thing: a pad used as a mouse over Bluetooth feels accelerated
(20.5.3, sensitivity at its minimum, acceleration off), and with Steam's trackball mode on the
pointer "shoots across the screen" when the finger lifts, while the same controller behaves on
Steam Link and on the PC itself (issue #170). No client setting sends the pads twice or scales
them: the in-app driver is the only path the pads take (`gamepadTouchpadAsMouse` and mouse
emulation act on Android input devices and on sticks), each changed sample is sent once, and the
scale chain is 1:1 (fork.125 section below).

What does differ over Bluetooth is the cadence, and what the host makes of it:

- The wired controller reports every 4 ms. Over Bluetooth LE one state arrives per connection
  interval, 11 to 15 ms on Android (a PC's own Bluetooth link gets 7.5 ms).
- The host's virtual controller is the wired one. Its driver (libvirtualgamepad `driver.cpp`)
  submits a report as soon as a pad MOVE arrives and otherwise repeats the last state 4 ms
  after the previous report. Steam therefore reads the pad standing still for three reports and
  then jumping by a whole interval's travel in a report that follows the last repeat by about
  3 ms.
- Everything Steam derives from the change per report is then computed from steps several times
  larger than the same swipe gives on a cable: the speed a trackball keeps on release, Steam's own
  pad acceleration, and the size of each mouse move that Windows' pointer ballistics act on.
  The distance of a plain drag is not affected, which matches "turn trackball mode off and it is
  normal".

(Replaced by the pacing in the section above; this is what 20.6.1 shipped.)

*Even out Bluetooth trackpad motion* (`checkbox_steam_controller_pad_smoothing`, on by default,
Bluetooth only) re-times the pads on the client. `SteamPadSmoother` plays the change between two
samples back over the following interval in equal steps at most 3.5 ms apart (15 ms: five steps
of 3 ms; 11.25 ms: four; 7.5 ms: three), so every report the host builds carries a new position
and its 4 ms repeat does not fire in between. The DOWN goes out at once, the UP follows the last
step at the same pace, a sample that arrives early keeps the pace, a late one starts at once, and
a backlog of more than one interval is skipped rather than played. A link that already delivers
every 6 ms or faster is passed through. The interval is measured from the state reports' arrival.

Cost: pad positions reach the host just under one Bluetooth interval later (about 12 ms at 15 ms).
Buttons, sticks, triggers and motion are not delayed. The USB cable and the puck are not touched.

What this does not fix: network jitter can still bunch two steps together before the host sees
them. The complete remedy is the host driver building its reports on a fixed 4 ms tick with the
pad interpolated there; this setting is what a client can do against the hosts that exist.

How to check on hardware, with the right pad as a mouse and trackball mode on:

1. Setting on (default): swipe and lift. The pointer should coast as it does with the controller
   connected to the PC. The 10 s pad line now ends with `pad re-timing on: link interval 15.0 ms,
   5 steps per sample, moves forwarded to the host left 0 right 412`.
2. Setting off, same swipes: the earlier behaviour, for comparison.
3. If on and off feel the same, the cadence is not the cause; send the stream log with the pad
   lines either way.

Harness: `tools/regression/test_steam_pad_smoothing.py` (43 checks): the plan in virtual time
(step count and pace per interval, early and late samples, backlog, release, re-touch, late
worker, two pads) and the production input class with its worker (order, one DOWN and one UP,
link loss in mid-segment, the announcement path, the log line).

### 20.5.4: pad and pointer-source diagnostics for the "right pad too fast" report

The right pad still felt too fast on a 20.5.3 stream with the host's trackpad sensitivity at its
minimum, acceleration off and gyro off (recording of 2026-11-04). The host pointer in that
recording moves smoothly within each swipe (bell-shaped speed, no back-and-forth steps, no
jumps), so two sources moving the pointer in turn is not what it shows; what it cannot show is
whether a second source moves it in the same direction, or whether each pad step is simply
large. Two log lines now separate those:

- `Pointer motion forwarded to the host from '<name>' (vid:pid, sources 0x..) as <path>; event
  source 0x.., tool N; Steam Controller driver link: BLE true/false, USB true/false`, once per
  input device whose motion `Game` forwards, on the relative-delta, absolute-position, drawn-cursor
  and legacy-touchpad paths. With the controller on the in-app driver, no such line should name
  the controller; one that does carries the ids the fork.125 filter did not expect. A line naming
  anything else (a headset's gaze pointer, a cover touchpad) is a second pointer source of its own.
- `Steam Controller BLE: pads over 10.0 s: 650 state reports (65/s); left pad: untouched; right
  pad: 2 down, 2 up, 180 moves sent (18/s), 0 unchanged skipped, step mean 412 max 2100 raw
  (0.6% / 3.2% of the pad), path 1.13 pad widths`, every 10 s in which a pad was touched. The
  state-report rate is the link's cadence (a BLE connection interval of about 15 ms gives 60-70/s,
  the wired unit 250/s). The host writes each MOVE's absolute position into the next virtual
  controller report and Steam turns the change between reports into one mouse move, so the step
  per MOVE is what Steam's sensitivity and then Windows' pointer ballistics ("Enhance pointer
  precision", on by default) act on. At the same finger speed a 15 ms cadence makes every step
  3-4 times the wired unit's, and Windows' curve is strongly superlinear (measured for the drawn
  cursor: 8 units move the pointer 22 px, 32 units 182 px), so the stream's pointer runs faster
  than the same controller on a cable even with every scale in the chain at 1:1. `down`/`up`
  counts far above the number of real touches mean the touch bit flaps and Steam sees new
  contacts instead of motion.

What to try against the second line: "Enhance pointer precision" off on the host (Settings >
Bluetooth & devices > Mouse > Additional mouse settings > Pointer Options) makes the pointer
speed independent of the step size; if that alone fixes the feel, the remedy belongs in the host
driver (interpolating the pad between stream updates at the 4 ms report cadence) rather than in
Steam's sensitivity.

### fork.125: the controller's own keyboard/mouse is dropped while the driver owns it

A user streaming with the controller on Bluetooth LE reported the right pad moving the host
pointer "way too fast", as if mouse acceleration were on. The pad coordinates themselves
travel unchanged: the client sends `raw / 65536 + 0.5`, the host scales that to 0..65535 and
the virtual controller's driver subtracts 32768 back to the same int16 the pad reported, and
Steam Input on the host does all pad-to-mouse conversion, so no scale in the chain can make
the pointer faster. What can is a second mouse: Android pairs the controller as the keyboard
and mouse that the firmware's lizard mode emulates, the right pad moves the device's pointer
whenever that mode is on, and the stream forwards every mouse device's deltas to the host.
The host then adds the forwarded pointer motion to Steam Input's own trackpad mouse. The
firmware re-arms lizard mode over Bluetooth LE between the driver's one-second keep-alives
(the reason the keep-alive exists), and Steam and SDL repeat their lizard-off write every 3 s
for the same reason, so the leak is intermittent and reads as acceleration.

Two changes:

- `Game` drops key and motion events whose `InputDevice` is the controller's own HID half while
  the in-app driver owns the controller: Valve vendor `0x28DE` with product `0x1303` while the
  BLE driver has a set-up link, `0x1302`/`0x1304` while the USB driver service is bound, or (a Bluetooth HID
  device without a PnP ID reports vendor 0) a device name the BLE manager would pair on. The
  first such event per device logs a warning naming the device, its ids and sources, and every
  500 dropped events an info line gives the running count, so a log shows whether lizard mode
  came back during the stream. Without the driver nothing is dropped: the controller stays a
  keyboard/mouse for the stream, as before.
- The BLE keep-alive sends `0x81` (CLEAR_DIGITAL_MAPPINGS) ahead of the settings triple each
  second, so a re-armed lizard mode loses its keyboard mappings again as well. The write queue
  keeps at most one waiting keep-alive of each kind, as it already did for the settings write.

Not yet confirmed on hardware: the warning line above is what a stream log should show on a
device where the pointer ran away. If it never appears while the pad still feels too fast, the
cause is elsewhere (the host's Steam layout, or Steam running on a client PC).

### fork.124: feedback drained before stream shutdown (ChatGPT audit 62)

- The six host feedback handlers (rumble, trigger rumble, Steam haptic, Steam settings, motion
  rate, LED) are serialized on the controller handler, and stop() takes that monitor once after
  setting the stopped flag and releasing the controller lock. A callback that passed its stopped
  check before stop() can no longer restart a motor or re-register a sensor on a retired context.
  The BLE driver's feedback entry points post to their own thread, so no new lock order arises.

### fork.123: USB attributes survive a session replay (ChatGPT audit 61)

- Starting a new stream while a cable or puck controller is already connected replays the
  controller to the new session; that replay reset wiped the cached firmware attributes while the
  one-query-per-link flag stayed set, so every session after the first sent no attributes and
  Steam's update notice came back. The cache is now cleared only on USB connect and disconnect;
  the BLE driver already clears its own on link loss.

### fork.122: retired-link attribute callbacks (ChatGPT audit 60)

- ControllerHandler now drops an attribute callback whose object is no longer the driver's
  current cached reading. The BLE driver announces outside its lifetime lock (fork.121), so an
  announcement delayed across a disconnect and reconnect could otherwise reach the replacement
  controller's host slot with the retired unit's firmware and serial. The check reads the volatile
  cache and takes no driver lock, so the fork.121 lock order is unchanged.

### fork.121: attribute delivery fixes (ChatGPT audit 59 + lock order)

- Wired and puck slots announce before their attribute queries finish; the USB driver service
  did not forward the late attribute callback to the stream listener, so the host never got the
  values the log line showed. It forwards now, like battery and touch events.
- A transient failure of the first settings write no longer skips the attribute queries for the
  whole connection: the first successful keep-alive runs them once per slot generation.
- A BLE link whose command characteristic lacks `PROPERTY_READ` skips the optional queries instead
  of retrying a read Android rejects locally until the watchdog recycled a working link.
- The final BLE reply caches the attributes while the link still holds its lifetime lock, so a
  concurrent link loss cannot be undone by a late completion. The listener callout happens after
  the lock is released: ControllerHandler's controller lock already orders before the driver's
  lock on the removal path (`destroy()` -> `rumble(0, 0)`), so calling the listener under the
  driver lock could deadlock a disconnect that coincides with the last attribute read.

### fork.120: the real controller's firmware attributes reach the host

Steam on the host showed "controller firmware update available" for the streamed controller. The
host's virtual Steam Controller (libvirtualgamepad `steam_controller` profile) answers Steam's
`GET_ATTRIBUTES_VALUES` (0x83) and `GET_DEVICE_INFO` (0xF2 sub 0) with constants captured from one wired
unit on 2026-10-05 (firmware build 0x6A4D85E3 = 2026-07-07 23:04 UTC, build id placeholder), so Steam
judged that unit's firmware, not yours, and nothing forwarded the real values.

- Each transport now reads the real unit's attributes once per link, after its setup writes, the way
  Steam asks for them: `83 00` (firmware/bootloader build time, board revision, capabilities; a puck
  may add radio tag 5 / dongle tag 8), `F2 01 00` (the 12-character build id), `AE 15 01` and
  `AE 15 00` (unit and board serial). Over the cable and the puck: SET_REPORT of the command on
  feature report 1 (wValue 0x0301, wIndex = the slot's interface, 64 bytes `01 <type> <len> ...`),
  then GET_REPORT of the same report for the reply (`01 <type> <len> payload`); over the puck the
  exchange reaches the paired controller. Over Bluetooth: the command is written to the feature
  characteristic 0x100f6c34 with a response and the reply is read back from the same characteristic,
  both through the serialized write queue (a read holds the write slot and the write watchdog like a
  write), 750 ms after setup so the settings writes and the battery read go first. The firmware answers
  these three over BLE (0x8F and 0xEA are the ones it refuses with status 4). A refused command, an
  unusable reply or a failed read only leaves that query's fields out of the valid mask.
- The arrival event advertises `LI_CCAP_STEAM_ATTRIBUTES` (0x4000) on all three transports, and a new
  packet (`LiSendSteamControllerAttributesEvent`, magic 0x55000008, 84 bytes; moonlight-common-c
  pyrowave #59) follows the arrival on the same reliable channel with the transport (usb/ble/puck), the
  valid mask, the six u32 values and the three strings (15 printable ASCII characters at most). When the
  read finishes after the controller was announced, the packet is sent then; the host applies a late
  packet. A link loss or a puck slot change forgets the attributes and the next link reads again.
  Stock hosts ignore the packet; nothing else in the arrival changes.
- Stream log, once per link: `Steam Controller <transport>: firmware build 2026-07-07 23:04Z
  (0x6a4d85e3), bootloader 2025-09-23 ..., board rev 74, capabilities 0x0, build id 26e1f7ef1955, serial
  FXA... (board MXA...), radio fw n/a, dongle fw n/a`, followed by the warning below; a unit that answers
  nothing logs `no firmware attributes read (the host keeps its defaults)` and sends nothing. Whether the
  puck's receiver adds the dongle firmware build time (tag 8) to the 0x83 reply is not known from the
  wired capture; the log line shows it.
- The Steam Controller driver option's help text describes the pass-through and carries the warning.

**NEVER start a controller firmware update from Steam while streaming. The update would target the virtual controller on the host, not the real controller; it cannot succeed and may leave Steam confused. Update firmware with the controller connected directly to a PC running Steam.**

Harnesses: `test_steam_usb.py` 78 -> 89 checks (the four queries and their GET_REPORTs on the slot's
interface after the settings write, the decoded values of the real unit's replies, transport puck vs.
usb, a partial answer, a silent unit, the kept/forgotten attributes across a wireless drop, the log
line and the warning); `test_steam_ble.py` 190 -> 212 checks (the scheduled query, four write/read
pairs through the queue with a response, the decoded values, the battery read's own path, link loss,
a refused command, an unusable reply, a failed read and a stack-refused read retried like a write,
partial results). versionCode 177.

### fork.119: wired IMU, the firmware watchdog, and IMU diagnostics

Field finding (Galaxy XR, 2026 Steam Controller, fork.117): the gyro follows the glyph on Steam's
controller test page over Bluetooth and over the puck, but not with the controller on the headset's
USB cable (PID 0x1302, 0x42 reports, `Steam Controller USB slot 0`). What the captures and the
host-side driver reference rule out, and what they leave:

- Report layout: the six IMU words sit at the same offsets in the wired 0x42 report, the 0x45 frame
  and the timestamped 0x47 frame (libvirtualgamepad `sc26_usb.h`: accel at 34, gyro at 40 of the
  report with its id; 0x47 shortens the IMU timestamp in front of them, not the block). The harness
  now feeds a 0x42, a 0x47 and a 0x45 with the same words and asserts identical gyro/accel vectors.
- Axis frame and scale: the real unit's USB capture with Steam (libvirtualgamepad
  `captures/sc26-steam-interrupt.tsv`, 29 953 reports at 4.00 ms) fitted against the accelerometer
  derivative (`da/dt = -w x a`) gives an identity, right-handed gyro frame (corr 0.73/0.80 on X/Y;
  Z barely rotated), 1 g on +Z at rest, and the integrated gyro matches the gravity tilt between
  quasi-static moments with a median ratio of 1.03 at 2000 deg/s full scale. The direct-BLE capture
  (`run2_input.tsv`, 7.50 ms notifications, 3 845 frames with a live IMU block) gives the same frame
  (0.52/0.46/0.42) and the same rest vector. The client's x, z, -y mapping is therefore right for both
  paths, and the words that reach the host over the cable are the ones a wired unit gives Steam.
- Link setup: the USB path writes the IMU mode Steam writes (48 = 0x18) with Steam's SET_REPORT
  framing (wValue 0x0301, wIndex = interface, 64 bytes starting `01 87`). The one write that
  differs from both Steam's USB session and the BLE link is 71, `STEAM_WATCHDOG_ENABLE`: the USB
  transport armed it (1) with a 1 s keep-alive, Steam never writes it (the unit's
  GET_SETTINGS_DEFAULTS answer has it at 0) and the BLE link disables it. A firmware watchdog that
  waits for Steam's own heartbeat (Steam re-writes lizard-off every 3 s and polls the attributes)
  and never sees it reverts the unit's settings, which turns the IMU mode off: the IMU words freeze
  until the next keep-alive re-arms them, which is a gyro that does not follow the glyph. The puck
  receives the same write, but its receiver keeps its own radio traffic to the controller, so the
  cable-connected unit is the one path where this would show.
- Change: the USB transport no longer arms the watchdog (71 = 0 while active and at stop; the stop
  path still restores lizard mode and turns the IMU off). The other triples are unchanged.
  **Hardware confirmation on the wired path is required**; the diagnostics below exist for that.
- Diagnostics: every 10 s while motion is enabled each transport logs
  `Steam Controller <transport>: IMU (raw, <report 0x42 | 0x45/0x47 notification>): accel ... gyro ...`
  with the last six raw words, the mapped vectors, how many reports arrived in the window, how many
  repeated the previous IMU words, and the peak |gyro|. The USB transport logs
  `link settings (feature report 1, interface N): lizard mode 0, IMU mode 0x18, Steam watchdog 0 ->
  accepted|write failed` once per connect and whenever the result changes.
- What to check on the headset with the controller on the cable, Steam's test page open:
  1. the gyro now follows the glyph as over Bluetooth;
  2. the stream log shows the `link settings ... accepted` line for `USB slot 0`;
  3. while moving the controller, the `IMU (raw, report 0x42)` lines show about 2 500 reports per
     window with a small "repeated" count and a peak |gyro| that tracks the motion. A large repeated
     count while the controller is moving means the IMU words are freezing (the firmware dropped the
     IMU mode): the watchdog was not the cause, and the raw words in those lines are the next lead;
  4. the same lines over the puck (`report 0x45` or `0x47`) and over Bluetooth, for the report rate
     and the words at rest (about `0 0 16384` on the accelerometer), to compare the three paths.

### fork.118: settings survive haptic bursts on the BLE write queue

- SteamControllerBle keeps a separate 16-deep budget for host settings commands inside the 32-write queue: ordinary haptics can no longer evict a 0x87 chunk, the 0x8E reset, or the link-setup restore that follows it; motor stops stay protected too; only a settings flood evicts older settings. jlobue10/moonlight-android #147 (ChatGPT audit 58).
- common-c pyrowave: an ordinary haptic event arriving at total callback-queue capacity is refused instead of displacing a reserved settings chunk (jlobue10/moonlight-common-c #58). versionCode 175.

### fork.117: upstream syncs (common-c RTSP parser rework, trackpad history)

- common-c pyrowave now carries upstream moonlight-stream `aeba988e0` (line-based RTSP parser rework: bounded end-of-message check, strtol-validated status/CSeq, case-insensitive headers, whitespace trimming) with the fork's guards re-applied on top: status codes outside 100..999 are malformed (C16-01) and `insertOption()` keeps its bool duplicate-header contract (C14-01). jlobue10/moonlight-common-c #57.
- moonlight-noir merged ClassicOldSong master `6c572009` (six 2024 trackpad commits). Every one was already in the fork by patch id, so the merge is history-only: the app tree is unchanged. jlobue10/moonlight-android #144.
- No client source changes; this release exists so the RTSP parser change ships. versionCode 174.

### fork.116: setup-time touches, write refusals, duplicate setup, and the settings queue

Seven fixes from an audit of fork.115, one of them in moonlight-common-c (pyrowave); none
changes what a working link sends.

- A finger on a pad during setup reached the host as a pointer it never saw go down. The state
  characteristic is subscribed first, so 250 Hz reports arrive before the controller is
  announced; the touch sent a DOWN to a listener with no context for the controller (dropped),
  and after the announcement the host got MOVEs (or nothing, after the dedupe) until the thumb
  lifted. `onReady` now forgets the pad state as it announces, without an UP (the host never
  saw the DOWN), so the next report sends a DOWN.
- An ATT refusal (status 1..0x7F) of a feature command, which the firmware answers with status
  4 for a message it does not know, was handled as a stack refusing a write request (the command
  characteristic offers write-without-response too): the link switched to write-without-response
  for good and re-queued the refused command, so every later settings write went without
  response and firmware refusals became invisible. The switch is now reserved for stack/link
  codes (0x80 and up, 133 among them); a peer refusal of a feature command drops that command
  and keeps the write type.
- The output-report framing ladder is gone. A refused id-less output report was retried with
  its report id, which fork.112 showed the firmware accepts and silently ignores, so one
  transient refusal silenced that report id for the rest of the link while `written` kept
  counting. A refusal is now retried once, id-less again and with a response, after the 50 ms
  write-retry delay; a second refusal within 2 s drops the report, and the framing stays id-less
  (never the id, never the feature forms, which the firmware refuses). The 10 s summary ends
  with each offered report's verdict for the link (`id-less framing: 0x80 accepted, 0x81
  refused x2, 0x82 not written`), so a silent link can be told from a refusing one.
- `onReady` ran again on a late or duplicate descriptor-write completion (`subscribeNext` finds
  nothing left): the keep-alive was re-armed, the reconnect budget reset, the setup commands
  re-queued and a second haptic self-test schedule interleaved with the first. Only the
  announcement was guarded; now the whole setup runs once per link.
- The host's haptic, settings, rumble and trigger-rumble packets were matched to a driver-fed
  controller by number alone. A fresh context is controller 0 until its first input assigns a
  number, so packets for a real controller 0 could be written to an unassigned Steam Controller.
  The USB-context loops now also require the number to be assigned (the input-device loops keep
  upstream's behaviour).
- The launch/resume and serverinfo failure lines (fork.115) appended the exception, and a 404 is
  a `FileNotFoundException` whose message is the whole URL, with the session key (`rikey`), its
  id and the unique id. The lines now name the exception class and the HTTP status only.
- common-c: a settings chunk was an ordinary event in the control callback queue, and more than
  32 haptic events queued behind it displaced it, so a burst of slide pulses while a 20-triple
  write waited dropped a chunk and the controller applied a partial write. Settings chunks now
  have their own bound (16) and are never displaced for a haptic event; a haptic burst evicts
  only haptic events. `tests/test_steam_settings.c` covers the burst over one chunk and over a
  chunked write, and the settings bound itself.

The harness grows from 171 to 183 checks: the DOWN after the announcement, the dropped feature
command, the id-less retry and drop with the summary verdicts, and the duplicate descriptor-write
completion.

### fork.115: launch logging, the feature-report command mask, and the self-test across a drop

Three fixes from an audit of fork.114, none of them changing what a working link sends.

- A launch that hangs was not visible in the stream log: this morning's log was silent for 23 s
  between `Surface is available, starting connection...` and the user giving up, because the
  launch and resume requests run without a read timeout and nothing was logged until they
  returned. The start path now logs the serverinfo request and the launch or resume request
  when it is sent (host address, app name and id) and again when it returns or fails, with the
  elapsed milliseconds. The requests themselves are unchanged, still with no read timeout.
- `triggerHaptic`, which rewrites a host's `0x82` command into the `ID_TRIGGER_HAPTIC_CMD`
  feature message when the output characteristic is missing, still assumed side 1 = left,
  which fork.114 corrected elsewhere. It now takes the pad from `isLeftPad()`, the measured mapping
  from fork.114: side 0 is the left pad (mask `0x01`), side 1 the right pad (`0x02`), anything
  else both. The mask's own bit assignment (bit 0 = left) is the existing assumption and has
  not been measured. This path is only taken when the output characteristic is missing or
  refuses the write.
- The haptic self-test's reports survived a link loss: `onLinkLost` removed every other
  callback but left the pending self-test runnables on the handler, and the next link's
  `onReady` scheduled a fresh set, so a drop and reconnect during the test played two
  interleaved schedules. Each report now carries the link it was scheduled for and does
  nothing if a different link is up when it runs, and `onLinkLost` removes the pending ones.
  `stop()` is unchanged.

The harness covers the mask for both sides and the schedule across a simulated drop and
reconnect: the lost link's reports write nothing to the replacement, which gets its own 18.

### fork.114: the side byte differs between the pulse and the command report

Measured on the author's controller on 2026-10-15, over USB (HID output reports through the
vendor collection) and over Bluetooth (writes to the same Valve-service characteristics this
client uses, captured with USBPcap on the PC's Bluetooth radio): a `0x81` pulse with side 0
lands on the right pad and side 1 on the left, as the client assumed, but a `0x82` command with
side 0 lands on the **left** pad and side 1 on the **right**. Every level was felt on both
transports, including the -14 dB click Steam sends in Big Picture, so neither the firmware's
BLE path nor these characteristics are where the stream's weak slide haptics come from.

Re-read with the right mapping, stream_24 shows the right pad received Steam's tick commands
(`82 01 01 00`) at under 2 per second, where Steam on a direct connection with the right pad as
a mouse sends 15 to 60 ticks per second on the same controller (both transports); the left pad
received the -14 dB clicks. What differs is how many commands Steam generates, which depends on
the active layout and on the pad input reaching it, and the per-pad counts below are what to
compare against those direct rates on the next stream run.

- The 10 s summary's per-pad counts (`host 0x82 x55 (L 37 R 18)`) now use the right numbering
  for each report; before fork.114 the 0x82 counts were labelled the wrong way round.
- The self-test addresses the right pad first for the commands as well as the pulses
  (`82 01 ..` then `82 00 ..`; `81 00 ..` then `81 01 ..`); fork.113 played its clicks and ticks
  on the opposite pad from its pulses.

**Resolved (stream_26, fork.114, boost 0).** On the host's desktop, with the right pad as a
mouse, Steam sends the streamed controller the same dense tick texture it sends a directly
connected one (`82 01 01 f7` at about 48 per second: `0x82 x475 (L 38 R 437)` then
`x567 (L 85 R 482)` per 10 s, all written, none evicted), and it feels as expected. The haptic
pipeline is at parity end to end, and the boost, pulse-scale and master-gain preferences are
no longer needed for slides (they stay, default off).

**Do not judge slide haptics on Big Picture's controller test page.** Every earlier "no slide
haptics" run (stream_23, 24, 25) was taken there. Steam puts a wired, and therefore also the
virtual, controller into a raw test mode on that page and sends no slide haptics for it (a
cable on the author's PC produced nothing for a right-pad slide there either). A controller
connected directly over Bluetooth keeps its desktop mouse ticks on that page only because one
of Steam's mode messages fails over Bluetooth (ATT error 4 in the capture), which made the
direct connection look like the reference when it was a side effect. Compare slide haptics on
the desktop or in a game layout with a mouse on the trackpad.

### fork.113: haptic self-test and per-side counts

fork.112 on the headset (stream_23, boost +6 dB, pulses 2x): "right pad has no haptic feedback
while scrolling most, if not all the time; left has it, but it feels incorrect". Across every
stream log so far Steam's tick commands (`82 <side> 01 ..`) have only ever gone to side 1 and its
click commands (`82 <side> 02 ..`) only to side 0, with the 400 µs pulses on both sides, side 1
dominant. The firmware numbers the sides 1 = left, 0 = right (hid-steam swaps its pad ids for
this report). The input path is not the cause: the client puts the left pad in the left half of
the single touchpad and the right pad in the right half, and the host maps the halves back the
same way (`vhf_gamepad.cpp`), which Steam's own controller test confirmed for both pads.

So the open question is whether the controller renders side 0 at all over BLE, and fork.113
makes that answerable without Steam in the loop:

- **Bluetooth haptic self-test at connect** (`checkbox_steam_controller_haptic_self_test`, off by
  default): 1.5 s after link setup the client writes, to the output characteristics exactly as a
  host report would go, right pad (side 0) then left (side 1): three click commands, then three
  tick commands, then three 2 ms pulses, 300 ms apart, the commands at the +6 dB ceiling. Boost
  and pulse scale do not apply. The log announces the schedule and the 10 s summary shows the
  writes (`written 0x82 x12`). What to note: which pad moves for each group. If the right pad
  stays silent for its own clicks and ticks, the firmware does not drive that pad from these
  reports over BLE (or the side numbering differs on this transport) and the next experiment is
  the side byte itself; if both pads respond, the firmware is fine and the difference is in what
  Steam sends for the right pad through the stream (rate or type), which the per-side counts
  below then show.
- The 10 s summary counts the host's 0x81 and 0x82 reports per side: `host 0x81 x23 (L 20 R 3),
  0x82 x52 (L 0 R 52)`. Scroll one pad at a time for a whole 10 s window and the line says
  whether Steam sent that pad anything.
- The 10 s stick/extents line adds `pad touch L yes/no R yes/no`, so a pad the controller never
  reported touched is visible too.

### fork.100: connection-attempt races and small MTUs

An audit of the driver (round 42) found three lifecycle gaps, none of them seen on the Galaxy
XR so far:

1. A connection result delivered on the stack's binder thread before `connectGatt()` returned
   was dropped (the handle was not published yet), and the dead handle was then stored as a
   live link: nothing armed a watchdog, no reconnect was scheduled, and the manager refuses to
   restart a driver whose link looks up, so the controller stayed silently unavailable for the
   stream. The driver now keeps such an early result and acts on it once `connectGatt()`
   returns (`the connection attempt failed before connectGatt returned` retires it; an early
   CONNECTED goes on to negotiate), and a 40 s connect watchdog recycles an attempt that never
   reports anything (`no connection result within 40000 ms; recycling the link`).
2. Two retirements of one link (a DISCONNECTED on the binder thread and a watchdog on the
   driver thread) could both run and spend two reconnect attempts. Retirement is now atomic:
   the second caller finds the handle already gone.
3. An MTU that stayed at 23 was only warned about; the link was announced to the host and
   every 45-byte state report then arrived truncated. The driver asks once more
   (`MTU 23 is too small for state reports; asking again`) and recycles a link that stays too
   small (`MTU 23 stayed too small for state reports; recycling the link`) instead of
   announcing a controller that never produces input.

If input still fails, include the app build, controller firmware, Android device/version and
logcat spanning stream start, several button presses, and stream stop. For example:
`adb logcat -d -v threadtime > moonlight-bluetooth.txt`.
