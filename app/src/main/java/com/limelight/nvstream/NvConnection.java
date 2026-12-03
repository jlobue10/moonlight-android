package com.limelight.nvstream;

import static java.lang.Thread.sleep;

import android.app.ActivityManager;
import android.content.Context;
import android.net.ConnectivityManager;
import android.net.IpPrefix;
import android.net.LinkProperties;
import android.net.Network;
import android.net.NetworkCapabilities;
import android.net.NetworkInfo;
import android.net.RouteInfo;
import android.os.Build;

import java.io.IOException;
import java.net.InetAddress;
import java.net.InetSocketAddress;
import java.net.Socket;
import java.nio.ByteBuffer;
import java.security.NoSuchAlgorithmException;
import java.security.SecureRandom;
import java.security.cert.X509Certificate;
import java.util.Objects;
import java.util.Timer;
import java.util.TimerTask;
import java.util.concurrent.Semaphore;
import java.util.concurrent.TimeUnit;

import javax.crypto.KeyGenerator;
import javax.crypto.SecretKey;

import org.xmlpull.v1.XmlPullParserException;

import com.limelight.LimeLog;
import com.limelight.nvstream.av.audio.AudioRenderer;
import com.limelight.nvstream.av.video.VideoDecoderRenderer;
import com.limelight.nvstream.http.ComputerDetails;
import com.limelight.nvstream.http.HostHttpResponseException;
import com.limelight.nvstream.http.LimelightCryptoProvider;
import com.limelight.nvstream.http.NvApp;
import com.limelight.nvstream.http.NvHTTP;
import com.limelight.nvstream.http.PairingManager;
import com.limelight.nvstream.input.MouseButtonPacket;
import com.limelight.nvstream.input.SteamControllerAttributes;
import com.limelight.nvstream.jni.MoonBridge;

public class NvConnection {
    // Context parameters
    private LimelightCryptoProvider cryptoProvider;
    private String uniqueId;
    private ConnectionContext context;
    private static Semaphore connectionAllowed = new Semaphore(1);
    // The permit belongs to this instance only between its start thread's acquire and
    // stop(); a stop issued before the acquire must neither release a permit it never
    // held nor let the start thread go on to a native start nobody will stop.
    // Serializes ownership transitions with the process-wide interrupt. Never hold
    // this lock while acquiring MoonBridge.class: a native start holds that monitor
    // and stop() must still be able to interrupt it.
    private final Object connectionStateLock = new Object();
    private boolean connectionPermitHeld;
    // The HTTP retry and pre-permit checks run outside connectionStateLock.
    private volatile boolean stopRequested;
    private final boolean isMonkey;
    private final Context appContext;
    // The thread start() spawned, so a stop issued during the HTTP launch can wait for
    // the launch request to be answered (a quit that follows the stop must reach the
    // host after the launch, not before it).
    private volatile Thread startThread;

    public NvConnection(Context appContext, ComputerDetails.AddressTuple host, int httpsPort, String uniqueId, StreamConfiguration config, LimelightCryptoProvider cryptoProvider, X509Certificate serverCert)
    {
        this.appContext = appContext;
        this.cryptoProvider = cryptoProvider;
        this.uniqueId = uniqueId;

        this.context = new ConnectionContext();
        this.context.serverAddress = host;
        this.context.httpsPort = httpsPort;
        this.context.streamConfig = config;
        this.context.serverCert = serverCert;

        // This is unique per connection
        this.context.riKey = generateRiAesKey();
        this.context.riKeyId = generateRiKeyId();

        this.isMonkey = ActivityManager.isUserAMonkey();
    }
    
    private static SecretKey generateRiAesKey() {
        try {
            KeyGenerator keyGen = KeyGenerator.getInstance("AES");

            // RI keys are 128 bits
            keyGen.init(128);

            return keyGen.generateKey();
        } catch (NoSuchAlgorithmException e) {
            e.printStackTrace();
            throw new RuntimeException(e);
        }
    }
    
    private static int generateRiKeyId() {
        return new SecureRandom().nextInt();
    }

