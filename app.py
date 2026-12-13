#!/usr/bin/env python3
"""Katch - a tiny private page for downloading your own videos at full quality.

One user, one page, his own links: YouTube / TikTok / Instagram.
Not a public downloader: no accounts, no API for other people, no listing.

Run locally:  python3 app.py    (http://127.0.0.1:8000)
"""

from __future__ import annotations

import hashlib
import logging
import os
import re
import shutil
import threading
import time
import uuid
from collections import OrderedDict
from queue import Queue

from flask import (Flask, Response, jsonify, redirect, request,
                   send_file, session, url_for)

import yt_dlp

BASE_DIR = os.path.dirname(os.path.abspath(__file__))
DOWNLOAD_DIR = os.environ.get("KATCH_DOWNLOAD_DIR", os.path.join(BASE_DIR, "downloads"))
FILE_TTL = int(os.environ.get("KATCH_FILE_TTL", "7200"))      # delete files after 2h
MAX_KEPT_JOBS = 40
MAX_QUEUED = 3
PIN = os.environ.get("KATCH_PIN", "").strip()

logging.basicConfig(level=logging.INFO,
                    format="%(asctime)s %(levelname)s %(message)s")
log = logging.getLogger("katch")


def _secret() -> str:
    """Stable secret so a restart or a redeploy doesn't kick the phone out.

    Derived from the PIN when no KATCH_SECRET is set, so there is one less thing to
    configure and the session survives a deploy.
    """
    env = os.environ.get("KATCH_SECRET")
    if env:
        return env
    if PIN:
        return hashlib.sha256(("katch-session:" + PIN).encode("utf-8")).hexdigest()
    path = os.path.join(BASE_DIR, ".secret")
    try:
        if os.path.exists(path):
            with open(path, "r", encoding="utf-8") as fh:
                val = fh.read().strip()
                if val:
                    return val
        val = uuid.uuid4().hex
        with open(path, "w", encoding="utf-8") as fh:
            fh.write(val)
        return val
    except OSError:
        return uuid.uuid4().hex


def _find_ffmpeg() -> str | None:
    """System ffmpeg if present, else the static one imageio-ffmpeg ships."""
    for cand in (os.environ.get("KATCH_FFMPEG"), shutil.which("ffmpeg")):
        if cand and os.path.isfile(cand) and os.access(cand, os.X_OK):
            return cand
    try:
        import imageio_ffmpeg
        return imageio_ffmpeg.get_ffmpeg_exe()
    except Exception:                                    # pragma: no cover
        return None


def _cookie_file() -> str | None:
    """Cookies are optional: they are what gets past YouTube/Instagram bot checks."""
    path = os.environ.get("KATCH_COOKIES_FILE")
    if path and os.path.isfile(path):
        return path
    blob = os.environ.get("KATCH_COOKIES")
    if blob and blob.strip():
        out = os.path.join(DOWNLOAD_DIR, "cookies.txt")
        os.makedirs(DOWNLOAD_DIR, exist_ok=True)
        with open(out, "w", encoding="utf-8") as fh:
            fh.write(blob.replace("\\n", "\n"))
        return out
    return None


FFMPEG = _find_ffmpeg()
COOKIE_FILE = _cookie_file()

app = Flask(__name__)
app.secret_key = _secret()
app.config["MAX_CONTENT_LENGTH"] = 8 * 1024


# --------------------------------------------------------------- the pages

PIN_ERROR = '<div class="err">الرقم غلط، جرّب تاني.</div>'

