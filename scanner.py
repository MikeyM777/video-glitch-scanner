"""Video Glitch Scanner - drop camera videos into the web page, press Start,
get a list of every freeze / drop / lag / broken picture with the exact second.

Run: START.bat  (or: python scanner.py)  -> http://localhost:8095
Needs: Python 3.8+, ffmpeg + ffprobe on PATH. Standard library only.
"""
import bisect, csv, ctypes, io, json, os, re, shutil, statistics, subprocess, sys, threading, time, urllib.request, uuid, webbrowser
from datetime import datetime
from http.server import ThreadingHTTPServer, BaseHTTPRequestHandler
from urllib.parse import urlparse, parse_qs

BASE = os.path.dirname(os.path.abspath(__file__))
UPLOADS = os.path.join(BASE, "uploads")
CLIPS = os.path.join(BASE, "clips")
JOBS_FILE = os.path.join(BASE, "jobs.json")
PORT = 8095
NOWIN = getattr(subprocess, "CREATE_NO_WINDOW", 0)
VIDEO_EXT = {".mp4", ".mkv", ".avi", ".mov", ".ts", ".mts", ".m2ts", ".m4v", ".wmv", ".asf", ".flv", ".webm", ".mpg",
             ".mpeg", ".vob", ".3gp", ".mxf", ".dav", ".mjpg", ".mjpeg", ".h264", ".264", ".h265", ".265", ".hevc"}

# detection thresholds (sensible defaults - no settings screen on purpose)
LAG_GAP = 0.5          # seconds between two frames -> lag
DROP_GAP = 3.0         # seconds between two frames -> stream drop
FREEZE_SEC = 2.0       # picture identical this long -> freeze
BLACK_SEC = 1.0        # black picture this long -> black screen
FPS_WIN = 5.0          # seconds per fps measurement
FPS_RATIO = 0.7        # 5 s window below 70% of normal fps -> fps drop

TYPES = {"drop": "נפילה", "lag": "לאג / קפיצה", "freeze": "תקיעה (תמונה קפואה)",
         "fps": "ירידת FPS", "artifact": "תמונה שבורה", "black": "מסך שחור",
         "time": "קפיצת זמן", "cut": "הקובץ נקטע", "error": "לא ניתן לקרוא"}

# ffmpeg log lines look like: "[h264 @ 0000abcd] [error] error while decoding MB ..."
RE_LOG = re.compile(r"^\[([^\]]+?) @ [^\]]+\] (?:\[[^\]]+ @ [^\]]+\] )?\[(\w+)\] (.*)")
RE_BAD_WARNING = re.compile(r"corrupt decoded frame|Skipping invalid|concealing", re.I)
RE_BAD_PACKET = re.compile(r"Packet corrupt \(stream = \d+, dts = (\d+)\)")
RE_TRUNCATED = re.compile(r"File ended prematurely|partial file|Truncating packet", re.I)
RE_TB = re.compile(r"config in time_base: (\d+)/(\d+)")
RE_PTS = re.compile(r"\bpts:\s*(-?\d+)\s")
RE_FREEZE_S = re.compile(r"freeze_start:\s*(-?[\d.]+)")
RE_FREEZE_E = re.compile(r"freeze_end:\s*(-?[\d.]+)")
RE_BLACK = re.compile(r"black_start:\s*(-?[\d.]+)\s+black_end:\s*(-?[\d.]+)")


class Cancelled(Exception):
    pass


def ffmpeg_bin(name):
    return shutil.which(name) or name


def make_kill_job():
    """Windows job object: when this program dies (window closed), its ffmpeg dies too."""
    if os.name != "nt":
        return None
    k = ctypes.windll.kernel32
    k.CreateJobObjectW.restype = ctypes.c_void_p
    k.SetInformationJobObject.argtypes = [ctypes.c_void_p, ctypes.c_int, ctypes.c_void_p, ctypes.c_uint32]
    k.AssignProcessToJobObject.argtypes = [ctypes.c_void_p, ctypes.c_void_p]
    job = k.CreateJobObjectW(None, None)
    info = (ctypes.c_uint64 * 18)()               # JOBOBJECT_EXTENDED_LIMIT_INFORMATION (64 bit, 144 bytes)
    info[2] = 0x2000                              # LimitFlags = JOB_OBJECT_LIMIT_KILL_ON_JOB_CLOSE
    k.SetInformationJobObject(job, 9, info, ctypes.sizeof(info))
    return job