    public void stop() {
        boolean owner;
        Thread pendingStart;
        synchronized (connectionStateLock) {
            stopRequested = true;
            // The native interrupt is process-wide. A cancelled HTTP launch or
            // repeated stop must not interrupt another instance's connection.
            // Keep the ownership check and interrupt atomic with permit retirement.
            owner = connectionPermitHeld;
            pendingStart = owner ? null : startThread;
            if (owner) {
                MoonBridge.interruptConnection();
            }
        }
        if (!owner) {
            // No native session to stop. If the start thread is still launching the
            // app over HTTP, wait for that request to be answered: the caller's
            // quitApp() must not overtake the launch on the host. The start thread
            // checks stopRequested after each attempt and before the permit, so this
            // is bounded by one HTTP request. That request (launch/resume) runs with
            // no read timeout on purpose (prep commands, display switches, slow
            // launchers), so the wait is uncapped: a cap let the quit overtake a launch
            // slower than it, and the worker calling here does unbounded I/O anyway.
            if (pendingStart != null && pendingStart != Thread.currentThread()) {
                try {
                    pendingStart.join();
                } catch (InterruptedException e) {
                    Thread.currentThread().interrupt();
                }
            }
            return;
        }

        // Moonlight-core is not thread-safe with respect to connection start and stop, so
        // we must not invoke that functionality in parallel.
        boolean releasePermit;
        synchronized (MoonBridge.class) {
            synchronized (connectionStateLock) {
                releasePermit = connectionPermitHeld;
                connectionPermitHeld = false;
            }
            if (releasePermit) {
                MoonBridge.stopConnection();
                MoonBridge.cleanupBridge();
            }
        }

        // Now a pending connection can be processed (only if this instance held the permit).
        if (releasePermit) {
            connectionAllowed.release();
        }
    }

    private InetAddress resolveServerAddress() throws IOException {
        // Try to find an address that works for this host
        InetAddress[] addrs = InetAddress.getAllByName(context.serverAddress.address);
        for (InetAddress addr : addrs) {
            try (Socket s = new Socket()) {
                s.setSoLinger(true, 0);
                s.connect(new InetSocketAddress(addr, context.serverAddress.port), 1000);
                return addr;
            } catch (IOException e) {
                e.printStackTrace();
            }
        }

        // If we made it here, we didn't manage to find a working address. If DNS returned any
        // address, we'll use the first available address and hope for the best.
        if (addrs.length > 0) {
            return addrs[0];
        }
        else {
            throw new IOException("No addresses found for "+context.serverAddress);
        }
    }

    private int detectServerConnectionType() {
        ConnectivityManager connMgr = (ConnectivityManager) appContext.getSystemService(Context.CONNECTIVITY_SERVICE);
        if (Build.VERSION.SDK_INT >= Build.VERSION_CODES.M) {
            Network activeNetwork = connMgr.getActiveNetwork();
            if (activeNetwork != null) {
                NetworkCapabilities netCaps = connMgr.getNetworkCapabilities(activeNetwork);
                if (netCaps != null) {
                    if (netCaps.hasTransport(NetworkCapabilities.TRANSPORT_VPN) ||
                            !netCaps.hasCapability(NetworkCapabilities.NET_CAPABILITY_NOT_VPN)) {
                        // VPNs are treated as remote connections
                        return StreamConfiguration.STREAM_CFG_REMOTE;
                    }
                    else if (netCaps.hasTransport(NetworkCapabilities.TRANSPORT_CELLULAR)) {
                        // Cellular is always treated as remote to avoid any possible
                        // issues with 464XLAT or similar technologies.
                        return StreamConfiguration.STREAM_CFG_REMOTE;
                    }
                }

                // Check if the server address is on-link
                LinkProperties linkProperties = connMgr.getLinkProperties(activeNetwork);
                if (linkProperties != null) {
                    InetAddress serverAddress;
                    try {
                        serverAddress = resolveServerAddress();
                    } catch (IOException e) {
                        e.printStackTrace();

                        // We can't decide without being able to resolve the server address
                        return StreamConfiguration.STREAM_CFG_AUTO;
                    }

                    // If the address is in the NAT64 prefix, always treat it as remote
                    if (Build.VERSION.SDK_INT >= Build.VERSION_CODES.R) {
                        IpPrefix nat64Prefix = linkProperties.getNat64Prefix();
                        if (nat64Prefix != null && nat64Prefix.contains(serverAddress)) {
                            return StreamConfiguration.STREAM_CFG_REMOTE;
                        }
                    }

                    for (RouteInfo route : linkProperties.getRoutes()) {
                        // Skip non-unicast routes (which are all we get prior to Android 13)
                        if (Build.VERSION.SDK_INT >= Build.VERSION_CODES.TIRAMISU && route.getType() != RouteInfo.RTN_UNICAST) {
                            continue;
                        }

                        // Find the first route that matches this address
                        if (route.matches(serverAddress)) {
                            // If there's no gateway, this is an on-link destination
                            if (Build.VERSION.SDK_INT >= Build.VERSION_CODES.Q) {
                                // We want to use hasGateway() because getGateway() doesn't adhere
                                // to documented behavior of returning null for on-link addresses.
                                if (!route.hasGateway()) {
                                    return StreamConfiguration.STREAM_CFG_LOCAL;
                                }
                            }
                            else {
                                // getGateway() is documented to return null for on-link destinations,
                                // but it actually returns the unspecified address (0.0.0.0 or ::).
                                InetAddress gateway = route.getGateway();
                                if (gateway == null || gateway.isAnyLocalAddress()) {
                                    return StreamConfiguration.STREAM_CFG_LOCAL;
                                }
                            }

                            // We _should_ stop after the first matching route, but for some reason
                            // Android doesn't always report IPv6 routes in descending order of
                            // specificity and metric. To handle that case, we enumerate all matching
                            // routes, assuming that an on-link route will always be preferred.
                        }
                    }
                }
            }
        }
        else {
            NetworkInfo activeNetworkInfo = connMgr.getActiveNetworkInfo();
            if (activeNetworkInfo != null) {
                switch (activeNetworkInfo.getType()) {
                    case ConnectivityManager.TYPE_VPN:
                    case ConnectivityManager.TYPE_MOBILE:
                    case ConnectivityManager.TYPE_MOBILE_DUN:
                    case ConnectivityManager.TYPE_MOBILE_HIPRI:
                    case ConnectivityManager.TYPE_MOBILE_MMS:
                    case ConnectivityManager.TYPE_MOBILE_SUPL:
                    case ConnectivityManager.TYPE_WIMAX:
                        // VPNs and cellular connections are always remote connections
                        return StreamConfiguration.STREAM_CFG_REMOTE;
                }
            }
        }

        // If we can't determine the connection type, let moonlight-common-c decide.
        return StreamConfiguration.STREAM_CFG_AUTO;
    }
    
