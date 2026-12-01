#!/usr/bin/env python3
"""Steam Controller pad re-timing: the planner in virtual time, then the real input class.

The planner (SteamPadSmoother) is pure, so its plan is checked exactly against a simulated
clock. The second half runs the production SteamControllerInput with its worker thread against
boundary fakes and real time; those checks only count and order events, they do not measure
the pace. No device, SDK or Bluetooth link is used (JDK 17+).
"""
import pathlib
import re
import subprocess
import sys
import tempfile

ROOT = pathlib.Path(__file__).resolve().parents[2]
JAVA = ROOT / 'app/src/main/java'

STUBS = {
 'android/content/Context.java': '''package android.content; public class Context { public static final int MODE_PRIVATE=0;
 public Context getApplicationContext(){return this;} public SharedPreferences getSharedPreferences(String n,int m){return new SharedPreferences();} }''',
 'android/content/SharedPreferences.java': '''package android.content; public class SharedPreferences {
 public float getFloat(String k,float d){return d;} public Editor edit(){return new Editor();}
 public static class Editor { public Editor putFloat(String k,float v){return this;} public void apply(){} } }''',
 'android/os/SystemClock.java': 'package android.os; public class SystemClock { public static long uptimeMillis(){return System.nanoTime()/1000000L;} }',
 'com/limelight/LimeLog.java': '''package com.limelight; public class LimeLog {
 public static final java.util.List<String> lines=java.util.Collections.synchronizedList(new java.util.ArrayList<>());
 public static void info(String s){lines.add(s);} public static void warning(String s){lines.add(s);} }''',
}