PIN_HTML = r"""<!DOCTYPE html>
<html lang="ar" dir="rtl">
<head>
<meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1">
<meta name="robots" content="noindex, nofollow">
<title>Katch</title>
<style>
  body{margin:0;min-height:100vh;background:#0f1115;color:#f2f4f8;
       font-family:-apple-system,BlinkMacSystemFont,"Segoe UI",Tahoma,sans-serif;
       display:flex;align-items:center;justify-content:center;padding:24px}
  .box{width:100%;max-width:380px;background:#181b22;border:1px solid #262b35;
       border-radius:18px;padding:22px}
  h1{margin:0 0 6px;font-size:28px}
  h1 span{color:#3ddc84}
  p{color:#9aa3b2;font-size:14px;margin:0 0 16px}
  input{width:100%;font-size:20px;padding:16px;border-radius:14px;border:1px solid #262b35;
        background:#11141a;color:#f2f4f8;text-align:center;letter-spacing:4px;direction:ltr}
  button{width:100%;font-size:18px;font-weight:700;padding:18px;margin-top:12px;border:0;
         border-radius:14px;background:#3ddc84;color:#06210f;min-height:60px}
  .err{color:#ff6b6b;font-size:14px;margin-top:12px}
</style>
</head>
<body>
  <div class="box">
    <h1>Kat<span>ch</span></h1>
    <p>اكتب الرقم السري عشان تفتح الصفحة.</p>
    <form method="post" action="/unlock">
      <input type="password" name="pin" inputmode="numeric" autofocus required>
      <button type="submit">افتح</button>
    </form>
    __ERROR__
  </div>
</body>
</html>
"""