    // PyroWave is intra-only: its bitrate follows the negotiated resolution and frame rate at a
    // target quality instead of the user's bitrate slider, optionally capped. See PyroWaveBitrate.
    private int getNegotiatedBitrate() {
        StreamConfiguration config = context.streamConfig;
        int formats = config.getSupportedVideoFormats();
        if ((formats & MoonBridge.VIDEO_FORMAT_MASK_PYROWAVE) == 0 || (context.serverCodecModeSupport & 0x00800000) == 0) {
            return config.getBitrate();
        }

        // Mirror moonlight-common-c's profile choice (SCM_PYROWAVE_* bits: 0x01000000 4:4:4,
        // 0x02000000 10-bit, 0x04000000 10-bit 4:4:4) so the budget matches what will stream.
        boolean serverHdr444 = (context.serverCodecModeSupport & 0x04000000) != 0;
        boolean serverHdr = (context.serverCodecModeSupport & 0x02000000) != 0;
        boolean server444 = (context.serverCodecModeSupport & 0x01000000) != 0;
        boolean use444, use10Bit;
        if ((formats & MoonBridge.VIDEO_FORMAT_PYROWAVE_HDR10_444) != 0 && serverHdr444) {
            use444 = true;
            use10Bit = true;
        } else if ((formats & MoonBridge.VIDEO_FORMAT_PYROWAVE_HDR10) != 0 && serverHdr) {
            use444 = false;
            use10Bit = true;
        } else {
            use444 = (formats & MoonBridge.VIDEO_FORMAT_PYROWAVE_444) != 0 && server444;
            use10Bit = false;
        }
        int fps = config.getRefreshRate();
        if (fps > 1000) {
            fps = Math.round(fps / 1000.0f);
        }
        fps = Math.max(fps, 1);
        // The picture's bitrate at the chosen quality, and the total that leaves the host that
        // much once it has taken audio, headers and parity out of it. Vibepollo rejects an
        // ANNOUNCE above 800000 kbps outright (no fallback); common-c caps the advertised value
        // as well, the limit in PyroWaveBitrate keeps the local budget honest.
        int packetSize = context.negotiatedPacketSize > 0 ?
                context.negotiatedPacketSize : config.getMaxPacketSize();
        int imageKbps = PyroWaveBitrate.imageKbps(context.negotiatedWidth, context.negotiatedHeight,
                fps, use444, use10Bit, config.getPyroWaveQualityPercent());
        int totalKbps = PyroWaveBitrate.requestKbps(context.negotiatedWidth, context.negotiatedHeight,
                fps, use444, use10Bit, config.getPyroWaveQualityPercent(), config.getPyroWaveMaxMbps(),
                packetSize, context.pyroWaveCriticalFecPercent, context.pyroWaveMinParityShards);
        int leftKbps = PyroWaveBitrate.imageKbpsOfTotal(totalKbps, fps, packetSize,
                context.pyroWaveCriticalFecPercent, context.pyroWaveMinParityShards);
        LimeLog.info(String.format(java.util.Locale.US,
                "PyroWave bitrate: %dx%d at %d fps, %s%s, quality %d %%: picture target %.0f Mbps, " +
                        "asking the host for %.0f Mbps in total (packets of %d bytes, critical parity %s, " +
                        "cap %s), which leaves the picture %.0f Mbps (%.1f dB on the author's scale)",
                context.negotiatedWidth, context.negotiatedHeight, fps, use444 ? "4:4:4" : "4:2:0",
                use10Bit ? " HDR10" : "", config.getPyroWaveQualityPercent(), imageKbps / 1000.0,
                totalKbps / 1000.0, packetSize,
                context.pyroWaveCriticalFecPercent >= 0 ?
                        context.pyroWaveCriticalFecPercent + " %" :
                        PyroWaveBitrate.DEFAULT_CRITICAL_FEC_PERCENT + " % assumed",
                config.getPyroWaveMaxMbps() > 0 ? config.getPyroWaveMaxMbps() + " Mbps" : "none",
                leftKbps / 1000.0,
                PyroWaveBitrate.qualityDb(context.negotiatedWidth, context.negotiatedHeight, fps,
                        use444, use10Bit, leftKbps)));
        return totalKbps;
    }

