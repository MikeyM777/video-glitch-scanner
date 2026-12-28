"""Video Glitch Scanner - drop camera videos into the web page, press Start,
get a list of every freeze / drop / lag / broken picture with the exact second.

Run: START.bat  (or: python scanner.py)  -> http://localhost:8095
Needs: Python 3.8+, ffmpeg + ffprobe on PATH. Standard library only.
"""
import json, os, re, subprocess, sys, threading, time, uuid, shutil, csv, io, statistics, ctypes
from datetime import datetime
from http.server import ThreadingHTTPServer, BaseHTTPRequestHandler
from urllib.parse import urlparse, parse_qs, unquote

BASE = os.path.dirname(os.path.abspath(__file__))
UPLOADS = os.path.join(BASE, "uploads")
CLIPS = os.path.join(BASE, "clips")
JOBS_FILE = os.path.join(BASE, "jobs.json")
PORT = 8095
NOWIN = getattr(subprocess, "CREATE_NO_WINDOW", 0)
VIDEO_EXT = {".mp4", ".mkv", ".avi", ".mov", ".ts", ".m4v", ".wmv", ".flv", ".webm", ".mpg", ".mpeg", ".3gp", ".h264", ".h265"}

# detection thresholds (sensible defaults - no settings screen on purpose)
LAG_GAP = 0.5          # seconds between two frames -> lag
DROP_GAP = 3.0         # seconds between two frames -> stream drop
FREEZE_SEC = 2.0       # picture identical this long -> freeze
BLACK_SEC = 1.0        # black picture this long -> black screen
FPS_RATIO = 0.7        # 5 s window below 70% of normal fps -> fps drop

TYPES = {"drop": "נפילה", "lag": "לאג / קפיצה", "freeze": "תקיעה (תמונה קפואה)",
         "fps": "ירידת FPS", "artifact": "תמונה שבורה", "black": "מסך שחור",
         "time": "קפיצת זמן", "cut": "הקובץ נקטע", "error": "לא ניתן לקרוא"}

DECODE_ERR = re.compile(r"(error while decoding|concealing|corrupt|Invalid NAL|missing picture|"
                        r"non-existing PPS|decode_slice|out of range|Packet corrupt|"
                        r"left block unavailable|Invalid data found|co located POCs|"
                        r"Error splitting|illegal|mmco)", re.I)
RE_PTS = re.compile(r"\bpts_time:\s*(-?[\d.]+)")
RE_FREEZE_S = re.compile(r"freeze_start:\s*([\d.]+)")
RE_FREEZE_E = re.compile(r"freeze_end:\s*([\d.]+)")
RE_BLACK = re.compile(r"black_start:\s*([\d.]+)\s+black_end:\s*([\d.]+)")


def ffmpeg_bin(name):
    return shutil.which(name) or name


# ---------------------------------------------------------------- analysis
def probe(path):
    r = subprocess.run([ffmpeg_bin("ffprobe"), "-v", "error", "-select_streams", "v:0",
                        "-show_entries", "stream=codec_name,width,height,avg_frame_rate,r_frame_rate:format=duration,size",
                        "-of", "json", path], capture_output=True, text=True, creationflags=NOWIN, timeout=60)
    d = json.loads(r.stdout or "{}")
    st = (d.get("streams") or [{}])[0]
    fmt = d.get("format") or {}

    def fr(s):
        try:
            a, b = s.split("/")
            return round(int(a) / int(b), 2) if int(b) else None
        except Exception:
            return None
    dur = fmt.get("duration")
    return {"codec": st.get("codec_name"), "width": st.get("width"), "height": st.get("height"),
            "fps": fr(st.get("avg_frame_rate", "")) or fr(st.get("r_frame_rate", "")),
            "duration": float(dur) if dur not in (None, "N/A") else None,
            "size": int(fmt.get("size") or 0), "has_video": bool(st)}


