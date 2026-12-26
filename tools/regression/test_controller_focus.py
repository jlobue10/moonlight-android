#!/usr/bin/env python3
"""Stream focus for the in-app Steam Controller drivers, without a device.

The production SteamControllerInput (report parsing, pad touches, the replay after a focus
regain) reports into the production ControllerHandler methods (the focus gate, the three
driver reporters, host rumble and Steam haptics, the input packet aggregation), with a
recording connection behind them. Checks: losing focus sends a neutral state, cancels every
contact on both pads, zeroes the gyro and stops the motors, behind any report already being
sent; nothing is forwarded or played while unfocused; the first report after focus returns
resends the held state and a DOWN for a finger still resting on a pad, with and without pad
pacing; other driver-fed controllers are not affected. The last part runs Game's own decision
of what counts as stream focus (its window, or the external display control activity's) and
checks that both windows report their focus changes.

There is no setting that keeps controller input alive in the background, so none is tested.
Window focus itself, the host's handling of the packets and the real controller need a device.
JDK 17+.
"""
import pathlib
import re
import subprocess
import tempfile

ROOT = pathlib.Path(__file__).resolve().parents[2]
JAVA = ROOT / 'app/src/main/java'
handler = (JAVA / 'com/limelight/binding/input/ControllerHandler.java').read_text(encoding='utf-8')
game = (JAVA / 'com/limelight/Game.java').read_text(encoding='utf-8')
control = (JAVA / 'com/limelight/utils/ExternalDisplayControlActivity.java').read_text(encoding='utf-8')


def method(source, marker):
    pattern = re.escape(marker).replace('public\\ void', 'public(?: synchronized)?\\ void')
    start = re.search(pattern, source).start()
    end = source.index('{', start)
    depth = 1
    while depth:
        end += 1
        depth += (source[end] == '{') - (source[end] == '}')
    return source[start:end + 1]


STUBS = {
 'android/content/Context.java': '''package android.content; public class Context { public static final int MODE_PRIVATE=0;
 public Context getApplicationContext(){return this;} public SharedPreferences getSharedPreferences(String n,int m){return new SharedPreferences();} }''',
 'android/content/SharedPreferences.java': '''package android.content; public class SharedPreferences {
 public float getFloat(String k,float d){return d;} public Editor edit(){return new Editor();}
 public static class Editor { public Editor putFloat(String k,float v){return this;} public void apply(){} } }''',
 'android/os/SystemClock.java': 'package android.os; public class SystemClock { public static long uptimeMillis(){return System.nanoTime()/1000000L;} }',
 'android/os/Build.java': 'package android.os; public class Build { public static class VERSION { public static int SDK_INT=0; } public static class VERSION_CODES { public static final int S=31; } }',
 'com/limelight/LimeLog.java': 'package com.limelight; public class LimeLog { public static void info(String s){} public static void warning(String s){} }',
}

