"""yt-downloader: the audio of one YouTube video, for ReelMatrix's licensed music.

Drop-in for the old pytubefix service (same address, same key, same replies):

  GET /download_audio?url=<YouTube link>&key=<API_KEY>   -> the audio file (audio/mp4 or audio/webm)
      404  the video isn't available
      401  missing or wrong key
      503  YouTube's bot check refused the download (sign-in missing or expired)
      500  anything else, as {"error": "..."}
  GET /health            -> {"ok": true, ...}        (Railway's health check; no YouTube call)
  GET /health?check=1    -> downloads one known video's smallest audio (and deletes it) and
                            says whether downloads work. No key needed; cached for 60 s.
                            With the key, &clients=tv,web_safari tries other YouTube clients.

Why yt-dlp with a signed-in account: since ~2026-12-21 YouTube refuses most downloads from
Railway's server addresses ("Sign in to confirm you're not a bot"). A signed-in session gets
through; its cookies come from the YT_COOKIES variable (see README.md).

Variables:
  API_KEY         required; the key ReelMatrix sends as ?key= (or the X-API-Key header)
  YT_COOKIES      the spare account's cookies.txt, as pasted text or base64
  CHECK_VIDEO_ID  the video /health?check=1 asks about (default: Dil Bechara title track)
  YT_CLIENTS      optional: yt-dlp YouTube clients to use, e.g. "tv,web_safari" (default: yt-dlp's)

Never logged: the key, the cookies.
"""

import base64
import hmac
import io
import logging
import os
import re
import shutil
import tempfile
import threading
import time
from urllib.parse import parse_qs, urlparse

import yt_dlp
from flask import Flask, jsonify, request, send_file

log = logging.getLogger("yt-downloader")
logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(message)s")

MAX_BYTES = 40 * 1024 * 1024  # ReelMatrix refuses anything bigger
ID_RE = re.compile(r"^[A-Za-z0-9_-]{11}$")
TMP = tempfile.gettempdir()

app = Flask(__name__)

# One download at a time: gentler on the account, and yt-dlp writes refreshed cookies back
# to the cookie file, which two downloads at once could garble. Run gunicorn with 1 worker.
_lock = threading.Lock()


class Blocked(Exception):
    """YouTube's bot check said no."""


class Unavailable(Exception):
    """The video is gone, private or blocked here."""


def video_id(url):
    """The 11-character id from a watch, youtu.be, shorts or embed link, or a bare id."""
    url = (url or "").strip()
    if ID_RE.match(url):
        return url
    try:
        u = urlparse(url)
    except ValueError:
        return None
    host = (u.hostname or "").lower()
    if host.endswith("youtu.be"):
        cand = u.path.strip("/").split("/")[0]
    elif host.endswith("youtube.com") or host.endswith("youtube-nocookie.com"):
        cand = parse_qs(u.query).get("v", [""])[0]
        if not cand:
            parts = [p for p in u.path.split("/") if p]
            if len(parts) >= 2 and parts[0] in ("shorts", "embed", "live", "v"):
                cand = parts[1]
    else:
        return None
    return cand if ID_RE.match(cand or "") else None


def cookie_text(raw):
    """YT_COOKIES as cookies.txt text: pasted as-is, or base64 of it."""
    raw = (raw or "").strip()
    if not raw:
        return ""
    if "\t" in raw or raw.startswith("#"):
        return raw + "\n"
    try:
        return base64.b64decode(raw, validate=False).decode("utf-8")
    except Exception:
        return ""


_cookie_path = None


def cookie_file():
    """Path of the cookie file yt-dlp reads (and refreshes), written once from YT_COOKIES."""
    global _cookie_path
    if _cookie_path and os.path.exists(_cookie_path):
        return _cookie_path
    text = cookie_text(os.environ.get("YT_COOKIES", ""))
    if not text:
        return None
    path = os.path.join(TMP, "yt-cookies.txt")
    fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    with os.fdopen(fd, "w") as f:
        f.write(text)
    _cookie_path = path
    return path