    // Mirror RTSP's codec priority using the advertised capabilities. A matching
    // lower-priority HDR codec does not make a higher-priority SDR codec HDR.
    // RTSP still validates SDP/bitstream compatibility later in the handshake.
    private static boolean shouldRequestHdr(int formats, int scm) {
        if ((scm & 0x00800000) != 0) {
            if (((formats & MoonBridge.VIDEO_FORMAT_PYROWAVE_HDR10_444) != 0 && (scm & 0x04000000) != 0) ||
                    ((formats & MoonBridge.VIDEO_FORMAT_PYROWAVE_HDR10) != 0 && (scm & 0x02000000) != 0)) {
                return true;
            }
            if (((formats & MoonBridge.VIDEO_FORMAT_PYROWAVE_444) != 0 && (scm & 0x01000000) != 0) ||
                    (formats & MoonBridge.VIDEO_FORMAT_PYROWAVE) != 0) {
                return false;
            }
        }
        if ((formats & MoonBridge.VIDEO_FORMAT_MASK_AV1) != 0 && (scm & 0xF0000) != 0) {
            return (formats & MoonBridge.VIDEO_FORMAT_AV1_MAIN10) != 0 && (scm & 0x20000) != 0;
        }
        if ((formats & MoonBridge.VIDEO_FORMAT_MASK_H265) != 0 && (scm & 0xF00) != 0) {
            return (formats & MoonBridge.VIDEO_FORMAT_H265_MAIN10) != 0 && (scm & 0x200) != 0;
        }
        return false;
    }