TEST = r'''package com.limelight.binding.input.driver;
import java.util.*;
import java.util.concurrent.*;
import android.content.Context;
import android.os.Build;
import com.limelight.LimeLog;
import com.limelight.nvstream.input.ControllerPacket;
import com.limelight.nvstream.input.MouseButtonPacket;
import com.limelight.nvstream.jni.MoonBridge;
import com.limelight.utils.Vector2d;
public class FocusRegression implements UsbDriverListener {
 static int checks,failed;
 static void check(boolean ok,String name){checks++;System.out.println((ok?"PASS ":"FAIL ")+name);if(!ok)failed++;}

 // ----- what ControllerHandler's methods need around them -----
 static class Vibrator {}
 static class SceManager {boolean rumble(Object device,short low,short high){return false;}}
 static class Preferences {boolean multiController=true,onscreenController,onlyL3R3,vibrateOsc,vibrateFallbackToDevice;int vibrateFallbackToDeviceStrength=100;}
 static class GenericControllerContext {
  int id;short controllerNumber;boolean assignedControllerNumber,reservedControllerNumber;
  int inputMap,mouseEmulationLastInputMap,mouseEmulationPixelMultiplier=1;boolean mouseEmulationActive,mouseEmulationXDown;
  byte leftTrigger,rightTrigger;short leftStickX,leftStickY,rightStickX,rightStickY;
  final Vector2d driverLeftStick=new Vector2d(),driverRightStick=new Vector2d();
  float leftStickDeadzoneRadius,rightStickDeadzoneRadius,triggerDeadzone;
 }
 static class InputDeviceContext extends GenericControllerContext {
  short gyroReportRateHz,accelReportRateHz,lowFreqMotor,highFreqMotor,leftTriggerMotor,rightTriggerMotor;
  long nextGyroReportNs,nextAccelReportNs;boolean quadVibrators;Object inputDevice;Vibrator vibrator,vibratorManager;
 }
 static class UsbDeviceContext extends InputDeviceContext {AbstractController device;}
 /** The connection, recording what would go to the host. */
 static class Connection {
  final List<String> events=Collections.synchronizedList(new ArrayList<>());
  final List<Float> touchX=Collections.synchronizedList(new ArrayList<>());
  volatile CountDownLatch entered,resume;   // set to hold the next state packet at the native boundary
  void sendControllerInput(short n,short mask,int buttons,byte lt,byte rt,short lx,short ly,short rx,short ry){
   CountDownLatch e=entered,r=resume;
   if(e!=null){entered=null;e.countDown();try{if(!r.await(3,TimeUnit.SECONDS))throw new AssertionError("held too long");}catch(InterruptedException x){throw new AssertionError(x);}}
   events.add("state:"+n+":"+Integer.toHexString(buttons)+":"+(lt&255)+":"+(rt&255)+":"+lx+":"+ly+":"+rx+":"+ry);
  }
  int sendControllerTouchEvent2(byte n,byte type,byte pad,int pointer,float x,float y,float p){touchX.add(x);events.add("touch:"+n+":"+type+":"+pad+":"+pointer);return 0;}
  int sendControllerMotionEvent(byte n,byte type,float x,float y,float z){events.add("motion:"+n+":"+type+":"+x+":"+y+":"+z);return 0;}
  void sendMouseButtonDown(byte b){throw new AssertionError();} void sendMouseButtonUp(byte b){throw new AssertionError();}
  void sendMouseScroll(byte b){throw new AssertionError();} void sendMouseHScroll(byte b){throw new AssertionError();}
  int count(String prefix){int n=0;synchronized(events){for(String e:events)if(e.startsWith(prefix))n++;}return n;}
 }
 volatile boolean stopped;
@FOCUS_FLAG@
 final Object controllerMaskLock=new Object();
 short currentControllers,initialControllers;
 final Preferences prefConfig=new Preferences();final Connection conn=new Connection();
 final SceManager sceManager=new SceManager();final Vibrator deviceVibrator=new Vibrator();
 final InputDeviceContext defaultContext=new InputDeviceContext();
 final InputDeviceContext[] inputDeviceContextSnapshot={};
 final ConcurrentHashMap<Integer,UsbDeviceContext> usbDeviceContexts=new ConcurrentHashMap<>();
 static final int NATIVE_MOTION_RATE_HZ=250;static final long MOTION_BURST_WINDOW_NS=16_000_000L;
 int phoneRumbles,nextNumber;
 void rumbleQuadVibrators(Vibrator v,short a,short b,short c,short d){}
 void rumbleDualVibrators(Vibrator v,short a,short b){}
 void rumbleSingleVibrator(Vibrator v,short a,short b){phoneRumbles++;}
 void assignControllerNumberIfNeeded(GenericControllerContext c){
  if(c.assignedControllerNumber)return;
  c.controllerNumber=(short)nextNumber++;c.assignedControllerNumber=true;currentControllers|=1<<c.controllerNumber;
  conn.events.add("arrival:"+c.controllerNumber);
 }
 public void deviceAdded(AbstractController c){UsbDeviceContext x=new UsbDeviceContext();x.id=c.getControllerId();x.device=c;usbDeviceContexts.put(x.id,x);}
 public void deviceRemoved(AbstractController c){usbDeviceContexts.remove(c.getControllerId());}
 @HANDLER_METHODS@

 // ----- the drivers -----
 static final int A=1,B=2;
 static final class Probe extends SteamControllerInput {
  final List<String> feedback=Collections.synchronizedList(new ArrayList<>());int replays;
  Probe(UsbDriverListener l,boolean smoothing){super(7,l,0x1303,new Context(),null,"test",true,false,GRIPS_PADDLES,false,smoothing);}
  public boolean start(){return true;} public void stop(){}
  public void rumble(short l,short h){feedback.add("rumble:"+l+":"+h);} public void rumbleTriggers(short l,short r){feedback.add("triggers:"+l+":"+r);}
  @Override public void steamHaptic(byte[] r){feedback.add("haptic:"+Integer.toHexString(r[0]&255));}
  @Override public void requestInputReplay(){replays++;super.requestInputReplay();}
  int seq;
  /** One 0x45 state report: buttons, the left stick's X, the right pad at rawX when touched, a gyro word. */
  void state(int buttons,int stickX,boolean rightTouched,int rawX,int gyro){
   byte[] p=new byte[45];p[0]=(byte)seq++;
   int b=buttons|(rightTouched?1<<21:0);
   p[1]=(byte)b;p[2]=(byte)(b>>8);p[3]=(byte)(b>>16);p[4]=(byte)(b>>24);
   p[9]=(byte)stickX;p[10]=(byte)(stickX>>8);
   p[23]=(byte)rawX;p[24]=(byte)(rawX>>8);p[27]=0;p[28]=0x40;
   p[39]=(byte)gyro;p[40]=(byte)(gyro>>8);
   handleState(p);
  }
 }
 /** A driver-fed controller that is not a Steam Controller (the USB Xbox drivers). */
 static final class Other extends AbstractController {
  final List<String> feedback=new ArrayList<>();int replays;
  Other(UsbDriverListener l){super(9,l,0x045e,0x02ea);type=MoonBridge.LI_CTYPE_XBOX;}
  public boolean start(){return true;} public void stop(){}
  public void rumble(short l,short h){feedback.add("rumble:"+l+":"+h);} public void rumbleTriggers(short l,short r){}
  @Override public void requestInputReplay(){replays++;}
  void press(int flags){buttonFlags=flags;reportInput();}
 }
 static void sleep(long ms){try{Thread.sleep(ms);}catch(InterruptedException e){throw new AssertionError(e);}}
 static boolean await(java.util.function.BooleanSupplier done){for(int i=0;i<400&&!done.getAsBoolean();i++)sleep(5);return done.getAsBoolean();}
 static float padX(int rawX){return rawX/65536f+0.5f;}
 static final String DOWN="touch:0:"+MoonBridge.LI_TOUCH_EVENT_DOWN+":1:0",MOVE="touch:0:"+MoonBridge.LI_TOUCH_EVENT_MOVE+":1:0",UP="touch:0:"+MoonBridge.LI_TOUCH_EVENT_UP+":1:0";
 static final String NEUTRAL="state:0:0:0:0:0:0:0:0",GYRO="motion:0:"+MoonBridge.LI_MOTION_TYPE_GYRO+":",ACCEL="motion:0:"+MoonBridge.LI_MOTION_TYPE_ACCEL+":";
 static final List<String> RELEASE=List.of(NEUTRAL,"touch:0:"+MoonBridge.LI_TOUCH_EVENT_CANCEL_ALL+":0:0","touch:0:"+MoonBridge.LI_TOUCH_EVENT_CANCEL_ALL+":1:0",GYRO+"0.0:0.0:0.0");
 static String held(int stick){return "state:0:"+Integer.toHexString(ControllerPacket.A_FLAG)+":0:0:"+stick+":0:0:0";}

 public static void main(String[] args)throws Exception{
  // A Steam Controller with A held, the left stick pushed and a finger on the right pad; the host asked for motion.
  FocusRegression h=new FocusRegression();Probe d=new Probe(h,false);h.deviceAdded(d);
  UsbDeviceContext ctx=h.usbDeviceContexts.get(7);ctx.gyroReportRateHz=ctx.accelReportRateHz=250;
  d.state(A,32767,true,1000,500);
  List<String> first=new ArrayList<>(h.conn.events);
  check(first.size()==5&&first.get(0).equals("arrival:0")&&first.get(1).equals(held(32767))&&first.get(2).equals(DOWN)&&first.get(3).startsWith(GYRO)&&!first.get(3).equals(GYRO+"0.0:0.0:0.0")&&first.get(4).startsWith(ACCEL),
        "focused: the held button and stick, the pad DOWN and the motion sample reach the host");
  h.handleRumble((short)0,(short)100,(short)200);h.handleSteamHaptic((short)0,new byte[]{(byte)0x82,0,2,0});
  check(d.feedback.equals(List.of("rumble:100:200","haptic:82")),"focused: the host's rumble and Steam haptics reach the driver");

  // Focus lost.
  h.conn.events.clear();d.feedback.clear();
  h.setStreamFocus(false);
  check(h.conn.events.equals(RELEASE),"losing focus sends a neutral state, cancels every contact on both pads and zeroes the gyro: "+h.conn.events);
  check(d.feedback.equals(List.of("rumble:0:0","triggers:0:0")),"losing focus stops the motors");
  h.conn.events.clear();d.feedback.clear();
  d.state(A,32767,true,3000,900);d.state(B,0,false,0,0);d.state(A,-20000,true,5000,700);
  check(h.conn.events.isEmpty(),"while unfocused no state, touch or motion report reaches the host: "+h.conn.events);
  h.prefConfig.vibrateFallbackToDevice=true;
  h.handleRumble((short)0,(short)100,(short)200);h.handleSteamHaptic((short)0,new byte[]{(byte)0x82,0,2,0});
  h.handleSteamHaptic((short)0,new byte[]{(byte)0x80,0,0,0,9,0,0,9,0,0});
  check(d.feedback.isEmpty()&&h.phoneRumbles==0,"while unfocused the host's rumble and haptics are not played, on the controller or the device's own vibrator");
  h.prefConfig.vibrateFallbackToDevice=false;
  h.setStreamFocus(false);
  check(h.conn.events.isEmpty()&&d.feedback.isEmpty()&&d.replays==0,"a repeated focus loss does nothing");

  // Another driver-fed controller is not held back.
  Other x=new Other(h);h.deviceAdded(x);x.press(ControllerPacket.B_FLAG);
  h.handleRumble((short)1,(short)7,(short)8);
  check(h.conn.events.equals(List.of("arrival:1","state:1:"+Integer.toHexString(ControllerPacket.B_FLAG)+":0:0:0:0:0:0"))&&x.feedback.equals(List.of("rumble:7:8")),
        "a driver-fed controller that is not a Steam Controller keeps its input and rumble while unfocused");

  // Focus back, the finger still on the pad where it last was and A still held.
  h.conn.events.clear();h.conn.touchX.clear();
  h.setStreamFocus(true);
  check(h.conn.events.isEmpty()&&d.replays==1&&x.replays==0&&d.feedback.isEmpty(),"regaining focus sends nothing by itself and asks only the Steam Controller driver to replay");
  d.state(A,-20000,true,5000,700);
  List<String> back=new ArrayList<>(h.conn.events);
  check(back.size()==4&&back.get(0).equals(held(-20000))&&back.get(1).equals(DOWN)&&h.conn.touchX.get(0)==padX(5000)&&back.get(2).startsWith(GYRO)&&!back.get(2).equals(GYRO+"0.0:0.0:0.0")&&back.get(3).startsWith(ACCEL),
        "the first report after focus returns resends the held state, a DOWN for the finger resting on the pad and the motion sample, although nothing changed since the report before: "+back);
  h.conn.events.clear();d.state(A,-20000,true,5000,700);
  check(h.conn.count("state")==0&&h.conn.count("touch")==0&&h.conn.count("motion")==2,"one replay per regain: the next unchanged report is deduplicated again");
  h.conn.events.clear();d.state(A,-20000,true,6000,700);d.state(0,0,false,0,700);
  check(h.conn.count(MOVE)==1&&h.conn.count(UP)==1&&h.conn.count(DOWN)==0&&h.conn.count("state:0:0:")==1,"then the pad moves and lifts and the button releases as usual");
  h.handleRumble((short)0,(short)100,(short)200);h.handleSteamHaptic((short)0,new byte[]{(byte)0x81,0,4,0,0,0,1,0});
  check(d.feedback.equals(List.of("rumble:100:200","haptic:81")),"and the host's rumble and haptics are played again");
  h.setStreamFocus(true);
  check(d.replays==1,"a repeated focus gain does nothing");

  // A finger put down while unfocused is a DOWN after the regain too.
  h.setStreamFocus(false);h.conn.events.clear();
  d.state(0,0,true,2000,0);d.state(0,0,true,2500,0);
  h.setStreamFocus(true);d.state(0,0,true,2500,0);
  List<String> put=new ArrayList<>(h.conn.events);
  check(put.size()==4&&put.get(0).equals(NEUTRAL)&&put.get(1).equals(DOWN)&&put.get(2).startsWith(GYRO)&&put.get(3).startsWith(ACCEL),
        "a finger put down while unfocused is reported as a DOWN once focus returns: "+put);

  // A report already at the native boundary finishes before the release; the release cannot be overtaken.
  d.state(0,0,false,0,0);h.conn.events.clear();
  CountDownLatch entered=new CountDownLatch(1),resume=new CountDownLatch(1);h.conn.resume=resume;h.conn.entered=entered;
  Thread link=new Thread(()->d.state(A,0,false,0,0),"link");link.setDaemon(true);link.start();
  check(entered.await(3,TimeUnit.SECONDS),"a state report is held at the native boundary");
  CountDownLatch released=new CountDownLatch(1);
  Thread ui=new Thread(()->{h.setStreamFocus(false);released.countDown();},"ui");ui.setDaemon(true);ui.start();
  check(!released.await(150,TimeUnit.MILLISECONDS),"the focus loss waits for the report being sent");
  resume.countDown();link.join(3000);ui.join(3000);
  int press=h.conn.events.indexOf("state:0:"+Integer.toHexString(ControllerPacket.A_FLAG)+":0:0:0:0:0:0"),neutral=h.conn.events.lastIndexOf(NEUTRAL);
  check(!link.isAlive()&&!ui.isAlive()&&press>=0&&neutral>press&&h.conn.count("state")==2,"the neutral state follows the report that was in flight: "+h.conn.events);
  h.setStreamFocus(true);

  // The host has not asked for gyro: no gyro sample is invented.
  FocusRegression n=new FocusRegression();Probe q=new Probe(n,false);n.deviceAdded(q);
  q.state(A,0,true,1000,500);n.conn.events.clear();n.setStreamFocus(false);
  check(n.conn.events.equals(RELEASE.subList(0,3)),"without gyro enabled by the host the release has no motion packet");
  n.setStreamFocus(true);

  // A controller the host never heard of is not announced by the release, and its first report is held like any other.
  FocusRegression u=new FocusRegression();Probe w=new Probe(u,false);u.deviceAdded(w);
  u.setStreamFocus(false);
  check(u.conn.events.isEmpty()&&w.feedback.equals(List.of("rumble:0:0","triggers:0:0")),"a controller without a number gets no packets from the release");
  w.state(A,0,true,1000,0);
  check(u.conn.events.isEmpty(),"its first report while unfocused does not announce it");
  u.setStreamFocus(true);w.state(A,0,true,1000,0);
  check(u.conn.events.size()>=3&&u.conn.events.get(0).equals("arrival:0")&&u.conn.events.get(1).equals("state:0:"+Integer.toHexString(ControllerPacket.A_FLAG)+":0:0:0:0:0:0")&&u.conn.events.get(2).equals(DOWN),
        "once focus returns it is announced with its state and the pad DOWN");

  // After stop nothing is sent or written.
  FocusRegression s=new FocusRegression();Probe z=new Probe(s,false);s.deviceAdded(z);z.state(A,0,true,1000,0);s.conn.events.clear();
  s.stopped=true;s.setStreamFocus(false);
  check(s.conn.events.isEmpty()&&z.feedback.isEmpty(),"a focus change after stop sends nothing and writes nothing");

  // With pad pacing (the Bluetooth default) the pad packets come from the worker thread.
  final FocusRegression p=new FocusRegression();final Probe m=new Probe(p,true);p.deviceAdded(m);
  for(int i=0;i<8;i++){m.state(0,0,false,0,0);sleep(15);}
  m.state(A,0,true,0,0);
  check(await(()->p.conn.count(DOWN)==1),"pad pacing: the DOWN reaches the host");
  p.setStreamFocus(false);
  int cancelled=p.conn.events.lastIndexOf("touch:0:"+MoonBridge.LI_TOUCH_EVENT_CANCEL_ALL+":1:0");
  for(int i=1;i<=6;i++){m.state(A,0,true,i*1500,0);sleep(15);}
  sleep(60);
  check(cancelled>=0&&p.conn.events.size()==cancelled+1,"pad pacing: after the release nothing the worker forwards reaches the host while unfocused");
  p.conn.events.clear();
  p.setStreamFocus(true);m.state(A,0,true,9000,0);
  check(await(()->p.conn.count(DOWN)==1&&p.conn.count("state:0:"+Integer.toHexString(ControllerPacket.A_FLAG)+":")==1)&&p.conn.count(UP)==0,
        "pad pacing: after the regain the resting finger is a fresh DOWN and the held button is resent");
  m.state(0,0,false,0,0);
  check(await(()->p.conn.count(UP)==1)&&p.conn.count(DOWN)==1,"pad pacing: and it lifts normally");

  System.out.println(checks+" checks, "+failed+" failures");
  if(failed!=0)System.exit(1);
 }
}
'''

