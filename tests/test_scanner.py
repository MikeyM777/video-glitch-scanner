"""Makes small videos with known faults and checks that each one is found, at the right second, and nothing else is.
Run:  python tests/test_scanner.py      (needs ffmpeg with libx264 + libx265, takes about a minute)
"""
import http.client, json, os, random, subprocess, sys, tempfile, threading, time, unittest
from concurrent.futures import ThreadPoolExecutor
from http.server import ThreadingHTTPServer
from urllib.parse import quote

sys.dont_write_bytecode = True
sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
import scanner

TMP = tempfile.TemporaryDirectory(ignore_cleanup_errors=True) if sys.version_info >= (3, 10) else tempfile.TemporaryDirectory()
D = TMP.name
X = "-c:v libx264 -preset veryfast -pix_fmt yuv420p -g 50"
SRC = "-f lavfi -i testsrc2=s=640x360:r=25:d=30"


def p(name): return os.path.join(D, name)


def read(path):
    with open(path, "rb") as f:
        return f.read()


def write(name, data):
    with open(p(name), "wb") as f:
        f.write(data)


def ff(args, out):
    subprocess.run(["ffmpeg", "-hide_banner", "-loglevel", "error", "-y", *args.split(), p(out)], check=True, cwd=D)


def damage(src, dst, t):
    """scramble the bytes of the frames in the 0.4 s after t"""
    r = subprocess.run(["ffprobe", "-v", "error", "-select_streams", "v:0", "-show_entries", "packet=pts_time,pos,size",
                        "-of", "json", p(src)], capture_output=True, text=True).stdout
    d = bytearray(read(p(src)))
    random.seed(1)
    for k in json.loads(r)["packets"]:
        if t <= float(k["pts_time"]) < t + 0.4:
            a, s = int(k["pos"]), int(k["size"])
            for i in range(a + s // 4, a + s):
                if random.random() < .1:
                    d[i] = random.randrange(256)
    write(dst, d)


def cat(dst, *src, part=1.0):
    data = b"".join(read(p(s)) for s in src)
    write(dst, data[:int(len(data) * part)])


def setUpModule():
    ff(f"{SRC} {X}", "clean.mp4")
    c = "-i clean.mp4"
    jobs = [
        (f"{c} -c copy", "clean.mkv"), (f"{c} -c copy -output_ts_offset 90000", "big_clock.ts"),
        (f"{c} -c copy -bsf:v h264_mp4toannexb", "raw.h264"), (f"{c} -c copy -movflags +faststart", "fast.mp4"),
        (f"{c} -vf setpts='PTS+gte(T,10)*20/TB+gte(T,20)*0.8/TB' -fps_mode vfr {X}", "gap.mp4"),
        (f"{c} -vf loop=loop=150:size=1:start=250,setpts=N/25/TB {X}", "freeze.mp4"),
        (f"{c} -vf trim=0:10,tpad=stop_mode=clone:stop_duration=6 {X}", "freeze_end.mp4"),
        (f"{c} -vf drawbox=t=fill:c=black:enable='between(t,12,15)' {X}", "black.mp4"),
        (f"{c} -vf select='lt(t,10)+not(mod(n,3))' -fps_mode vfr {X}", "slow_most.mp4"),
        (f"{c} -vf select='(lt(t,10)+gt(t,25)+not(mod(n,3)))*not(between(t,17,17.7))' -fps_mode vfr {X}", "slow_and_lag.mp4"),
        (f"{c} -vf setpts='floor(N/6)*0.24/TB+mod(N,6)*0.003/TB' -fps_mode passthrough -enc_time_base 1:1000 {X}", "bursts.mkv"),
        (f"-f lavfi -i testsrc2=s=320x180:r=25:d=10 {X}", "small.ts"),
        (f"-f lavfi -i testsrc2=s=640x360:r=25:d=10 -output_ts_offset 10 {X}", "large.ts"),
        (f"-f lavfi -i sine=d=14 -itsoffset 4 -i clean.mp4 -map 0:a -map 1:v -t 14 -c:v copy -c:a aac", "late.mkv"),
        ("-f lavfi -i sine=d=3 -c:a aac", "sound.mp4"),
        (f"{c} -c:v libx265 -preset ultrafast -x265-params log-level=none", "hevc.mp4"),
        ("-f lavfi -i testsrc2=s=854x480:r=25:d=6 -vf crop=853:479,format=yuv444p -c:v libx264", "odd.mp4"),
    ]
    with ThreadPoolExecutor(4) as ex:
        list(ex.map(lambda a: ff(*a), jobs))
    ff("-i gap.mp4 -c copy", "gap.ts")
    ff("-i clean.mp4 -t 12 -c copy", "part.ts")
    damage("clean.mp4", "broken.mp4", 20)
    damage("hevc.mp4", "broken_hevc.mp4", 20)
    ff("-i broken.mp4 -c copy -output_ts_offset 90000", "broken.ts")
    cat("restart.ts", "part.ts", "small.ts")
    cat("resize.ts", "small.ts", "large.ts")
    cat("cut.mp4", "fast.mp4", part=.5)
    cat("cut.mkv", "clean.mkv", part=.5)
    cat("no_index.mp4", "clean.mp4", part=.5)
    cat("corrupt illegal שלום.mp4", "clean.mp4")
    write("junk.mp4", os.urandom(50000))


class Analyze(unittest.TestCase):
    def check(self, name, *want, tol=0.15):
        """want: (type, start, end) in order; nothing more and nothing less"""
        info, issues = scanner.analyze(p(name))
        got = [(i["type"], i["start"], i["end"]) for i in issues]
        self.assertEqual([g[0] for g in got], [w[0] for w in want], f"{name}: {got}")
        for g, w in zip(got, want):
            self.assertAlmostEqual(g[1], w[1], delta=w[3] if len(w) > 3 else tol, msg=f"{name}: {got}")
            self.assertAlmostEqual(g[2], w[2], delta=w[3] if len(w) > 3 else tol, msg=f"{name}: {got}")
        return info, issues

    def test_clean_files_have_no_issues(self):
        for f in ("clean.mp4", "clean.mkv", "big_clock.ts", "raw.h264", "hevc.mp4", "odd.mp4", "bursts.mkv", "corrupt illegal שלום.mp4"):
            with self.subTest(f):
                self.check(f)

    def test_gaps(self):
        for f in ("gap.mp4", "gap.ts"):
            with self.subTest(f):
                self.check(f, ("drop", 9.96, 30), ("lag", 39.96, 40.8))

    def test_freeze(self):
        self.check("freeze.mp4", ("freeze", 10, 16))
        self.check("freeze_end.mp4", ("freeze", 10, 16))

    def test_black(self): self.check("black.mp4", ("black", 12, 15))

    def test_low_fps(self):
        self.check("slow_most.mp4", ("fps", 10, 30, .8))
        self.check("slow_and_lag.mp4", ("fps", 10, 25, .8), ("lag", 17, 17.75))

    def test_broken_picture(self):
        for f in ("broken.mp4", "broken.ts", "broken_hevc.mp4"):
            with self.subTest(f):
                _, issues = scanner.analyze(p(f))
                self.assertEqual({i["type"] for i in issues}, {"artifact"}, issues)
                self.assertTrue(all(19.8 <= i["start"] and i["end"] <= 20.5 for i in issues), issues)

    def test_clock_jumps_back(self):
        _, issues = scanner.analyze(p("restart.ts"))
        t = [i for i in issues if i["type"] == "time"]
        self.assertEqual(len(t), 1, issues)
        self.assertAlmostEqual(t[0]["start"], 12, delta=.5)
        self.assertLessEqual({i["type"] for i in issues}, {"time", "artifact"})

    def test_resolution_change(self):
        info, issues = scanner.analyze(p("resize.ts"))
        self.assertEqual(info["frames"], 500)
        self.assertLessEqual({i["type"] for i in issues}, {"artifact", "time"}, issues)

    def test_late_picture(self): self.check("late.mkv", ("drop", 0, 4))

    def test_cut_files(self):
        for f in ("cut.mp4", "cut.mkv"):
            with self.subTest(f):
                _, issues = scanner.analyze(p(f))
                self.assertEqual(issues[-1]["type"], "cut", issues)
                self.assertAlmostEqual(issues[-1]["end"], 30, delta=.2)

    def test_unreadable(self):
        for f in ("no_index.mp4", "junk.mp4", "sound.mp4"):
            with self.subTest(f):
                self.check(f, ("error", 0, 0))


class Web(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        scanner.BASE, scanner.UPLOADS, scanner.CLIPS, scanner.JOBS_FILE = D, p("uploads"), p("clips"), p("jobs.json")
        cls.jobs = scanner.Jobs()
        cls.srv = ThreadingHTTPServer(("127.0.0.1", 0), scanner.make_handler(cls.jobs))
        threading.Thread(target=cls.srv.serve_forever, daemon=True).start()

    @classmethod
    def tearDownClass(cls): cls.srv.shutdown(); cls.srv.server_close()

    def req(self, method, url, body=None, headers={}):
        c = http.client.HTTPConnection("127.0.0.1", self.srv.server_port, timeout=60)
        c.request(method, url, body, headers)
        r = c.getresponse()
        data = r.read()
        return r.status, (json.loads(data) if "json" in r.getheader("Content-Type", "") else data), r

    def upload(self, f, name=None):
        s, j, _ = self.req("POST", "/api/upload?name=" + quote(name or f), read(p(f)))
        self.assertEqual(s, 200, j)
        return j

    def job(self, jid): return next((j for j in self.req("GET", "/api/jobs")[1]["jobs"] if j["id"] == jid), None)

    def wait(self, jid, status=("done", "failed")):
        for _ in range(600):
            j = self.job(jid)
            if j["status"] in status:
                return j
            time.sleep(.05)
        self.fail(j)

    def setUp(self): self.req("POST", "/api/clear")

    def test_whole_flow(self):
        name = "מצלמה 1 + 50%25 " + "a" * 200 + ".MP4"
        j = self.upload("gap.mp4", name)
        self.assertEqual(j["name"], name)
        self.assertEqual(self.req("POST", "/api/start")[1]["started"], 1)
        j = self.wait(j["id"])
        self.assertEqual([i["type"] for i in j["issues"]], ["drop", "lag"])
        s, clip, _ = self.req("GET", f"/api/clip?id={j['id']}&n=0")
        self.assertEqual(s, 200, clip)
        s, part, r = self.req("GET", clip["url"], headers={"Range": "bytes=100-199"})
        self.assertEqual((s, len(part)), (206, 100))
        self.assertIn("נפילה", self.req("GET", "/api/export.csv")[1].decode("utf-8-sig"))
        self.req("POST", f"/api/remove?id={j['id']}")
        self.assertEqual(os.listdir(p("uploads")) + os.listdir(p("clips")), [])

    def test_clips_of_odd_files(self):
        for f in ("restart.ts", "gap.ts"):
            j = self.upload(f)
            self.req("POST", "/api/start")
            j = self.wait(j["id"])
            for n in range(len(j["issues"])):
                s, c, _ = self.req("GET", f"/api/clip?id={j['id']}&n={n}")
                self.assertEqual(s, 200, c)
        odd = {"id": "odd", "path": p("odd.mp4"), "issues": [{"start": 1, "end": 1}], "info": {}}
        clip = scanner.make_clip(odd, 0)[0]
        self.assertTrue(os.path.exists(clip))
        os.remove(clip)

    def test_remove_while_checking(self):
        a, b = self.upload("clean.mp4"), self.upload("small.ts")
        self.req("POST", "/api/start")
        self.wait(a["id"], ("running",))
        self.req("POST", f"/api/remove?id={a['id']}")
        self.assertIsNone(self.job(a["id"]))
        self.assertEqual(self.wait(b["id"])["status"], "done")
        self.assertEqual(len(os.listdir(p("uploads"))), 1)

    def test_bad_uploads(self):
        self.assertIn("לא קובץ וידאו", self.req("GET", "/api/can_upload?size=5&name=a.txt")[1]["error"])
        self.assertIn("ריק", self.req("GET", "/api/can_upload?size=0&name=a.mp4")[1]["error"])
        self.assertIn("מקום בדיסק", self.req("GET", f"/api/can_upload?size={10**16}&name=a.mp4")[1]["error"])
        c = http.client.HTTPConnection("127.0.0.1", self.srv.server_port)
        c.putrequest("POST", "/api/upload?name=half.mp4"); c.putheader("Content-Length", "1000000"); c.endheaders()
        c.send(b"x" * 1000); c.close()
        time.sleep(.5)
        self.assertEqual([f for f in os.listdir(p("uploads")) if "half" in f], [])

    def test_other_sites_are_refused(self):
        self.assertEqual(self.req("POST", "/api/clear", headers={"Origin": "http://evil.example"})[0], 403)
        self.assertEqual(self.req("GET", "/api/jobs", headers={"Host": "evil.example"})[0], 403)

    def test_restart_continues(self):
        write("jobs2.json", json.dumps([{"id": "r", "name": "r", "path": p("small.ts"), "status": "running", "progress": 5, "info": {}, "issues": []}]).encode())
        old, scanner.JOBS_FILE = scanner.JOBS_FILE, p("jobs2.json")
        try:
            jobs = scanner.Jobs()
            for _ in range(200):
                if jobs.get("r")["status"] == "done": break
                time.sleep(.05)
            self.assertEqual(jobs.get("r")["status"], "done")
            time.sleep(.3)
        finally:
            scanner.JOBS_FILE = old


if __name__ == "__main__":
    unittest.main()