KILL_JOB = make_kill_job() if sys.maxsize > 2 ** 32 else None


def popen(cmd, on_proc, **kw):
    p = subprocess.Popen(cmd, creationflags=NOWIN, **kw)
    if KILL_JOB:
        ctypes.windll.kernel32.AssignProcessToJobObject(KILL_JOB, int(p._handle))
    on_proc(p)
    return p


# ---------------------------------------------------------------- analysis
def probe(path):
    r = subprocess.run([ffmpeg_bin("ffprobe"), "-v", "error", "-select_streams", "V:0",
                        "-show_entries", "stream=codec_name,width,height,avg_frame_rate,r_frame_rate:format=start_time,duration,size",
                        "-of", "json", path], capture_output=True, encoding="utf-8", errors="replace",
                       creationflags=NOWIN, timeout=120)
    d = json.loads(r.stdout or "{}")
    st = (d.get("streams") or [{}])[0]
    fmt = d.get("format") or {}

    def fr(s):
        try:
            a, b = s.split("/")
            return round(int(a) / int(b), 2) if int(b) else None
        except Exception:
            return None

    def num(v):
        return float(v) if v not in (None, "N/A") else None
    why = ""
    if not st:
        if "moov atom not found" in r.stderr:
            why = "הקובץ לא נסגר כמו שצריך (ההקלטה או ההעתקה נקטעה באמצע), ולכן אי אפשר לפתוח אותו"
        elif fmt:
            why = "אין וידאו בקובץ הזה"
        else:
            why = "הקובץ פגום, ריק או בפורמט לא מוכר"
    return {"codec": st.get("codec_name"), "width": st.get("width"), "height": st.get("height"),
            "fps": fr(st.get("avg_frame_rate", "")) or fr(st.get("r_frame_rate", "")),
            "start_time": num(fmt.get("start_time")) or 0.0, "duration": num(fmt.get("duration")),
            "size": int(fmt.get("size") or 0), "has_video": bool(st), "why": why}


def locate_errors(path, raw, rough, start, seekable, on_progress, on_proc):
    """Exact frame of every decode error. The main pass decodes on many threads, so there an error is logged
    up to dozens of frames before its own frame. ffprobe with one thread ties each error to its frame.
    One thread is slow, so only the parts around the errors are read when the file allows it."""
    last, parts = len(raw) - 1, []                           # parts: first frame, last frame that can hold the error
    for k, _ in rough:
        a, b = max(0, min(k, last) - 10), min(last, k + 100)
        if parts and a <= parts[-1][1] + 250:
            parts[-1][1] = b
        else:
            parts.append([a, b])
    cmd = [ffmpeg_bin("ffprobe"), "-v", "quiet", "-threads", "1", "-select_streams", "V:0", "-show_log", "24",
           "-show_frames", "-show_entries", "frame=pts_time:log=level,message", "-of", "compact"]
    partial = seekable and len(parts) <= 200 and all(b > a for a, b in zip(raw, raw[1:]))
    if partial:                                              # start 8 s early: the first frames after a jump are unreliable
        cmd += ["-read_intervals", ",".join(f"{max(0, raw[a] - 8) + start:.3f}%{raw[b] + start + 0.5:.3f}" for a, b in parts)]
    total = sum(b - a for a, b in parts) if partial else len(raw)
    p = popen(cmd + [path], on_proc, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL)
    hits, n, last_report = [], 0, 0
    for line in p.stdout:
        if not line.startswith(b"frame|"):
            continue
        if b"log|level=" in line:
            text = line.decode("utf-8", "replace")
            bad = sum(1 for lv, msg in re.findall(r"log\|level=(\d+)\|message=(.*?)(?=log\|level=|$)", text)
                      if int(lv) <= 16 or RE_BAD_WARNING.search(msg))
            m = re.search(r"pts_time=(-?[\d.]+)", text)
            if bad and partial and m:
                k = bisect.bisect_left(raw, float(m.group(1)) - start - 0.001)
                if any(a <= k <= b for a, b in parts):
                    hits.append((min(k, last), bad))
            elif bad and not partial:
                hits.append((min(n, last), bad))
        n += 1
        if time.time() - last_report > 0.5:
            on_progress(min(99, n / max(total, 1) * 100), None, "locate")
            last_report = time.time()
    p.wait()
    for a, b in parts:                                       # never lose an error that was seen in the main pass
        if not any(a <= k <= b for k, _ in hits):
            hits += [(k, c) for k, c in rough if a <= min(k, last) <= b]
    return hits