# Game's decision, with the two windows faked.
GAME_TEST = r'''
import java.util.*;
public class GameFocus {
 static class ExternalDisplayControlActivity {static ExternalDisplayControlActivity instance;boolean focus;boolean hasWindowFocus(){return focus;}}
 static class ControllerHandler {final List<Boolean> calls=new ArrayList<>();void setStreamFocus(boolean f){calls.add(f);}}
 static class StreamContainer {boolean xr;boolean isXrStereoInUse(){return xr;}}
 ControllerHandler controllerHandler;StreamContainer streamContainer;boolean windowFocus;boolean hasWindowFocus(){return windowFocus;}
 @GAME_METHOD@
 static int failed;
 static void check(boolean ok,String name){System.out.println((ok?"PASS ":"FAIL ")+name);if(!ok)failed++;}
 public static void main(String[] args){
  GameFocus g=new GameFocus();boolean ignored=true;
  try{g.updateControllerFocus();}catch(RuntimeException e){ignored=false;}
  check(ignored,"a focus change before the controller handler exists is ignored");
  g.controllerHandler=new ControllerHandler();
  g.windowFocus=true;g.updateControllerFocus();g.windowFocus=false;g.updateControllerFocus();
  check(g.controllerHandler.calls.equals(List.of(true,false)),"the stream window's own focus decides when no external display control activity exists");
  ExternalDisplayControlActivity c=new ExternalDisplayControlActivity();ExternalDisplayControlActivity.instance=c;
  c.focus=true;g.updateControllerFocus();c.focus=false;g.updateControllerFocus();
  check(g.controllerHandler.calls.equals(List.of(true,false,true,false)),"the external display control activity's focus counts as the stream's (it forwards its input to the stream)");
  g.windowFocus=true;g.updateControllerFocus();
  check(g.controllerHandler.calls.get(4),"the stream window's focus still counts while that activity exists");
  // Android XR stereo: the app window is hidden and its focus there is not established on a
  // headset, so the stereo path never releases the controller.
  ExternalDisplayControlActivity.instance=null;g.windowFocus=false;g.streamContainer=new StreamContainer();
  g.updateControllerFocus();g.streamContainer.xr=true;g.updateControllerFocus();
  check(g.controllerHandler.calls.size()==7&&!g.controllerHandler.calls.get(5)&&g.controllerHandler.calls.get(6),
        "an unfocused window releases the controller in a flat stream, but not while the Android XR stereo path is in use");
  if(failed!=0)System.exit(1);
 }
}
'''