def signed_in_cookies():
    """True if the cookies hold a Google sign-in (not just a visitor's cookies)."""
    text = cookie_text(os.environ.get("YT_COOKIES", ""))
    names = {line.split("\t")[5] for line in text.splitlines() if line.count("\t") >= 6 and not line.startswith("# ")}
    return bool(names & {"SAPISID", "__Secure-3PSID", "__Secure-1PSID", "SID"})


CLIENT_RE = re.compile(r"^[a-z_]{2,24}$")


def clients_from(text):
    """'tv,web_safari' -> ['tv', 'web_safari']: yt-dlp YouTube clients to ask, in order."""
    return [c for c in (x.strip().lower() for x in (text or "").split(",")) if CLIENT_RE.match(c)]


def ydl_options(out_dir, clients=None, fmt="bestaudio[ext=m4a]/bestaudio"):
    opts = {
        "format": fmt,
        "outtmpl": os.path.join(out_dir, "%(id)s.%(ext)s"),
        "noplaylist": True,
        "quiet": True,
        "no_warnings": True,
        "noprogress": True,
        "max_filesize": MAX_BYTES,
        "socket_timeout": 20,
        "retries": 2,
        "js_runtimes": {"node": {}},  # YouTube's signature challenges need a JS runtime
        "cachedir": os.path.join(TMP, "yt-dlp-cache"),
    }
    cf = cookie_file()
    if cf:
        opts["cookiefile"] = cf
    # Which YouTube app yt-dlp pretends to be. Some are refused from server addresses where
    # others work; YT_CLIENTS sets the default, ?clients= tries others (key needed).
    clients = clients or clients_from(os.environ.get("YT_CLIENTS", ""))
    if clients:
        opts["extractor_args"] = {"youtube": {"player_client": clients}}
    return opts


# What YouTube's refusal of a server address looks like (all seen from Railway 2026-12-27):
# the bot-check message, a 403 on the file, an empty file, or the audio formats withheld.
BOT_RE = re.compile(
    r"confirm you.?re not a bot|sign in to confirm|detected as a bot|please sign in|HTTP Error 403"
    r"|downloaded file is empty|requested format is not available",
    re.I,
)
GONE_RE = re.compile(
    r"video unavailable|private video|has been removed|no longer available|not available in your country"
    r"|account associated with this video has been terminated|this video is unavailable|does not exist",
    re.I,
)


def classify(err):
    msg = str(err)
    if BOT_RE.search(msg):
        return Blocked(msg)
    if GONE_RE.search(msg):
        return Unavailable(msg)
    return err


def fetch_audio(vid, out_dir, clients=None, fmt="bestaudio[ext=m4a]/bestaudio"):
    """Download the audio of video `vid` into out_dir; returns the file's path."""
    with _lock:
        try:
            with yt_dlp.YoutubeDL(ydl_options(out_dir, clients, fmt)) as ydl:
                info = ydl.extract_info(f"https://www.youtube.com/watch?v={vid}", download=True)
        except yt_dlp.utils.DownloadError as e:
            raise classify(e) from None
    files = [os.path.join(out_dir, f) for f in os.listdir(out_dir) if not f.endswith((".part", ".ytdl"))]
    if not files:
        raise RuntimeError("no audio file was written" + (" (over 40 MB?)" if info else ""))
    return max(files, key=os.path.getsize)


def probe(vid, clients=None):
    """Really download `vid`'s smallest audio and delete it; returns its size in bytes.
    (Looking a video up is not enough: from a server address YouTube often lists the
    formats and then refuses the file itself with HTTP 403.)"""
    out_dir = tempfile.mkdtemp(prefix="yt-check-")
    try:
        return os.path.getsize(fetch_audio(vid, out_dir, clients, fmt="worstaudio/bestaudio"))
    finally:
        shutil.rmtree(out_dir, ignore_errors=True)