def analyze(path, on_progress=lambda pct, sec, stage: None, on_proc=lambda p: None):
    """on_progress(percent or None, seconds checked, stage).  All times are seconds from the start of the file."""
    info = probe(path)
    if not info["has_video"]:
        return info, [{"type": "error", "start": 0, "end": 0, "detail": info["why"]}]
    dur, start = info["duration"] or 0, info["start_time"]
    # -copyts: without it ffmpeg silently "repairs" gaps over 10 s in .ts files and the drop disappears
    # -reinit_filter 0: a resolution change in the middle must not reset the freeze detector
    vf = (f"setpts=PTS-({start:.6f})/TB,scale=320:-2,format=yuv420p,freezedetect=n=-50dB:d={FREEZE_SEC},"
          f"blackdetect=d={BLACK_SEC}:pix_th=0.10,showinfo=checksum=0")
    cmd = [ffmpeg_bin("ffmpeg"), "-hide_banner", "-nostdin", "-nostats", "-loglevel", "repeat+level+info", "-copyts",
           "-reinit_filter", "0", "-i", path, "-map", "0:V:0", "-vf", vf, "-f", "null", "-"]
    p = popen(cmd, on_proc, stderr=subprocess.PIPE, stdout=subprocess.DEVNULL)
    raw, freezes, blacks, errors, packets = [], [], [], [], []     # all by frame number, not by time
    tb, fz_start, last_report, truncated, last_error = 1.0, None, 0, False, ""
    for line in p.stderr:
        m = RE_LOG.match(line.decode("utf-8", "replace").rstrip())
        if not m:
            continue
        ctx, level, msg = m.groups()
        if ctx.startswith("Parsed_showinfo"):
            f = RE_PTS.search(msg)
            if f and msg.startswith("n:"):
                raw.append(int(f.group(1)) * tb)
                if time.time() - last_report > 0.5:
                    on_progress(min(99, raw[-1] / dur * 100) if dur else None, raw[-1], "scan")
                    last_report = time.time()
            elif RE_TB.search(msg):
                a, b = RE_TB.search(msg).groups()
                tb = int(a) / int(b)
        elif ctx.startswith("Parsed_") or ctx.startswith("freezedetect") or ctx.startswith("blackdetect"):
            a, b, c = RE_FREEZE_S.search(msg), RE_FREEZE_E.search(msg), RE_BLACK.search(msg)
            if a:
                fz_start = nearest(raw, float(a.group(1)))
            elif b and fz_start is not None:
                freezes.append((fz_start, len(raw)))         # the frame that moves again is the next one
                fz_start = None
            elif c:
                blacks.append((nearest(raw, float(c.group(1))), nearest(raw, float(c.group(2)))))
        else:
            if RE_TRUNCATED.search(msg):
                truncated = True
            k = RE_BAD_PACKET.search(msg)
            if k:                                            # lost network packets in a .ts recording
                packets.append((len(raw), int(k.group(1)) / 90000 - start))
            elif (level in ("error", "fatal") and re.match(rf"{re.escape(info['codec'] or '-')}$|dec:|vist#", ctx)) \
                    or RE_BAD_WARNING.search(msg):
                errors.append((len(raw), 1))
            if level in ("error", "fatal") and ctx.split("#")[0] not in ("null", "out"):
                last_error = msg
    rc = p.wait()
    if not raw:
        return info, [{"type": "error", "start": 0, "end": 0,
                       "detail": "לא נקרא אף פריים: הקובץ פגום או בפורמט לא נתמך" + (f" ({last_error[:120]})" if last_error else "")}]
    last = len(raw) - 1
    if fz_start is not None:                                 # still frozen at the end of the file
        freezes.append((fz_start, last))
    if errors:
        errors = locate_errors(path, raw, errors, start, bool(dur), on_progress, on_proc)
    for n, t in packets:                                     # the packet is a little ahead of the last frame shown
        ahead = range(min(n, last), min(n + 500, last + 1))
        errors.append((min(ahead, key=lambda i: abs(raw[i] - t)), 1))

    # one clock from the start of the file. If the time inside the file jumps back, keep counting forward.
    steps = [b - a for a, b in zip(raw, raw[1:])]
    med = statistics.median([x for x in steps if x > 0] or [0.04])
    lead = max(0.0, raw[0])
    pos, back, issues = [lead], False, []
    for i, g in enumerate(steps):
        if g < -max(0.05, 2 * med):
            back = True
            pos.append(pos[-1] + med)
            issues.append({"type": "time", "start": pos[-1], "end": pos[-1],
                           "detail": f"השעון בתוך הקובץ חזר אחורה {-g:.1f} שניות. ייתכן שהמצלמה או ההקלטה הופעלו מחדש. "
                                     "מכאן והלאה הזמן בנגן יכול להיות שונה מהזמן כאן"})
        else:
            pos.append(pos[-1] + max(0.0, g))

    # normal fps = what this video holds most of the time it is healthy (robust to bursts and to long bad parts)
    lag_min = max(LAG_GAP, 4 * med)
    gaps = [(pos[i], pos[i + 1]) for i in range(last) if pos[i + 1] - pos[i] > lag_min]

    def fps_in(a, b):
        """frames per second between a and b, not counting time inside gaps; None if too little is left"""
        t = (b - a) - sum(max(0.0, min(b, y) - max(a, x + med)) for x, y in near(gaps, a, b))
        return (bisect.bisect_left(pos, b) - bisect.bisect_left(pos, a)) / t if t >= (b - a) * 0.4 else None
    wins, t = [], pos[0]
    while t + FPS_WIN <= pos[-1] + med:
        wins.append((t, fps_in(t, t + FPS_WIN)))
        t += FPS_WIN / 2
    if wins:                                                 # and the last seconds, which the steps above can miss
        wins.append((pos[-1] + med - FPS_WIN, fps_in(pos[-1] + med - FPS_WIN, pos[-1] + med)))
    rates = sorted(f for _, f in wins if f)
    healthy = (pos[-1] - pos[0]) - sum(y - x - med for x, y in gaps)
    fps_norm = rates[int(len(rates) * 0.8)] if len(rates) >= 3 else (last / healthy if healthy > 0 else 1 / med)

    lead_gap = [(0.0, lead, "בתחילת הקובץ")] if lead > 1.0 else []
    for a, b, where in lead_gap + [(a, b, "") for a, b in gaps]:
        g = b - a
        miss = f" (חסרים בערך {max(1, round(g * fps_norm) - 1)} פריימים)" if not where else ""
        if g > DROP_GAP:
            issues.append({"type": "drop", "start": a, "end": b, "detail": f"לא הגיעה תמונה {g:.1f} שניות {where}".strip() + miss})
        else:
            issues.append({"type": "lag", "start": a, "end": b, "detail": f"הפסקה של {g:.2f} שניות בתמונה {where}".strip() + miss})

    runs = []
    for t, f in wins:
        if f is not None and f < fps_norm * FPS_RATIO:
            if runs and t <= runs[-1][1]:
                runs[-1][1] = t + FPS_WIN
            else:
                runs.append([t, t + FPS_WIN])
    for a, b in runs:                                        # 5 s windows are coarse: trim the healthy seconds at the edges
        ok = lambda x: (fps_in(x, x + 1) or 0) >= fps_norm * FPS_RATIO
        while b - a > 2 and ok(a):
            a += 0.5
        while b - a > 2 and ok(b - 1):
            b -= 0.5
        f = fps_in(a, b)
        if f is not None:
            issues.append({"type": "fps", "start": a, "end": min(b, pos[-1]), "detail": f"בממוצע {f:.1f} פריימים בשנייה במקום {fps_norm:.1f}"})

    for a, b in freezes:
        a, b = pos[a], pos[min(b, last)]
        issues.append({"type": "freeze", "start": a, "end": b,
                       "detail": f"התמונה לא זזה {b - a:.1f} שניות. אם צולם מקום בלי שום תנועה, זה תקין"})
    for a, b in blacks:
        issues.append({"type": "black", "start": pos[a], "end": pos[b], "detail": f"מסך שחור {pos[b] - pos[a]:.1f} שניות"})
    grp = None
    for k, n in sorted(errors):                              # errors within 1 s of each other are one event
        t = pos[min(k, last)]
        if grp and t - grp["end"] <= 1.0:
            grp["end"], grp["_n"] = t, grp["_n"] + n
        else:
            grp = {"type": "artifact", "start": t, "end": t, "_n": n}
            issues.append(grp)
    for g in issues:
        if g["type"] == "artifact":
            n = g.pop("_n")
            g["detail"] = ("שגיאת פענוח אחת" if n == 1 else f"{n} שגיאות פענוח") + ": ריבועים, מריחות או תמונה שבורה"

    end = pos[-1]
    if dur and not back and end < dur - 3:
        issues.append({"type": "cut", "start": end, "end": dur,
                       "detail": f"התמונה נגמרת ב-{fmt_t(end)}, אבל אורך הקובץ הוא {fmt_t(dur)}"})
    elif truncated:
        issues.append({"type": "cut", "start": end, "end": end, "detail": "הקובץ לא שלם: ההקלטה או ההעתקה נקטעה כאן"})
    if rc != 0:
        issues.append({"type": "error", "start": end, "end": end,
                       "detail": f"הבדיקה נעצרה ב-{fmt_t(end)} בגלל שגיאה בקובץ. מה שאחרי זה לא נבדק ({last_error[:120] or rc})"})

    # one real problem should show once: a gap with no frames / a black screen also looks "frozen"
    def covered(i):
        ln = max(i["end"] - i["start"], 0.01)
        return sum(max(0.0, min(i["end"], g["end"]) - max(i["start"], g["start"]))
                   for g in issues if g["type"] in ("drop", "lag", "black")) > ln * 0.5
    issues = [i for i in issues if i["type"] != "freeze" or not covered(i)]

    for i in issues:
        i["start"], i["end"] = round(i["start"], 2), round(i["end"], 2)
        if back:                                             # seeking by time is unreliable in such a file
            i["frame"] = max(0, bisect.bisect_left(pos, i["start"] - 3))
    issues.sort(key=lambda x: x["start"])
    if back:
        info["duration"] = None                              # the length written in such a file is wrong
    info.update(measured_fps=round(fps_norm, 2), frames=len(raw), video_len=round(end, 2))
    return info, issues