failures = 0
with tempfile.TemporaryDirectory(prefix='controller-focus-') as directory:
    work = pathlib.Path(directory)
    constants = re.findall(r'public static final (?:byte|short|int) LI_(?:CCAP|CTYPE|TOUCH_EVENT|BATTERY_STATE|MOTION_TYPE|SCATTR)[^;]+;',
                           (JAVA / 'com/limelight/nvstream/jni/MoonBridge.java').read_text(encoding='utf-8'))
    STUBS['com/limelight/nvstream/jni/MoonBridge.java'] = 'package com.limelight.nvstream.jni; public class MoonBridge {' + '\n'.join(constants) + '}'
    methods = '\n'.join(method(handler, m) for m in (
        '    public void setStreamFocus(', '    private boolean suppressedForFocus(',
        '    public void reportControllerState(', '    public void reportControllerMotion(', '    public void reportControllerTouch(',
        '    public void handleRumble(', '    public void handleSteamHaptic(',
        '    private void sendControllerInputPacket(', '    private byte maxByMagnitude(', '    private short maxByMagnitude(',
        '    private short getActiveControllerMask(', '    private static short driverStickAxis(', '    private void handleDeadZone('))
    flag = re.search(r'    private volatile boolean steamInputSuppressed;', handler).group()
    STUBS['com/limelight/binding/input/driver/FocusRegression.java'] = TEST.replace('@HANDLER_METHODS@', methods).replace('@FOCUS_FLAG@', flag)
    for name, source in STUBS.items():
        path = work / name
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(source, encoding='utf-8')
    sources = list(work.rglob('*.java')) + [JAVA / p for p in (
        'com/limelight/binding/input/driver/AbstractController.java',
        'com/limelight/binding/input/driver/SteamControllerInput.java',
        'com/limelight/binding/input/driver/SteamPadSmoother.java',
        'com/limelight/binding/input/driver/UsbDriverListener.java',
        'com/limelight/nvstream/input/ControllerPacket.java',
        'com/limelight/nvstream/input/MouseButtonPacket.java',
        'com/limelight/nvstream/input/SteamControllerAttributes.java',
        'com/limelight/utils/Vector2d.java')]
    subprocess.run(['java', 'com.sun.tools.javac.Main', '-d', str(work / 'classes'), *map(str, sources)], check=True)
    failures += subprocess.run(['java', '-cp', str(work / 'classes'),
                                'com.limelight.binding.input.driver.FocusRegression'], timeout=120).returncode != 0

    (work / 'GameFocus.java').write_text(GAME_TEST.replace('@GAME_METHOD@', method(game, '    public void updateControllerFocus(')), encoding='utf-8')
    subprocess.run(['java', 'com.sun.tools.javac.Main', '-d', str(work / 'game'), str(work / 'GameFocus.java')], check=True)
    failures += subprocess.run(['java', '-cp', str(work / 'game'), 'GameFocus'], timeout=30).returncode != 0

# Both windows report their focus changes.
game_focus = method(game, '    public void onWindowFocusChanged(boolean hasFocus)')
control_focus = method(control, '    public void onWindowFocusChanged(boolean hasFocus)')
container = (JAVA / 'com/limelight/ui/StreamContainer.java').read_text(encoding='utf-8')
xr_in_use = method(container, '    public boolean isXrStereoInUse()') if '    public boolean isXrStereoInUse()' in container else ''
for ok, name in (
    ('return xrStereo && xrPresenter != null;' in xr_in_use,
     "the Android XR stereo path counts as in use from the Full Space request, before the screen is up"),
    ('updateControllerFocus();' in game_focus and game_focus.index('super.onWindowFocusChanged(hasFocus)') < game_focus.index('updateControllerFocus();'),
     "the stream window reports every focus change to the controller handler"),
    ('Game.instance.updateControllerFocus();' in control_focus and control_focus.index('isGameInstanceAvailable()') < control_focus.index('Game.instance.updateControllerFocus();'),
     "the external display control activity reports its focus changes too, only while a stream exists"),
):
    print(('PASS ' if ok else 'FAIL ') + name)
    failures += not ok
raise SystemExit(1 if failures else 0)