TEST = r'''package com.limelight.binding.input.driver;
import java.util.*;
import android.content.Context;
import com.limelight.nvstream.jni.MoonBridge;
public class PadSmoothingRegression {
 static int checks,failed;
 static void check(boolean ok,String name){checks++;System.out.println((ok?"PASS ":"FAIL ")+name);if(!ok)failed++;}
 static final long MS=1_000_000L;
 static boolean near(float a,float b){return Math.abs(a-b)<1e-5f;}

 // ----- the planner, in virtual time -----
 static final class Out { final long at; final SteamPadSmoother.Event e; Out(long at,SteamPadSmoother.Event e){this.at=at;this.e=e;} }
 /** Plays the worker: takes what is due every 0.25 ms of virtual time up to untilNs. */
 static long drain(SteamPadSmoother s,long fromNs,long untilNs,List<Out> out){
  long t=fromNs;
  for(;t<=untilNs;t+=MS/4){for(SteamPadSmoother.Event e:s.take(t))out.add(new Out(t,e));}
  return t;
 }
 static List<Out> moves(List<Out> all,int pad){List<Out> m=new ArrayList<>();for(Out o:all)if(o.e.type==SteamPadSmoother.MOVE&&o.e.pad==pad)m.add(o);return m;}

 static void planner(){
  check(SteamPadSmoother.stepsFor(4*MS)==1&&SteamPadSmoother.stepsFor(6*MS)==1&&SteamPadSmoother.stepsFor(0)==1,
        "a link at the wired cadence (or not measured yet) is passed through, one event per sample");
  check(SteamPadSmoother.stepsFor(7500000)==3&&SteamPadSmoother.stepsFor(11250000)==4&&SteamPadSmoother.stepsFor(15*MS)==5,
        "Bluetooth intervals of 7.5, 11.25 and 15 ms are divided into 3, 4 and 5 steps");
  check(SteamPadSmoother.stepsFor(500*MS)==12,"a stall is capped at 12 steps");
  for(long interval:new long[]{7500000,11250000,15*MS,20*MS,40*MS,500*MS}){
   long span=Math.min(interval,SteamPadSmoother.MAX_INTERVAL_NS);
   if(span/SteamPadSmoother.stepsFor(interval)>SteamPadSmoother.MAX_STEP_NS){check(false,"step gap above the limit at "+interval);return;}
  }
  check(true,"no planned gap between steps exceeds 3.5 ms, below the host driver's 4 ms repeat timer");

  // A steady swipe at a 15 ms link: down, three samples 5 % of the pad apart, lift.
  SteamPadSmoother s=new SteamPadSmoother();List<Out> out=new ArrayList<>();
  s.sample(1,0,15*MS,true,0.10f,0.5f,0.5f);
  long t=drain(s,0,14*MS,out);
  check(out.size()==1&&out.get(0).e.type==SteamPadSmoother.DOWN&&out.get(0).at==0&&near(out.get(0).e.x,0.10f)&&out.get(0).e.pad==1,
        "the touch goes down at once, at the sampled position");
  s.sample(1,15*MS,15*MS,true,0.15f,0.5f,0.5f);t=drain(s,t,29*MS+3*MS/4,out);
  s.sample(1,30*MS,15*MS,true,0.20f,0.5f,0.5f);t=drain(s,t,44*MS+3*MS/4,out);
  s.sample(1,45*MS,15*MS,true,0.25f,0.5f,0.5f);t=drain(s,t,59*MS+3*MS/4,out);
  s.sample(1,60*MS,15*MS,false,0,0,0);t=drain(s,t,80*MS,out);
  List<Out> m=moves(out,1);
  check(m.size()==15,"three samples become fifteen moves ("+m.size()+")");
  boolean even=m.size()==15,paced=m.size()==15;float prev=0.10f;
  for(int i=0;i<m.size();i++){
   even&=near(m.get(i).e.x-prev,0.01f);prev=m.get(i).e.x;
   paced&=m.get(i).at==15*MS+i*3*MS;
  }
  check(even,"every move carries one fifth of a sample's travel (1 % of the pad instead of 5 %)");
  check(paced,"the moves are 3 ms apart, also across the sample boundaries");
  check(m.size()==15&&m.get(4).e.x==0.15f&&m.get(9).e.x==0.20f&&m.get(14).e.x==0.25f,
        "each segment ends exactly on its sample");
  Out last=out.get(out.size()-1);
  check(last.e.type==SteamPadSmoother.UP&&last.at==60*MS&&m.size()==15&&last.at-m.get(14).at==3*MS,
        "the release follows the last move at the same pace");
  check(!s.hasPending()&&s.nextDueNs()==Long.MAX_VALUE&&s.clear()==0,"nothing is left waiting and the host holds no touch");

  // A sample that arrives early keeps the pace; a late one starts at once.
  s=new SteamPadSmoother();out=new ArrayList<>();
  s.sample(0,0,15*MS,true,0.1f,0.5f,0.5f);t=drain(s,0,14*MS,out);
  s.sample(0,15*MS,15*MS,true,0.2f,0.5f,0.5f);t=drain(s,t,27*MS+3*MS/4,out);
  s.sample(0,28*MS,15*MS,true,0.3f,0.5f,0.5f);t=drain(s,t,45*MS,out);   // 2 ms early
  m=moves(out,0);
  check(m.size()==10&&m.get(4).at==27*MS&&m.get(5).at==30*MS,"an early sample's first step still comes one step after the previous one");
  s.sample(0,70*MS,15*MS,true,0.4f,0.5f,0.5f);t=drain(s,t,90*MS,out);   // late
  m=moves(out,0);
  check(m.size()==15&&m.get(10).at==70*MS,"a late sample starts at once");

  // Samples arriving three times as fast as the measured interval must not pile up.
  s=new SteamPadSmoother();out=new ArrayList<>();
  s.sample(0,0,15*MS,true,0f,0.5f,0.5f);t=drain(s,0,4*MS+3*MS/4,out);
  float x=0;long at=0;
  for(int i=1;i<=40;i++){at=i*5*MS;x=i*0.01f;s.sample(0,at,15*MS,true,x,0.5f,0.5f);t=drain(s,t,at+5*MS-MS/4,out);}
  long drainedAt=-1;
  for(;t<=at+60*MS;t+=MS/4){for(SteamPadSmoother.Event e:s.take(t))out.add(new Out(t,e));if(!s.hasPending()&&drainedAt<0)drainedAt=t;}
  m=moves(out,0);
  check(drainedAt>=0&&drainedAt-at<=30*MS,"a backlog is bounded: the plan ends within two intervals of the last sample ("+(drainedAt-at)/1e6+" ms)");
  check(!m.isEmpty()&&m.get(m.size()-1).e.x==x,"and it still ends on the last sampled position");
  boolean forward=true;float px=-1;for(Out o:m){forward&=o.e.x>=px;px=o.e.x;}
  check(forward,"skipping the backlog never moves the pad backwards");

  // The wired cadence: one move per sample, due on arrival, position untouched.
  s=new SteamPadSmoother();out=new ArrayList<>();
  s.sample(0,0,4*MS,true,0.1f,0.2f,0.3f);
  for(int i=1;i<=5;i++)s.sample(0,i*4*MS,4*MS,true,0.1f+i*0.01f,0.2f,0.3f);
  check(s.nextDueNs()==0,"pass-through plans nothing ahead of time");
  List<SteamPadSmoother.Event> all=new ArrayList<>();for(int i=0;i<=5;i++)all.addAll(s.take(i*4*MS));
  boolean exact=all.size()==6&&all.get(0).type==SteamPadSmoother.DOWN;
  for(int i=1;i<all.size();i++)exact&=all.get(i).type==SteamPadSmoother.MOVE&&all.get(i).dueNs==i*4*MS&&all.get(i).x==0.1f+i*0.01f;
  check(exact,"at 4 ms every sample is one move, due when it arrived");

  // An unchanged sample plans nothing; a pressure change alone is stepped like a movement.
  s=new SteamPadSmoother();s.sample(0,0,15*MS,true,0.5f,0.5f,0.2f);s.take(0);
  s.sample(0,15*MS,15*MS,true,0.5f,0.5f,0.2f);
  check(!s.hasPending(),"a resting finger plans nothing");
  s.sample(0,30*MS,15*MS,true,0.5f,0.5f,0.7f);
  all=s.take(30*MS);List<SteamPadSmoother.Event> rest=new ArrayList<>();for(long tt=30*MS+MS;tt<=45*MS;tt+=MS)rest.addAll(s.take(tt));
  check(all.size()==1&&near(all.get(0).pressure,0.3f)&&rest.size()==4&&rest.get(3).pressure==0.7f&&all.get(0).x==0.5f,
        "a pressure change is spread over the steps and leaves the position alone");

  // Lift and touch again before the release went out: the release stays first.
  s=new SteamPadSmoother();s.sample(0,0,15*MS,true,0.1f,0.5f,0.5f);s.take(0);
  s.sample(0,15*MS,15*MS,true,0.2f,0.5f,0.5f);
  s.sample(0,16*MS,15*MS,false,0,0,0);
  s.sample(0,17*MS,15*MS,true,0.8f,0.5f,0.5f);
  all=new ArrayList<>();for(long tt=15*MS;tt<=60*MS;tt+=MS/2)all.addAll(s.take(tt));
  int up=-1,down=-1;for(int i=0;i<all.size();i++){if(all.get(i).type==SteamPadSmoother.UP)up=i;if(all.get(i).type==SteamPadSmoother.DOWN)down=i;}
  check(all.size()==7&&up==5&&down==6&&all.get(down).dueNs>=all.get(up).dueNs&&all.get(down).x==0.8f,
        "a new touch waits behind the previous touch's moves and release");
  check(s.clear()==1,"and the host then holds the new touch");

  // The worker woke late: steps that came due together reach the host as one, never as a burst.
  s=new SteamPadSmoother();s.sample(1,0,15*MS,true,0.1f,0.5f,0.5f);
  s.sample(1,15*MS,15*MS,true,0.2f,0.5f,0.5f);
  all=s.take(100*MS);
  check(all.size()==2&&all.get(0).type==SteamPadSmoother.DOWN&&all.get(1).type==SteamPadSmoother.MOVE&&all.get(1).x==0.2f,
        "a late take forwards the touch and only the newest position");
  s.sample(1,115*MS,15*MS,true,0.3f,0.5f,0.5f);s.sample(1,130*MS,15*MS,false,0,0,0);
  all=s.take(500*MS);
  check(all.size()==2&&all.get(0).type==SteamPadSmoother.MOVE&&all.get(0).x==0.3f&&all.get(1).type==SteamPadSmoother.UP,
        "a late take never drops the release");

  // clear(): what the host holds is what was taken, not what was sampled.
  s=new SteamPadSmoother();s.sample(0,0,15*MS,true,0.1f,0.5f,0.5f);
  check(s.clear()==0&&!s.hasPending(),"a touch the host never saw is forgotten without an UP");
  s.sample(0,MS,15*MS,true,0.1f,0.5f,0.5f);all=s.take(MS);
  check(all.size()==1&&all.get(0).type==SteamPadSmoother.DOWN,"the next sample after a clear is a fresh DOWN");
  s.sample(0,16*MS,15*MS,true,0.2f,0.5f,0.5f);s.sample(1,16*MS,15*MS,true,0.2f,0.5f,0.5f);s.take(16*MS);
  check(s.clear()==3&&!s.hasPending()&&s.clear()==0,"clear reports both held pads once and drops their waiting steps");

  // Two pads at once: each keeps its own plan, and the events come out in time order.
  s=new SteamPadSmoother();out=new ArrayList<>();
  s.sample(0,0,15*MS,true,0.1f,0.5f,0.5f);s.sample(1,0,15*MS,true,0.9f,0.5f,0.5f);t=drain(s,0,14*MS,out);
  s.sample(0,15*MS,15*MS,true,0.2f,0.5f,0.5f);s.sample(1,15*MS,15*MS,true,0.8f,0.5f,0.5f);t=drain(s,t,40*MS,out);
  boolean ordered=true;for(int i=1;i<out.size();i++)ordered&=out.get(i).at>=out.get(i-1).at;
  check(moves(out,0).size()==5&&moves(out,1).size()==5&&ordered&&moves(out,0).get(4).e.x==0.2f&&moves(out,1).get(4).e.x==0.8f,
        "two pads are planned independently and forwarded in time order");
 }

 // ----- the production input class with its worker, in real time -----
 static final class Touch { final byte pad,type;final int pointer;final float x; Touch(byte pad,byte type,int pointer,float x){this.pad=pad;this.type=type;this.pointer=pointer;this.x=x;} }
 static final class Recorder implements UsbDriverListener {
  final List<Touch> touches=Collections.synchronizedList(new ArrayList<>());
  public void reportControllerState(int id,int b,float lx,float ly,float rx,float ry,float lt,float rt){}
  public void reportControllerMotion(int id,byte type,float x,float y,float z){}
  public void reportControllerTouch(int id,byte pad,byte type,int pointer,float x,float y,float p){touches.add(new Touch(pad,type,pointer,x));}
  public void deviceRemoved(AbstractController c){} public void deviceAdded(AbstractController c){}
  int count(byte type){int n=0;synchronized(touches){for(Touch t:touches)if(t.type==type)n++;}return n;}
 }
 static final class Probe extends SteamControllerInput {
  Probe(UsbDriverListener l,boolean split,boolean smoothing){super(1,l,0x1303,new Context(),null,"test",false,split,GRIPS_PADDLES,false,smoothing);}
  Probe(UsbDriverListener l,boolean split){super(1,l,0x1303,new Context(),null,"test",false,split,GRIPS_PADDLES,false);}
  public boolean start(){return true;} public void stop(){}
  public void rumble(short l,short h){} public void rumbleTriggers(short l,short r){}
  int seq;
  /** One 0x45 state report: the right pad at rawX (when touched), everything else at rest. */
  void state(boolean rightTouched,int rawX){
   byte[] p=new byte[45];p[0]=(byte)seq++;
   int buttons=rightTouched?1<<21:0;
   p[1]=(byte)buttons;p[2]=(byte)(buttons>>8);p[3]=(byte)(buttons>>16);p[4]=(byte)(buttons>>24);
   p[23]=(byte)rawX;p[24]=(byte)(rawX>>8);p[27]=0;p[28]=0x40;
   handleState(p);
  }
  void linkLost(){releaseTouches();}
  void announced(){forgetTouches();}
 }
 static void sleep(long ms){try{Thread.sleep(ms);}catch(InterruptedException e){throw new AssertionError(e);}}
 static boolean await(java.util.function.BooleanSupplier done){
  for(int i=0;i<400&&!done.getAsBoolean();i++)sleep(5);
  return done.getAsBoolean();
 }
 static float expectedX(int rawX,boolean split){float v=rawX/65536f+0.5f;return split?0.5f+v*0.5f:v;}

 static void integration(){
  final byte DOWN=MoonBridge.LI_TOUCH_EVENT_DOWN,MOVE=MoonBridge.LI_TOUCH_EVENT_MOVE,UP=MoonBridge.LI_TOUCH_EVENT_UP;

  // Off (the constructor the USB transport uses): one event per sample, on the caller's thread.
  Recorder r=new Recorder();Probe d=new Probe(r,false);
  d.state(true,0);d.state(true,1000);d.state(true,1000);d.state(true,2000);d.state(false,0);
  boolean same=r.touches.size()==4&&r.touches.get(0).type==DOWN&&r.touches.get(1).type==MOVE&&r.touches.get(2).type==MOVE&&r.touches.get(3).type==UP;
  check(same&&r.touches.get(2).x==expectedX(2000,false)&&r.touches.get(0).pad==1&&r.touches.get(0).pointer==0,
        "without re-timing every changed sample is forwarded as it arrives, on touchpad 1");
  r=new Recorder();d=new Probe(r,true);d.state(true,0);d.state(false,0);
  check(r.touches.size()==2&&r.touches.get(0).pad==0&&r.touches.get(0).pointer==1&&r.touches.get(0).x==expectedX(0,true)&&r.touches.get(1).pointer==1,
        "split pads: the right pad is finger 1 in the right half of touchpad 0, for the DOWN and the UP");
  d.state(true,0);d.linkLost();d.linkLost();
  check(r.count(UP)==2&&r.count(DOWN)==2,"link loss releases a held pad once");

  // On, at a link that reports every 15 ms: let the interval settle, then swipe.
  final Recorder on=new Recorder();Probe s=new Probe(on,false,true);
  for(int i=0;i<12;i++){s.state(false,0);sleep(15);}
  check(on.touches.isEmpty(),"an untouched pad forwards nothing");
  final int samples=8;
  s.state(true,0);sleep(15);
  for(int i=1;i<=samples;i++){s.state(true,i*2000);sleep(15);}
  s.state(false,0);
  check(await(()->on.count(UP)==1),"the release reaches the host");
  sleep(40);
  List<Touch> seen;synchronized(on.touches){seen=new ArrayList<>(on.touches);}
  int moves=on.count(MOVE);
  check(seen.get(0).type==DOWN&&seen.get(seen.size()-1).type==UP&&on.count(DOWN)==1&&on.count(UP)==1,
        "one DOWN first, one UP last, nothing after the release");
  check(moves>=2*samples&&moves<=12*samples,"the worker forwards several moves per sample ("+moves+" for "+samples+" samples)");
  boolean forward=true,right=true;float px=-1;for(Touch t:seen){if(t.type!=UP){forward&=t.x>=px;px=t.x;}right&=t.pad==1&&t.pointer==0;}
  check(forward&&right,"the positions only advance, all on touchpad 1");
  check(seen.size()>=2&&seen.get(seen.size()-2).x==expectedX(samples*2000,false),"the last move is the last sampled position");

  // Link loss in the middle of a planned segment: one UP, and nothing after it.
  final Recorder lost=new Recorder();Probe l=new Probe(lost,true,true);
  for(int i=0;i<8;i++){l.state(false,0);sleep(15);}
  l.state(true,0);sleep(15);l.state(true,4000);sleep(4);
  l.linkLost();
  int after=lost.touches.size();
  sleep(60);
  List<Touch> ls;synchronized(lost.touches){ls=new ArrayList<>(lost.touches);}
  check(ls.size()==after&&lost.count(DOWN)==1&&lost.count(UP)==1&&ls.get(ls.size()-1).type==UP&&ls.get(ls.size()-1).pointer==1,
        "link loss sends one UP for the held pad and drops the steps still waiting");
  l.linkLost();sleep(20);
  check(lost.touches.size()==after,"a second link loss sends nothing");

  // The announcement path: a touch planned before the controller was announced is forgotten.
  final Recorder ann=new Recorder();Probe a=new Probe(ann,false,true);
  for(int i=0;i<8;i++){a.state(false,0);sleep(15);}
  a.state(true,0);
  check(await(()->ann.count(DOWN)==1),"a touch during setup is forwarded (the handler drops it for want of a context)");
  a.announced();
  a.state(true,0);
  check(await(()->ann.count(DOWN)==2)&&ann.count(UP)==0,"after the announcement the held finger is a fresh DOWN, with no UP in between");
  a.state(false,0);
  check(await(()->ann.count(UP)==1),"and it is released normally");

  // The diagnostics line names the re-timing so a stream log shows it was active.
  final Recorder lg=new Recorder();Probe g=new Probe(lg,false,true);
  com.limelight.LimeLog.lines.clear();
  g.state(false,0);sleep(15);g.state(true,0);sleep(15);g.state(true,3000);sleep(15);g.state(false,0);
  await(()->lg.count(UP)==1);
  try{java.lang.reflect.Field due=SteamControllerInput.class.getDeclaredField("padLogDueMs");due.setAccessible(true);due.setLong(g,1);}
  catch(ReflectiveOperationException e){throw new AssertionError(e);}
  g.state(false,0);
  boolean named=false;synchronized(com.limelight.LimeLog.lines){for(String line:com.limelight.LimeLog.lines)named|=line.contains("pads over")&&line.contains("pad re-timing on: link interval")&&line.contains("moves forwarded to the host left 0 right");}
  check(named,"the 10 s pad line reports the re-timing, the measured interval and the moves forwarded");
 }

 public static void main(String[] args){
  planner();
  integration();
  System.out.println(checks+" checks, "+failed+" failures");
  if(failed!=0)System.exit(1);
 }
}
'''

