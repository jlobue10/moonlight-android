package com.limelight.binding.input.driver;

import com.limelight.nvstream.input.SteamControllerAttributes;
import com.limelight.nvstream.jni.MoonBridge;

public abstract class AbstractController {

    private final int deviceId;
    private final int vendorId;
    private final int productId;

    private UsbDriverListener listener;

    protected int buttonFlags, supportedButtonFlags;
    protected float leftTrigger, rightTrigger;
    protected float rightStickX, rightStickY;
    protected float leftStickX, leftStickY;
    protected float gyroX, gyroY, gyroZ;
    protected float accelX, accelY, accelZ;
    protected short capabilities;
    protected byte type;

    public int getControllerId() {
        return deviceId;
    }

    public int getVendorId() {
        return vendorId;
    }

    public int getProductId() {
        return productId;
    }

    public int getSupportedButtonFlags() {
        return supportedButtonFlags;
    }

    public short getCapabilities() {
        return capabilities;
    }

    public byte getType() {
        return type;
    }

    protected void setButtonFlag(int buttonFlag, int data) {
        if (data != 0) {
            buttonFlags |= buttonFlag;
        } else {
            buttonFlags &= ~buttonFlag;
        }
    }

    protected void reportInput() {
        listener.reportControllerState(deviceId, buttonFlags, leftStickX, leftStickY,
                rightStickX, rightStickY, leftTrigger, rightTrigger);
    }

    /**
     * Reports a state captured earlier, for a driver that sends its input on a schedule of its
     * own (the fields may have moved on by the time it goes out).
     */
    protected void reportInput(int buttonFlags, float leftStickX, float leftStickY,
                               float rightStickX, float rightStickY, float leftTrigger, float rightTrigger) {
        listener.reportControllerState(deviceId, buttonFlags, leftStickX, leftStickY,
                rightStickX, rightStickY, leftTrigger, rightTrigger);
    }

    // New method to report motion events
    protected void reportMotion() {
        listener.reportControllerMotion(deviceId, MoonBridge.LI_MOTION_TYPE_GYRO, gyroX, gyroY, gyroZ);
        listener.reportControllerMotion(deviceId, MoonBridge.LI_MOTION_TYPE_ACCEL, accelX, accelY, accelZ);
    }

    protected void reportTouch(byte touchpadIndex, byte eventType, int pointerId, float x, float y, float pressure) {
        listener.reportControllerTouch(deviceId, touchpadIndex, eventType, pointerId, x, y, pressure);
    }

    protected void reportBattery(byte batteryState, byte batteryPercentage) {
        listener.reportControllerBattery(deviceId, batteryState, batteryPercentage);
    }

    protected void reportSteamAttributes(SteamControllerAttributes attributes) {
        listener.reportControllerSteamAttributes(deviceId, attributes);
    }

    /**
     * The real Steam Controller's firmware attributes read on the current link, or null for any
     * other controller and until the read finishes. Sent to the host right after the arrival event.
     */
    public SteamControllerAttributes getSteamAttributes() {
        return null;
    }

    public abstract boolean start();

    public abstract void stop();

    public AbstractController(int deviceId, UsbDriverListener listener, int vendorId, int productId) {
        this.deviceId = deviceId;
        this.listener = listener;
        this.vendorId = vendorId;
        this.productId = productId;
    }

    public abstract void rumble(short lowFreqMotor, short highFreqMotor);

    public abstract void rumbleTriggers(short leftTrigger, short rightTrigger);

    /**
     * A Steam Controller (2026) haptic output report to replay, id first (0x80 rumble, 0x81
     * pulse, 0x82 command, ...). Only sent to a controller that advertised LI_CCAP_STEAM_HAPTIC.
     */
    public void steamHaptic(byte[] report) {
    }

    /**
     * A Steam Controller (2026) settings write from the host's Steam: 0x87 SET_SETTINGS_VALUES with
     * (id, lo, hi) triples, or 0x8E LOAD_DEFAULT_SETTINGS with none. Only sent to a controller that
     * advertised LI_CCAP_STEAM_SETTINGS; a transport applies what its link can take.
     */
    public void steamSettings(byte command, byte[] triples) {
    }

    /**
     * The listener dropped this controller's reports for a while (the stream was unfocused) and
     * released its input on the host: resend the current state with the next report. Only the
     * Steam Controller drivers are held back this way; the others have nothing to replay.
     */
    public void requestInputReplay() {
    }

    protected void notifyDeviceRemoved() {
        listener.deviceRemoved(this);
    }

    protected void notifyDeviceAdded() {
        listener.deviceAdded(this);
    }
}