    private boolean startApp() throws XmlPullParserException, IOException
    {
        NvHTTP h = new NvHTTP(context.serverAddress, context.httpsPort, uniqueId, context.serverCert, cryptoProvider);

        // Bracket the serverinfo request in the log as well: it is the first thing the start
        // path waits on, and a stall here looks the same as a stalled launch from the outside.
        LimeLog.info("Requesting serverinfo from " + context.serverAddress);
        long serverInfoStartMs = System.currentTimeMillis();
        String serverInfo;
        try {
            serverInfo = h.getServerInfo(true);
        } catch (IOException | XmlPullParserException e) {
            LimeLog.warning("The serverinfo request to " + context.serverAddress + " failed after "
                    + (System.currentTimeMillis() - serverInfoStartMs) + " ms: " + NvHTTP.describeFailure(e));
            throw e;
        }
        LimeLog.info("The serverinfo request to " + context.serverAddress + " returned after "
                + (System.currentTimeMillis() - serverInfoStartMs) + " ms");

        context.serverAppVersion = h.getServerVersion(serverInfo);
        if (context.serverAppVersion == null) {
            context.connListener.displayMessage("Server version malformed");
            return false;
        }

        ComputerDetails details = h.getComputerDetails(serverInfo);
        context.isNvidiaServerSoftware = details.nvidiaServer;

        // May be missing for older servers
        context.serverGfeVersion = h.getGfeVersion(serverInfo);
                
        if (h.getPairState(serverInfo) != PairingManager.PairState.PAIRED) {
            context.connListener.displayMessage("Device not paired with computer");
            return false;
        }

        context.serverCodecModeSupport = (int)h.getServerCodecModeSupport(serverInfo);
        context.pyroWaveCriticalFecPercent = h.getOptionalByte(serverInfo, "PyroWaveCriticalFecPercentage");
        context.pyroWaveMinParityShards = h.getOptionalByte(serverInfo, "PyroWaveMinParityShards");

        // The launch flag changes the host display; request HDR only for the codec
        // that wins negotiation, not merely any mutually supported 10-bit codec.
        int formats = context.streamConfig.getSupportedVideoFormats();
        boolean wantedHdr = (formats & MoonBridge.VIDEO_FORMAT_MASK_10BIT) != 0;
        context.negotiatedHdr = shouldRequestHdr(formats, context.serverCodecModeSupport);
        if (wantedHdr && !context.negotiatedHdr) {
            context.connListener.displayTransientMessage("The selected streaming codec does not support HDR with this device and host. The stream will be SDR.");
        }
        
        //
        // Decide on negotiated stream parameters now
        //
        
        // Check for a supported stream resolution
        if ((context.streamConfig.getWidth() > 4096 || context.streamConfig.getHeight() > 4096) &&
                (h.getServerCodecModeSupport(serverInfo) & 0x200) == 0 && context.isNvidiaServerSoftware) {
            context.connListener.displayMessage("Your host PC does not support streaming at resolutions above 4K.");
            return false;
        }
        else if ((context.streamConfig.getWidth() > 4096 || context.streamConfig.getHeight() > 4096) &&
                (context.streamConfig.getSupportedVideoFormats() & ~MoonBridge.VIDEO_FORMAT_MASK_H264) == 0) {
            context.connListener.displayMessage("Your streaming device must support HEVC or AV1 to stream at resolutions above 4K.");
            return false;
        }
        else if (context.streamConfig.getHeight() >= 2160 && !h.supports4K(serverInfo)) {
            // Client wants 4K but the server can't do it
            context.connListener.displayTransientMessage("You must update GeForce Experience to stream in 4K. The stream will be 1080p.");
            
            // Lower resolution to 1080p
            context.negotiatedWidth = 1920;
            context.negotiatedHeight = 1080;
        }
        else {
            // Take what the client wanted
            context.negotiatedWidth = context.streamConfig.getWidth();
            context.negotiatedHeight = context.streamConfig.getHeight();
        }

        // We will perform some connection type detection if the caller asked for it
        if (context.streamConfig.getRemote() == StreamConfiguration.STREAM_CFG_AUTO) {
            context.negotiatedRemoteStreaming = detectServerConnectionType();
            context.negotiatedPacketSize =
                    context.negotiatedRemoteStreaming == StreamConfiguration.STREAM_CFG_REMOTE ?
                            1024 : context.streamConfig.getMaxPacketSize();
        }
        else {
            context.negotiatedRemoteStreaming = context.streamConfig.getRemote();
            context.negotiatedPacketSize = context.streamConfig.getMaxPacketSize();
        }
        
        //
        // Video stream format will be decided during the RTSP handshake
        //
        
        NvApp app = context.streamConfig.getApp();
        
        // If the client did not provide an exact app ID, do a lookup with the applist
        if (!context.streamConfig.getApp().isInitialized()) {
            LimeLog.info("Using deprecated app lookup method - Please specify an app ID in your StreamConfiguration instead");
            app = h.getAppByName(context.streamConfig.getApp().getAppName());
            if (app == null) {
                context.connListener.displayMessage("The app " + context.streamConfig.getApp().getAppName() + " is not in GFE app list");
                return false;
            }
        }
        
        // If there's a game running, resume it
        if (h.getCurrentGame(serverInfo) != 0 || (h.getCurrentGameUUID(serverInfo) != null && !h.getCurrentGameUUID(serverInfo).isEmpty())) {
            try {
                if (h.getCurrentGame(serverInfo) == app.getAppId() || Objects.equals(h.getCurrentGameUUID(serverInfo), app.getAppUUID())) {
                    LimeLog.info("Resuming app \"" + app.getAppName() + "\" (id " + app.getAppId() + ") on " + context.serverAddress);
                    if (!h.launchApp(context, "resume", app.getAppUUID(), app.getAppId(), context.negotiatedHdr)) {
                        context.connListener.displayMessage("Failed to resume existing session");
                        return false;
                    }
                } else if (Objects.equals(NvApp.REMOTE_INPUT_UUID, app.getAppUUID())) {
                    // When launching InputOnly, we shouldn't try terminating the current running app
                    return launchNotRunningApp(h, context);
                } else {
                    return quitAndLaunch(h, context);
                }
            } catch (HostHttpResponseException e) {
                if (e.getErrorCode() == 470) {
                    // This is the error you get when you try to resume a session that's not yours.
                    // Because this is fairly common, we'll display a more detailed message.
                    context.connListener.displayMessage("This session wasn't started by this device," +
                            " so it cannot be resumed. End streaming on the original " +
                            "device or the PC itself and try again. (Error code: "+e.getErrorCode()+")");
                    return false;
                }
                else if (e.getErrorCode() == 525) {
                    context.connListener.displayMessage("The application is minimized. Resume it on the PC manually or " +
                            "quit the session and start streaming again.");
                    return false;
                } else {
                    throw e;
                }
            }
            
            LimeLog.info("Resumed existing game session");
            return true;
        }
        else {
            return launchNotRunningApp(h, context);
        }
    }