def analyze(path, on_progress=lambda p: None):
    info = probe(path)
    if not info["has_video"]:
        return info, [{"type": "error", "start": 0, "end": 0, "detail": "לא נמצא וידאו בקובץ, או שהקובץ פגום"}]
    dur = info["duration"] or 0
    vf = (f"scale=320:-2,freezedetect=n=-50dB:d={FREEZE_SEC},"
          f"blackdetect=d={BLACK_SEC}:pix_th=0.10,showinfo")
    cmd = [ffmpeg_bin("ffmpeg"), "-hide_banner", "-nostdin", "-v", "info", "-threads", "0",
           "-i", path, "-map", "0:v:0", "-vf", vf, "-f", "null", "-"]
    p = subprocess.Popen(cmd, stderr=subprocess.PIPE, stdout=subprocess.DEVNULL, creationflags=NOWIN)
    times, freezes, blacks, errors = [], [], [], []
    fz_start, last_t, last_report = None, 0.0, 0
    for raw in p.stderr:
        line = raw.decode("utf-8", "replace")
        if "showinfo" in line:
            m = RE_PTS.search(line)
            if m:
                last_t = float(m.group(1))
                times.append(last_t)
                if dur and time.time() - last_report > 0.5:
                    on_progress(min(99, last_t / dur * 100))
                    last_report = time.time()
            continue
        m = RE_FREEZE_S.search(line)
        if m:
            fz_start = float(m.group(1)); continue
        m = RE_FREEZE_E.search(line)
        if m and fz_start is not None:
            freezes.append((fz_start, float(m.group(1)))); fz_start = None; continue
        m = RE_BLACK.search(line)
        if m:
            blacks.append((float(m.group(1)), float(m.group(2)))); continue
        if DECODE_ERR.search(line):
            errors.append((last_t, line.strip()[:160]))
    rc = p.wait()
    if fz_start is not None:                      # still frozen at the end of the file
        freezes.append((fz_start, times[-1] if times else fz_start))

    t0 = times[0] if times else 0.0
    rel = lambda t: max(0.0, round(t - t0, 2))
    issues = []

    # timestamps: gaps (lag / drop) and jumps back in time
    if len(times) > 2:
        iv = [b - a for a, b in zip(times, times[1:])]
        pos = [x for x in iv if x > 0]
        med = statistics.median(pos) if pos else 0.04
        fps_norm = 1 / med if med else (info["fps"] or 25)
        for i, g in enumerate(iv):
            if g < -0.05:
                issues.append({"type": "time", "start": rel(times[i + 1]), "end": rel(times[i + 1]),
                               "detail": f"הזמן בקובץ קפץ אחורה ב-{-g:.2f} שניות"})
            elif g > max(DROP_GAP, 4 * med):
                issues.append({"type": "drop", "start": rel(times[i]), "end": rel(times[i + 1]),
                               "detail": f"לא הגיע אף פריים {g:.1f} שניות (חסרים בערך {int(g / med) - 1} פריימים)"})
            elif g > max(LAG_GAP, 4 * med):
                issues.append({"type": "lag", "start": rel(times[i]), "end": rel(times[i + 1]),
                               "detail": f"הפסקה של {g:.2f} שניות בין פריימים (חסרים בערך {int(g / med) - 1})"})
        # fps drops in 5 s windows (ignoring windows that are already a drop)
        j, run = 0, None
        win = 5.0
        t = times[0]
        while t + win <= times[-1]:
            while times[j] < t:
                j += 1
            k = j
            while k < len(times) and times[k] < t + win:
                k += 1
            fps = (k - j) / win
            low = fps < fps_norm * FPS_RATIO
            if low and run is None:
                run = [t, t + win, fps]
            elif low:
                run[1], run[2] = t + win, min(run[2], fps)
            elif run is not None:
                issues.append({"type": "fps", "start": rel(run[0]), "end": rel(run[1]),
                               "detail": f"FPS ירד ל-{run[2]:.1f} במקום {fps_norm:.1f}"})
                run = None
            t += win / 2
        if run is not None:
            issues.append({"type": "fps", "start": rel(run[0]), "end": rel(run[1]),
                           "detail": f"FPS ירד ל-{run[2]:.1f} במקום {fps_norm:.1f}"})
        info["measured_fps"] = round(fps_norm, 2)

    for a, b in freezes:
        issues.append({"type": "freeze", "start": rel(a), "end": rel(b),
                       "detail": f"התמונה לא זזה {b - a:.1f} שניות"})
    for a, b in blacks:
        issues.append({"type": "black", "start": rel(a), "end": rel(b), "detail": f"מסך שחור {b - a:.1f} שניות"})
    # decode errors: group the ones within 1 s of each other
    grp = None
    for t, msg in errors:
        if grp and t - grp["_last"] <= 1.0:
            grp["_n"] += 1; grp["_last"] = t; grp["end"] = rel(t)
        else:
            if grp: issues.append(grp)
            grp = {"type": "artifact", "start": rel(t), "end": rel(t), "_n": 1, "_last": t, "_msg": msg}
    if grp: issues.append(grp)
    for g in issues:
        if g["type"] == "artifact":
            g.pop("_msg", None)
            g["detail"] = f"{g.pop('_n')} שגיאות פענוח: ריבועים, מריחות או תמונה שבורה"
            g.pop("_last", None)

    if not times:
        issues.append({"type": "error", "start": 0, "end": 0, "detail": "לא נקרא אף פריים - הקובץ פגום או בפורמט לא נתמך"})
    elif dur and rel(times[-1]) < dur - 3:
        issues.append({"type": "cut", "start": rel(times[-1]), "end": round(dur, 2),
                       "detail": f"הווידאו נגמר ב-{fmt_t(rel(times[-1]))} אבל הקובץ אמור להיות באורך {fmt_t(dur)}"})
    elif rc != 0 and not issues:
        issues.append({"type": "error", "start": rel(times[-1]), "end": rel(times[-1]), "detail": "ffmpeg נעצר עם שגיאה"})

    # de-duplicate: one real problem should show once
    def overlap(a, b):
        return max(0.0, min(a["end"], b["end"]) - max(a["start"], b["start"]))
    gaps = [i for i in issues if i["type"] in ("drop", "lag")]
    blk = [i for i in issues if i["type"] == "black"]
    keep = []
    for i in issues:
        if i["type"] == "freeze":
            ln = max(i["end"] - i["start"], 0.01)
            if any(overlap(i, g) > ln * 0.5 for g in gaps + blk):
                continue          # a gap with no frames / a black screen also looks "frozen"
        if i["type"] == "fps" and any(g["start"] >= i["start"] - 0.1 and g["start"] <= i["end"] for g in gaps):
            continue              # the fps dip is just that gap, already listed
        keep.append(i)
    issues = keep

    info["frames"] = len(times)
    info["video_len"] = rel(times[-1]) if times else 0
    issues.sort(key=lambda x: x["start"])
    return info, issues