def nearest(raw, t):
    """latest frame whose time is closest to t (searches back from the newest frame)"""
    best = max(0, len(raw) - 1)
    for i in range(len(raw) - 1, -1, -1):
        if abs(raw[i] - t) < abs(raw[best] - t):
            best = i
        elif raw[i] < t - 1:
            break
    return best


def near(gaps, a, b):
    i = max(0, bisect.bisect_left(gaps, (a, a)) - 1)
    while i < len(gaps) and gaps[i][0] < b:
        yield gaps[i]
        i += 1


def fmt_t(s):
    s = round(max(0, s), 2)
    return f"{int(s // 3600):02d}:{int(s % 3600 // 60):02d}:{s % 60:05.2f}"


# ---------------------------------------------------------------- jobs
class Jobs:
    def __init__(self):
        self.lock = threading.RLock()
        self.items = []
        self.wake = threading.Event()
        self.current = None                               # (job id, ffmpeg process) being checked now
        if os.path.exists(JOBS_FILE):
            try:
                with open(JOBS_FILE, encoding="utf-8") as f:
                    self.items = json.load(f)
            except (ValueError, OSError):
                self.items = []
        for j in self.items:
            if not os.path.exists(j["path"]):             # the whole folder was moved
                j["path"] = os.path.join(UPLOADS, os.path.basename(j["path"]))
            if j["status"] in ("running", "queued"):      # interrupted by a restart -> run again
                j["status"], j["progress"] = "queued", 0
        self.items = [j for j in self.items if os.path.exists(j["path"])]
        if os.path.isdir(UPLOADS):                        # half uploads left by a crash
            for f in os.listdir(UPLOADS):
                if f.endswith(".part"):
                    remove_file(os.path.join(UPLOADS, f))
        self.save()
        threading.Thread(target=self.worker, daemon=True).start()
        self.wake.set()

    def save(self):
        with self.lock:
            tmp = JOBS_FILE + ".tmp"
            for attempt in range(5):                      # antivirus can hold the file for a moment
                try:
                    with open(tmp, "w", encoding="utf-8") as f:
                        json.dump(self.items, f, ensure_ascii=False)
                    os.replace(tmp, JOBS_FILE)
                    return
                except OSError as e:
                    err = e
                    time.sleep(0.1)
            print("Could not save the list:", err)        # results stay on screen; never stop the checks for this

    def snapshot(self):
        with self.lock:
            return [{k: v for k, v in j.items() if k != "path"} for j in self.items]

    def add(self, path, name):
        j = {"id": uuid.uuid4().hex[:10], "name": name, "path": path, "status": "ready",
             "progress": 0, "added": time.time(), "info": {}, "issues": []}
        with self.lock:
            self.items.append(j)
            self.save()
        return {k: v for k, v in j.items() if k != "path"}

    def get(self, jid):
        with self.lock:
            return next((j for j in self.items if j["id"] == jid), None)

    def start_all(self):
        with self.lock:
            n = 0
            for j in self.items:
                if j["status"] in ("ready", "failed"):
                    j["status"], j["progress"] = "queued", 0
                    n += 1
            self.save()
        self.wake.set()
        return n

    def remove(self, jid):
        with self.lock:
            j = self.get(jid)
            if not j:
                return
            self.items.remove(j)
            self.save()
            if self.current and self.current[0] == jid:   # being checked right now: stop it
                self.current[1].kill()
                self.current[1].wait()
        if os.path.dirname(os.path.abspath(j["path"])) == UPLOADS:
            remove_file(j["path"])
        if os.path.isdir(CLIPS):
            for f in os.listdir(CLIPS):
                if f.startswith(jid):
                    remove_file(os.path.join(CLIPS, f))

    def check(self, j):
        def prog(pct, sec, stage):
            j.update(progress=None if pct is None else round(pct, 1), sec=sec, stage=stage)

        def on_proc(p):
            with self.lock:
                if j not in self.items:
                    p.kill()
                    raise Cancelled
                self.current = (j["id"], p)
        try:
            info, issues = analyze(j["path"], prog, on_proc)
            res = dict(info=info, issues=issues, status="done", progress=100, finished=time.time())
        except Cancelled:
            return
        except subprocess.TimeoutExpired:
            res = dict(status="failed", error="הקובץ לא נקרא תוך 2 דקות. נסה שוב")
        except Exception as e:
            res = dict(status="failed", error=str(e)[:300])
        with self.lock:
            self.current = None
            j.update(res)

    def worker(self):
        while True:
            self.wake.wait()
            self.wake.clear()
            while True:
                with self.lock:
                    j = next((x for x in self.items if x["status"] == "queued"), None)
                    if not j:
                        break
                    j.update(status="running", progress=0, sec=0, stage="scan", error="")
                self.check(j)
                self.save()