INDEX_HTML = r"""<!DOCTYPE html>
<html lang="ar" dir="rtl">
<head>
<meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1, viewport-fit=cover">
<meta name="robots" content="noindex, nofollow">
<meta name="apple-mobile-web-app-capable" content="yes">
<meta name="theme-color" content="#0f1115">
<title>Katch</title>
<style>
  :root{
    --bg:#0f1115; --card:#181b22; --line:#262b35; --text:#f2f4f8;
    --muted:#9aa3b2; --accent:#3ddc84; --accent-ink:#06210f; --danger:#ff6b6b;
  }
  *{box-sizing:border-box; -webkit-tap-highlight-color:transparent}
  body{
    margin:0; min-height:100vh; background:var(--bg); color:var(--text);
    font-family:-apple-system,BlinkMacSystemFont,"Segoe UI",Tahoma,sans-serif;
    display:flex; flex-direction:column; align-items:center;
    padding:24px 18px calc(28px + env(safe-area-inset-bottom));
  }
  header{width:100%; max-width:520px; margin:8px 0 18px; text-align:center}
  .logo{font-size:34px; font-weight:800; letter-spacing:-.5px; margin:0}
  .logo span{color:var(--accent)}
  .tag{margin:8px 0 0; color:var(--muted); font-size:15px; line-height:1.5}
  main{width:100%; max-width:520px}
  .card{background:var(--card); border:1px solid var(--line); border-radius:18px; padding:16px}
  label{display:block; font-size:14px; color:var(--muted); margin:0 0 8px}
  input[type=url], input[type=text]{
    width:100%; font-size:17px; padding:16px; border-radius:14px;
    border:1px solid var(--line); background:#11141a; color:var(--text);
    direction:ltr; text-align:left;
  }
  input:focus{outline:2px solid var(--accent); outline-offset:1px}
  button{
    width:100%; font-size:18px; font-weight:700; padding:18px; margin-top:12px;
    border:0; border-radius:14px; background:var(--accent); color:var(--accent-ink);
    min-height:60px;
  }
  button:disabled{opacity:.45}
  button.ghost{background:#222733; color:var(--text); font-weight:600}
  .status{margin-top:14px; font-size:16px; line-height:1.6; min-height:24px}
  .status.err{color:var(--danger)}
  .bar{height:8px; border-radius:99px; background:#11141a; overflow:hidden; margin-top:12px; display:none}
  .bar i{display:block; height:100%; width:0; background:var(--accent); transition:width .3s}
  .meta{margin-top:10px; color:var(--muted); font-size:14px; word-break:break-word}
  .file{display:none; margin-top:14px}
  a.dl{
    display:block; text-align:center; text-decoration:none; font-size:18px; font-weight:700;
    padding:18px; border-radius:14px; background:#1f7a4a; color:#fff; min-height:60px;
  }
  footer{max-width:520px; width:100%; margin-top:22px; color:var(--muted); font-size:13px; line-height:1.7; text-align:center}
  .pill{display:inline-block; border:1px solid var(--line); border-radius:99px; padding:4px 10px; margin:0 3px; font-size:12px}
</style>
</head>
<body>
<header>
  <h1 class="logo">Kat<span>ch</span></h1>
  <p class="tag">حمّل فيديوهاتك بأعلى جودة، من غير علامة مائية.</p>
</header>

<main>
  <div class="card">
    <form id="form">
      <label for="url">لينك الفيديو</label>
      <input id="url" name="url" type="url" inputmode="url" autocomplete="off"
             placeholder="https://..." required>
      <button id="go" type="submit">نزّل الفيديو</button>
    </form>

    <div class="bar" id="bar"><i id="fill"></i></div>
    <div class="status" id="status"></div>
    <div class="meta" id="meta"></div>

    <div class="file" id="file">
      <a class="dl" id="dl" href="#">حمّل الملف</a>
      <button class="ghost" id="again" type="button">فيديو تاني</button>
    </div>
  </div>

  <footer>
    <span class="pill">يوتيوب</span><span class="pill">تيك توك</span><span class="pill">إنستجرام</span>
    <p>للفيديوهات اللي انت ناشرها على قنواتك بس. الأداة خاصة، مش لحد تاني.</p>
  </footer>
</main>

<script>
(function () {
  var form = document.getElementById('form'),
      input = document.getElementById('url'),
      go = document.getElementById('go'),
      statusEl = document.getElementById('status'),
      metaEl = document.getElementById('meta'),
      bar = document.getElementById('bar'),
      fill = document.getElementById('fill'),
      fileBox = document.getElementById('file'),
      dl = document.getElementById('dl'),
      again = document.getElementById('again'),
      timer = null;

  function human(bytes) {
    if (!bytes) return '';
    var mb = bytes / (1024 * 1024);
    return mb >= 1024 ? (mb / 1024).toFixed(2) + ' GB' : mb.toFixed(1) + ' MB';
  }

  function reset() {
    if (timer) { clearInterval(timer); timer = null; }
    statusEl.className = 'status';
    statusEl.textContent = '';
    metaEl.textContent = '';
    bar.style.display = 'none';
    fill.style.width = '0';
    fileBox.style.display = 'none';
    go.disabled = false;
    go.textContent = 'نزّل الفيديو';
  }

  function poll(id) {
    timer = setInterval(function () {
      fetch('/api/job/' + id).then(function (r) { return r.json(); }).then(function (j) {
        if (j.error) { throw new Error(j.error); }
        if (j.status === 'queued' || j.status === 'running' || j.status === 'downloading') {
          statusEl.textContent = j.message || 'جاري التحضير...';
          if (j.progress) { bar.style.display = 'block'; fill.style.width = j.progress + '%'; }
          return;
        }
        clearInterval(timer); timer = null;
        if (j.status === 'done') {
          statusEl.textContent = 'تم. الفيديو جاهز.';
          bar.style.display = 'block';
          fill.style.width = '100%';
          metaEl.textContent = (j.title ? j.title : '') + (j.size ? ' · ' + human(j.size) : '');
          dl.href = j.download_url;
          fileBox.style.display = 'block';
          go.disabled = false;
          go.textContent = 'نزّل الفيديو';
        } else {
          statusEl.className = 'status err';
          statusEl.textContent = j.message || 'حصلت مشكلة.';
          bar.style.display = 'none';
          go.disabled = false;
          go.textContent = 'جرّب تاني';
        }
      }).catch(function (e) {
        clearInterval(timer); timer = null;
        statusEl.className = 'status err';
        statusEl.textContent = e.message || 'حصلت مشكلة في الاتصال.';
        go.disabled = false;
        go.textContent = 'جرّب تاني';
      });
    }, 1500);
  }

  form.addEventListener('submit', function (ev) {
    ev.preventDefault();
    var url = (input.value || '').trim();
    if (!url) return;
    reset();
    go.disabled = true;
    go.textContent = 'بشتغل...';
    statusEl.textContent = 'ببعت الطلب...';
    fetch('/api/fetch', {
      method: 'POST',
      headers: {'Content-Type': 'application/json'},
      body: JSON.stringify({url: url})
    }).then(function (r) { return r.json(); }).then(function (j) {
      if (j.error) { throw new Error(j.error); }
      statusEl.textContent = 'في الطابور...';
      poll(j.job_id);
    }).catch(function (e) {
      statusEl.className = 'status err';
      statusEl.textContent = e.message || 'حصلت مشكلة.';
      go.disabled = false;
      go.textContent = 'نزّل الفيديو';
    });
  });

  again.addEventListener('click', function () {
    reset();
    input.value = '';
    input.focus();
  });

  // iOS Shortcut / share sheet: /?url=<encoded link> starts the download at once.
  var shared = new URLSearchParams(location.search).get('url');
  if (shared) {
    input.value = shared;
    if (history.replaceState) { history.replaceState(null, '', '/'); }
    form.dispatchEvent(new Event('submit', {cancelable: true}));
  }
})();
</script>
</body>
</html>
"""