def fmt_t(s):
    s = max(0, s)
    return f"{int(s // 3600):02d}:{int(s % 3600 // 60):02d}:{s % 60:05.2f}"


# ---------------------------------------------------------------- jobs
class Jobs:
    def __init__(self):
        self.lock = threading.RLock()
        self.items = []
        self.wake = threading.Event()
        if os.path.exists(JOBS_FILE):
            try:
                with open(JOBS_FILE, encoding="utf-8") as f:
                    self.items = json.load(f)
            except ValueError:
                self.items = []
        for j in self.items:                          # interrupted by a restart -> run again
            if j["status"] in ("running", "queued"):
                j["status"], j["progress"] = "queued", 0
        self.items = [j for j in self.items if os.path.exists(j["path"])]
        self.save()
        threading.Thread(target=self.worker, daemon=True).start()
        self.wake.set()

    def save(self):
        with self.lock:
            tmp = JOBS_FILE + ".tmp"
            with open(tmp, "w", encoding="utf-8") as f:
                json.dump(self.items, f, ensure_ascii=False)
            os.replace(tmp, JOBS_FILE)

    def add(self, path, name):
        j = {"id": uuid.uuid4().hex[:10], "name": name, "path": path, "status": "ready",
             "progress": 0, "added": time.time(), "info": {}, "issues": []}
        with self.lock:
            self.items.append(j)
            self.save()
        return j

    def get(self, jid):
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
        if j["path"].startswith(UPLOADS):
            try: os.remove(j["path"])
            except OSError: pass

    def worker(self):
        while True:
            self.wake.wait()
            self.wake.clear()
            while True:
                with self.lock:
                    j = next((x for x in self.items if x["status"] == "queued"), None)
                    if not j:
                        break
                    j["status"], j["progress"] = "running", 0
                try:
                    def prog(p, j=j):
                        j["progress"] = round(p, 1)
                    info, issues = analyze(j["path"], prog)
                    j.update(info=info, issues=issues, status="done", progress=100, finished=time.time())
                except Exception as e:
                    j.update(status="failed", error=str(e)[:300])
                self.save()