def remove_file(path):
    for _ in range(10):                                   # Windows keeps a just-closed file locked for a moment
        try:
            os.remove(path)
            return
        except FileNotFoundError:
            return
        except OSError:
            time.sleep(0.1)


# ---------------------------------------------------------------- clips / open
CLIP_LOCK = threading.Lock()


def make_clip(j, n):
    """12 s (longer for a long problem, up to 60 s) starting 3 s before issue number n"""
    os.makedirs(CLIPS, exist_ok=True)
    x = j["issues"][n]
    start = max(0.0, x["start"] - 3)
    length = min(60.0, max(12.0, x["end"] - start + 3))
    out = os.path.join(CLIPS, f"{j['id']}_{n}.mp4")
    scale = "scale='trunc(min(1280,iw)/2)*2':-2"
    if "frame" in x:                                      # broken clock inside the file: cut by frame number
        fps = j["info"].get("measured_fps") or 25
        src, vf = ["-i", j["path"]], f"select='gte(n,{x['frame']})',setpts=N/{fps}/TB,{scale}"
    else:
        src, vf = ["-dts_delta_threshold", "1000000", "-ss", f"{start:.2f}", "-i", j["path"]], scale
    with CLIP_LOCK:
        if not os.path.exists(out):
            tmp = out + ".tmp"
            p = popen([ffmpeg_bin("ffmpeg"), "-hide_banner", "-nostdin", "-loglevel", "error", "-y", *src, "-t", f"{length:.2f}",
                       "-map", "0:V:0", "-vf", vf, "-c:v", "libx264", "-preset", "ultrafast", "-pix_fmt", "yuv420p",
                       "-movflags", "+faststart", "-f", "mp4", tmp], lambda p: None,
                      stderr=subprocess.PIPE, stdout=subprocess.DEVNULL)
            try:
                err = p.communicate(timeout=600)[1].decode("utf-8", "replace")
            except subprocess.TimeoutExpired:
                p.kill(); p.communicate()
                err = "timeout"
            if p.returncode != 0 or not os.path.exists(tmp) or os.path.getsize(tmp) < 1000:
                remove_file(tmp)
                raise RuntimeError("לא הצלחתי להכין את הקטע. נסה ״פתח קובץ״. " + err[-200:])
            os.replace(tmp, out)
    return out, start, length