# ----------------------------------------------------------------- job store

jobs: "OrderedDict[str, dict]" = OrderedDict()
jobs_lock = threading.Lock()
work: "Queue[tuple[str, str]]" = Queue()


def new_job(url: str) -> str:
    job_id = uuid.uuid4().hex[:12]
    with jobs_lock:
        jobs[job_id] = {
            "id": job_id,
            "url": url,
            "status": "queued",
            "message": "في الطابور...",
            "progress": 0,
            "title": None,
            "filename": None,
            "path": None,
            "size": None,
            "created": time.time(),
        }
        while len(jobs) > MAX_KEPT_JOBS:
            _, old = jobs.popitem(last=False)
            _drop_file(old)
    work.put((job_id, url))
    return job_id


def set_job(job_id: str, **kw) -> None:
    with jobs_lock:
        if job_id in jobs:
            jobs[job_id].update(kw)


def get_job(job_id: str) -> dict | None:
    with jobs_lock:
        job = jobs.get(job_id)
        return dict(job) if job else None


def _drop_file(job: dict) -> None:
    path = job.get("path")
    if path and os.path.exists(path):
        try:
            os.remove(path)
        except OSError:
            pass
    folder = os.path.dirname(path) if path else None
    if folder and os.path.isdir(folder) and os.path.abspath(folder) != os.path.abspath(DOWNLOAD_DIR):
        shutil.rmtree(folder, ignore_errors=True)


# ------------------------------------------------------------- friendly text

RULES = [
    (r"sign in to confirm you.{0,4}re not a bot",
     "يوتيوب رفض الطلب من السيرفر (بيشك إنه بوت). ده حماية من عندهم مش مشكلة في اللينك."),
    (r"login required|rate-limit|rate limit|unable to extract data|empty media response"
     r"|requested content is not available|401",
     "إنستجرام مش بيسمح بالتحميل من غير تسجيل دخول. محتاج ملف كوكيز من حسابك."),
    (r"unexpected response from webpage request|captcha|verify|blocked",
     "الموقع رفض الطلب من السيرفر (صفحة تحقق ضد البوتات). جرّب تاني بعد شوية."),
    (r"unsupported url",
     "اللينك ده مش مدعوم. الصق لينك فيديو من يوتيوب أو تيك توك أو إنستجرام."),
    (r"private video|is private|login required to view|members-only",
     "الفيديو خاص، مش متاح للتحميل من غير حساب."),
    (r"not available in your country|geo.?restrict",
     "الفيديو مش متاح في البلد اللي السيرفر شغال منه."),
    (r"video unavailable|has been removed|does not exist|404|no video formats found",
     "الفيديو مش موجود أو اتشال، أو اللينك غلط."),
    (r"timed out|timeout|connection reset|connection refused|temporary failure|network",
     "النت قطع أو الموقع مش رادّ. جرّب تاني."),
    (r"ffmpeg", "مشكلة في تجهيز الملف (ffmpeg). جرّب تاني أو كلّم اللي ظبط الأداة."),
]


