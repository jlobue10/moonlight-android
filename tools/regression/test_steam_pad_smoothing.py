#!/usr/bin/env python3
"""Steam Controller pad pacing: the planner in virtual time, then the real input class.

The planner (SteamPadSmoother) is pure, so it is driven on a simulated clock and its packets
are fed to a model of the host's virtual controller (a report per packet at arrival, a repeat
4.3 ms after the last report). The checks read what Steam would read: each report's pad travel
over the time since the previous report. The second half runs the production
SteamControllerInput with its worker thread against boundary fakes and real time; those checks
only count and order events, they do not measure the pace. No device, SDK or Bluetooth link is
used (JDK 17+).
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
import com.limelight.nvstream.input.ControllerPacket;
import com.limelight.nvstream.jni.MoonBridge;
public class PadSmoothingRegression {
 static int checks,failed;
 static void check(boolean ok,String name){checks++;System.out.println((ok?"PASS ":"FAIL ")+name);if(!ok)failed++;}
 static final long MS=1_000_000L,US=1_000L,SLOT=SteamPadSmoother.SLOT_NS,LATE=SteamPadSmoother.LATE_NS;
 static boolean near(double a,double b,double tolerance){return Math.abs(a-b)<=tolerance;}
 static SteamPadSmoother.Event ev(int pad,byte type,float x){return new SteamPadSmoother.Event(pad,type,x,0.5f,0.5f,false);}

 // ----- the host, as its virtual controller presents the packets to Steam -----
 /**
  * A report per packet at its arrival, and a repeat of the state 4.3 ms after the last report
  * (the driver's 4 ms timer plus its latency). The speed is what a reader of the reports gets:
  * a pad's change between two reports over the time between them, in pad widths per second.
  */
 static final class Host {
  static final long REPEAT=4300*US;
  long last=-1;final boolean[] down=new boolean[2];final float[] x=new float[2];
  final List<Double> speeds=new ArrayList<>();final List<Long> speedAt=new ArrayList<>();
  double peak,slowest=Double.MAX_VALUE,path;int repeats,repeatsWhileDown,inputs;
  void idle(long until){while(last>=0&&until-last>REPEAT){last+=REPEAT;repeats++;if(down[0]||down[1])repeatsWhileDown++;}}
  void packet(long at,SteamPadSmoother.Event e){
   idle(at);
   if(e.type==SteamPadSmoother.MOVE&&down[e.pad]&&e.x!=x[e.pad]){
    double travel=Math.abs(e.x-x[e.pad]),speed=travel/((at-last)/1e9);
    speeds.add(speed);speedAt.add(at);peak=Math.max(peak,speed);slowest=Math.min(slowest,speed);path+=travel;
   }
   if(e.type!=SteamPadSmoother.UP)x[e.pad]=e.x;
   down[e.pad]=e.type!=SteamPadSmoother.UP;
   last=at;
  }
  void input(long at){idle(at);last=at;inputs++;}
 }

 // ----- the planner with its worker, in virtual time -----
 static final class Out { final long at; final SteamPadSmoother.Event e; Out(long at,SteamPadSmoother.Event e){this.at=at;this.e=e;} }
 static final class Sim {
  final SteamPadSmoother s=new SteamPadSmoother();final Host host=new Host();final List<Out> out=new ArrayList<>();
  long t,interval=15*MS,pending=-1,lateAt=-1;boolean stuck,inputQueued;
  /** How late the worker wakes for a slot. */
  java.util.function.LongSupplier late=()->0L;
  void poll(){
   SteamPadSmoother.Event e=s.poll(t);
   if(e!=null){out.add(new Out(t,e));host.packet(t,e);}
   // The owner's rule for buttons and sticks: right behind a pad packet, or at once when none flow.
   if(inputQueued&&(e!=null||!s.holdsInput(t))){host.input(t+20*US);inputQueued=false;}
  }
  /** Runs the worker up to a time. A wake that would come later stays under way (pending). */
  void run(long until){
   for(int guard=0;;guard++){
    long wake=pending;
    if(wake<0){long next=s.nextPollNs(t);if(next==Long.MAX_VALUE)break;long by=late.getAsLong();wake=Math.max(next,t)+by;if(by>0)lateAt=wake;}
    if(wake>until){pending=wake;break;}
    pending=-1;
    if(guard>1_000_000){stuck=true;break;}
    t=wake;poll();
   }
   t=Math.max(t,until);
  }
  /** A sample wakes an idle worker at once; one that is on its way to a slot arrives when it arrives. */
  void sample(long at,int pad,boolean touched,float x){run(at);s.sample(pad,at,interval,touched,x,0.5f,0.5f);if(pending<0)poll();}
  void input(long at){run(at);if(s.holdsInput(at))inputQueued=true;else host.input(at);}
  List<Out> of(int pad,byte type){List<Out> m=new ArrayList<>();for(Out o:out)if(o.e.type==type&&o.e.pad==pad)m.add(o);return m;}
  List<Out> steps(int pad){List<Out> m=new ArrayList<>();for(Out o:out)if(o.e.type==SteamPadSmoother.MOVE&&o.e.pad==pad&&!o.e.repeat)m.add(o);return m;}
  int repeats(){int n=0;for(Out o:out)if(o.e.repeat)n++;return n;}
  /** Smallest and largest time between two packets from the index of the first DOWN to the last UP. */
  long[] spacing(){long min=Long.MAX_VALUE,max=0;for(int i=1;i<out.size();i++){long d=out.get(i).at-out.get(i-1).at;min=Math.min(min,d);max=Math.max(max,d);}return new long[]{min,max};}
 }

 static void planner(){
  final byte DOWN=SteamPadSmoother.DOWN,MOVE=SteamPadSmoother.MOVE,UP=SteamPadSmoother.UP;
  final double V=0.05/0.015;   // the test swipe: 5 % of the pad per 15 ms sample, in pad widths per second

  check(SteamPadSmoother.playbackNs(15*MS,0)==15*MS&&SteamPadSmoother.playbackNs(7500000,0)==7500000&&SteamPadSmoother.playbackNs(2*SLOT,0)==2*SLOT,
        "a sample's change is played back over the link's interval");
  check(SteamPadSmoother.playbackNs(0,0)==15*MS&&SteamPadSmoother.playbackNs(500*MS,0)==40*MS&&SteamPadSmoother.playbackNs(2*SLOT-1,0)==0,
        "an unmeasured interval counts as 15 ms, a stall is capped at 40 ms, and under two slots there is nothing to divide");
  boolean shrinks=SteamPadSmoother.playbackNs(15*MS,15*MS/4)==15*MS&&SteamPadSmoother.playbackNs(15*MS,15*MS)==13593750&&SteamPadSmoother.playbackNs(15*MS,31*MS)==3750000;
  long before=Long.MAX_VALUE;for(long ahead=0;ahead<=60*MS;ahead+=MS/2){long d=SteamPadSmoother.playbackNs(15*MS,ahead);shrinks&=d<=before&&d>=15*MS/4;before=d;}
  check(shrinks,"a path that already reaches too far ahead is played faster, by degrees and never below a quarter of the interval");

  // The fault this class exists for, on the host model alone.
  Host raw=new Host();
  raw.packet(0,ev(1,DOWN,0.10f));raw.packet(15*MS,ev(1,MOVE,0.15f));raw.packet(30*MS,ev(1,MOVE,0.20f));
  check(raw.peak>5*V&&raw.repeatsWhileDown==6,"host model: a 15 ms sample forwarded as it arrives lands behind the host's repeat and reads "+String.format(Locale.ROOT,"%.1f",raw.peak/V)+" times the finger's speed");
  raw=new Host();
  raw.packet(0,ev(1,DOWN,0.10f));raw.packet(3*MS,ev(1,MOVE,0.11f));raw.packet(6*MS,ev(1,MOVE,0.12f));raw.packet(10*MS+MS/2,ev(1,MOVE,0.13f));
  check(raw.peak>5*V,"host model: a step sent 3 ms after the last that arrives 1.5 ms late loses the race with that repeat ("+String.format(Locale.ROOT,"%.1f",raw.peak/V)+" times)");

  // A steady swipe at a 15 ms link, the worker on time: down, three samples 5 % of the pad apart, lift.
  Sim a=new Sim();
  a.sample(0,1,true,0.10f);a.sample(15*MS,1,true,0.15f);a.sample(30*MS,1,true,0.20f);a.sample(45*MS,1,true,0.25f);a.sample(60*MS,1,false,0);
  a.run(200*MS);a.host.idle(200*MS);
  check(!a.stuck&&a.out.get(0).at==0&&a.out.get(0).e.type==DOWN&&a.out.get(0).e.x==0.10f&&a.out.get(0).e.pad==1,
        "the touch goes down at once, at the sampled position");
  List<Out> m=a.steps(1);
  check(m.size()>=16&&m.size()<=20,"three samples become about six steps each ("+m.size()+")");
  double slowest=Double.MAX_VALUE;for(int i=1;i<a.host.speeds.size();i++)slowest=Math.min(slowest,a.host.speeds.get(i));
  check(near(a.host.peak,V,V*0.01)&&near(slowest,V,V*0.01)&&a.host.speeds.get(0)<=V*1.01,
        "every report that moves the pad reads the finger's speed (slowest "+String.format(Locale.ROOT,"%.3f",slowest/V)+", fastest "+String.format(Locale.ROOT,"%.3f",a.host.peak/V)+" of it; the first step after the rest is a short one, "+String.format(Locale.ROOT,"%.2f",a.host.speeds.get(0)/V)+")");
  check(a.host.repeatsWhileDown==0,"the host never repeats the state on its own while the pad is touched");
  long[] gaps=a.spacing();
  check(gaps[0]>=SLOT/2&&gaps[1]<=LATE,"packets are between half a slot and 3.3 ms apart for the whole touch ("+gaps[0]/1e6+" to "+gaps[1]/1e6+" ms)");
  Out lastStep=m.get(m.size()-1),end=a.out.get(a.out.size()-1);
  check(lastStep.e.x==0.25f&&lastStep.at==60*MS&&near(a.host.path,0.15,1e-6),"the path ends exactly on the last sample, when its interval is over, and no travel is lost");
  check(end.e.type==UP&&end.at==60*MS+SLOT&&a.of(1,UP).size()==1&&a.of(1,DOWN).size()==1,"the release follows the last step one slot later");
  check(a.s.nextPollNs(200*MS)==Long.MAX_VALUE&&!a.s.holdsInput(200*MS)&&a.s.clear()==0,"nothing is left waiting and the host holds no touch");
  int restRepeats=0;for(Out o:a.out)if(o.e.repeat&&o.at<=15*MS)restRepeats++;
  check(restRepeats==4&&a.out.get(1).e.repeat&&a.out.get(1).at==LATE&&a.out.get(2).at==2*LATE,"a touched pad at rest is repeated every 3.3 ms, ahead of the host's own repeat ("+restRepeats+" before the first movement)");

  // Samples that arrive when the path is about to end or just has (every other one 0.7 ms
  // before its end, at a 14 ms link): the end that was being planned is no longer the end.
  Sim pre=new Sim();pre.interval=14*MS;final double V14=0.05/0.014;
  pre.sample(0,1,true,0.10f);pre.sample(14*MS,1,true,0.15f);
  for(int i=2;i<=12;i++)pre.sample(i*14*MS-(i%2)*700*US,1,true,0.10f+i*0.05f);
  pre.sample(13*14*MS,1,false,0);pre.run(400*MS);
  double earlySlowest=Double.MAX_VALUE,earlyFastest=0;
  for(int i=1;i<pre.host.speeds.size();i++){earlySlowest=Math.min(earlySlowest,pre.host.speeds.get(i));earlyFastest=Math.max(earlyFastest,pre.host.speeds.get(i));}
  check(!pre.stuck&&earlySlowest>=V14*0.97&&earlyFastest<=V14*1.03&&near(pre.host.path,0.60,1e-5)&&pre.host.repeatsWhileDown==0,
        "samples that arrive just before the path ends: every report still reads the finger's speed ("+String.format(Locale.ROOT,"%.3f to %.3f",earlySlowest/V14,earlyFastest/V14)+" of it)");

  // The worker wakes up to 0.9 ms late, the samples arrive up to 1 ms early or late, the speed varies.
  Sim j=new Sim();final Random rnd=new Random(20261201);
  j.late=()->rnd.nextInt(900)*US;
  float x=0.1f;double fastest=0,total=0;long at=0;
  j.sample(0,1,true,x);
  for(int i=1;i<=60;i++){
   float step=0.01f+0.008f*(float)Math.sin(i/5.0);
   at=i*15*MS+(rnd.nextInt(2001)-1000)*US;x+=step;total+=step;fastest=Math.max(fastest,step/0.015);
   j.sample(at,1,true,x);
  }
  j.sample(at+15*MS,1,false,0);j.run(at+300*MS);
  m=j.steps(1);
  check(!j.stuck&&j.host.peak<=fastest*1.10,"a late worker and uneven samples: no report reads more than 1.1 times the fastest stretch of the swipe ("+String.format(Locale.ROOT,"%.2f",j.host.peak/fastest)+")");
  check(j.host.repeatsWhileDown==0,"and the host still never repeats on its own");
  check(m.get(m.size()-1).e.x==x&&near(j.host.path,total,1e-4)&&j.out.get(j.out.size()-1).e.type==UP,"the swipe ends on its last sample and is followed by the release");

  // The worker is held up for 12 ms in the middle of a swipe.
  Sim h=new Sim();final int[] wakes={0};
  h.late=()->++wakes[0]==20?12*MS:0L;
  h.sample(0,1,true,0.10f);for(int i=1;i<=6;i++)h.sample(i*15*MS,1,true,0.10f+i*0.05f);
  h.sample(105*MS,1,false,0);h.run(400*MS);
  int stall=-1;for(int i=1;i<h.out.size();i++)if(h.out.get(i).at-h.out.get(i-1).at>10*MS)stall=i;
  check(stall>0&&h.out.get(stall).e.repeat&&h.s.statResyncs==1&&!h.out.get(stall+1).e.repeat&&h.out.get(stall+1).at-h.out.get(stall).at==SLOT,
        "after a stall the first packet moves nothing and the movement resumes one slot behind it");
  check(h.host.repeatsWhileDown>=2&&h.host.peak>V*1.10&&h.host.peak<=V*1.20,"the host repeated during the stall, and what was missed is taken back by degrees, not in one step ("+String.format(Locale.ROOT,"%.2f",h.host.peak/V)+" times the finger's speed at most)");
  m=h.steps(1);
  check(m.get(m.size()-1).e.x==0.10f+6*0.05f&&near(h.host.path,0.30,1e-5)&&h.out.get(h.out.size()-1).e.type==UP,"and the pad still arrives on the last sample before the release");

  // A device that is late for every slot: the pad must keep following.
  Sim d=new Sim();
  d.late=()->3500*US;
  d.sample(0,1,true,0.10f);for(int i=1;i<=6;i++)d.sample(i*15*MS,1,true,0.10f+i*0.05f);
  d.sample(105*MS,1,false,0);d.run(400*MS);
  m=d.steps(1);
  Out release=d.out.get(d.out.size()-1);
  check(!d.stuck&&!m.isEmpty()&&m.get(m.size()-1).e.x==0.10f+6*0.05f&&release.e.type==UP&&release.at<=135*MS&&d.s.statResyncs==SteamPadSmoother.MAX_RESYNCS,
        "a worker that is late every time gives up restoring the timing and keeps the pad following (released "+(release.at-105*MS)/1e6+" ms after the lift)");

  // One wake-up 1.5 ms late in the middle of a swipe: what the tester's tablet did for 2 % of its slots.
  Sim lw=new Sim();final int[] oWakes={0};
  lw.late=()->++oWakes[0]==20?1500*US:0L;
  lw.sample(0,1,true,0.10f);for(int i=1;i<=20;i++)lw.sample(i*15*MS,1,true,0.10f+i*0.05f);
  lw.sample(315*MS,1,false,0);lw.run(600*MS);
  check(lw.s.statResyncs==1&&lw.host.repeatsWhileDown==0,"one late wake-up costs one packet without movement, and the host still does not repeat on its own");
  check(lw.host.peak>V*1.02&&lw.host.peak<=V*1.08,"the 4 ms it cost are taken back at no more than 1.08 times the finger's speed ("+String.format(Locale.ROOT,"%.3f",lw.host.peak/V)+"; 1.25 times up to 20.6.3)");
  check(lw.s.statWorstBehindNs>=3*MS&&lw.s.statWorstBehindNs<=5*MS&&lw.s.statSteps==lw.steps(1).size(),"the planner reports how far playback was behind ("+lw.s.statWorstBehindNs/1e6+" ms at worst)");
  Out oUp=lw.out.get(lw.out.size()-1);m=lw.steps(1);
  check(oUp.e.type==UP&&oUp.at<=315*MS+SLOT+MS/2&&m.get(m.size()-1).e.x==0.10f+20*0.05f&&near(lw.host.path,1.0,1e-5),"and are gone by the end of the swipe (released "+(oUp.at-315*MS)/1e6+" ms after the lift)");
  check(a.s.statWorstBehindNs==0&&a.s.statSteps==a.steps(1).size(),"a worker that is on time is never behind");

  // A late wake-up (0.9 to 2.4 ms) at any point of the last 60 ms before the lift, at links of
  // 13, 14 and 15 ms (so the end of the path falls anywhere between two slots): playback is
  // still behind when the path ends, and it must end in whole steps all the same.
  double slowestEnd=Double.MAX_VALUE,slowestEarly=Double.MAX_VALUE,fastestEnd=0;long latestRelease=0,soonestResume=Long.MAX_VALUE;boolean ended=true;int resumes=0;
  for(long link=13*MS;link<=15*MS;link+=MS)for(int k=30;k<=62;k++)for(long lateBy=900*US;lateBy<=2400*US;lateBy+=100*US){
   Sim e9=new Sim();final int[] w9={0};final int lateAt=k;final long lateNs=lateBy;final double v9=0.05/(link/1e9);
   e9.interval=link;e9.late=()->++w9[0]==lateAt?lateNs:0L;
   e9.sample(0,1,true,0.10f);for(int i=1;i<=8;i++)e9.sample(i*link,1,true,0.10f+i*0.05f);
   e9.sample(9*link,1,false,0);e9.run(400*MS);
   List<Double> sp=e9.host.speeds;Out up9=e9.out.get(e9.out.size()-1);List<Out> m9=e9.steps(1);
   ended&=up9.e.type==UP&&m9.get(m9.size()-1).e.x==0.10f+8*0.05f&&e9.s.statResyncs<=1;
   // (The packet that was itself late is left out: when it is the last of a path it has only
   // the travel that was left to carry, over a longer time. Nothing can be done about that one.)
   boolean early=e9.lateAt<m9.get(m9.size()-1).at-10*MS;
   for(int i=Math.max(1,sp.size()-3);i<sp.size();i++)if(e9.host.speedAt.get(i)!=e9.lateAt){
    slowestEnd=Math.min(slowestEnd,sp.get(i)/v9);fastestEnd=Math.max(fastestEnd,sp.get(i)/v9);
    if(early)slowestEarly=Math.min(slowestEarly,sp.get(i)/v9);
   }
   latestRelease=Math.max(latestRelease,up9.at-9*link);
   for(int i=1;i+1<e9.out.size();i++){
    Out p9=e9.out.get(i),n9=e9.out.get(i+1);
    if(p9.e.repeat&&p9.at>link&&n9.e.type==MOVE&&!n9.e.repeat){soonestResume=Math.min(soonestResume,n9.at-p9.at);resumes++;}
   }
  }
  check(ended&&slowestEarly>=0.95&&fastestEnd<=1.08,"a late wake-up 10 ms or more before the end of the path: the last three steps read the finger's speed ("+String.format(Locale.ROOT,"%.2f to %.2f",slowestEarly,fastestEnd)+" of it)");
  check(slowestEnd>=0.5,"a late wake-up in the last 10 ms: the path still ends in steps of half the finger's speed or more, never in a sliver (slowest "+String.format(Locale.ROOT,"%.2f",slowestEnd)+"; 0.08 without planning the end behind the packet that moved nothing)");
  check(latestRelease<=SLOT+7*MS,"and the release follows at most "+latestRelease/1e6+" ms after the lift");
  check(resumes>=1200&&soonestResume>=SLOT,"wherever the late wake-up falls, also in the last slots of the path, the movement resumes a full slot behind the packet that moved nothing ("+resumes+" cases, soonest "+soonestResume/1e6+" ms)");

  // A long stall: beyond 20 ms behind the pace is 1.25 times, so the pad cannot trail without bound.
  Sim g=new Sim();final int[] gWakes={0};
  g.late=()->++gWakes[0]==20?40*MS:0L;
  g.sample(0,1,true,0.10f);for(int i=1;i<=14;i++)g.sample(i*15*MS,1,true,0.10f+i*0.05f);
  g.sample(225*MS,1,false,0);g.run(600*MS);
  m=g.steps(1);
  check(g.host.peak>V*1.20&&g.host.peak<=V*1.26&&m.get(m.size()-1).e.x==0.10f+14*0.05f&&g.out.get(g.out.size()-1).e.type==UP,
        "a 40 ms stall is taken back at 1.25 times the pace, never faster ("+String.format(Locale.ROOT,"%.2f",g.host.peak/V)+")");

  // Rest, then move again.
  Sim r=new Sim();
  r.sample(0,1,true,0.10f);r.sample(15*MS,1,true,0.15f);
  r.run(100*MS);
  int sent=r.out.size();
  check(r.s.nextPollNs(100*MS)==Long.MAX_VALUE&&!r.s.holdsInput(100*MS)&&r.out.get(sent-1).at<=15*MS+SteamPadSmoother.ACTIVE_HOLD_NS+LATE,
        "40 ms after the last change of a resting pad the packets stop");
  r.run(200*MS);
  check(r.out.size()==sent,"and nothing is sent while it rests");
  r.sample(200*MS,1,true,0.20f);r.sample(215*MS,1,true,0.25f);r.sample(230*MS,1,false,0);r.run(400*MS);
  check(r.out.get(sent).at==200*MS&&r.out.get(sent).e.repeat&&r.out.get(sent).e.x==0.15f&&!r.out.get(sent+1).e.repeat&&r.out.get(sent+1).at==200*MS+SLOT,
        "the first packet after a rest moves nothing (the host has been repeating on its own); the movement starts one slot later");
  check(r.host.peak<=V*1.26&&r.steps(1).get(r.steps(1).size()-1).e.x==0.25f,"so the first step is not read as a flick ("+String.format(Locale.ROOT,"%.2f",r.host.peak/V)+" of the finger's speed at most)");

  // A sample that arrives 4 ms late leaves the path dry for a moment.
  Sim l=new Sim();
  l.sample(0,1,true,0.10f);l.sample(15*MS,1,true,0.15f);l.sample(30*MS,1,true,0.20f);l.sample(49*MS,1,true,0.25f);l.sample(64*MS,1,false,0);l.run(300*MS);
  boolean bridged=false;for(Out o:l.out)bridged|=o.e.repeat&&o.at==45*MS+LATE;
  check(bridged&&l.host.repeatsWhileDown==0&&l.host.peak<=V*1.26&&l.steps(1).get(l.steps(1).size()-1).e.x==0.25f,
        "a late sample is bridged with a repeat 3.3 ms after the last step; the host does not repeat and nothing reads too fast");

  // The link misses a sample and delivers it together with the next one.
  Sim u=new Sim();
  u.sample(0,1,true,0.10f);u.sample(15*MS,1,true,0.15f);u.sample(30*MS,1,true,0.20f);
  u.sample(60*MS,1,true,0.25f);u.sample(60*MS+MS/2,1,true,0.30f);
  for(int i=5;i<=12;i++)u.sample(i*15*MS,1,true,0.10f+i*0.05f);
  u.sample(195*MS,1,false,0);u.run(400*MS);
  m=u.steps(1);
  check(u.host.peak<=V*1.12&&u.host.repeatsWhileDown==0&&m.get(m.size()-1).e.x==0.10f+12*0.05f&&near(u.host.path,0.60,1e-5),
        "two samples delivered together are played one after the other, the delay is taken back by degrees ("+String.format(Locale.ROOT,"%.2f",u.host.peak/V)+" times the finger's speed at most)");

  // Buttons and sticks changing on every sample while the pad moves.
  Sim b=new Sim();
  check(!b.s.holdsInput(0),"with no pad touched buttons and sticks are not held back");
  b.input(0);
  b.sample(MS,1,true,0.10f);
  for(int i=1;i<=6;i++){b.input(i*15*MS);b.sample(i*15*MS,1,true,0.10f+i*0.05f);b.input(i*15*MS+7*MS);}
  b.sample(105*MS,1,false,0);b.run(400*MS);
  check(b.host.inputs==13&&!b.inputQueued,"every button and stick state is forwarded");
  check(b.host.peak<=V*1.03,"each one goes right behind a pad packet, where it does not change what the next step reads (fastest report "+String.format(Locale.ROOT,"%.3f",b.host.peak/V)+" of the finger's speed)");
  Host ahead=new Host();
  ahead.packet(0,ev(1,DOWN,0.10f));ahead.packet(2*MS,ev(1,MOVE,0.1067f));ahead.input(3900*US);ahead.packet(4*MS,ev(1,MOVE,0.1133f));
  check(ahead.peak>5*V,"host model: the same state sent just ahead of a step makes that step read "+String.format(Locale.ROOT,"%.0f",ahead.peak/V)+" times too fast");

  // Samples arriving three times as fast as the measured interval must not pile up.
  Sim f=new Sim();
  f.sample(0,0,true,0f);
  x=0;at=0;
  for(int i=1;i<=60;i++){at=i*5*MS;x=i*0.01f;f.sample(at,0,true,x);}
  long drained=-1;
  for(long t=at;t<=at+100*MS&&drained<0;t+=MS/2){f.run(t);List<Out> fs=f.steps(0);if(!fs.isEmpty()&&fs.get(fs.size()-1).e.x==x)drained=t;}
  check(drained>=0&&drained-at<=45*MS,"a backlog is bounded: the path ends within three intervals of the last sample ("+(drained-at)/1e6+" ms)");
  boolean forward=true;float px=-1;for(Out o:f.out){if(o.e.type!=UP){forward&=o.e.x>=px;px=o.e.x;}}
  check(forward&&f.host.peak<=2.0*1.5,"and it is played forwards only, at no more than 1.5 times the finger's speed ("+String.format(Locale.ROOT,"%.2f",f.host.peak/2.0)+")");

  // An unchanged sample plans nothing; a pressure change alone is played back like a movement.
  SteamPadSmoother s=new SteamPadSmoother();
  s.sample(0,0,15*MS,true,0.5f,0.5f,0.2f);
  SteamPadSmoother.Event e=s.poll(0);
  check(e!=null&&e.type==DOWN&&e.pressure==0.2f,"the DOWN carries the sampled pressure");
  s.sample(0,90*MS,15*MS,true,0.5f,0.5f,0.2f);
  check(s.nextPollNs(90*MS)==Long.MAX_VALUE,"a resting finger plans nothing");
  s.sample(0,100*MS,15*MS,true,0.5f,0.5f,0.7f);
  e=s.poll(100*MS);
  SteamPadSmoother.Event e2=s.poll(100*MS+SLOT);
  check(e!=null&&e.repeat&&e.pressure==0.2f&&e2!=null&&!e2.repeat&&near(e2.pressure,0.2+0.5*(SLOT/1e6)/15,1e-5)&&e2.x==0.5f,
        "a pressure change is spread over the interval and leaves the position alone");
  SteamPadSmoother.Event lastEvent=e2;
  for(long t=100*MS+SLOT;t<=120*MS;t+=MS/4){SteamPadSmoother.Event n=s.poll(t);if(n!=null&&!n.repeat)lastEvent=n;}
  check(lastEvent.pressure==0.7f&&lastEvent.x==0.5f,"and ends on the sampled pressure");

  // Lift and touch again before the release went out: the release stays first.
  Sim q=new Sim();
  q.sample(0,0,true,0.1f);q.sample(15*MS,0,true,0.2f);q.sample(16*MS,0,false,0);q.sample(17*MS,0,true,0.8f);q.run(200*MS);
  int up=-1,down=-1;boolean below=true;
  for(int i=1;i<q.out.size();i++){Out o=q.out.get(i);if(o.e.type==UP)up=i;if(o.e.type==DOWN)down=i;if(up<0&&o.e.type==MOVE)below&=o.e.x<=0.2f;}
  check(up>0&&down==up+1&&below&&q.out.get(up-1).e.x==0.2f&&q.out.get(down).e.x==0.8f&&q.of(0,UP).size()==1&&q.of(0,DOWN).size()==2&&q.out.get(down).at-q.out.get(up).at==SLOT,
        "a new touch waits behind the previous touch's path and release");
  check(q.s.clear()==1,"and the host then holds the new touch");

  // A tap that came and went before the worker ran.
  s=new SteamPadSmoother();
  s.sample(1,0,15*MS,true,0.3f,0.5f,0.5f);s.sample(1,15*MS,15*MS,false,0,0,0);
  e=s.poll(100*MS);e2=s.poll(100*MS+MS);
  SteamPadSmoother.Event e3=s.poll(100*MS+SLOT);
  check(e!=null&&e.type==DOWN&&e.x==0.3f&&e2==null&&e3!=null&&e3.type==UP&&s.nextPollNs(100*MS+SLOT+1)==Long.MAX_VALUE,
        "a late worker still forwards the touch and its release, one slot apart");

  // clear(): what the host holds is what was polled, not what was sampled.
  s=new SteamPadSmoother();s.sample(0,0,15*MS,true,0.1f,0.5f,0.5f);
  check(s.clear()==0&&s.nextPollNs(0)==Long.MAX_VALUE,"a touch the host never saw is forgotten without an UP");
  s.sample(0,MS,15*MS,true,0.1f,0.5f,0.5f);e=s.poll(MS);
  check(e!=null&&e.type==DOWN,"the next sample after a clear is a fresh DOWN");
  s.sample(1,MS,15*MS,true,0.2f,0.5f,0.5f);e=s.poll(MS+SLOT);
  s.sample(0,16*MS,15*MS,true,0.2f,0.5f,0.5f);
  check(e!=null&&e.type==DOWN&&e.pad==1&&s.clear()==3&&s.nextPollNs(16*MS)==Long.MAX_VALUE&&s.clear()==0,"clear reports both held pads once and drops what was planned");

  // Two pads at once take turns.
  Sim two=new Sim();
  two.sample(0,0,true,0.1f);two.sample(0,1,true,0.9f);
  for(int i=1;i<=3;i++){two.sample(i*15*MS,0,true,0.1f+i*0.05f);two.sample(i*15*MS,1,true,0.9f-i*0.05f);}
  two.sample(60*MS,0,false,0);two.sample(60*MS,1,false,0);two.run(300*MS);
  boolean turns=true;int both=0;
  for(int i=1;i<two.out.size();i++){
   Out p=two.out.get(i-1),o=two.out.get(i);
   if(p.e.type==MOVE&&o.e.type==MOVE&&!p.e.repeat&&!o.e.repeat&&o.at<58*MS){turns&=p.e.pad!=o.e.pad;both++;}
  }
  gaps=two.spacing();
  check(!two.stuck&&both>12&&turns&&gaps[0]>=SLOT/2,"two moving pads take turns, still one packet per slot");
  List<Out> left=two.steps(0),right=two.steps(1);
  check(left.get(left.size()-1).e.x==0.1f+3*0.05f&&right.get(right.size()-1).e.x==0.9f-3*0.05f&&two.of(0,UP).size()==1&&two.of(1,UP).size()==1&&two.s.clear()==0,
        "each ends on its own last sample and is released");
 }

 // ----- the production input class with its worker, in real time -----
 static final class Touch { final byte pad,type;final int pointer;final float x; Touch(byte pad,byte type,int pointer,float x){this.pad=pad;this.type=type;this.pointer=pointer;this.x=x;} }
 static final class State { final int buttons;final Thread thread;final boolean behindTouch; State(int buttons,Thread thread,boolean behindTouch){this.buttons=buttons;this.thread=thread;this.behindTouch=behindTouch;} }
 static final class Recorder implements UsbDriverListener {
  final List<Touch> touches=Collections.synchronizedList(new ArrayList<>());
  final List<State> states=Collections.synchronizedList(new ArrayList<>());
  volatile Thread lastTouchThread;
  /** Every packet in the order it was handed over: "S" a state ("Sa" with A held), "D1"/"M1"/"U1" a pad event on that touchpad. */
  final List<String> order=Collections.synchronizedList(new ArrayList<>());
  public void reportControllerState(int id,int b,float lx,float ly,float rx,float ry,float lt,float rt){order.add((b&ControllerPacket.A_FLAG)!=0?"Sa":"S");states.add(new State(b,Thread.currentThread(),lastTouchThread==Thread.currentThread()));}
  public void reportControllerMotion(int id,byte type,float x,float y,float z){}
  public void reportControllerTouch(int id,byte pad,byte type,int pointer,float x,float y,float p){order.add((type==MoonBridge.LI_TOUCH_EVENT_DOWN?"D":type==MoonBridge.LI_TOUCH_EVENT_UP?"U":"M")+pad);lastTouchThread=Thread.currentThread();touches.add(new Touch(pad,type,pointer,x));}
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
  void state(boolean rightTouched,int rawX){state(rightTouched,rawX,false);}
  /** The same with the A button held or not. */
  void state(boolean rightTouched,int rawX,boolean a){
   byte[] p=new byte[45];p[0]=(byte)seq++;
   int buttons=(rightTouched?1<<21:0)|(a?1:0);
   p[1]=(byte)buttons;p[2]=(byte)(buttons>>8);p[3]=(byte)(buttons>>16);p[4]=(byte)(buttons>>24);
   p[23]=(byte)rawX;p[24]=(byte)(rawX>>8);p[27]=0;p[28]=0x40;
   handleState(p);
  }
  /** One 0x45 state report with both pads (each at its rawX when touched) and the A button. */
  void pads(boolean leftTouched,int leftX,boolean rightTouched,int rightX,boolean a){
   byte[] p=new byte[45];p[0]=(byte)seq++;
   int buttons=(leftTouched?1<<25:0)|(rightTouched?1<<21:0)|(a?1:0);
   p[1]=(byte)buttons;p[2]=(byte)(buttons>>8);p[3]=(byte)(buttons>>16);p[4]=(byte)(buttons>>24);
   p[17]=(byte)leftX;p[18]=(byte)(leftX>>8);p[21]=0;p[22]=0x40;
   p[23]=(byte)rightX;p[24]=(byte)(rightX>>8);p[27]=0;p[28]=0x40;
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
        "without pacing every changed sample is forwarded as it arrives, on touchpad 1");
  r=new Recorder();d=new Probe(r,true);d.state(true,0);d.state(false,0);
  check(r.touches.size()==2&&r.touches.get(0).pad==0&&r.touches.get(0).pointer==1&&r.touches.get(0).x==expectedX(0,true)&&r.touches.get(1).pointer==1,
        "split pads: the right pad is finger 1 in the right half of touchpad 0, for the DOWN and the UP");
  d.state(true,0);d.linkLost();d.linkLost();
  check(r.count(UP)==2&&r.count(DOWN)==2,"link loss releases a held pad once");
  int statesOff=r.states.size();
  d.state(true,0,true);d.state(true,500,false);
  boolean direct=r.states.size()==statesOff+2;synchronized(r.states){for(State st:r.states)direct&=st.thread==Thread.currentThread();}
  check(direct,"without pacing buttons are forwarded as they arrive, on the caller's thread");

  // Off: the order inside one sample. The host makes a report of every packet, so a state sent
  // ahead of the sample's pad MOVE or UP would be a report with the new buttons and the old pad.
  r=new Recorder();d=new Probe(r,false);
  d.pads(false,0,true,0,false);
  check(r.order.equals(List.of("S","D1")),"without pacing the first report's state leaves ahead of the touch it comes with "+r.order);
  r.order.clear();d.pads(false,0,true,1000,true);
  check(r.order.equals(List.of("M1","Sa")),"a button change and a pad move in one sample leave as MOVE, then state "+r.order);
  r.order.clear();d.pads(false,0,false,0,false);
  check(r.order.equals(List.of("U1","S")),"a button change and a lift in one sample leave as UP, then state "+r.order);
  r.order.clear();d.pads(false,0,true,2000,true);
  check(r.order.equals(List.of("Sa","D1")),"a button change and a first touch in one sample leave as state, then DOWN "+r.order);
  r.order.clear();d.pads(false,0,true,3000,true);d.pads(false,0,true,3000,false);d.pads(false,0,true,3000,false);
  check(r.order.equals(List.of("M1","S")),"a pad-only sample is one MOVE, a state-only sample one state, an unchanged sample nothing "+r.order);
  r.order.clear();d.pads(true,500,true,4000,true);
  check(r.order.equals(List.of("M1","Sa","D0")),"one pad moving while the other is first touched: MOVE, state, DOWN "+r.order);
  r.order.clear();d.pads(false,0,true,5000,false);
  check(r.order.equals(List.of("U0","M1","S")),"one pad lifting while the other moves: UP and MOVE, then state "+r.order);
  r.order.clear();d.pads(true,500,false,0,true);
  check(r.order.equals(List.of("U1","Sa","D0")),"one pad lifting while the other is first touched: UP, state, DOWN "+r.order);
  r.order.clear();d.linkLost();d.pads(true,500,false,0,true);
  check(r.order.equals(List.of("U0","D0")),"after a link loss the held pad is a fresh DOWN, with no state when none changed "+r.order);
  r=new Recorder();d=new Probe(r,true);
  d.pads(true,0,true,0,false);r.order.clear();d.pads(true,1000,false,0,true);
  check(r.order.equals(List.of("M0","U0","Sa"))&&r.touches.get(r.touches.size()-2).pointer==0&&r.touches.get(r.touches.size()-1).pointer==1,
        "split pads keep the rule: both fingers of touchpad 0 ahead of the state "+r.order);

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
  check(moves>=samples&&moves<=20*samples,"the worker forwards the movement in more packets than there were samples ("+moves+" for "+samples+" samples)");
  boolean forward=true,right=true;float px=-1;for(Touch t:seen){if(t.type!=UP){forward&=t.x>=px;px=t.x;}right&=t.pad==1&&t.pointer==0;}
  check(forward&&right,"the positions only advance, all on touchpad 1");
  check(seen.size()>=2&&seen.get(seen.size()-2).x==expectedX(samples*2000,false),"the last move is the last sampled position");

  // Buttons while the pad moves: forwarded by the worker, right behind a pad packet, in order.
  final Recorder in=new Recorder();final Probe b=new Probe(in,false,true);
  for(int i=0;i<8;i++){b.state(false,0);sleep(15);}
  int idle=in.states.size();
  b.state(false,0,true);b.state(false,0,false);
  boolean atOnce=in.states.size()==idle+2;for(int i=idle;i<in.states.size();i++)atOnce&=in.states.get(i).thread==Thread.currentThread();
  check(atOnce&&(in.states.get(idle).buttons&ControllerPacket.A_FLAG)!=0&&(in.states.get(idle+1).buttons&ControllerPacket.A_FLAG)==0,
        "with pacing on and no pad touched, buttons are still forwarded at once on the caller's thread");
  final int base=in.states.size();
  b.state(true,0);sleep(15);
  b.state(true,2000,true);sleep(15);
  b.state(true,4000,false);sleep(15);
  b.state(true,6000,true);b.state(true,8000,false);sleep(15);   // two changes before the worker's next slot
  b.state(true,10000,true);sleep(15);
  b.state(false,0,false);
  check(await(()->in.count(UP)==1&&in.states.size()>=base+6),"every button state sent during a swipe arrives");
  List<State> held;synchronized(in.states){held=new ArrayList<>(in.states.subList(base,in.states.size()));}
  boolean order=true,behind=true;boolean expect=false;int presses=0;
  for(State st:held){
   boolean aDown=(st.buttons&ControllerPacket.A_FLAG)!=0;
   if(aDown!=expect){expect=aDown;if(aDown)presses++;behind&=st.thread!=Thread.currentThread()&&st.behindTouch;}
  }
  order=presses==3&&!expect;
  check(order,"in the order they happened: three presses and three releases of A");
  check(behind,"each one on the worker's thread, behind a pad packet");
  sleep(120);
  int rested=in.states.size();
  b.state(false,0,true);
  check(in.states.size()==rested+1&&in.states.get(rested).thread==Thread.currentThread(),"once the pad is released and the packets have stopped, buttons go out at once again");
  b.state(false,0,false);

  // A button state still waiting when the link is lost is forwarded, not dropped.
  b.state(true,0);sleep(15);b.state(true,3000);sleep(4);
  int beforeLoss=in.states.size(),upsBefore=in.count(UP);
  b.state(true,6000,true);
  b.linkLost();
  check(in.states.size()==beforeLoss+1&&(in.states.get(beforeLoss).buttons&ControllerPacket.A_FLAG)!=0&&in.count(UP)==upsBefore+1,
        "link loss forwards a waiting button state and releases the pad");

  // Link loss in the middle of a planned segment: one UP, and nothing after it.
  final Recorder lost=new Recorder();Probe l=new Probe(lost,true,true);
  for(int i=0;i<8;i++){l.state(false,0);sleep(15);}
  l.state(true,0);sleep(15);l.state(true,4000);sleep(4);
  l.linkLost();
  int after=lost.touches.size();
  sleep(60);
  List<Touch> ls;synchronized(lost.touches){ls=new ArrayList<>(lost.touches);}
  check(ls.size()==after&&lost.count(DOWN)==1&&lost.count(UP)==1&&ls.get(ls.size()-1).type==UP&&ls.get(ls.size()-1).pointer==1,
        "link loss sends one UP for the held pad and drops what was still planned");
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

  // Focus regained: the handler cancelled every contact and sent a neutral state while the
  // stream was unfocused, and dropped what this driver reported meanwhile.
  final Recorder foc=new Recorder();Probe f=new Probe(foc,false,true);
  for(int i=0;i<8;i++){f.state(false,0);sleep(15);}
  f.state(true,0,true);
  check(await(()->foc.count(DOWN)==1&&foc.states.size()>=2),"a touch and a held button are forwarded");
  sleep(120);   // the finger rests: the cadence comes to rest and nothing is queued
  int focStates=foc.states.size(),focTouches=foc.touches.size();
  f.state(true,0,true);
  check(foc.states.size()==focStates&&foc.touches.size()==focTouches,"an unchanged report forwards nothing");
  f.requestInputReplay();
  check(foc.states.size()==focStates&&foc.touches.size()==focTouches,"a replay request forwards nothing by itself");
  f.state(true,0,true);
  check(await(()->foc.count(DOWN)==2&&foc.states.size()==focStates+1)&&foc.count(UP)==0&&(foc.states.get(focStates).buttons&ControllerPacket.A_FLAG)!=0,
        "after a focus regain the next report resends the held button and a fresh DOWN for the resting finger, with no UP in between");
  sleep(120);
  int focAfter=foc.states.size(),focDowns=foc.count(DOWN);
  f.state(true,0,true);sleep(40);
  check(foc.states.size()==focAfter&&foc.count(DOWN)==focDowns,"one replay per request");
  f.state(false,0);
  check(await(()->foc.count(UP)==1),"and the finger is released normally");

  // The diagnostics line names the pacing so a stream log shows it was active.
  final Recorder lg=new Recorder();Probe g=new Probe(lg,false,true);
  com.limelight.LimeLog.lines.clear();
  g.state(false,0);sleep(15);g.state(true,0);sleep(15);g.state(true,3000);sleep(15);g.state(false,0);
  await(()->lg.count(UP)==1);
  try{java.lang.reflect.Field due=SteamControllerInput.class.getDeclaredField("padLogDueMs");due.setAccessible(true);due.setLong(g,1);}
  catch(ReflectiveOperationException e){throw new AssertionError(e);}
  g.state(false,0);
  boolean named=false;synchronized(com.limelight.LimeLog.lines){for(String line:com.limelight.LimeLog.lines)named|=line.contains("pads over")&&line.contains("pad pacing on: link interval")&&line.contains("one packet per 2.5 ms while a pad moves, steps sent left 0 right")&&line.contains("late wake-ups (worst")&&line.contains("state reports late, longest gap")&&line.contains("playback behind");}
  check(named,"the 10 s pad line reports the pacing, the measured interval and its late reports, the steps sent, the worker's late wake-ups and how far playback was behind");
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