VLC_PATHS = [r"C:\Program Files\VideoLAN\VLC\vlc.exe", r"C:\Program Files (x86)\VideoLAN\VLC\vlc.exe"]


def open_at(path, t):
    vlc = next((p for p in VLC_PATHS if os.path.exists(p)), None)
    if vlc:
        subprocess.Popen([vlc, f"--start-time={max(0, t - 3):.1f}", path])
        return "vlc"
    os.startfile(path)
    return "default"


# ---------------------------------------------------------------- web
def safe_name(name):
    """name for the file on disk: legal in Windows and short enough for the path limit"""
    stem, ext = os.path.splitext(re.sub(r'[<>:"/\\|?*\x00-\x1f]', "_", name))
    return stem[:60].strip() + ext.lower()


def upload_problem(name, size):
    if os.path.splitext(name)[1].lower() not in VIDEO_EXT:
        return f"{name}: זה לא קובץ וידאו"
    if size == 0:
        return f"{name}: הקובץ ריק"
    free = shutil.disk_usage(BASE).free
    if size + (500 << 20) > free:
        return f"{name}: אין מספיק מקום בדיסק. צריך {size / 1e9:.1f} GB ופנויים {free / 1e9:.1f} GB"
    return ""


def make_handler(jobs):
    class H(BaseHTTPRequestHandler):
        def log_message(self, *a): pass

        def send(self, code, body, ctype="application/json; charset=utf-8", extra=None):
            if isinstance(body, (dict, list)):
                body = json.dumps(body, ensure_ascii=False).encode()
            elif isinstance(body, str):
                body = body.encode()
            self.send_response(code)
            self.send_header("Content-Type", ctype)
            self.send_header("Content-Length", str(len(body)))
            self.send_header("Cache-Control", "no-store")
            for k, v in (extra or {}).items():
                self.send_header(k, v)
            self.end_headers()
            self.wfile.write(body)

        def allowed(self):
            """only our own page may talk to the program, not other web sites open in the browser"""
            ours = {f"{h}:{self.server.server_port}" for h in ("127.0.0.1", "localhost")}
            origin = self.headers.get("Origin")
            if self.headers.get("Host") in ours and (not origin or origin.split("//")[-1] in ours):
                return True
            self.send(403, {"error": "forbidden"})

        def send_video(self, p):
            """with Range support, otherwise the browser cannot jump inside the clip"""
            size = os.path.getsize(p)
            a, b, code, extra = 0, size - 1, 200, {"Accept-Ranges": "bytes"}
            m = re.match(r"bytes=(\d*)-(\d*)$", self.headers.get("Range") or "")
            if m and (m.group(1) or m.group(2)):
                if m.group(1):
                    a, b = int(m.group(1)), min(b, int(m.group(2) or b))
                else:
                    a = max(0, size - int(m.group(2)))
                if a > b:
                    return self.send(416, "", extra={"Content-Range": f"bytes */{size}"})
                code, extra["Content-Range"] = 206, f"bytes {a}-{b}/{size}"
            with open(p, "rb") as f:
                f.seek(a)
                self.send(code, f.read(b - a + 1), "video/mp4", extra)

        def do_GET(self):
            try:
                if self.allowed():
                    self.get()
            except ConnectionError:
                pass
            except Exception as e:
                self.send(500, {"error": str(e)})

        def do_POST(self):
            try:
                if self.allowed():
                    self.post()
            except ConnectionError:
                pass
            except Exception as e:
                self.send(500, {"error": str(e)})

        def get(self):
            u = urlparse(self.path)
            q = parse_qs(u.query)
            if u.path in ("/", "/index.html"):
                with open(os.path.join(BASE, "web", "index.html"), "rb") as f:
                    return self.send(200, f.read(), "text/html; charset=utf-8")
            if u.path == "/api/jobs":
                return self.send(200, {"jobs": jobs.snapshot(), "types": TYPES})
            if u.path == "/api/can_upload":
                return self.send(200, {"error": upload_problem(q.get("name", [""])[0], int(q.get("size", ["0"])[0]))})
            if u.path == "/api/clip":
                j = jobs.get(q.get("id", [""])[0])
                if not j:
                    return self.send(404, {"error": "הקובץ לא נמצא"})
                out, start, length = make_clip(j, int(q.get("n", ["0"])[0]))
                return self.send(200, {"url": "/clips/" + os.path.basename(out), "start": start, "length": length})
            if u.path.startswith("/clips/"):
                p = os.path.join(CLIPS, os.path.basename(u.path))
                if not os.path.exists(p):
                    return self.send(404, "")
                return self.send_video(p)
            if u.path == "/api/export.csv":
                buf = io.StringIO()
                w = csv.writer(buf)
                w.writerow(["קובץ", "סוג", "מתחיל ב", "נגמר ב", "משך (שניות)", "פרטים"])
                for j in jobs.snapshot():
                    if j["status"] == "failed":
                        w.writerow([j["name"], "הבדיקה נכשלה", "", "", "", j.get("error", "")])
                    elif j["status"] != "done":
                        w.writerow([j["name"], "עדיין לא נבדק", "", "", "", ""])
                    elif not j["issues"]:
                        w.writerow([j["name"], "תקין", "", "", "", "לא נמצאו תקלות"])
                    for i in j["issues"] if j["status"] == "done" else []:
                        w.writerow([j["name"], TYPES.get(i["type"], i["type"]), fmt_t(i["start"]), fmt_t(i["end"]),
                                    round(i["end"] - i["start"], 2), i["detail"]])
                body = ("\ufeff" + buf.getvalue()).encode("utf-8")
                return self.send(200, body, "text/csv; charset=utf-8", {
                    "Content-Disposition": f'attachment; filename="video_check_{datetime.now():%Y%m%d_%H%M}.csv"'})
            return self.send(404, {"error": "not found"})

        def post(self):
            u = urlparse(self.path)
            q = parse_qs(u.query)
            if u.path == "/api/upload":
                name = q.get("name", [""])[0]
                n = int(self.headers.get("Content-Length") or 0)
                err = upload_problem(name, n)
                if err:
                    return self.send(400, {"error": err})
                os.makedirs(UPLOADS, exist_ok=True)
                path = os.path.join(UPLOADS, f"{uuid.uuid4().hex[:6]}_{safe_name(name)}")
                left = n
                try:
                    with open(path + ".part", "wb") as f:      # stream to disk, never into memory
                        while left > 0:
                            chunk = self.rfile.read(min(4 << 20, left))
                            if not chunk:
                                raise ConnectionAbortedError("ההעלאה נקטעה")
                            f.write(chunk)
                            left -= len(chunk)
                    os.replace(path + ".part", path)
                except BaseException:
                    remove_file(path + ".part")
                    raise
                return self.send(200, jobs.add(path, name))
            if u.path == "/api/start":
                return self.send(200, {"started": jobs.start_all()})
            if u.path == "/api/remove":
                jobs.remove(q.get("id", [""])[0])
                return self.send(200, {"ok": True})
            if u.path == "/api/clear":
                for j in reversed(jobs.snapshot()):        # the running one last, so the next in line never starts
                    jobs.remove(j["id"])
                return self.send(200, {"ok": True})
            if u.path == "/api/open":
                j = jobs.get(q.get("id", [""])[0])
                if not j:
                    return self.send(404, {"error": "הקובץ לא נמצא"})
                how = open_at(j["path"], float(q.get("t", ["0"])[0]))
                return self.send(200, {"ok": True, "player": how})
            if u.path == "/api/reveal":
                j = jobs.get(q.get("id", [""])[0])
                if not j:
                    return self.send(404, {"error": "הקובץ לא נמצא"})
                subprocess.Popen(f'explorer /select,"{j["path"]}"')
                return self.send(200, {"ok": True})
            return self.send(404, {"error": "not found"})

    return H