# ---------------------------------------------------------------- clips / open
def make_clip(j, t):
    os.makedirs(CLIPS, exist_ok=True)
    start = max(0.0, t - 3)
    out = os.path.join(CLIPS, f"{j['id']}_{int(start * 10)}.mp4")
    if not os.path.exists(out):
        r = subprocess.run([ffmpeg_bin("ffmpeg"), "-hide_banner", "-loglevel", "error", "-y",
                            "-ss", f"{start:.2f}", "-i", j["path"], "-t", "12", "-map", "0:v:0",
                            "-vf", "scale='min(1280,iw)':-2", "-c:v", "libx264", "-preset", "ultrafast",
                            "-pix_fmt", "yuv420p", "-movflags", "+faststart", out],
                           capture_output=True, creationflags=NOWIN, timeout=300)
        if r.returncode != 0 or not os.path.exists(out):
            raise RuntimeError(r.stderr.decode("utf-8", "replace")[-300:] or "לא הצלחתי לחתוך קטע")
    return out, start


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
    name = os.path.basename(unquote(name or "video")).strip()
    name = re.sub(r'[<>:"/\\|?*\x00-\x1f]', "_", name)[:150]
    return name or "video"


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

        def do_GET(self):
            try:
                self.get()
            except (BrokenPipeError, ConnectionResetError):
                pass
            except Exception as e:
                self.send(500, {"error": str(e)})

        def do_POST(self):
            try:
                self.post()
            except (BrokenPipeError, ConnectionResetError):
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
                return self.send(200, {"jobs": [{k: v for k, v in j.items() if k != "path"} for j in jobs.items],
                                       "types": TYPES})
            if u.path == "/api/clip":
                j = jobs.get(q.get("id", [""])[0])
                if not j:
                    return self.send(404, {"error": "הקובץ לא נמצא"})
                out, start = make_clip(j, float(q.get("t", ["0"])[0]))
                return self.send(200, {"url": "/clips/" + os.path.basename(out), "start": start})
            if u.path.startswith("/clips/"):
                p = os.path.join(CLIPS, os.path.basename(u.path))
                if not os.path.exists(p):
                    return self.send(404, "")
                with open(p, "rb") as f:
                    return self.send(200, f.read(), "video/mp4")
            if u.path == "/api/export.csv":
                buf = io.StringIO()
                w = csv.writer(buf)
                w.writerow(["קובץ", "סוג", "מתחיל ב", "נגמר ב", "משך (שניות)", "פרטים"])
                for j in jobs.items:
                    for i in j.get("issues", []):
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
                name = safe_name(q.get("name", ["video"])[0])
                if os.path.splitext(name)[1].lower() not in VIDEO_EXT:
                    return self.send(400, {"error": f"{name}: זה לא קובץ וידאו"})
                n = int(self.headers.get("Content-Length") or 0)
                os.makedirs(UPLOADS, exist_ok=True)
                path = os.path.join(UPLOADS, f"{uuid.uuid4().hex[:6]}_{name}")
                left = n
                with open(path, "wb") as f:                # stream to disk, never into memory
                    while left > 0:
                        chunk = self.rfile.read(min(4 << 20, left))
                        if not chunk:
                            break
                        f.write(chunk)
                        left -= len(chunk)
                if left > 0:
                    os.remove(path)
                    return self.send(400, {"error": "ההעלאה נקטעה"})
                return self.send(200, jobs.add(path, name))
            if u.path == "/api/start":
                return self.send(200, {"started": jobs.start_all()})
            if u.path == "/api/remove":
                jobs.remove(q.get("id", [""])[0])
                return self.send(200, {"ok": True})
            if u.path == "/api/clear":
                for j in list(jobs.items):
                    if j["status"] != "running":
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
                if j:
                    subprocess.Popen(["explorer", "/select,", j["path"]])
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
    try:
        srv = Server(("127.0.0.1", PORT), make_handler(Jobs()))
    except OSError:
        print("Already running.")
        sys.exit(3)
    print(f"Running: http://localhost:{PORT}   (close this window to stop)")
    if "--no-browser" not in sys.argv:
        import webbrowser
        threading.Timer(0.5, webbrowser.open, args=(f"http://localhost:{PORT}",)).start()
    srv.serve_forever()


if __name__ == "__main__":
    main()