def key_ok():
    want = os.environ.get("API_KEY", "")
    got = request.args.get("key") or request.headers.get("X-API-Key") or ""
    return bool(want) and hmac.compare_digest(got.encode(), want.encode())


def blocked_message():
    if not os.environ.get("YT_COOKIES"):
        return "YouTube bot check: no sign-in cookies set (YT_COOKIES)"
    if not signed_in_cookies():
        return "YouTube bot check: YT_COOKIES has no signed-in session; export them while signed in"
    return "YouTube sign-in expired or refused: export new cookies for the spare account (README.md)"


@app.get("/download_audio")
def download_audio():
    if not os.environ.get("API_KEY"):
        return jsonify(error="API_KEY is not set on this service"), 500
    if not key_ok():
        return jsonify(error="missing or wrong key"), 401
    vid = video_id(request.args.get("url"))
    if not vid:
        return jsonify(error="not a YouTube video link"), 400
    clients = clients_from(request.args.get("clients"))
    out_dir = tempfile.mkdtemp(prefix="yt-")
    t0 = time.time()
    try:
        path = fetch_audio(vid, out_dir, clients or None)
    except Blocked:
        shutil.rmtree(out_dir, ignore_errors=True)
        log.warning("blocked %s (%.1fs)", vid, time.time() - t0)
        return jsonify(error=f"{vid} {blocked_message()}"), 503
    except Unavailable as e:
        shutil.rmtree(out_dir, ignore_errors=True)
        log.info("unavailable %s: %s", vid, str(e)[:160])
        return jsonify(error=f"{vid} is not available"), 404
    except Exception as e:
        shutil.rmtree(out_dir, ignore_errors=True)
        log.exception("failed %s", vid)
        return jsonify(error=f"{vid} {str(e)[:200]}"), 500
    # At most 40 MB: read it and delete the folder now, so nothing is left behind.
    try:
        with open(path, "rb") as f:
            data = f.read()
    finally:
        shutil.rmtree(out_dir, ignore_errors=True)
    log.info("ok %s %d bytes (%.1fs)%s", vid, len(data), time.time() - t0, f" clients={','.join(clients)}" if clients else "")
    mime = "audio/mp4" if path.endswith((".m4a", ".mp4")) else "audio/webm" if path.endswith(".webm") else "audio/mpeg"
    return send_file(io.BytesIO(data), mimetype=mime, as_attachment=True, download_name=os.path.basename(path))


_check = {"at": 0.0, "body": None}


@app.get("/health")
def health():
    body = {
        "ok": True,
        "yt_dlp": yt_dlp.version.__version__,
        "cookies": bool(os.environ.get("YT_COOKIES")),
        "signed_in_cookies": signed_in_cookies(),
        "key_set": bool(os.environ.get("API_KEY")),
    }
    if request.args.get("check") != "1":
        return jsonify(body)
    # Trying other clients costs a download each, so that needs the key; the plain check doesn't.
    clients = clients_from(request.args.get("clients")) if key_ok() else []
    if not clients and _check["body"] and time.time() - _check["at"] < 60:
        return jsonify({**body, **_check["body"], "cached": True})
    vid = os.environ.get("CHECK_VIDEO_ID", "PMCu0JtizCk")
    t0 = time.time()
    try:
        res = {"youtube": "ok", "bytes": probe(vid, clients or None)}
    except Blocked:
        res = {"youtube": "blocked", "error": blocked_message()}
    except Unavailable:
        res = {"youtube": "check video unavailable; set CHECK_VIDEO_ID"}
    except Exception as e:
        res = {"youtube": "error", "error": str(e)[:200]}
    res["seconds"] = round(time.time() - t0, 1)
    if clients:
        res["clients"] = clients
    else:
        _check.update(at=time.time(), body=res)
    return jsonify({**body, **res})