with tempfile.TemporaryDirectory(prefix='pad-smoothing-') as directory:
    work = pathlib.Path(directory)
    constants = re.findall(r'public static final (?:byte|short|int) LI_(?:CCAP|CTYPE|TOUCH_EVENT|BATTERY_STATE|MOTION_TYPE|SCATTR)[^;]+;',
                           (JAVA / 'com/limelight/nvstream/jni/MoonBridge.java').read_text())
    STUBS['com/limelight/nvstream/jni/MoonBridge.java'] = 'package com.limelight.nvstream.jni; public class MoonBridge {' + '\n'.join(constants) + '}'
    STUBS['com/limelight/binding/input/driver/PadSmoothingRegression.java'] = TEST
    for name, source in STUBS.items():
        path = work / name
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(source)
    sources = list(work.rglob('*.java')) + [JAVA / p for p in (
        'com/limelight/binding/input/driver/AbstractController.java',
        'com/limelight/binding/input/driver/SteamControllerInput.java',
        'com/limelight/binding/input/driver/SteamPadSmoother.java',
        'com/limelight/binding/input/driver/UsbDriverListener.java',
        'com/limelight/nvstream/input/ControllerPacket.java',
        'com/limelight/nvstream/input/SteamControllerAttributes.java')]
    subprocess.run(['java', 'com.sun.tools.javac.Main', '-d', str(work / 'classes'), *map(str, sources)], check=True)
    raise SystemExit(subprocess.run(['java', '-cp', str(work / 'classes'),
                                     'com.limelight.binding.input.driver.PadSmoothingRegression'], timeout=120).returncode)
