#!/usr/bin/env python3
"""Run the production host power-action parsing (NvHTTP.parsePowerResponse and the sleep
predicates) over a scripted pull parser.

The sleep action is two paired-HTTPS requests; what is checked here is everything decided
from host XML: the serverinfo advertisement, the discovery reply that yields the one-time
token, and the acceptance reply. No request is made.
"""
import pathlib, subprocess, sys, tempfile
ROOT = pathlib.Path(__file__).resolve().parents[2]
NVHTTP = 'app/src/main/java/com/limelight/nvstream/http/NvHTTP.java'

def read(path):
    return (subprocess.check_output(['git', 'show', 'HEAD:' + path], cwd=ROOT, text=True, encoding='utf-8')
            if '--baseline' in sys.argv else (ROOT / path).read_text(encoding='utf-8'))

def block(source, marker):
    start = source.index(marker); end = source.index('{', start); depth = 1
    while depth:
        end += 1; depth += (source[end] == '{') - (source[end] == '}')
    return source[start:end + 1]

source = read(NVHTTP)
production = '\n'.join(block(source, marker) for marker in (
    '    static final class PowerResponse',
    '    static PowerResponse parsePowerResponse(',
    '    static boolean isSleepAdvertised(',
    '    public boolean getServerSleepAdvertised(',
    '    static String confirmedSleepToken(',
    '    static boolean isSleepAccepted(',
))
code = r'''
import java.io.*;
import java.util.*;
public class PowerActionRegression {
    static class XmlPullParserException extends Exception { XmlPullParserException(String m) { super(m); } }
    static class HostHttpResponseException extends IOException { HostHttpResponseException(int code, String m) { super(m); } }
    interface XmlPullParser {
        int START_DOCUMENT = 0, END_DOCUMENT = 1, START_TAG = 2, END_TAG = 3, TEXT = 4;
        String NO_NAMESPACE = "";
        void setInput(Reader r) throws XmlPullParserException; int getEventType(); int next() throws XmlPullParserException;
        String getName(); String getText(); String getAttributeValue(String ns, String name);
    }
    // A minimal scripted pull parser: tags become START/END events, everything between them TEXT.
    // Like a real one it refuses a document that ends with elements still open.
    static class ScriptedParser implements XmlPullParser {
        final List<Integer> types = new ArrayList<>(); final List<String> values = new ArrayList<>();
        final List<Map<String, String>> attrs = new ArrayList<>(); int pos = -1; int open;
        public void setInput(Reader r) throws XmlPullParserException {
            StringBuilder sb = new StringBuilder(); int c;
            try { while ((c = r.read()) >= 0) sb.append((char) c); } catch (IOException e) { throw new RuntimeException(e); }
            String xml = sb.toString(); int i = 0;
            while (i < xml.length()) {
                int lt = xml.indexOf('<', i);
                if (lt < 0) break;
                if (lt > i) { types.add(TEXT); values.add(xml.substring(i, lt)); attrs.add(null); }
                int gt = xml.indexOf('>', lt);
                if (gt < 0) throw new XmlPullParserException("unterminated tag");
                String tag = xml.substring(lt + 1, gt).trim();
                if (tag.startsWith("/")) { types.add(END_TAG); values.add(tag.substring(1)); attrs.add(null); open--; }
                else {
                    String[] parts = tag.split("\\s+"); Map<String, String> a = new HashMap<>();
                    for (int p = 1; p < parts.length; p++) { int eq = parts[p].indexOf('='); if (eq > 0) a.put(parts[p].substring(0, eq), parts[p].substring(eq + 1).replace("\"", "")); }
                    types.add(START_TAG); values.add(parts[0]); attrs.add(a); open++;
                }
                i = gt + 1;
            }
        }
        public int getEventType() { return pos < 0 ? START_DOCUMENT : (pos < types.size() ? types.get(pos) : END_DOCUMENT); }
        public int next() throws XmlPullParserException {
            ++pos;
            if (pos >= types.size() && open != 0) throw new XmlPullParserException("unexpected end of document");
            return getEventType();
        }
        public String getName() { return pos >= 0 && pos < values.size() ? values.get(pos) : null; }
        public String getText() { return getName(); }
        public String getAttributeValue(String ns, String name) { return attrs.get(pos) == null ? null : attrs.get(pos).get(name); }
    }
    static class XmlPullParserFactory {
        static XmlPullParserFactory newInstance() { return new XmlPullParserFactory(); }
        void setNamespaceAware(boolean b) {}
        XmlPullParser newPullParser() { return new ScriptedParser(); }
    }
''' + production + r'''
    static int checks, failures;
    static void check(boolean ok, String message) { ++checks; if (!ok) ++failures; System.out.println((ok ? "PASS " : "FAIL ") + message); }
    static final String TOKEN = "0123456789abcdef0123456789abcdef0123456789abcdef0123456789abcdef";
    static String caps(String extra) {
        return "<root status_code=\"200\"><PowerActionVersion>1</PowerActionVersion><SleepSupported>1</SleepSupported><SleepAllowed>1</SleepAllowed>" + extra + "</root>";
    }
    static boolean refused(String xml) throws Exception {
        try { confirmedSleepToken(parsePowerResponse(xml)); return false; } catch (HostHttpResponseException e) { return true; }
    }
    static boolean malformed(String xml) throws Exception {
        try { parsePowerResponse(xml); return false; } catch (XmlPullParserException e) { return true; }
    }
    public static void main(String[] args) throws Exception {
        PowerActionRegression http = new PowerActionRegression();
        String serverInfo = "<root status_code=\"200\"><hostname>PC</hostname><SupportedDisplayMode><DisplayMode><Width>1920</Width></DisplayMode></SupportedDisplayMode>"
                + "<PowerActionVersion>1</PowerActionVersion><SleepSupported>1</SleepSupported><SleepAllowed>1</SleepAllowed></root>";
        check(http.getServerSleepAdvertised(serverInfo), "serverinfo with version 1, supported and allowed advertises sleep");
        check(!http.getServerSleepAdvertised("<root status_code=\"200\"><hostname>PC</hostname></root>"), "a host without the extension does not advertise sleep");
        check(!http.getServerSleepAdvertised(serverInfo.replace("<SleepAllowed>1", "<SleepAllowed>0")), "sleep that is not allowed is not advertised");
        check(!http.getServerSleepAdvertised(serverInfo.replace("<PowerActionVersion>1", "<PowerActionVersion>2")), "an unknown extension version is not advertised");
        check(!http.getServerSleepAdvertised(serverInfo.replace("status_code=\"200\"", "status_code=\"401\"")), "an error reply is not an advertisement");
        check(!http.getServerSleepAdvertised("not xml"), "garbage is not an advertisement");

        String ready = caps("<SleepAvailable>1</SleepAvailable><SleepActiveSessionPolicy>idle-only</SleepActiveSessionPolicy><SleepToken>" + TOKEN + "</SleepToken>");
        check(TOKEN.equals(confirmedSleepToken(parsePowerResponse(ready))), "a complete discovery reply yields its token");
        check(refused(ready.replace("<SleepAvailable>1", "<SleepAvailable>0")), "a host with an active session is refused");
        check(refused(ready.replace("idle-only", "always")), "an unknown session policy is refused");
        check(refused(ready.replace(TOKEN, TOKEN.substring(1))), "a short token is refused");
        check(refused(ready.replace(TOKEN, TOKEN.toUpperCase())), "a token outside lowercase hex is refused");
        check(refused(caps("<SleepAvailable>1</SleepAvailable><SleepActiveSessionPolicy>idle-only</SleepActiveSessionPolicy>")), "a reply without a token is refused");
        check(malformed(ready.replace("</SleepToken>", "</SleepToken><SleepToken>" + TOKEN + "</SleepToken>")), "a repeated field is malformed");
        check(malformed(ready.replace("</root>", "")), "a truncated reply is malformed");
        check(malformed("<other status_code=\"200\"></other>"), "a reply without a root element is malformed");
        check(malformed("<root><SleepAccepted>1</SleepAccepted></root>"), "a reply without a status is malformed");
        check(malformed("<root status_code=\"abc\"></root>"), "a non-numeric status is malformed");

        check(isSleepAccepted(parsePowerResponse("<root status_code=\"202\"><SleepAccepted>1</SleepAccepted></root>")), "status 202 with SleepAccepted is acceptance");
        check(!isSleepAccepted(parsePowerResponse("<root status_code=\"200\"><SleepAccepted>1</SleepAccepted></root>")), "status 200 is not acceptance");
        check(!isSleepAccepted(parsePowerResponse("<root status_code=\"202\"><SleepAccepted>0</SleepAccepted></root>")), "SleepAccepted 0 is not acceptance");
        check(!isSleepAccepted(parsePowerResponse("<root status_code=\"202\"><Other><SleepAccepted>1</SleepAccepted></Other></root>")), "a nested SleepAccepted is not acceptance");
        System.out.println(checks + " checks, " + failures + " failures");
        System.exit(failures == 0 ? 0 : 1);
    }
}
'''
with tempfile.TemporaryDirectory() as tmp:
    path = pathlib.Path(tmp) / 'PowerActionRegression.java'
    path.write_text(code, encoding='utf-8')
    subprocess.check_call(['javac', '-nowarn', '-d', tmp, str(path)])
    sys.exit(subprocess.call(['java', '-cp', tmp, 'PowerActionRegression']))
