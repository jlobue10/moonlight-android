#!/usr/bin/env python3
"""Exercise the production puck transport and shared input mapper with fake Android USB I/O.

JDK 17+, no SDK or USB hardware. Firmware, USB scheduling and RF timing need a real puck.
"""
import ast
from pathlib import Path
import re
import subprocess
import tempfile

ROOT = Path(__file__).resolve().parents[2]
JAVA = ROOT / 'app/src/main/java'
# Reuse the Android boundary fakes, not another implementation of the driver.
module = ast.parse((Path(__file__).with_name('test_steam_ble.py')).read_text())
STUBS = ast.literal_eval(next(n.value for n in module.body if isinstance(n, ast.Assign) and any(isinstance(t, ast.Name) and t.id == 'STUBS' for t in n.targets)))
STUBS.update({
'android/os/Handler.java': '''package android.os; import java.util.*; public class Handler {
 static class Task {Handler h;Runnable r;long due;Task(Handler h,Runnable r,long d){this.h=h;this.r=r;due=d;}}
 static final List<Task> tasks=new ArrayList<>(); public Handler(Looper l){}
 public boolean post(Runnable r){return postDelayed(r,0);} public boolean postDelayed(Runnable r,long d){synchronized(tasks){tasks.add(new Task(this,r,SystemClock.now+d));}return true;}
 public void removeCallbacks(Runnable r){synchronized(tasks){tasks.removeIf(t->t.h==this&&t.r==r);}}
 public void removeCallbacksAndMessages(Object o){synchronized(tasks){tasks.removeIf(t->t.h==this);}}
 public static void runReady(){for(int i=0;i<10000;i++){Task next=null;synchronized(tasks){for(Task t:tasks)if(t.due<=SystemClock.now){next=t;break;}if(next!=null)tasks.remove(next);}if(next==null)return;next.r.run();}throw new AssertionError("task spin");}
}''',
'android/os/SystemClock.java': 'package android.os; public class SystemClock {public static volatile long now; public static long uptimeMillis(){return now;}}',
'android/hardware/usb/UsbConstants.java': 'package android.hardware.usb; public class UsbConstants {public static final int USB_CLASS_HID=3,USB_ENDPOINT_XFER_INT=3,USB_DIR_IN=128,USB_DIR_OUT=0;}',
'android/hardware/usb/UsbEndpoint.java': '''package android.hardware.usb; public class UsbEndpoint {
 public int address; public UsbEndpoint(int a){address=a;} public int getDirection(){return address&128;} public int getType(){return 3;} public int getMaxPacketSize(){return 64;}}''',
'android/hardware/usb/UsbInterface.java': '''package android.hardware.usb; public class UsbInterface {public int id;public boolean out;
 public UsbInterface(int i,boolean o){id=i;out=o;}public int getId(){return id;}public int getInterfaceClass(){return 3;}public int getAlternateSetting(){return 0;}
 public int getEndpointCount(){return out?2:1;}public UsbEndpoint getEndpoint(int n){return new UsbEndpoint(id|(n==0?128:0));}}''',
'android/hardware/usb/UsbDevice.java': '''package android.hardware.usb; public class UsbDevice {
 public int vendor=0x28de,product=0x1304; public UsbInterface[] interfaces={new UsbInterface(0,true),new UsbInterface(5,true),new UsbInterface(1,true),new UsbInterface(3,true),new UsbInterface(2,true),new UsbInterface(4,true)};
 public int getVendorId(){return vendor;}public int getProductId(){return product;}public int getDeviceId(){return 7;}public String getDeviceName(){return "puck";}
 public int getInterfaceCount(){return interfaces.length;}public UsbInterface getInterface(int n){return interfaces[n];}}''',
'android/hardware/usb/UsbDeviceConnection.java': '''package android.hardware.usb; import java.util.*; public class UsbDeviceConnection {
 public static class Tx {public int index,value,endpoint;public byte[] data;Tx(int i,int v,int e,byte[] d){index=i;value=v;endpoint=e;data=d.clone();}}
 public java.util.concurrent.ConcurrentHashMap<Integer,java.util.concurrent.ConcurrentLinkedQueue<byte[]>> input=new java.util.concurrent.ConcurrentHashMap<>();
 public void receive(int id,byte[] r){input.computeIfAbsent(id,k->new java.util.concurrent.ConcurrentLinkedQueue<>()).add(r);}
 public List<Integer> claims=new ArrayList<>(),releases=new ArrayList<>();public List<Tx> tx=new ArrayList<>();public int closes,failClaim=-1;public boolean failOut,failControl;
 public boolean claimInterface(UsbInterface i,boolean force){if(!force)throw new AssertionError();if(i.id==failClaim)return false;claims.add(i.id);return true;}
 public boolean releaseInterface(UsbInterface i){releases.add(i.id);return true;}public void close(){closes++;}
 public int bulkTransfer(UsbEndpoint e,byte[] b,int n,int timeout){if(e.getDirection()==128){var q=input.get(e.address&127);byte[] r=q==null?null:q.poll();if(r!=null){System.arraycopy(r,0,b,0,r.length);return r.length;}try{Thread.sleep(timeout);}catch(InterruptedException x){}return -1;}tx.add(new Tx(-1,0,e.address,Arrays.copyOf(b,n)));return failOut?n-1:n;}
 // Feature-report replies by query (0x83, 0xF2xx sub id, 0xAExx tag); a GET_REPORT with no entry fails like a silent unit.
 public Map<Integer,byte[]> replies=new HashMap<>();public List<Tx> gets=new ArrayList<>();public int lastQuery=-1;
 static int queryKey(byte[] b){int t=b[1]&0xff;return t==0x83?0x83:(t<<8)|(b[3]&0xff);}
 public int controlTransfer(int type,int req,int value,int index,byte[] b,int n,int timeout){
  if(type==0xA1&&req==1){if(value!=0x301)throw new AssertionError();gets.add(new Tx(index,value,-1,new byte[0]));byte[] r=replies.get(lastQuery);if(r==null)return -1;int m=Math.min(r.length,n);System.arraycopy(r,0,b,0,m);return m;}
  if(type!=0x21||req!=9)throw new AssertionError();tx.add(new Tx(index,value,-1,Arrays.copyOf(b,n)));if(value==0x301&&b[1]!=(byte)0x87)lastQuery=queryKey(b);return failControl?n-1:n;}
}'''
})
TEST = r'''
import java.util.*;import java.lang.reflect.*;import android.content.*;import android.os.*;import android.hardware.usb.*;
import com.limelight.binding.input.driver.*;import com.limelight.nvstream.input.ControllerPacket;import com.limelight.nvstream.input.SteamControllerAttributes;import com.limelight.nvstream.jni.MoonBridge;
public class UsbRegression {
 static int checks,failed;
 static void check(boolean b,String n){checks++;System.out.println((b?"PASS ":"FAIL ")+n);if(!b)failed++;}
 static Object get(Object o,String key)throws Exception{for(Class<?> c=o.getClass();c!=null;c=c.getSuperclass()){try{Field f=c.getDeclaredField(key);f.setAccessible(true);return f.get(o);}catch(NoSuchFieldException e){}}throw new NoSuchFieldException(key);}
 static Object slot(SteamControllerUsb d,int iface)throws Exception{for(Object s:(List<?>)get(d,"slots"))if(((UsbInterface)get(s,"iface")).id==iface)return s;throw new AssertionError();}
 static void input(Object s,byte[] r,int n)throws Exception{Method m=s.getClass().getDeclaredMethod("handleReport",byte[].class,int.class);m.setAccessible(true);synchronized(s){m.invoke(s,r,n);}}
 static void put16(byte[] b,int off,int v){b[off]=(byte)v;b[off+1]=(byte)(v>>8);}
 static boolean near(float a,float b){return Math.abs(a-b)<0.0001f;}
 static byte[] hex(String s){byte[] b=new byte[s.length()/2];for(int i=0;i<b.length;i++)b[i]=(byte)Integer.parseInt(s.substring(2*i,2*i+2),16);return b;}
 // The wired unit's replies (libvirtualgamepad captures/sc26-steam-handshake.txt), framed as GET_REPORT returns them: 01 <type> <len> payload.
 static void realUnit(UsbDeviceConnection io){io.replies.put(0x83,hex("01831e010213000002000000000a2ef9d26804e3854d6a094a0000000ba00f0000"));io.replies.put(0xF200,hex("01f22900e3854d6a4a0000003236653166376566313935350000000046584139393632343033373837000000"));io.replies.put(0xAE01,hex("01ae140146584139393632343033373837000000000000"));io.replies.put(0xAE00,hex("01ae14004d584132473632333036354434000000000000"));}
 static class Events implements UsbDriverListener {
  List<Integer> added=new java.util.concurrent.CopyOnWriteArrayList<>(),removed=new java.util.concurrent.CopyOnWriteArrayList<>();List<float[]> touch=new ArrayList<>(),motion=new ArrayList<>();int states,flags,battery=-1,percent=-1;float lx,ly,lt,rt;
  // Every packet in the order it was handed over: "S" a state ("Sa" with A held), "D1"/"M1"/"U1" a pad event on that touchpad.
  List<String> order=new java.util.concurrent.CopyOnWriteArrayList<>();
  public void reportControllerState(int i,int f,float x,float y,float rx,float ry,float l,float r){order.add((f&ControllerPacket.A_FLAG)!=0?"Sa":"S");states++;flags=f;lx=x;ly=y;lt=l;rt=r;}
  public void reportControllerMotion(int i,byte t,float x,float y,float z){motion.add(new float[]{i,t,x,y,z});}
  public void reportControllerTouch(int i,byte pad,byte event,int ptr,float x,float y,float p){order.add((event==MoonBridge.LI_TOUCH_EVENT_DOWN?"D":event==MoonBridge.LI_TOUCH_EVENT_UP?"U":"M")+pad);touch.add(new float[]{i,pad,event,ptr,x,y,p});}
  public void reportControllerBattery(int i,byte s,byte p){battery=s;percent=p&255;}
  List<SteamControllerAttributes> attrs=new java.util.concurrent.CopyOnWriteArrayList<>();
  public void reportControllerSteamAttributes(int i,SteamControllerAttributes a){attrs.add(a);}
  public void deviceAdded(AbstractController c){added.add(c.getControllerId());}public void deviceRemoved(AbstractController c){removed.add(c.getControllerId());}
 }
 static SteamControllerUsb make(UsbDevice d,UsbDeviceConnection c,Events e){return make(d,c,e,500);}
 static SteamControllerUsb make(UsbDevice d,UsbDeviceConnection c,Events e,int holdMs){return new SteamControllerUsb(d,c,100,new UsbServiceRelay(e),new Context(),true,false,SteamControllerInput.GRIPS_PADDLES,holdMs,false);}
 // The "Rumble hold limit" a fresh install runs with: the setting's default, read from preferences.xml by the script.
 static final int DEFAULT_HOLD=@DEFAULT_HOLD@;
 /** Lets virtual time pass in 40 ms steps while the controller keeps reporting (a silent slot expires after 3 s). */
 static void pass(Object s,long ms)throws Exception{for(long t=0;t<ms;t+=40){SystemClock.now+=40;input(s,state(0x42),54);Handler.runReady();}}
 /** 0x80 rumble reports written to a slot's endpoint: with the motors on, or motors off. */
 static long rumbleWrites(UsbDeviceConnection io,int ep,boolean on){return io.tx.stream().filter(t->t.endpoint==ep&&t.data.length==10&&t.data[0]==(byte)0x80&&((t.data[4]|t.data[5]|t.data[7]|t.data[8])!=0)==on).count();}
 static byte[] state(int id){byte[] r=new byte[id==0x42?54:46];r[0]=(byte)id;r[1]=3;int buttons=1|(1<<6)|(1<<7)|(1<<14)|(1<<20)|(1<<21)|(1<<25)|(1<<28)|(1<<29);for(int i=0;i<4;i++)r[i+2]=(byte)(buttons>>(8*i));
  put16(r,6,32767);put16(r,8,16384);put16(r,10,16384);put16(r,12,-16384);put16(r,14,-32767);put16(r,16,32767);
  int p=id==0x47?20:18;if(id==0x47)put16(r,18,0xabcd);put16(r,p,-16384);put16(r,p+2,16384);put16(r,p+4,16384);put16(r,p+6,16384);put16(r,p+8,-16384);put16(r,p+10,8192);
  put16(r,34,16384);put16(r,36,-8192);put16(r,38,4096);put16(r,40,16384);put16(r,42,-8192);put16(r,44,4096);return r;}
 static byte[] pulse(int side,int count){return new byte[]{(byte)0x81,(byte)side,4,0,0,0,(byte)count,0};}
 static byte[] imu(int id){byte[] r=state(id);put16(r,34,100);put16(r,36,-200);put16(r,38,16384);put16(r,40,-3000);put16(r,42,2000);put16(r,44,1000);return r;}
 static boolean same(float[] a,float[] b){return a[1]==b[1]&&near(a[2],b[2])&&near(a[3],b[3])&&near(a[4],b[4]);}
 static void close(SteamControllerUsb d)throws Exception{d.stop();Handler.runReady();for(Object s:(List<?>)get(d,"slots")){Thread t=(Thread)get(s,"reader");if(t!=null){t.join(1000);check(!t.isAlive(),"slot read thread exits after stop");}}}
 public static void main(String[] args)throws Exception{
  UsbDevice dev=new UsbDevice();check(SteamControllerUsb.canClaimDevice(dev),"2026 puck VID/PID is accepted");dev.product=0x1142;check(!SteamControllerUsb.canClaimDevice(dev),"2015 receiver is not mistaken for the 2026 puck");dev.product=0x1303;check(!SteamControllerUsb.canClaimDevice(dev),"BLE PID is not claimed over USB");dev.product=0x1304;dev.vendor=1;check(!SteamControllerUsb.canClaimDevice(dev),"non-Valve VID is rejected");dev.vendor=0x28de;
  UsbDeviceConnection io=new UsbDeviceConnection();Events e=new Events();SteamControllerUsb d=make(dev,io,e);check(d.start(),"puck starts");Handler.runReady();check(new HashSet<>(io.claims).equals(Set.of(2,3,4,5)),"only controller interfaces 2..5 are claimed even in shuffled descriptor order");check(e.added.isEmpty()&&io.tx.isEmpty(),"empty receiver creates no phantom gamepads and receives no controller writes");
  Object s2=slot(d,2),s3=slot(d,3),s4=slot(d,4),s5=slot(d,5);
  for(int id:new int[]{0x42,0x45,0x47}){byte[] r=state(id);for(int n=1;n<r.length;n++)input(s3,r,n);}input(s3,new byte[]{0x40,2},2);input(s3,new byte[]{0x79,2},1);check(e.added.isEmpty(),"truncated state and wireless reports and lizard reports cannot announce a controller");
  realUnit(io);List<String> attrLines=new ArrayList<>(),attrWarnings=new ArrayList<>();com.limelight.LimeLog.warningHook=m->{if(m.contains("firmware update"))attrWarnings.add(m);};
  input(s5,state(0x42),54);check(e.added.equals(List.of(103)),"first valid report discovers a preconnected controller in the correct slot");List<String> setup=new ArrayList<>();com.limelight.LimeLog.infoHook=m->{if(m.contains("link settings"))setup.add(m);if(m.contains("firmware build")||m.contains("no firmware attributes"))attrLines.add(m);};Handler.runReady();com.limelight.LimeLog.infoHook=null;com.limelight.LimeLog.warningHook=null;UsbDeviceConnection.Tx config=io.tx.get(0);check(config.index==5&&config.value==0x301&&config.data.length==64&&config.data[0]==1&&config.data[1]==(byte)0x87&&config.data[2]==9&&config.data[3]==9&&config.data[4]==0&&config.data[6]==48&&config.data[7]==0x18&&config.data[9]==71&&config.data[10]==0,"settings use report 1 and the actual slot interface, with lizard off, raw IMU and the firmware watchdog left disabled (as Steam and the BLE link leave it)");check(setup.size()==1&&setup.get(0).contains("USB slot 5")&&setup.get(0).contains("IMU mode 0x18")&&setup.get(0).contains("Steam watchdog 0")&&setup.get(0).contains("accepted"),"the connect-time settings write is logged once with its triples and result");
  // Firmware attributes: after the settings write, four feature queries on the slot's interface, each a SET_REPORT then a GET_REPORT of report 1.
  List<UsbDeviceConnection.Tx> queries=io.tx.stream().filter(t->t.value==0x301&&t.data[1]!=(byte)0x87).collect(java.util.stream.Collectors.toList());
  check(queries.size()==4&&queries.stream().allMatch(t->t.index==5&&t.data.length==64&&t.data[0]==1)&&io.tx.indexOf(queries.get(0))>io.tx.indexOf(config)
   &&queries.get(0).data[1]==(byte)0x83&&queries.get(0).data[2]==0&&queries.get(1).data[1]==(byte)0xF2&&queries.get(1).data[2]==1&&queries.get(1).data[3]==0
   &&queries.get(2).data[1]==(byte)0xAE&&queries.get(2).data[2]==0x15&&queries.get(2).data[3]==1&&queries.get(3).data[1]==(byte)0xAE&&queries.get(3).data[2]==0x15&&queries.get(3).data[3]==0,
   "after the settings write the slot asks 83 00, F2 01 00, AE 15 01 and AE 15 00 through feature report 1 of its own interface, as Steam does");
  check(io.gets.size()==4&&io.gets.stream().allMatch(t->t.index==5&&t.value==0x301),"each query is followed by one GET_REPORT of feature report 1 on the same interface");
  check(e.attrs.size()==1&&e.attrs.get(0).transport==MoonBridge.LI_SCATTR_TRANSPORT_PUCK&&e.attrs.get(0).validMask==(MoonBridge.LI_SCATTR_FIRMWARE_BUILD_TIME|MoonBridge.LI_SCATTR_BOOTLOADER_BUILD_TIME|MoonBridge.LI_SCATTR_BOARD_REVISION|MoonBridge.LI_SCATTR_CAPABILITIES|MoonBridge.LI_SCATTR_BUILD_ID|MoonBridge.LI_SCATTR_SERIALS),
   "the puck slot reports one attribute set, transport puck, with the six fields the wired unit answers (no radio or dongle build time)");
  SteamControllerAttributes real=e.attrs.isEmpty()?new SteamControllerAttributes(MoonBridge.LI_SCATTR_TRANSPORT_PUCK):e.attrs.get(0);
  check(real.firmwareBuildTime==0x6A4D85E3&&real.bootloaderBuildTime==0x68D2F92E&&real.boardRevision==0x4A&&real.capabilities==0&&real.buildId.equals("26e1f7ef1955")&&real.unitSerial.equals("FXA9962403787")&&real.boardSerial.equals("MXA2G623065D4"),
   "the real unit's 0x83, 0xF2 and 0xAE replies decode to its build times, board revision, build id and both serials");
  check(((AbstractController)s5).getSteamAttributes()==real,"the slot keeps the attributes so an arrival announced later can send them");
  check(attrLines.size()==1&&attrLines.get(0).contains("USB slot 5: firmware build 2026-07-07 23:04Z (0x6a4d85e3), bootloader 2025-09-23")&&attrLines.get(0).contains("board rev 74")&&attrLines.get(0).contains("build id 26e1f7ef1955")&&attrLines.get(0).contains("serial FXA9962403787 (board MXA2G623065D4)")&&attrLines.get(0).contains("dongle fw n/a"),
   "the stream log shows what is forwarded, with ISO dates");
  check(attrWarnings.size()==1&&attrWarnings.get(0).contains("NEVER start a controller firmware update from Steam while streaming"),"the firmware-update warning is logged with the attributes");
  check((((AbstractController)s5).getCapabilities()&MoonBridge.LI_CCAP_STEAM_ATTRIBUTES)!=0,"arrival advertises LI_CCAP_STEAM_ATTRIBUTES");
  check((e.flags&(ControllerPacket.A_FLAG|ControllerPacket.PLAY_FLAG|ControllerPacket.BACK_FLAG|ControllerPacket.PADDLE1_FLAG|ControllerPacket.LEFT_GRIP_TOUCH_FLAG|ControllerPacket.RIGHT_GRIP_TOUCH_FLAG|ControllerPacket.RIGHT_STICK_TOUCH_FLAG))==(ControllerPacket.A_FLAG|ControllerPacket.PLAY_FLAG|ControllerPacket.BACK_FLAG|ControllerPacket.PADDLE1_FLAG|ControllerPacket.LEFT_GRIP_TOUCH_FLAG|ControllerPacket.RIGHT_GRIP_TOUCH_FLAG|ControllerPacket.RIGHT_STICK_TOUCH_FLAG),"buttons, paddles, start/back and capacitive sensors reach the shared mapping");
  check(near(e.lx,16384f/32767)&&near(e.ly,16384f/32767)&&e.lt==1&&near(e.rt,16384f/32767),"stick signs and analog trigger scaling match the BLE/host convention");
  check(e.touch.size()==2&&e.touch.get(0)[1]==0&&e.touch.get(1)[1]==1&&near(e.touch.get(0)[4],.25f)&&near(e.touch.get(0)[5],.25f)&&near(e.touch.get(1)[4],.75f)&&near(e.touch.get(1)[6],.25f),"both touchpads retain independent positions and pressure");
  check(e.motion.size()==2&&near(e.motion.get(0)[2],1000)&&near(e.motion.get(0)[3],250)&&near(e.motion.get(0)[4],500)&&near(e.motion.get(1)[2],9.80665f),"gyro and accelerometer units and axes match the host protocol");
  int old=e.states;input(s5,state(0x42),54);check(e.states==old&&e.touch.size()==2,"unchanged buttons and touch moves are deduplicated");
  input(s2,state(0x45),46);input(s4,state(0x47),46);check(e.added.containsAll(List.of(100,102))&&e.touch.size()==6&&near(e.touch.get(4)[4],.25f)&&near(e.touch.get(5)[4],.75f),"0x45 and timestamped 0x47 reports decode without shifting pad or IMU fields");Handler.runReady();
  e.motion.clear();input(s5,imu(0x42),54);input(s4,imu(0x47),46);input(s2,imu(0x45),46);check(e.motion.size()==6&&same(e.motion.get(0),e.motion.get(2))&&same(e.motion.get(2),e.motion.get(4))&&same(e.motion.get(1),e.motion.get(3))&&same(e.motion.get(3),e.motion.get(5)),"a wired 0x42 report, a puck 0x47 frame and a 0x45 frame with the same IMU words report the same gyro and accel vectors");
  check(e.motion.get(0)[1]==MoonBridge.LI_MOTION_TYPE_GYRO&&near(e.motion.get(0)[2],-3000*(2000f/32768f))&&near(e.motion.get(0)[3],1000*(2000f/32768f))&&near(e.motion.get(0)[4],-2000*(2000f/32768f))&&e.motion.get(1)[1]==MoonBridge.LI_MOTION_TYPE_ACCEL&&near(e.motion.get(1)[2],100*(2f*9.80665f/32768f))&&near(e.motion.get(1)[3],16384*(2f*9.80665f/32768f))&&near(e.motion.get(1)[4],200*(2f*9.80665f/32768f)),"the wired IMU words map as x, z, -y at 2000 deg/s and 2 g full scale, as the real unit's capture integrates");
  List<String> imuLines=new ArrayList<>();com.limelight.LimeLog.infoHook=m->{if(m.contains("IMU (raw"))imuLines.add(m);};input(s5,imu(0x42),54);SystemClock.now+=10_000;input(s5,imu(0x42),54);com.limelight.LimeLog.infoHook=null;check(imuLines.size()==1&&imuLines.get(0).contains("USB slot 5: IMU (raw, report 0x42)")&&imuLines.get(0).contains("accel 100 -200 16384 gyro -3000 2000 1000")&&imuLines.get(0).contains("4 reports in window, 3 repeated the previous IMU words"),"the wired slot logs its raw IMU words, report format and repeated-block count at most every 10 s");
  check((((AbstractController)s5).getCapabilities()&MoonBridge.LI_CCAP_SC26_BUTTONS)!=0,"arrival advertises authoritative SC2026 clicks");
  byte[] clicks=state(0x42);clicks[5]|=4;clicks[4]|=(byte)128;input(s5,clicks,54);
  check((e.flags&(ControllerPacket.LEFT_PAD_CLICK_FLAG|ControllerPacket.RIGHT_PAD_CLICK_FLAG|ControllerPacket.LEFT_TRIGGER_CLICK_FLAG|ControllerPacket.RIGHT_TRIGGER_CLICK_FLAG|ControllerPacket.TOUCHPAD_FLAG))==(ControllerPacket.LEFT_PAD_CLICK_FLAG|ControllerPacket.RIGHT_TRIGGER_CLICK_FLAG|ControllerPacket.TOUCHPAD_FLAG),"physical left pad and right trigger clicks stay independent of other touched pad and analog triggers");
  input(s5,state(0x42),54);check((e.flags&(ControllerPacket.LEFT_PAD_CLICK_FLAG|ControllerPacket.RIGHT_TRIGGER_CLICK_FLAG))==0,"physical click releases survive state deduplication");
  input(s3,state(0x42),54);Handler.runReady();check(new HashSet<>(e.added).equals(Set.of(100,101,102,103)),"four concurrent controllers have independent identities");
  // Listener attachment replays input without creating a new physical link or re-querying identity.
  Map<Integer,SteamControllerAttributes> replayedAttributes=new HashMap<>();
  Events rebound=new Events(){@Override public void deviceAdded(AbstractController c){super.deviceAdded(c);replayedAttributes.put(c.getControllerId(),c.getSteamAttributes());}};
  int readsBeforeReplay=io.gets.size();d.reportAttachedControllers(rebound);
  check(new HashSet<>(rebound.added).equals(Set.of(100,101,102,103)),"service rebind replays every active controller");
  check(replayedAttributes.size()==4&&replayedAttributes.values().stream().allMatch(Objects::nonNull)&&replayedAttributes.get(103)==real&&((AbstractController)s5).getSteamAttributes()==real,"replayed arrivals retain each connected slot's queried attributes");
  int statesBeforeReplay=e.states,touchesBeforeReplay=e.touch.size();input(s5,state(0x42),54);Handler.runReady();
  check(e.states==statesBeforeReplay+1&&e.touch.size()==touchesBeforeReplay+2,"listener attachment still resets input deduplication and replays held touches");
  check(io.gets.size()==readsBeforeReplay,"listener attachment preserves the one-query-per-link attribute budget");
  // Stream focus regained: the handler released this controller on the host while it was unfocused and asks for a replay.
  int statesBeforeFocus=e.states,touchesBeforeFocus=e.touch.size();((AbstractController)s5).requestInputReplay();
  check(e.states==statesBeforeFocus&&e.touch.size()==touchesBeforeFocus,"a replay request sends nothing by itself (it may be made under the listener's lock)");
  input(s5,state(0x42),54);
  check(e.states==statesBeforeFocus+1&&e.touch.size()==touchesBeforeFocus+2&&e.touch.get(touchesBeforeFocus)[2]==MoonBridge.LI_TOUCH_EVENT_DOWN&&e.touch.get(touchesBeforeFocus+1)[2]==MoonBridge.LI_TOUCH_EVENT_DOWN&&e.touch.get(touchesBeforeFocus)[1]!=e.touch.get(touchesBeforeFocus+1)[1],
   "after a focus regain the next report resends the unchanged state and a DOWN for the finger resting on each pad");
  input(s5,state(0x42),54);check(e.states==statesBeforeFocus+1&&e.touch.size()==touchesBeforeFocus+2,"one replay per request: the following unchanged report is deduplicated again");
  byte[] battery=new byte[15];battery[0]=0x43;battery[1]=4;battery[2]=100;input(s5,battery,14);check(e.battery==-1,"truncated battery report is ignored");input(s5,battery,15);check(e.battery==MoonBridge.LI_BATTERY_STATE_FULL&&e.percent==100,"battery state and level are forwarded");
  AbstractController c5=(AbstractController)s5;io.tx.clear();for(int id=0x80;id<=0x85;id++){int n=new int[]{10,8,4,10,9,4}[id-0x80];byte[] r=new byte[n];r[0]=(byte)id;r[1]=1;if(id==0x81)r[6]=1;c5.steamHaptic(r);Handler.runReady();check(io.tx.get(io.tx.size()-1).endpoint==5&&Arrays.equals(io.tx.get(io.tx.size()-1).data,r),"native haptic report "+Integer.toHexString(id)+" reaches only its slot unchanged");}
  int sent=io.tx.size();c5.steamHaptic(new byte[]{(byte)0x81,1});c5.steamHaptic(new byte[64]);for(int side=3;side<256;side++)c5.steamHaptic(pulse(side,0));Handler.runReady();check(io.tx.size()==sent,"invalid haptic IDs, lengths and sides cause no USB writes");
  io.replies.clear();e.attrs.clear();int getsBefore=io.gets.size();
  c5.steamHaptic(pulse(0,1));input(s5,new byte[]{0x79,1},2);check(((AbstractController)s5).getSteamAttributes()==null,"a wireless disconnect forgets the attributes (the slot may host another controller next)");input(s5,state(0x42),54);io.tx.clear();Handler.runReady();check(io.tx.stream().noneMatch(t->t.endpoint==5),"queued feedback from a disconnected generation is not replayed after reconnect");
  check(io.gets.size()==getsBefore+4&&e.attrs.isEmpty()&&((AbstractController)s5).getSteamAttributes()==null,"reconnect asks again; a unit that answers no query is reported to nobody and keeps no attributes");check(e.removed.equals(List.of(103))&&e.added.stream().filter(i->i==103).count()==2&&e.states>old,"wireless disconnect removes only its slot and reconnect resends held input");
  // Fill the bounded queue while the output worker is held. A stop must survive effects.
  byte[] zeroDuration=pulse(0,5);zeroDuration[2]=0;c5.steamHaptic(zeroDuration);for(int i=0;i<100;i++)c5.steamHaptic(pulse(1,1));check(((ArrayDeque<?>)get(s5,"outputs")).size()<=32,"effect overload keeps the output queue bounded");io.tx.clear();Handler.runReady();check(io.tx.stream().anyMatch(t->Arrays.equals(t.data,zeroDuration)),"zero-duration motor stop survives effect overload");
  io.tx.clear();c5.rumble((short)1234,(short)5678);Handler.runReady();SystemClock.now+=40;Handler.runReady();check(io.tx.stream().filter(t->t.endpoint==5&&t.data[0]==(byte)0x80).count()==2,"rumble refreshes at 40 ms without host reissuance");SystemClock.now+=500;Handler.runReady();check(io.tx.stream().anyMatch(t->t.endpoint==5&&t.data.length==10&&t.data[4]==0&&t.data[5]==0&&t.data[7]==0&&t.data[8]==0),"rumble hold deadline sends motors off");
  // A tolerated transfer failure must not discard a motor-stop command.
  byte[] motorStop=pulse(0,0);io.tx.clear();io.failOut=true;c5.steamHaptic(motorStop);Handler.runReady();
  check((boolean)get(s5,"connected")&&((ArrayDeque<?>)get(s5,"outputs")).size()==1,"failed stop remains queued while the slot tolerates a transient error");
  int attempts=io.tx.size();Handler.runReady();check(io.tx.size()==attempts,"failed stop retry waits instead of spinning");
  for(int i=0;i<100;i++)c5.steamHaptic(pulse(1,1));
  check(((ArrayDeque<?>)get(s5,"outputs")).size()<=32,"retained stop shares the bounded output queue under overload");
  io.failOut=false;io.tx.clear();SystemClock.now+=40;Handler.runReady();
  check(!io.tx.isEmpty()&&Arrays.equals(io.tx.get(0).data,motorStop),"recovered USB link sends the retained stop before later effects");
  io.failOut=true;c5.steamHaptic(motorStop);Handler.runReady();input(s5,new byte[]{0x79,1},2);input(s5,state(0x42),54);
  io.failOut=false;io.tx.clear();SystemClock.now+=40;Handler.runReady();
  check(io.tx.stream().noneMatch(t->Arrays.equals(t.data,motorStop)),"disconnect cancels a pending stop retry before a new controller generation");
  // Stops retry autonomously; a retained stop is one strike however often it is retried, and
  // the retry backs off (40, 80, 160 ms ...) so a stalled pipe does not spend the failure budget.
  io.failOut=true;io.tx.clear();c5.steamHaptic(motorStop);Handler.runReady();
  SystemClock.now+=40;Handler.runReady();check((boolean)get(s5,"connected"),"two failed stop attempts retain the slot");
  SystemClock.now+=80;Handler.runReady();int stopTries=io.tx.size();check(stopTries==3&&(boolean)get(s5,"connected"),"a third failed stop retry is not a third strike");
  SystemClock.now+=100;Handler.runReady();check(io.tx.size()==stopTries,"stop retries back off after each failure");
  SystemClock.now+=60;Handler.runReady();check(io.tx.size()==stopTries+1&&(boolean)get(s5,"connected"),"the backed-off retry fires at 160 ms and the slot is retained");
  io.failOut=false;SystemClock.now+=1000;input(s5,state(0x42),54);Handler.runReady();
  check(io.tx.stream().anyMatch(t->t.endpoint==5&&Arrays.equals(t.data,motorStop))&&((ArrayDeque<?>)get(s5,"outputs")).isEmpty(),"the retained stop is delivered once the pipe recovers");
  // Latest 0x80 state supersedes an obsolete stop, even while it awaits retry.
  io.failOut=true;c5.rumble((short)0,(short)0);Handler.runReady();
  c5.rumble((short)1,(short)2);io.failOut=false;io.tx.clear();SystemClock.now+=40;Handler.runReady();
  check(io.tx.stream().noneMatch(t->t.endpoint==5&&t.data[0]==(byte)0x80&&t.data[4]==0&&t.data[7]==0),"new rumble supersedes an obsolete pending rumble stop");
  c5.rumble((short)0,(short)0);Handler.runReady();
  io.failOut=true;c5.steamHaptic(pulse(0,1));Handler.runReady();check((boolean)get(s5,"connected"),"one short USB output transfer does not retire the slot (Android reports a timeout, a STALL and a detach alike)");for(int i=0;i<2;i++){c5.steamHaptic(pulse(0,1));Handler.runReady();}check(!(boolean)get(s5,"connected"),"three consecutive short USB output transfers retire the affected slot");input(s5,state(0x42),54);check(!(boolean)get(s5,"connected"),"failed output has a reconnect backoff");io.failOut=false;SystemClock.now+=1000;input(s5,state(0x42),54);Handler.runReady();check((boolean)get(s5,"connected"),"later state recovers after transient output failure");
  io.failControl=true;SystemClock.now+=1000;Handler.runReady();check((boolean)get(s5,"connected"),"one feature keepalive failure does not retire the slot");for(int i=0;i<2;i++){SystemClock.now+=1000;Handler.runReady();}check(!(boolean)get(s5,"connected"),"three consecutive keepalive failures retire the slot");io.failControl=false;SystemClock.now+=1000;input(s5,state(0x42),54);Handler.runReady();check((boolean)get(s5,"connected"),"state reconnects after feature failure");
  close(d);d.stop();Handler.runReady();check(io.closes==1&&new HashSet<>(io.releases).equals(Set.of(2,3,4,5)),"stop closes once and releases only owned controller interfaces");check(io.tx.stream().anyMatch(t->t.value==0x301&&t.data[4]==1&&t.data[7]==0&&t.data[9]==71&&t.data[10]==0),"stop restores lizard mode, disables raw IMU and leaves the watchdog disabled");int adds=e.added.size();check(!d.start()&&e.added.size()==adds,"stopped receiver cannot restart on its retired output thread");
  UsbDeviceConnection fail=new UsbDeviceConnection();fail.failClaim=3;SteamControllerUsb bad=make(new UsbDevice(),fail,new Events());check(!bad.start()&&fail.closes==1&&fail.releases.equals(List.of(5)),"partial claim failure releases prior claims and closes the connection");
  UsbDevice wired=new UsbDevice();wired.product=0x1302;wired.interfaces=new UsbInterface[]{new UsbInterface(0,false)};UsbDeviceConnection wi=new UsbDeviceConnection();Events we=new Events();SteamControllerUsb wd=make(wired,wi,we);check(wd.start(),"direct wired SC2026 uses the same transport");Object ws=slot(wd,0);wi.replies.put(0x83,hex("01831e010213000002000000000a2ef9d26804e3854d6a094a0000000ba00f0000"));List<String> wiredSetup=new ArrayList<>();com.limelight.LimeLog.infoHook=m->{if(m.contains("link settings"))wiredSetup.add(m);};input(ws,state(0x42),54);Handler.runReady();check(wi.tx.stream().anyMatch(t->t.index==0&&t.value==0x301&&t.data[1]==(byte)0x87&&t.data[3]==9&&t.data[4]==0&&t.data[6]==48&&t.data[7]==0x18&&t.data[9]==71&&t.data[10]==0),"a cable-connected SC2026 (PID 0x1302) gets lizard off, the raw IMU on and the Steam watchdog disabled through feature report 1 on interface 0");SystemClock.now+=1000;Handler.runReady();check(wi.tx.stream().filter(t->t.value==0x301).count()>=2&&wiredSetup.size()==1&&wiredSetup.get(0).contains("USB slot 0")&&wiredSetup.get(0).contains("accepted"),"the keep-alive repeats the settings write without logging it again");wi.failControl=true;SystemClock.now+=1000;Handler.runReady();wi.failControl=false;check(wiredSetup.size()==2&&wiredSetup.get(1).contains("write failed")&&(boolean)get(ws,"connected"),"a failed settings write is logged once and does not retire the wired slot");com.limelight.LimeLog.infoHook=null;
  check(we.attrs.size()==1&&we.attrs.get(0).transport==MoonBridge.LI_SCATTR_TRANSPORT_USB&&we.attrs.get(0).validMask==(MoonBridge.LI_SCATTR_FIRMWARE_BUILD_TIME|MoonBridge.LI_SCATTR_BOOTLOADER_BUILD_TIME|MoonBridge.LI_SCATTR_BOARD_REVISION|MoonBridge.LI_SCATTR_CAPABILITIES)&&we.attrs.get(0).buildId.isEmpty()&&we.attrs.get(0).unitSerial.isEmpty()&&wi.gets.size()==4,
   "a cable-connected unit reports transport usb; when only 0x83 answers, the mask carries just its four fields and the strings stay empty");
  List<SteamControllerAttributes> wiredReplay=new ArrayList<>();int wiredReads=wi.gets.size();
  wd.reportAttachedControllers(new Events(){@Override public void deviceAdded(AbstractController c){wiredReplay.add(c.getSteamAttributes());}});
  check(wiredReplay.size()==1&&wiredReplay.get(0)==we.attrs.get(0)&&wi.gets.size()==wiredReads,"wired listener replay also retains cached attributes without new queries");
  ((AbstractController)ws).steamHaptic(pulse(1,1));Handler.runReady();check(wi.tx.stream().anyMatch(t->t.index==0&&t.value==0x281&&t.data.length==8),"without interrupt OUT, haptics use HID SET_REPORT(output) on the proper interface");close(wd);
  // A transient first settings failure must not permanently skip the one-time attributes.
  UsbDeviceConnection recoverIo=new UsbDeviceConnection();Events recoverEvents=new Events();
  SteamControllerUsb recover=make(wired,recoverIo,recoverEvents);recover.start();Object recoverSlot=slot(recover,0);
  realUnit(recoverIo);recoverIo.failControl=true;input(recoverSlot,state(0x42),54);Handler.runReady();
  check((boolean)get(recoverSlot,"connected")&&recoverEvents.attrs.isEmpty()&&recoverIo.gets.isEmpty(),"a rejected initial setup keeps the USB slot live and defers attributes");
  recoverIo.failControl=false;SystemClock.now+=1000;Handler.runReady();
  check(recoverEvents.attrs.size()==1&&recoverIo.gets.size()==4&&((AbstractController)recoverSlot).getSteamAttributes()==recoverEvents.attrs.get(0),"the first successful keep-alive after setup failure reads and forwards attributes");
  int recoveredReads=recoverIo.gets.size();SystemClock.now+=1000;Handler.runReady();
  check(recoverIo.gets.size()==recoveredReads,"later successful keep-alives do not repeat the attribute queries");close(recover);
  // The order inside one sample, on the cable (0x42) and the puck (timestamped 0x47). The host makes
  // a report of every packet: a pad's MOVE or UP must leave ahead of the sample's state, a DOWN behind it.
  for(int id:new int[]{0x42,0x47}){
   String link=id==0x42?"cable 0x42":"puck 0x47";int n=id==0x42?54:46,pad=id==0x47?20:18;
   UsbDeviceConnection orderIo=new UsbDeviceConnection();Events oe=new Events();SteamControllerUsb od=make(id==0x42?wired:new UsbDevice(),orderIo,oe);od.start();Object os=slot(od,id==0x42?0:2);
   byte[] r=state(id);input(os,r,n);Handler.runReady();
   check(oe.order.equals(List.of("Sa","D0","D1")),link+": the first report's state leaves ahead of the touches it comes with "+oe.order);
   oe.order.clear();r[2]^=1;put16(r,pad+6,20000);input(os,r,n);
   check(oe.order.equals(List.of("M1","S")),link+": a button change and a pad move in one sample leave as MOVE, then state "+oe.order);
   oe.order.clear();r[2]^=1;r[4]&=~(1<<5);input(os,r,n);
   check(oe.order.equals(List.of("U1","Sa")),link+": a button change and a lift in one sample leave as UP, then state "+oe.order);
   oe.order.clear();r[2]^=1;r[4]|=1<<5;put16(r,pad,-20000);input(os,r,n);
   check(oe.order.equals(List.of("M0","S","D1")),link+": a button change, a move on one pad and a first touch on the other leave as MOVE, state, DOWN "+oe.order);
   oe.order.clear();put16(r,pad,-10000);input(os,r,n);r[2]^=1;input(os,r,n);input(os,r,n);
   check(oe.order.equals(List.of("M0","Sa")),link+": a pad-only sample is one MOVE, a state-only sample one state, an unchanged sample nothing "+oe.order);
   close(od);
  }
  // The actual service forwarders must tolerate an unbound listener and deliver to its replacement.
  UsbServiceRelay relay=new UsbServiceRelay(null);SteamControllerAttributes forwarded=new SteamControllerAttributes(MoonBridge.LI_SCATTR_TRANSPORT_USB);
  relay.reportControllerSteamAttributes(100,forwarded);relay.listener=recoverEvents;int forwardedBefore=recoverEvents.attrs.size();
  relay.reportControllerSteamAttributes(100,forwarded);
  check(recoverEvents.attrs.size()==forwardedBefore+1&&recoverEvents.attrs.get(forwardedBefore)==forwarded,"the USB service delivers late attributes to the current listener and safely ignores an absent listener");
  // An ordinary rumble (the host's motor values) arrives once and lasts until the host's zero. The hold
  // limit a fresh install runs with must not cut it short; a host that falls silent is cut off after 60 s.
  {UsbDeviceConnection ri=new UsbDeviceConnection();Events re=new Events();SteamControllerUsb rd=make(new UsbDevice(),ri,re,DEFAULT_HOLD);rd.start();Object rs=slot(rd,2);AbstractController rc=(AbstractController)rs;
   input(rs,state(0x42),54);Handler.runReady();ri.tx.clear();
   rc.rumble((short)1234,(short)5678);Handler.runReady();pass(rs,2000);
   long on=rumbleWrites(ri,2,true);pass(rs,80);
   check(on>=45&&rumbleWrites(ri,2,true)>on&&rumbleWrites(ri,2,false)==0,"default hold limit ("+DEFAULT_HOLD+"): one ordinary rumble command is still re-sent every 40 ms after 2 s, with no motors off ("+on+" writes in 2 s)");
   rc.rumble((short)0,(short)0);Handler.runReady();on=rumbleWrites(ri,2,true);
   boolean off=rumbleWrites(ri,2,false)==1;pass(rs,400);
   check(off&&rumbleWrites(ri,2,true)==on&&rumbleWrites(ri,2,false)==1,"the host's zero stops an ordinary rumble at once: one motors off and no further re-send");
   ri.tx.clear();rc.rumble((short)1234,(short)5678);Handler.runReady();pass(rs,59_800);
   on=rumbleWrites(ri,2,true);pass(rs,80);
   boolean alive=rumbleWrites(ri,2,true)>on&&rumbleWrites(ri,2,false)==0;
   pass(rs,400);on=rumbleWrites(ri,2,true);pass(rs,400);
   check(alive&&rumbleWrites(ri,2,false)==1&&rumbleWrites(ri,2,true)==on,"default hold limit: a host that falls silent is re-sent for 60 s (still at 59.9 s), then one motors off ends it");
   // Steam's own 0x80 report is not an ordinary rumble: Steam sends it again while its rumble lasts.
   byte[] steamRumble={(byte)0x80,0,0,0,0x10,0x27,0,0x10,0x27,0};
   ri.tx.clear();rc.steamHaptic(steamRumble);Handler.runReady();pass(rs,400);
   boolean held=rumbleWrites(ri,2,true)>=9&&rumbleWrites(ri,2,false)==0;pass(rs,200);on=rumbleWrites(ri,2,true);pass(rs,400);
   check(held&&rumbleWrites(ri,2,false)==1&&rumbleWrites(ri,2,true)==on,"default hold limit: one of Steam's own 0x80 reports is held 0.5 s as before, then motors off");
   ri.tx.clear();for(int i=0;i<50;i++){rc.steamHaptic(steamRumble);Handler.runReady();pass(rs,40);}
   boolean steady=rumbleWrites(ri,2,false)==0&&rumbleWrites(ri,2,true)>=50;
   rc.steamHaptic(new byte[]{(byte)0x80,0,0,0,0,0,0,0,0,0});Handler.runReady();on=rumbleWrites(ri,2,true);pass(rs,400);
   check(steady&&rumbleWrites(ri,2,false)==1&&rumbleWrites(ri,2,true)==on,"Steam's 0x80 sent again every 40 ms for 2 s is never interrupted, and Steam's zero stops it at once");
   ri.tx.clear();rc.rumble((short)1234,(short)5678);Handler.runReady();pass(rs,1000);close(rd);on=rumbleWrites(ri,2,true);SystemClock.now+=400;Handler.runReady();
   check(ri.tx.stream().anyMatch(t->t.endpoint==2&&t.data.length==10&&t.data[0]==(byte)0x80&&(t.data[4]|t.data[5]|t.data[7]|t.data[8])==0)&&rumbleWrites(ri,2,true)==on,"the end of the stream stops an ordinary rumble that was still running");}
  // A chosen hold limit still ends both kinds, for hosts that never send the zero.
  {UsbDeviceConnection ri=new UsbDeviceConnection();Events re=new Events();SteamControllerUsb rd=make(new UsbDevice(),ri,re,2000);rd.start();Object rs=slot(rd,2);AbstractController rc=(AbstractController)rs;
   input(rs,state(0x42),54);Handler.runReady();ri.tx.clear();
   rc.rumble((short)1234,(short)5678);Handler.runReady();pass(rs,1900);
   boolean alive=rumbleWrites(ri,2,false)==0;pass(rs,200);long on=rumbleWrites(ri,2,true);pass(rs,400);
   check(alive&&rumbleWrites(ri,2,false)==1&&rumbleWrites(ri,2,true)==on,"a chosen hold limit of 2 s ends an ordinary rumble after 2 s");
   ri.tx.clear();rc.steamHaptic(new byte[]{(byte)0x80,0,0,0,0x10,0x27,0,0x10,0x27,0});Handler.runReady();pass(rs,1900);
   alive=rumbleWrites(ri,2,false)==0;pass(rs,200);on=rumbleWrites(ri,2,true);pass(rs,400);
   check(alive&&rumbleWrites(ri,2,false)==1&&rumbleWrites(ri,2,true)==on,"and holds one of Steam's own 0x80 reports as long, as before");close(rd);}
  UsbDevice liveDevice=new UsbDevice();UsbDeviceConnection liveIo=new UsbDeviceConnection();Events liveEvents=new Events();SteamControllerUsb live=make(liveDevice,liveIo,liveEvents);live.start();
  liveIo.receive(2,state(0x42));for(int i=0;i<200&&liveEvents.added.isEmpty();i++)Thread.sleep(5);
  check(liveEvents.added.equals(List.of(100)),"actual read loop discovers a controller from interrupt IN");
  synchronized(slot(live,2)){SystemClock.now+=3001;}
  for(int i=0;i<200&&liveEvents.removed.isEmpty();i++)Thread.sleep(5);
  check(liveEvents.removed.equals(List.of(100)),"silent input expires through the actual read loop without a detach broadcast");close(live);
  System.out.println(checks+" checks, "+failed+" failures");if(failed!=0)System.exit(1);
 }
}
'''
# Exercise the same service listener hop used by wired and puck controllers, including
# the interface default if a new callback was accidentally omitted from the service.
service = (JAVA/'com/limelight/binding/input/driver/UsbDriverService.java').read_text()
forwarders = service[service.index('    @Override\n    public void reportControllerState('):service.index('    public class UsbEventReceiver')]
STUBS['UsbServiceRelay.java'] = """import java.util.*;import com.limelight.binding.input.driver.*;
import com.limelight.nvstream.input.SteamControllerAttributes;
public class UsbServiceRelay implements UsbDriverListener {
 public volatile UsbDriverListener listener;
 private final List<AbstractController> controllers=new ArrayList<>();
 public UsbServiceRelay(UsbDriverListener l){listener=l;}
""" + forwarders + '}\n'
def default_rumble_hold():
    """The hold limit a fresh install runs with: the setting's default, which the reader of the setting must share."""
    xml = (ROOT/'app/src/main/res/xml/preferences.xml').read_text()
    at = xml.index('@array/steam_controller_rumble_hold_names')
    block = xml[xml.rindex('<ListPreference', 0, at):xml.index('/>', at)]
    key = re.search(r'android:key="([^"]+)"', block).group(1)
    default = re.search(r'android:defaultValue="([^"]+)"', block).group(1)
    config = (JAVA/'com/limelight/preferences/PreferenceConfiguration.java').read_text()
    assert f'STEAM_CONTROLLER_RUMBLE_HOLD_PREF_STRING = "{key}";' in config, key
    assert f'prefs.getString(STEAM_CONTROLLER_RUMBLE_HOLD_PREF_STRING, "{default}")' in config, default
    return int(default)