def main():
    for st in (sys.stdout,):
        try: st.reconfigure(encoding="utf-8", errors="replace")
        except Exception: pass
    if not shutil.which("ffmpeg") or not shutil.which("ffprobe"):
        print("ffmpeg / ffprobe not found - run START.bat (it installs them).")
        sys.exit(1)

    class Server(ThreadingHTTPServer):
        allow_reuse_address = False
        daemon_threads = True

    def show(port):
        if "--no-browser" not in sys.argv:
            webbrowser.open(f"http://localhost:{port}")
    for port in range(PORT, PORT + 10):
        try:
            srv = Server(("127.0.0.1", port), None)
            break
        except OSError:                                   # taken: by us (just show the page) or by another program
            try:
                with urllib.request.urlopen(f"http://127.0.0.1:{port}/api/jobs", timeout=3) as r:
                    ours = b'"types"' in r.read()
            except Exception:
                ours = False
            if ours:
                print("Already running.")
                show(port)
                sys.exit(3)
    else:
        print("No free port. Restart the computer and try again.")
        sys.exit(1)
    srv.RequestHandlerClass = make_handler(Jobs())        # only after we own the port: a second start must not touch the list
    print(f" The page: http://localhost:{port}")
    show(port)
    srv.serve_forever()


if __name__ == "__main__":
    main()