def friendly(err: str) -> str:
    low = err.lower()
    for pattern, msg in RULES:
        if re.search(pattern, low):
            return msg
    return "حصلت مشكلة وأنا بجيب الفيديو. جرّب تاني، ولو كررت جرّب لينك تاني."


# ------------------------------------------------------------------- worker

def make_hook(job_id: str):
    def hook(d):
        if d.get("status") == "downloading":
            total = d.get("total_bytes") or d.get("total_bytes_estimate") or 0
            done = d.get("downloaded_bytes") or 0
            pct = min(99, int(done * 100 / total)) if total else 0
            set_job(job_id, status="downloading", progress=pct,
                    message=f"جاري التحميل... {pct}%" if total else "جاري التحميل...")
        elif d.get("status") == "finished":
            set_job(job_id, progress=95, message="خلص التحميل، بجهّز الملف...")
    return hook


def safe_name(title: str, ext: str) -> str:
    name = re.sub(r"[\\/:*?\"<>|\r\n\t]+", " ", title or "video").strip()
    name = re.sub(r"\s+", " ", name)[:80].strip() or "video"
    return f"{name}.{ext}"


def run_job(job_id: str, url: str) -> None:
    folder = os.path.join(DOWNLOAD_DIR, job_id)
    os.makedirs(folder, exist_ok=True)
    opts = {
        "format": "bv*+ba/b",
        "merge_output_format": "mp4",
        "outtmpl": os.path.join(folder, "video.%(ext)s"),
        "noplaylist": True,
        "quiet": True,
        "no_warnings": True,
        "noprogress": True,
        "retries": 3,
        "fragment_retries": 3,
        "socket_timeout": 30,
        "concurrent_fragment_downloads": 4,
        "restrictfilenames": True,
        "progress_hooks": [make_hook(job_id)],
        "postprocessors": [{"key": "FFmpegVideoRemuxer", "preferedformat": "mp4"}],
    }
    if FFMPEG:
        opts["ffmpeg_location"] = FFMPEG
    if COOKIE_FILE:
        opts["cookiefile"] = COOKIE_FILE

    set_job(job_id, status="running", message="بفتح اللينك...")
    try:
        with yt_dlp.YoutubeDL(opts) as ydl:
            info = ydl.extract_info(url, download=True) or {}
        title = info.get("title") or "video"

        produced = [os.path.join(folder, f) for f in os.listdir(folder)]
        produced = [p for p in produced if os.path.isfile(p) and not p.endswith(".part")]
        if not produced:
            raise RuntimeError("no output file produced")
        produced.sort(key=os.path.getsize, reverse=True)
        src = produced[0]
        ext = os.path.splitext(src)[1].lstrip(".").lower() or "mp4"
        final = os.path.join(folder, "final." + ext)
        os.replace(src, final)
        for extra in produced[1:]:
            try:
                os.remove(extra)
            except OSError:
                pass

        set_job(job_id, status="done", progress=100, message="جاهز",
                title=title, path=final, size=os.path.getsize(final),
                filename=safe_name(title, ext))
        log.info("done %s %s bytes %s", job_id, os.path.getsize(final), title[:60])
    except yt_dlp.utils.DownloadError as exc:
        log.warning("download error %s: %s", job_id, exc)
        set_job(job_id, status="error", message=friendly(str(exc)), progress=0)
    except Exception as exc:                              # pragma: no cover
        log.exception("unexpected error %s", job_id)
        set_job(job_id, status="error", message=friendly(str(exc)), progress=0)