    protected boolean quitAndLaunch(NvHTTP h, ConnectionContext context) throws IOException,
            XmlPullParserException {
        try {
            if (!h.quitApp()) {
                context.connListener.displayMessage("Failed to quit previous session! You must quit it manually");
                return false;
            } 
        } catch (HostHttpResponseException e) {
            if (e.getErrorCode() == 599) {
                context.connListener.displayMessage("This session wasn't started by this device," +
                        " so it cannot be quit. End streaming on the original " +
                        "device or the PC itself. (Error code: "+e.getErrorCode()+")");
                return false;
            }
            else {
                throw e;
            }
        }

        return launchNotRunningApp(h, context);
    }
    
    private boolean launchNotRunningApp(NvHTTP h, ConnectionContext context)
            throws IOException, XmlPullParserException {
        // Launch the app since it's not running
        NvApp app = context.streamConfig.getApp();
        LimeLog.info("Launching app \"" + app.getAppName() + "\" (id " + app.getAppId() + ") on " + context.serverAddress);
        if (!h.launchApp(context, "launch", app.getAppUUID(), app.getAppId(), context.negotiatedHdr)) {
            context.connListener.displayMessage("Failed to launch application");
            return false;
        }
        
        LimeLog.info("Launched new game session");
        
        return true;
    }