TEST = TEST.replace('@DEFAULT_HOLD@', str(default_rumble_hold()))
with tempfile.TemporaryDirectory() as temp:
    work=Path(temp)
    constants = re.findall(r'public static final (?:byte|short|int) LI_(?:CCAP|CTYPE|TOUCH_EVENT|BATTERY_STATE|MOTION_TYPE|SCATTR)[^;]+;', (JAVA/'com/limelight/nvstream/jni/MoonBridge.java').read_text())
    STUBS['com/limelight/nvstream/jni/MoonBridge.java']='package com.limelight.nvstream.jni; public class MoonBridge {'+'\n'.join(constants)+'}'
    STUBS['UsbRegression.java']=TEST
    for name,source in STUBS.items():
        p=work/name;p.parent.mkdir(parents=True,exist_ok=True);p.write_text(source)
    sources=list(work.rglob('*.java'))+[JAVA/p for p in (
        'com/limelight/binding/input/driver/AbstractController.java',
        'com/limelight/binding/input/driver/UsbDriverListener.java',
        'com/limelight/binding/input/driver/SteamControllerInput.java',
        'com/limelight/binding/input/driver/SteamPadSmoother.java',
        'com/limelight/binding/input/driver/SteamControllerUsb.java',
        'com/limelight/nvstream/input/ControllerPacket.java',
        'com/limelight/nvstream/input/SteamControllerAttributes.java')]
    subprocess.run(['java','com.sun.tools.javac.Main','-d',str(work/'classes'),*map(str,sources)],check=True)
    raise SystemExit(subprocess.run(['java','-cp',str(work/'classes'),'UsbRegression'],timeout=30).returncode)