def worker() -> None:
    while True:
        job_id, url = work.get()
        try:
            run_job(job_id, url)
        finally:
            work.task_done()


def sweeper() -> None:
    while True:
        time.sleep(600)
        now = time.time()
        with jobs_lock:
            for job_id in list(jobs):
                job = jobs[job_id]
                if job["status"] in ("done", "error") and now - job["created"] > FILE_TTL:
                    _drop_file(job)
                    jobs.pop(job_id, None)


_bg_started = False
_bg_lock = threading.Lock()


def ensure_background():
    """Start the queue worker inside the process that actually serves requests.

    Import-time threads do not survive a server that forks workers (gunicorn does),
    so the first request starts them. Without this a job sits in the queue forever.
    """
    global _bg_started
    with _bg_lock:
        if _bg_started:
            return
        _bg_started = True
        threading.Thread(target=worker, daemon=True, name="katch-worker").start()
        threading.Thread(target=sweeper, daemon=True, name="katch-sweeper").start()

# ------------------------------------------------------------------- routes

URL_RE = re.compile(r"https?://[^\s<>\"']+")


def extract_url(text: str) -> str | None:
    match = URL_RE.search(text or "")
    return match.group(0) if match else None


def unlocked() -> bool:
    return (not PIN) or bool(session.get("katch_ok"))


@app.route("/")
def index():
    ensure_background()
    if not unlocked():
        return Response(PIN_HTML.replace("__ERROR__", ""), mimetype="text/html")
    return Response(INDEX_HTML, mimetype="text/html")


@app.route("/unlock", methods=["POST"])
def unlock():
    if not PIN:
        return redirect(url_for("index"))
    if (request.form.get("pin") or "").strip() == PIN:
        session["katch_ok"] = True
        session.permanent = True
        return redirect(url_for("index"))
    return Response(PIN_HTML.replace("__ERROR__", PIN_ERROR), status=401, mimetype="text/html")


@app.post("/api/fetch")
def api_fetch():
    ensure_background()
    if not unlocked():
        return jsonify({"error": "locked"}), 401
    url = extract_url((request.get_json(silent=True) or {}).get("url", ""))
    if not url:
        return jsonify({"error": "محتاج لينك صحيح، بيبدأ بـ http"}), 400
    if work.qsize() >= MAX_QUEUED:
        return jsonify({"error": "في طلبات كتير في الطابور، استنى شوية وجرّب تاني"}), 429
    return jsonify({"job_id": new_job(url)})


@app.get("/api/job/<job_id>")
def api_job(job_id: str):
    ensure_background()
    if not unlocked():
        return jsonify({"error": "locked"}), 401
    job = get_job(job_id)
    if not job:
        return jsonify({"error": "الطلب مش موجود"}), 404
    return jsonify({
        "status": job["status"],
        "message": job["message"],
        "progress": job["progress"],
        "title": job["title"],
        "size": job["size"],
        "download_url": url_for("download", job_id=job_id) if job["status"] == "done" else None,
    })


@app.get("/download/<job_id>")
def download(job_id: str):
    if not unlocked():
        return redirect(url_for("index"))
    job = get_job(job_id)
    if not job or job["status"] != "done" or not os.path.isfile(job["path"]):
        return "الملف مش موجود", 404
    return send_file(job["path"], as_attachment=True, download_name=job["filename"])


@app.get("/healthz")
def healthz():
    ensure_background()
    return jsonify({"ok": True, "ffmpeg": bool(FFMPEG), "cookies": bool(COOKIE_FILE)})


if __name__ == "__main__":
    os.makedirs(DOWNLOAD_DIR, exist_ok=True)
    log.info("ffmpeg=%s cookies=%s pin=%s", FFMPEG, bool(COOKIE_FILE), bool(PIN))
    app.run(host="0.0.0.0", port=int(os.environ.get("PORT", "8000")), threaded=True)