    public void start(final AudioRenderer audioRenderer, final VideoDecoderRenderer videoDecoderRenderer, final NvConnectionListener connectionListener)
    {
        new Thread(new Runnable() {
            public void run() {
                startThread = Thread.currentThread();
                context.connListener = connectionListener;
                context.videoCapabilities = videoDecoderRenderer.getCapabilities();

                String appName = context.streamConfig.getApp().getAppName();

                context.connListener.stageStarting(appName);

                int tryCount = 0;

                do {
                    boolean retry = false;
                    if (stopRequested) {
                        // The activity left: no further launch attempts for a dead caller.
                        return;
                    }
                    try {
                        if (!startApp()) {
                            retry = context.connListener.stageFailed(appName, 0, 0);
                            if (!retry) {
                                return;
                            }
                        }
                        context.connListener.stageComplete(appName);
                    } catch (HostHttpResponseException e) {
                        e.printStackTrace();
                        context.connListener.displayMessage(e.getMessage());
                        retry = context.connListener.stageFailed(appName, 0, e.getErrorCode());
                        if (!retry) {
                            return;
                        }
                    } catch (XmlPullParserException | IOException e) {
                        e.printStackTrace();
                        context.connListener.displayMessage(e.getMessage());
                        retry = context.connListener.stageFailed(appName, MoonBridge.ML_PORT_FLAG_TCP_47984 | MoonBridge.ML_PORT_FLAG_TCP_47989, tryCount < 2 ? 0 : -408);
                        if (!retry) {
                            return;
                        }
                    }

                    if (!retry) break;
                    tryCount += 1;

                    try {
                        sleep(2000);
                    } catch (InterruptedException e) {
                        throw new RuntimeException(e);
                    }
                } while (tryCount < 5);

                if (tryCount >= 5) {
                    context.connListener.stageFailed(appName, 0, -408);
                    return;
                }

                ByteBuffer ib = ByteBuffer.allocate(16);
                ib.putInt(context.riKeyId);

                if (stopRequested) {
                    // Stopped during the launch: do not queue behind another session's
                    // permit for a caller that is gone.
                    return;
                }

                // Acquire the connection semaphore to ensure we only have one
                // connection going at once.
                try {
                    // Cancellation must also work after HTTP completed and another
                    // connection owns the permit. Do not interrupt the HTTP request:
                    // stop() still waits for its reply before the caller can quit.
                    while (!connectionAllowed.tryAcquire(100, TimeUnit.MILLISECONDS)) {
                        if (stopRequested) {
                            return;
                        }
                    }
                } catch (InterruptedException e) {
                    context.connListener.displayMessage(e.getMessage());
                    context.connListener.stageFailed(appName, 0, 0);
                    return;
                }

                // Moonlight-core is not thread-safe with respect to connection start and stop, so
                // we must not invoke that functionality in parallel.
                synchronized (MoonBridge.class) {
                    synchronized (connectionStateLock) {
                        if (stopRequested) {
                            // stop() ran while this thread was still launching the app over HTTP:
                            // there is nobody left to stop a native connection, so do not start one.
                            connectionAllowed.release();
                            return;
                        }
                        connectionPermitHeld = true;
                    }
                    MoonBridge.setupBridge(videoDecoderRenderer, audioRenderer, connectionListener);
                    int ret = MoonBridge.startConnection(context.serverAddress.address,
                            context.serverAppVersion, context.serverGfeVersion, context.rtspSessionUrl,
                            context.serverCodecModeSupport,
                            context.negotiatedWidth, context.negotiatedHeight,
                            context.streamConfig.getRefreshRate(), getNegotiatedBitrate(),
                            // If the host turns out not to offer a compatible PyroWave bitstream,
                            // common-c falls back to a conventional codec at the slider bitrate
                            // rather than the PyroWave bits-per-pixel budget.
                            context.streamConfig.getBitrate(),
                            context.negotiatedPacketSize, context.negotiatedRemoteStreaming,
                            context.streamConfig.getAudioConfiguration().toInt(),
                            context.streamConfig.getSupportedVideoFormats(),
                            context.streamConfig.getClientRefreshRateX100(),
                            context.riKey.getEncoded(), ib.array(),
                            context.videoCapabilities,
                            context.streamConfig.getColorSpace(),
                            context.streamConfig.getColorRange());
                    if (ret != 0) {
                        // LiStartConnection() failed, so the caller is not expected
                        // to stop the connection themselves. We need to release their
                        // semaphore count for them.
                        // Native startup already unwound its resources. Release the Java
                        // bridge references too; stop() no longer owns this failed attempt.
                        MoonBridge.cleanupBridge();
                        synchronized (connectionStateLock) {
                            connectionPermitHeld = false;
                        }
                        connectionAllowed.release();
                        return;
                    }
                }
            }
        }).start();
    }

    public void sendExecServerCmd(final int cmdId) {
        if (!isMonkey) {
            MoonBridge.sendExecServerCmd(cmdId);
        }
    }
    
    public void sendMouseMove(final short deltaX, final short deltaY)
    {
        if (!isMonkey) {
            MoonBridge.sendMouseMove(deltaX, deltaY);
        }
    }

    public void sendMousePosition(short x, short y, short referenceWidth, short referenceHeight)
    {
        if (!isMonkey) {
            MoonBridge.sendMousePosition(x, y, referenceWidth, referenceHeight);
        }
    }

    public void sendMouseMoveAsMousePosition(short deltaX, short deltaY, short referenceWidth, short referenceHeight)
    {
        if (!isMonkey) {
            MoonBridge.sendMouseMoveAsMousePosition(deltaX, deltaY, referenceWidth, referenceHeight);
        }
    }

    public void sendMouseButtonDown(final byte mouseButton)
    {
        if (!isMonkey) {
            MoonBridge.sendMouseButton(MouseButtonPacket.PRESS_EVENT, mouseButton);
        }
    }
    
    public void sendMouseButtonUp(final byte mouseButton)
    {
        if (!isMonkey) {
            MoonBridge.sendMouseButton(MouseButtonPacket.RELEASE_EVENT, mouseButton);
        }
    }
    
    public void sendControllerInput(final short controllerNumber,
            final short activeGamepadMask, final int buttonFlags,
            final byte leftTrigger, final byte rightTrigger,
            final short leftStickX, final short leftStickY,
            final short rightStickX, final short rightStickY)
    {
        if (!isMonkey) {
            MoonBridge.sendMultiControllerInput(controllerNumber, activeGamepadMask, buttonFlags,
                    leftTrigger, rightTrigger, leftStickX, leftStickY, rightStickX, rightStickY);
        }
    }

    public void sendKeyboardInput(final short keyMap, final byte keyDirection, final byte modifier, final byte flags) {
        if (!isMonkey) {
            MoonBridge.sendKeyboardInput(keyMap, keyDirection, modifier, flags);
        }
    }
    
