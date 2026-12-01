#!/usr/bin/env python3
"""Compile the production FrameTimeGraph and check what the overlay line draws.

The class has no Android dependency, so it is compiled as is: the scale (nominal interval
at half height, twice nominal full), oldest-first order, the 48-frame window, pauses
left off the graph, and reset.
"""
import pathlib, subprocess, sys, tempfile
ROOT = pathlib.Path(__file__).resolve().parents[2]
PATH = 'app/src/main/java/com/limelight/binding/video/FrameTimeGraph.java'
source = (subprocess.check_output(['git', 'show', 'HEAD:' + PATH], cwd=ROOT, text=True, encoding='utf-8')
          if '--baseline' in sys.argv else (ROOT / PATH).read_text(encoding='utf-8'))
test = r'''
import com.limelight.binding.video.FrameTimeGraph;
public class FrameTimeGraphRegression {
    static int checks, failures;
    static void check(boolean ok, String message) { ++checks; if (!ok) ++failures; System.out.println((ok ? "PASS " : "FAIL ") + message); }
    static final char LOW = '▁', NOMINAL = '▄', FULL = '█';
    public static void main(String[] args) {
        FrameTimeGraph graph = new FrameTimeGraph();
        check(graph.render(60).isEmpty() && graph.worstUs() == 0, "an empty graph draws nothing");
        graph.onFrame(1000000);
        check(graph.render(60).isEmpty(), "one frame has no interval yet");
        long t = 1000000;
        for (int i = 0; i < 5; i++) { t += 16667; graph.onFrame(t); }
        String line = graph.render(60);
        check(line.length() == 5 && line.chars().allMatch(c -> c == NOMINAL), "frames at the nominal interval draw even bars at half height");
        t += 33334; graph.onFrame(t);
        check(graph.render(60).charAt(5) == FULL, "a frame twice as late fills the line");
        t += 100000; graph.onFrame(t);
        check(graph.render(60).endsWith(String.valueOf(FULL)) && graph.worstUs() == 100000, "a very late frame is clamped and reported as the worst");
        t += 4000; graph.onFrame(t);
        check(graph.render(60).endsWith(String.valueOf(LOW)), "an early frame draws the lowest bar");
        int before = graph.render(60).length();
        t += 5000000; graph.onFrame(t);
        check(graph.render(60).length() == before, "a pause longer than a second is not a frame time");
        t += 16667; graph.onFrame(t);
        check(graph.render(60).length() == before + 1, "the frame after a pause is measured from the pause's end");
        graph.onFrame(t - 1);
        check(graph.render(60).length() == before + 1, "a timestamp that goes backwards is ignored");
        for (int i = 0; i < 100; i++) { t += 16667; graph.onFrame(t); }
        line = graph.render(60);
        check(line.length() == 48 && line.chars().allMatch(c -> c == NOMINAL) && graph.worstUs() < 20000, "the window keeps the last 48 intervals and forgets older spikes");
        t += 33334; graph.onFrame(t);
        check(graph.render(60).indexOf(FULL) == 47, "the newest interval is drawn last");
        check(graph.render(120).chars().filter(c -> c == FULL).count() == 48, "the scale follows the stream's frame rate");
        check(graph.render(0).isEmpty(), "a zero frame rate draws nothing");
        graph.reset();
        check(graph.render(60).isEmpty() && graph.worstUs() == 0, "reset clears the graph");
        System.out.println(checks + " checks, " + failures + " failures");
        System.exit(failures == 0 ? 0 : 1);
    }
}
'''
with tempfile.TemporaryDirectory(prefix='frametime-graph-') as directory:
    work = pathlib.Path(directory)
    production = work / 'FrameTimeGraph.java'
    production.write_text(source, encoding='utf-8')
    path = work / 'FrameTimeGraphRegression.java'
    path.write_text(test, encoding='utf-8')
    subprocess.run(['java', 'com.sun.tools.javac.Main', '-encoding', 'UTF-8', '-d', str(work), str(production), str(path)], check=True)
    raise SystemExit(subprocess.run(['java', '-cp', str(work), 'FrameTimeGraphRegression']).returncode)
