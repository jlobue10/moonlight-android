# Artemis Android

Previously named Moonlight Noir

An open source client for [Apollo](https://github.com/ClassicOldSong/Apollo)/[Sunshine](https://github.com/LizardByte/Sunshine).

Artemis Android will allow you to stream your collection of games from your Windows PC to your Android device,
whether in your own home or over the internet.

Artemis is currently the best fork of Moonlight with loads of optimizations for office usage.

A more seamless experience with virtual display will be Artemis paired with [Apollo](https://github.com/ClassicOldSong/Apollo).

# About this fork

This fork ([jlobue10/moonlight-android](https://github.com/jlobue10/moonlight-android)) adds the following on top of Artemis. The Steam Controller and PyroWave features **need a host that supports them**; against any other host the app behaves like stock Artemis.

- **Steam Controller 2026 support.** The controller connects to the Android device over Bluetooth LE, USB or the USB puck and is streamed to the host as a Steam Controller, with Steam's haptic and settings output forwarded back to the real controller. The host needs [Vibepollo](https://github.com/jlobue10/Vibepollo) with the Steam Controller profile and the [libvirtualgamepad](https://github.com/jlobue10/libvirtualgamepad) virtual-controller driver. Both are available from those forks today, and their upstream submissions ([Nonary/Vibepollo#629](https://github.com/Nonary/Vibepollo/pull/629), [Nonary/libvirtualgamepad#6](https://github.com/Nonary/libvirtualgamepad/pull/6)) are open. Against a host without that support the controller still works as an ordinary gamepad. Details: [docs/STEAM_CONTROLLER.md](docs/STEAM_CONTROLLER.md) and [docs/SC2026_USB_PUCK.md](docs/SC2026_USB_PUCK.md).
- **PyroWave support.** The PyroWave video codec, decoded on the device with Vulkan and carried in this fork's [moonlight-common-c](https://github.com/jlobue10/moonlight-common-c) branch. The host needs to offer it: Vibepollo 2.0.0 or newer, where PyroWave is opt-in on both sides. Details: [docs/PYROWAVE.md](docs/PYROWAVE.md).
- **Surround passthrough.** 5.1 audio can be encoded on the device to Dolby Digital, DTS or Dolby TrueHD and passed through over HDMI to a TV, soundbar or receiver that does not accept multichannel PCM (Audio settings, off by default). Details: [docs/SURROUND_PASSTHROUGH.md](docs/SURROUND_PASSTHROUGH.md).
- **Host sleep.** A paired, idle host that advertises the power-action extension (Vibepollo/Amaterasu, as in Nonary's moonlight-qt) gets a "Put PC to sleep" entry in its long-press menu, next to Wake-On-LAN for the way back. Hosts without the extension show no entry.
- **Per-app stream profile.** An app's long-press menu can bind one of the settings profiles to that app on that host; its streams then use that profile (resolution, frame rate, bitrate, HDR and the rest) in place of the active one.
- **Frame pacing timed to the display refresh.** An opt-in Frame Pacing mode for Android 13 and newer (Settings, Frame pacing, "Timed to the display refresh", experimental). Each decoded frame is released for a display refresh chosen from the host's frame timestamps and the display's own frame timelines, so frames near a refresh deadline do not alternate between two refreshes. It does not change or limit the stream's frame rate: a stream faster than the panel still runs at its full rate and the display shows the newest frame. The policy is adapted from [Clue](https://github.com/DanielD2G/Clue) by DanielD2G and the Clue contributors (GPL-3.0), see [Credits](#credits).
- **Frametime graph.** An optional line in the full performance stats that draws the arrival interval of the last 48 frames (Settings, under the performance stats options).
- **Host capture latency.** With a host that sends capture timestamps, the performance overlay shows the time from the host capturing a frame to its first packet arriving, with the clock uncertainty.
- **Desktop touchpad mode.** Opt-in tools for a captured touchpad with a keyboard: 3- and 4-finger swipes and taps as Windows shortcuts, pinch to zoom, a typing pause and edge rejection for palms, scroll speed, an app-drawn cursor that follows the finger without the stream's delay, and Ctrl+Shift+M / Ctrl+Shift+I / Ctrl+Alt+` shortcuts (Input settings, all off by default). Details: [docs/DESKTOP_TOUCHPAD.md](docs/DESKTOP_TOUCHPAD.md).

Releases of this fork are published from [this repository's Releases page](https://github.com/jlobue10/moonlight-android/releases) as `v<version>` (v20.4.0 onwards; earlier builds were `v20.3.0-fork.N`), with the same app id, `com.limelight.noir`. A build from this fork cannot be installed over the official Artemis release (different signing key): uninstall that first. Obtainium setup is in [docs/RELEASING.md](docs/RELEASING.md).

# Features

If you switch back to the main stream version, you'll be missing the following awesome features which are very unlikely to be added there:

1. Custom virtual buttons with import and export support.
2. [Custom resolutions](https://github.com/moonlight-stream/moonlight-android/pull/1349).
3. Custom bitrates.
4. [Multiple mouse mode switching](https://github.com/moonlight-stream/moonlight-android/pull/1304) (normal mouse, [multi-touch](https://github.com/moonlight-stream/moonlight-android/pull/1364), touchpad, disabled, local cursor mode).
5. Optimized virtual gamepad skins and free joystick.
6. External monitor mode.
7. Joycon D-pad support.
8. Simplified performance information display.
9. [Game back menu](https://github.com/moonlight-stream/moonlight-android/pull/1171).
10. Custom shortcut commands.
11. Easy soft keyboard switching.
12. Portrait mode.
13. Display on top mode, useful for foldable phones.
14. [Virtual touchpad space and sensitivity adjustment](https://github.com/moonlight-stream/moonlight-android/issues/1348#issuecomment-2236344729) for playing right-click view games, such as Warcraft.
15. Force use device's own vibration motor (in case your gamepad's vibration is not effective).
16. Gamepad debugging page to view gamepad vibration and gyroscope information, as well as Android kernel version information.
17. Trackpad tap/scrolling support
18. Natural track pad mode with touch screen
19. Non-QWERTY keyboard layout support
20. Quick Meta key with physical BACK button
21. Frame rate lock fix for some devices
22. Video scale mode: Fit/Fill/Stretch
23. View pan/zoom support
24. Rotate screen in-game
25. Add option to quit app directly
26. Samsung DeX scrolling support
27. Proper click/scroll/right-click for trackpad on generic Android tablet when using local cursor
28. Virtual Display integration with [Apollo](https://github.com/ClassicOldSong/Apollo)
29. Server Command integration with [Apollo](https://github.com/ClassicOldSong/Apollo)
30. Clipboard sync (requires Apollo)
31. SBS 3D for external Displays (Using AI MiDaS v2 Lite)

# Disclaimer

This is the `go away` version of Moonlight Android.

I got kicked from Moonlight and Sunshine's Discord server literally for helping people out.

This is what I got for finding a bug, opened an issue, getting no response, troubleshoot myself, fixed the issue myself, shared it by PR to the main repo hoping my efforts can help someone else during the maintainance gap.

Yes, I'm going away. Fixes and improvements on this fork are not necessarily be merged to the main repo either. I have also started [a fork of Sunshine called Apollo](https://github.com/ClassicOldSong/Apollo) and will add useful features that will never get merged by the main repo shortly. [Apollo](https://github.com/ClassicOldSong/Apollo) and [Moonlight Noir](https://github.com/ClassicOldSong/moonlight-android) will no longer be compatible with OG Sunshine and OG Moonlight eventually, but they'll work even better with much more carefully designed features.

The main repo had stayed silent for 5 months, with nobody actually responding to issues, and people are getting totally no help besides the limited FAQ in their Discord server. I tried to answer issues and questions, solve problems within my ablilty but I got kicked out just for helping others.

**PRs for feature improvements are welcomed here unlike the main repo, your ideas are more likely to be appreciated and your efforts are actually being respected. We welcome people who can and willing to share their efforts, helping yourselves and other people in need.**

**Update**: They have contacted me and apologized for this incident, but the fact it **happened** still motivated me to start my own fork.

## Downloads
* [Download APK directly](https://github.com/ClassicOldSong/moonlight-android/releases)
* [Use Obtainium](https://apps.obtainium.imranr.dev/redirect?r=obtainium://app/%7B%22id%22%3A%22com.limelight.noir%22%2C%22url%22%3A%22https%3A%2F%2Fgithub.com%2FClassicOldSong%2Fmoonlight-android%22%2C%22author%22%3A%22ClassicOldSong%22%2C%22name%22%3A%22Artemis%22%2C%22additionalSettings%22%3A%22%7B%5C%22apkFilterRegEx%5C%22%3A%5C%22nonRoot%5C%22%2C%5C%22matchGroutToUse%5C%22%3A%5C%22%241%5C%22%2C%5C%22versionExtractionRegEx%5C%22%3A%5C%22v(.%2B)%5C%22%7D%22%7D) (recommended)

## Building
* Install Android Studio and the Android NDK
* Run ‘git submodule update --init --recursive’ from within moonlight-android/
* In moonlight-android/, create a file called ‘local.properties’. Add an ‘ndk.dir=’ property to the local.properties file and set it equal to your NDK directory.
* Build the APK using Android Studio or gradle

## Authors

* [Cameron Gutman](https://github.com/cgutman)  
* [Diego Waxemberg](https://github.com/dwaxemberg)  
* [Aaron Neyer](https://github.com/Aaronneyer)  
* [Andrew Hennessy](https://github.com/yetanothername)

Moonlight is the work of students at [Case Western](http://case.edu) and was
started as a project at [MHacks](http://mhacks.org).

# Credits

- [Moonlight](https://github.com/moonlight-stream/moonlight-android) by Cameron Gutman and contributors, and [Artemis](https://github.com/ClassicOldSong/moonlight-android) by ClassicOldSong, which this fork is built on.
- [Clue](https://github.com/DanielD2G/Clue) by DanielD2G and the Clue contributors (GPL-3.0): the "Timed to the display refresh" frame pacing mode. `PresentPolicy`, `HostTimeMap` and their tests in `com.limelight.binding.video.pacing` are adapted from Clue's `com.clue.video` package, and `DisplayTimedPresenter` follows Clue's `CluePresenter` and `ClueVsyncSource`. Each file's header says where it comes from and how it was changed.