    public void sendMouseScroll(final byte scrollClicks) {
        if (!isMonkey) {
            MoonBridge.sendMouseHighResScroll((short)(scrollClicks * 120)); // WHEEL_DELTA
        }
    }

    public void sendMouseHScroll(final byte scrollClicks) {
        if (!isMonkey) {
            MoonBridge.sendMouseHighResHScroll((short)(scrollClicks * 120)); // WHEEL_DELTA
        }
    }

    public void sendMouseHighResScroll(final short scrollAmount) {
        if (!isMonkey) {
            MoonBridge.sendMouseHighResScroll(scrollAmount);
        }
    }

    public void sendMouseHighResHScroll(final short scrollAmount) {
        if (!isMonkey) {
            MoonBridge.sendMouseHighResHScroll(scrollAmount);
        }
    }

    public int sendTouchEvent(byte eventType, int pointerId, float x, float y, float pressureOrDistance,
                              float contactAreaMajor, float contactAreaMinor, short rotation) {
        if (!isMonkey) {
            return MoonBridge.sendTouchEvent(eventType, pointerId, x, y, pressureOrDistance,
                    contactAreaMajor, contactAreaMinor, rotation);
        }
        else {
            return MoonBridge.LI_ERR_UNSUPPORTED;
        }
    }

    public int sendPenEvent(byte eventType, byte toolType, byte penButtons, float x, float y,
                            float pressureOrDistance, float contactAreaMajor, float contactAreaMinor,
                            short rotation, byte tilt) {
        if (!isMonkey) {
            return MoonBridge.sendPenEvent(eventType, toolType, penButtons, x, y, pressureOrDistance,
                    contactAreaMajor, contactAreaMinor, rotation, tilt);
        }
        else {
            return MoonBridge.LI_ERR_UNSUPPORTED;
        }
    }

    public int sendControllerArrivalEvent(byte controllerNumber, short activeGamepadMask, byte type,
                                          int supportedButtonFlags, short capabilities) {
        return MoonBridge.sendControllerArrivalEvent(controllerNumber, activeGamepadMask, type, supportedButtonFlags, capabilities);
    }

    public int sendControllerTouchEvent(byte controllerNumber, byte eventType, int pointerId,
                                        float x, float y, float pressure) {
        if (!isMonkey) {
            return MoonBridge.sendControllerTouchEvent(controllerNumber, eventType, pointerId, x, y, pressure);
        }
        else {
            return MoonBridge.LI_ERR_UNSUPPORTED;
        }
    }

    public int sendControllerTouchEvent2(byte controllerNumber, byte eventType, byte touchpadIndex, int pointerId,
                                         float x, float y, float pressure) {
        if (!isMonkey) {
            return MoonBridge.sendControllerTouchEvent2(controllerNumber, eventType, touchpadIndex, pointerId, x, y, pressure);
        }
        else {
            return MoonBridge.LI_ERR_UNSUPPORTED;
        }
    }

    public int sendControllerMotionEvent(byte controllerNumber, byte motionType,
                                         float x, float y, float z) {
        if (!isMonkey) {
            return MoonBridge.sendControllerMotionEvent(controllerNumber, motionType, x, y, z);
        }
        else {
            return MoonBridge.LI_ERR_UNSUPPORTED;
        }
    }

    public void sendControllerBatteryEvent(byte controllerNumber, byte batteryState, byte batteryPercentage) {
        MoonBridge.sendControllerBatteryEvent(controllerNumber, batteryState, batteryPercentage);
    }

    /** The real Steam Controller's firmware attributes, after its arrival event (Vibepollo extension). */
    public int sendSteamControllerAttributesEvent(byte controllerNumber, SteamControllerAttributes a) {
        return MoonBridge.sendSteamControllerAttributesEvent(controllerNumber, a.transport, (byte) a.validMask,
                a.firmwareBuildTime, a.bootloaderBuildTime, a.boardRevision, a.capabilities,
                a.radioFirmwareBuildTime, a.dongleFirmwareBuildTime, a.buildId, a.unitSerial, a.boardSerial);
    }

    public void sendUtf8Text(final String text) {
        if (!isMonkey) {
            MoonBridge.sendUtf8Text(text.getBytes(java.nio.charset.StandardCharsets.UTF_8));
        }
    }

    public static String findExternalAddressForMdns(String stunHostname, int stunPort) {
        return MoonBridge.findExternalAddressIP4(stunHostname, stunPort);
    }
}
