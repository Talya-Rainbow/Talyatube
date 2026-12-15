#!/usr/bin/env python3
"""
Talya-Tube: a shared feed of messages, photos and videos for Talya's bat mitzvah.
Run:  python3 server.py   then open http://127.0.0.1:8081
"""

from __future__ import annotations

import hashlib
import json
import os
import re
import secrets
import time
import uuid
from http.server import ThreadingHTTPServer, BaseHTTPRequestHandler
from pathlib import Path
from urllib.parse import parse_qs, urlparse, unquote

ROOT = Path(__file__).resolve().parent
STATIC = ROOT / "static"
# Use env dirs so Render persistent disk (or any mounted volume) keeps data forever
DATA = Path(os.environ.get("DATA_DIR") or (ROOT / "data"))
UPLOADS = Path(os.environ.get("UPLOAD_DIR") or (ROOT / "uploads"))
DB_SQLITE = DATA / "talyatube.sqlite3"
DB_JSON_LEGACY = DATA / "db.json"
PORT = int(os.environ.get("PORT", "8081"))

# Optional durable video storage (Cloudflare R2 / any S3-compatible bucket)
# If set, uploaded videos go to the cloud instead of ephemeral disk
R2_ACCOUNT_ID = os.environ.get("R2_ACCOUNT_ID", "").strip()
R2_ACCESS_KEY_ID = os.environ.get("R2_ACCESS_KEY_ID", "").strip()
R2_SECRET_ACCESS_KEY = os.environ.get("R2_SECRET_ACCESS_KEY", "").strip()
R2_BUCKET = os.environ.get("R2_BUCKET", "").strip()
R2_PUBLIC_BASE = os.environ.get("R2_PUBLIC_BASE", "").strip().rstrip("/")  # e.g. https://pub-xxx.r2.dev
S3_ENDPOINT = os.environ.get("S3_ENDPOINT", "").strip().rstrip("/")
if not S3_ENDPOINT and R2_ACCOUNT_ID:
    S3_ENDPOINT = f"https://{R2_ACCOUNT_ID}.r2.cloudflarestorage.com"

STATIC.mkdir(exist_ok=True)
UPLOADS.mkdir(exist_ok=True)
DATA.mkdir(exist_ok=True)

# ---------- DB ----------
# The whole DB is one JSON document kept in memory.
# Every save writes it to local SQLite AND (if a bucket is configured) to
# the cloud bucket as DB_OBJECT_KEY, so nothing is lost when Render restarts.

import sqlite3
import threading
import signal
import sys

_db_lock = threading.RLock()
_DB = None  # in-memory copy
DB_OBJECT_KEY = os.environ.get("DB_OBJECT_KEY", "talyatube-db.json")


def default_db():
    return {"users": {}, "videos": [], "sessions": {}, "settings": {}}


def _s3_enabled():
    return bool(S3_ENDPOINT and R2_ACCESS_KEY_ID and R2_SECRET_ACCESS_KEY and R2_BUCKET)


def _sqlite_conn():
    conn = sqlite3.connect(str(DB_SQLITE), check_same_thread=False)
    conn.execute("CREATE TABLE IF NOT EXISTS kv (k TEXT PRIMARY KEY, v TEXT NOT NULL)")
    conn.commit()
    return conn


def _load_local():
    conn = _sqlite_conn()
    try:
        row = conn.execute("SELECT v FROM kv WHERE k='main'").fetchone()
        if row:
            return json.loads(row[0])
    finally:
        conn.close()
    if DB_JSON_LEGACY.exists():
        try:
            with open(DB_JSON_LEGACY, "r", encoding="utf-8") as f:
                return json.load(f)
        except Exception:
            pass
    return None


def _write_local(payload: str):
    conn = _sqlite_conn()
    try:
        conn.execute(
            "INSERT INTO kv(k, v) VALUES('main', ?) ON CONFLICT(k) DO UPDATE SET v=excluded.v",
            (payload,),
        )
        conn.commit()
    finally:
        conn.close()


def _load_remote():
    """Return the DB from the bucket, None if it isn't there yet.
    Raises on network/auth errors so we never start with an empty DB by mistake."""
    from urllib.error import HTTPError
    for attempt in range(5):
        try:
            raw = _s3_request("GET", DB_OBJECT_KEY)
            return json.loads(raw.decode("utf-8"))
        except HTTPError as e:
            if e.code == 404:
                return None
            err = e
        except Exception as e:
            err = e
        print(f"Could not read DB from bucket (attempt {attempt + 1}):", err)
        time.sleep(2 * (attempt + 1))
    raise RuntimeError(f"Bucket unreachable, refusing to start with an empty DB: {err}")


def _init_db():
    global _DB
    db = None
    if _s3_enabled():
        db = _load_remote()
        if db is not None:
            print(f"Loaded DB from bucket: {len(db.get('videos', []))} videos, {len(db.get('users', {}))} users")
    if db is None:
        db = _load_local() or default_db()
    for k, v in default_db().items():
        db.setdefault(k, v)
    _DB = db
    save_db(db)


def load_db():
    with _db_lock:
        if _DB is None:
            _init_db()
        return _DB


# Background uploader: coalesces many quick saves into one bucket write.
_pending_payload = None
_pending_cv = threading.Condition()


def _uploader_loop():
    global _pending_payload
    while True:
        with _pending_cv:
            while _pending_payload is None:
                _pending_cv.wait()
        time.sleep(1.0)  # let a burst of saves settle
        _flush_remote()


def _flush_remote():
    global _pending_payload
    with _pending_cv:
        payload = _pending_payload
        _pending_payload = None
    if payload is None:
        return
    for attempt in range(5):
        try:
            _s3_request("PUT", DB_OBJECT_KEY, payload.encode("utf-8"), "application/json")
            return
        except Exception as e:
            print(f"DB upload to bucket failed (attempt {attempt + 1}):", e)
            time.sleep(2 * (attempt + 1))
    # keep it pending so the next save retries
    with _pending_cv:
        if _pending_payload is None:
            _pending_payload = payload
        _pending_cv.notify()


def save_db(db):
    global _pending_payload
    with _db_lock:
        payload = None
        for _ in range(5):
            try:
                payload = json.dumps(db, ensure_ascii=False)
                break
            except RuntimeError:  # dict changed during dump by another thread
                time.sleep(0.01)
        if payload is None:
            return
        _write_local(payload)
    if _s3_enabled():
        with _pending_cv:
            _pending_payload = payload
            _pending_cv.notify()


def _on_shutdown(signum, frame):
    print("Shutting down, saving DB to bucket...")
    if _s3_enabled():
        _flush_remote()
    sys.exit(0)


def store_file(key: str, data: bytes, content_type: str = "application/octet-stream") -> str:
    """Save file to the bucket (if configured) and local disk. Returns its URL."""
    if _s3_enabled():
        last = None
        for attempt in range(3):
            try:
                _s3_request("PUT", key, data, content_type)
                last = None
                break
            except Exception as e:
                last = e
                print(f"Bucket upload failed (attempt {attempt + 1}):", e)
                time.sleep(1 + attempt)
        if last is not None:
            raise RuntimeError("Could not save file to cloud storage")
        if R2_PUBLIC_BASE:
            return f"{R2_PUBLIC_BASE}/{key}"
        return "/uploads/" + key  # served by fetching from the bucket

    dest = UPLOADS / key
    dest.parent.mkdir(parents=True, exist_ok=True)
    dest.write_bytes(data)
    return "/uploads/" + key


def delete_stored_file(key: str):
    if not key:
        return
    try:
        (UPLOADS / key).unlink()
    except Exception:
        pass
    if _s3_enabled():
        try:
            _s3_request("DELETE", key)
        except Exception as e:
            print("Bucket delete failed:", e)


def _s3_request(method: str, key: str, data: bytes = b"", content_type: str = "", want_headers: bool = False):
    """Minimal AWS Signature V4 request for S3-compatible APIs (R2, B2, S3)."""
    import datetime
    import hmac
    from urllib.parse import quote
    from urllib.request import Request, urlopen

    service = "s3"
    region = os.environ.get("S3_REGION", "auto")
    host = S3_ENDPOINT.replace("https://", "").replace("http://", "")
    path = f"/{R2_BUCKET}/{quote(key, safe='/-_.~')}"
    url = f"{S3_ENDPOINT}{path}"
    t = datetime.datetime.now(datetime.timezone.utc)
    amz_date = t.strftime("%Y%m%dT%H%M%SZ")
    datestamp = t.strftime("%Y%m%d")
    payload_hash = hashlib.sha256(data).hexdigest()

    headers = {"host": host, "x-amz-content-sha256": payload_hash, "x-amz-date": amz_date}
    if content_type:
        headers["content-type"] = content_type
    names = sorted(headers)
    canonical_headers = "".join(f"{n}:{headers[n]}\n" for n in names)
    signed_headers = ";".join(names)
    canonical_request = f"{method}\n{path}\n\n{canonical_headers}\n{signed_headers}\n{payload_hash}"
    algorithm = "AWS4-HMAC-SHA256"
    credential_scope = f"{datestamp}/{region}/{service}/aws4_request"
    string_to_sign = (
        f"{algorithm}\n{amz_date}\n{credential_scope}\n"
        + hashlib.sha256(canonical_request.encode()).hexdigest()
    )

    def _sign(k, msg):
        return hmac.new(k, msg.encode("utf-8"), hashlib.sha256).digest()

    k_signing = _sign(_sign(_sign(_sign(("AWS4" + R2_SECRET_ACCESS_KEY).encode("utf-8"), datestamp), region), service), "aws4_request")
    signature = hmac.new(k_signing, string_to_sign.encode("utf-8"), hashlib.sha256).hexdigest()
    authorization = (
        f"{algorithm} Credential={R2_ACCESS_KEY_ID}/{credential_scope}, "
        f"SignedHeaders={signed_headers}, Signature={signature}"
    )
    req = Request(url, data=(data if method in ("PUT", "POST") else None), method=method)
    for n in names:
        if n != "host":
            req.add_header(n, headers[n])
    req.add_header("Authorization", authorization)
    with urlopen(req, timeout=300) as resp:
        return resp.headers if want_headers else resp.read()


def s3_object_size(key: str):
    """Size in bytes of an object in the bucket, or None if it isn't there."""
    from urllib.error import HTTPError
    try:
        h = _s3_request("HEAD", key, want_headers=True)
        return int(h.get("Content-Length") or 0)
    except HTTPError as e:
        if e.code == 404:
            return None
        raise


def s3_presign_put(key: str, expires: int = 3600) -> str:
    """A signed URL that lets a phone PUT one file straight into the bucket
    (AWS Signature V4 query signing), so big videos never pass through this server."""
    import datetime
    import hmac
    from urllib.parse import quote

    region = os.environ.get("S3_REGION", "auto")
    host = S3_ENDPOINT.replace("https://", "").replace("http://", "")
    path = f"/{R2_BUCKET}/{quote(key, safe='/-_.~')}"
    t = datetime.datetime.now(datetime.timezone.utc)
    amz_date = t.strftime("%Y%m%dT%H%M%SZ")
    datestamp = t.strftime("%Y%m%d")
    scope = f"{datestamp}/{region}/s3/aws4_request"
    params = {
        "X-Amz-Algorithm": "AWS4-HMAC-SHA256",
        "X-Amz-Credential": f"{R2_ACCESS_KEY_ID}/{scope}",
        "X-Amz-Date": amz_date,
        "X-Amz-Expires": str(expires),
        "X-Amz-SignedHeaders": "host",
    }
    query = "&".join(f"{quote(k, safe='-_.~')}={quote(v, safe='-_.~')}" for k, v in sorted(params.items()))
    canonical_request = f"PUT\n{path}\n{query}\nhost:{host}\n\nhost\nUNSIGNED-PAYLOAD"
    string_to_sign = (
        f"AWS4-HMAC-SHA256\n{amz_date}\n{scope}\n"
        + hashlib.sha256(canonical_request.encode()).hexdigest()
    )

    def _sign(k, msg):
        return hmac.new(k, msg.encode("utf-8"), hashlib.sha256).digest()

    k_signing = _sign(_sign(_sign(_sign(("AWS4" + R2_SECRET_ACCESS_KEY).encode("utf-8"), datestamp), region), "s3"), "aws4_request")
    signature = hmac.new(k_signing, string_to_sign.encode("utf-8"), hashlib.sha256).hexdigest()
    return f"{S3_ENDPOINT}{path}?{query}&X-Amz-Signature={signature}"


def media_url(key: str) -> str:
    if _s3_enabled() and R2_PUBLIC_BASE:
        return f"{R2_PUBLIC_BASE}/{key}"
    return "/uploads/" + key


# ---------- users & posts ----------

# Typing this as your name gives delete-anything access and shows you as ADMIN_DISPLAY.
# Set ADMIN_NAME in Render's Environment if this code is in a public repo.
ADMIN_NAME = os.environ.get("ADMIN_NAME", "Aba313").strip()
ADMIN_DISPLAY = os.environ.get("ADMIN_DISPLAY", "Aba").strip()
MAX_UPLOAD = int(os.environ.get("MAX_UPLOAD_MB", "200")) * 1024 * 1024
MAX_TEXT = 1000

IMAGE_EXT = {"image/jpeg": ".jpg", "image/png": ".png", "image/gif": ".gif", "image/webp": ".webp",
             "image/heic": ".heic", "image/heif": ".heif"}
VIDEO_EXT = {"video/mp4": ".mp4", "video/quicktime": ".mov", "video/webm": ".webm", "video/3gpp": ".3gp"}


_pending_uploads = {}  # post id -> {user_id, key, kind, expires}


def media_kind(ctype: str):
    ctype = (ctype or "").split(";")[0].strip().lower()
    if ctype.startswith("image/"):
        return "image", IMAGE_EXT.get(ctype, ".jpg")
    if ctype.startswith("video/"):
        return "video", VIDEO_EXT.get(ctype, ".mp4")
    return None, None


def public_user(u: dict) -> dict:
    return {
        "id": u["id"],
        "display_name": u.get("display_name") or u.get("username") or "",
        "is_admin": bool(u.get("is_admin")),
    }


def public_post(db, p: dict, me) -> dict:
    """Shape a stored post for the feed (also handles posts from the old video app)."""
    author = db["users"].get(p.get("user_id")) or {}
    liked_by = p.get("liked_by") or []
    kind = p.get("type") or "video"
    text = p.get("text")
    if text is None:  # old video posts had a title instead
        text = p.get("title") or ""
    return {
        "id": p["id"],
        "type": kind,
        "text": text,
        "url": p.get("url") or "",
        "user_id": p.get("user_id"),
        "author": author.get("display_name") or p.get("channel") or "",
        "created_at": p.get("created_at", 0),
        "hearts": len(liked_by) + int(p.get("likes") or 0),
        "hearted": bool(me and me["id"] in liked_by),
        "mine": bool(me and p.get("user_id") == me["id"]),
    }


def event_over(db) -> bool:
    return bool(db.get("settings", {}).get("event_over"))


def apply_name(user: dict, name: str):
    if ADMIN_NAME and name.lower() == ADMIN_NAME.lower():
        user["is_admin"] = True
        user["display_name"] = ADMIN_DISPLAY
    else:
        user["display_name"] = name


# ---------- handler ----------

class Handler(BaseHTTPRequestHandler):
    server_version = "TalyaTube/2.0"

    def log_message(self, fmt, *args):
        print(f"[{self.log_date_time_string()}] {args[0] if args else fmt}")

    def _json(self, status, obj, extra_headers=None):
        body = json.dumps(obj, ensure_ascii=False).encode("utf-8")
        self.send_response(status)
        self.send_header("Content-Type", "application/json; charset=utf-8")
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Cache-Control", "no-store")
        for k, v in (extra_headers or {}).items():
            self.send_header(k, v)
        self.end_headers()
        self.wfile.write(body)

    def _read_body(self, limit=1_000_000) -> bytes:
        n = int(self.headers.get("Content-Length") or 0)
        if n > limit:
            raise ValueError("too large")
        return self.rfile.read(n) if n else b""

    def _read_json(self):
        try:
            return json.loads(self._read_body().decode("utf-8") or "{}")
        except Exception:
            return None

    def _session_user(self, db):
        sid = None
        auth = self.headers.get("Authorization") or ""
        if auth.lower().startswith("bearer "):
            sid = auth[7:].strip()
        if not sid:
            m = re.search(r"(?:^|;\s*)session=([a-zA-Z0-9]+)", self.headers.get("Cookie") or "")
            if m:
                sid = m.group(1)
        sess = db.get("sessions", {}).get(sid) if sid else None
        if not sess:
            return None
        return db["users"].get(sess.get("user_id"))

    # ----- GET -----

    def do_GET(self):
        path = urlparse(self.path).path

        if path == "/api/me":
            db = load_db()
            u = self._session_user(db)
            return self._json(200, {"user": public_user(u) if u else None, "event_over": event_over(db)})

        if path in ("/api/posts", "/api/videos"):
            db = load_db()
            me = self._session_user(db)
            posts = sorted(db["videos"], key=lambda p: p.get("created_at", 0))
            return self._json(200, {"posts": [public_post(db, p, me) for p in posts], "event_over": event_over(db)})

        if path.startswith("/uploads/"):
            key = unquote(path[len("/uploads/"):])
            if not re.fullmatch(r"[\w\-.]+", key):
                return self._json(404, {"error": "Not found"})
            local = UPLOADS / key
            if not local.is_file() and _s3_enabled():
                try:  # not on this server's disk: fetch from the bucket and cache it
                    local.write_bytes(_s3_request("GET", key))
                except Exception:
                    pass
            return self._serve_file(local, cache="public, max-age=31536000, immutable")

        if path in ("/", "/index.html", "/talya", "/talya/", "/talyatube", "/talyatube/", "/talya-tube", "/talya-tube/"):
            return self._serve_file(STATIC / "talya.html", "text/html; charset=utf-8", cache="no-cache")

        candidate = (STATIC / path.lstrip("/")).resolve()
        if candidate.is_file() and STATIC.resolve() in candidate.parents:
            return self._serve_file(candidate, cache="no-cache")

        self._json(404, {"error": "Not found"})

    def _serve_file(self, filepath: Path, content_type=None, cache="no-cache"):
        filepath = filepath.resolve()
        if not filepath.is_file():
            return self._json(404, {"error": "Not found"})
        if not content_type:
            content_type = {
                ".html": "text/html; charset=utf-8", ".js": "application/javascript",
                ".css": "text/css", ".json": "application/json", ".svg": "image/svg+xml",
                ".webmanifest": "application/manifest+json",
                ".mp4": "video/mp4", ".webm": "video/webm", ".mov": "video/quicktime", ".3gp": "video/3gpp",
                ".jpg": "image/jpeg", ".jpeg": "image/jpeg", ".png": "image/png",
                ".gif": "image/gif", ".webp": "image/webp", ".heic": "image/heic", ".heif": "image/heif",
            }.get(filepath.suffix.lower(), "application/octet-stream")
        size = filepath.stat().st_size
        start, end = 0, size - 1
        m = re.match(r"bytes=(\d*)-(\d*)$", self.headers.get("Range") or "")
        partial = bool(m and size and (m.group(1) or m.group(2)))
        if partial:
            if m.group(1):
                start = int(m.group(1))
                if m.group(2):
                    end = min(int(m.group(2)), size - 1)
            else:  # suffix range: last N bytes
                start = max(0, size - int(m.group(2)))
            if start > end:
                self.send_response(416)
                self.send_header("Content-Range", f"bytes */{size}")
                self.send_header("Content-Length", "0")
                self.end_headers()
                return
        length = end - start + 1 if size else 0
        self.send_response(206 if partial else 200)
        self.send_header("Content-Type", content_type)
        self.send_header("Content-Length", str(length))
        self.send_header("Accept-Ranges", "bytes")
        self.send_header("Cache-Control", cache)
        if partial:
            self.send_header("Content-Range", f"bytes {start}-{end}/{size}")
        self.end_headers()
        with open(filepath, "rb") as f:
            f.seek(start)
            left = length
            while left > 0:
                chunk = f.read(min(1024 * 1024, left))
                if not chunk:
                    break
                self.wfile.write(chunk)
                left -= len(chunk)

    # ----- POST -----

    def do_POST(self):
        path = urlparse(self.path).path
        db = load_db()
        user = self._session_user(db)

        # Name only, remembered per device. Also used to change your name.
        if path == "/api/device-login":
            data = self._read_json()
            if data is None:
                return self._json(400, {"error": "Invalid request"})
            device_id = (data.get("device_id") or "").strip()[:80]
            name = re.sub(r"\s+", " ", (data.get("display_name") or "")).strip()[:40]
            if len(device_id) < 8:
                return self._json(400, {"error": "Missing device"})
            if not name:
                return self._json(400, {"error": "Enter a name"})
            with _db_lock:
                found = next((u for u in db["users"].values() if u.get("device_id") == device_id), None)
                if not found:
                    uid = str(uuid.uuid4())[:12]
                    found = {"id": uid, "username": uid, "device_id": device_id, "created_at": int(time.time())}
                    db["users"][uid] = found
                apply_name(found, name)
                sid = secrets.token_hex(24)
                db.setdefault("sessions", {})[sid] = {"user_id": found["id"], "expires": time.time() + 60 * 60 * 24 * 365}
            save_db(db)
            return self._json(200, {"ok": True, "token": sid, "user": public_user(found)}, {
                "Set-Cookie": f"session={sid}; Path=/; HttpOnly; SameSite=Lax; Max-Age=31536000",
            })

        if not user:
            return self._json(401, {"error": "Enter your name first"})

        # After the event the feed is view-only for everyone except the admin
        if event_over(db) and not user.get("is_admin") and path.startswith("/api/posts"):
            return self._json(403, {"error": "event_over"})

        if path == "/api/admin/settings":
            if not user.get("is_admin"):
                return self._json(403, {"error": "Admin only"})
            data = self._read_json() or {}
            with _db_lock:
                settings = db.setdefault("settings", {})
                if "event_over" in data:
                    settings["event_over"] = bool(data["event_over"])
            save_db(db)
            return self._json(200, {"ok": True, "event_over": event_over(db)})

        # Text message
        if path == "/api/posts":
            data = self._read_json()
            if data is None:
                return self._json(400, {"error": "Invalid request"})
            text = (data.get("text") or "").strip()
            if not text:
                return self._json(400, {"error": "Message is empty"})
            if len(text) > MAX_TEXT:
                return self._json(400, {"error": "Message is too long"})
            post = {"id": str(uuid.uuid4())[:12], "type": "text", "text": text,
                    "user_id": user["id"], "created_at": int(time.time()), "liked_by": []}
            with _db_lock:
                db["videos"].append(post)
            save_db(db)
            return self._json(201, {"ok": True, "post": public_post(db, post, user)})

        # Photo or video: the raw file is the request body
        # Step 1 of a direct upload: hand the phone a signed link to the bucket
        if path == "/api/posts/upload-url":
            data = self._read_json() or {}
            kind, ext = media_kind(data.get("type"))
            if not kind:
                return self._json(400, {"error": "Only photos and videos"})
            try:
                size = int(data.get("size") or 0)
            except (TypeError, ValueError):
                size = 0
            if size <= 0:
                return self._json(400, {"error": "Empty file"})
            if size > MAX_UPLOAD:
                return self._json(413, {"error": "too_large"})
            if not _s3_enabled():
                return self._json(200, {"mode": "server"})  # no bucket: send it to /api/posts/media
            pid = str(uuid.uuid4())[:12]
            now = time.time()
            with _db_lock:
                for k in [k for k, v in _pending_uploads.items() if v["expires"] < now]:
                    _pending_uploads.pop(k, None)
                _pending_uploads[pid] = {"user_id": user["id"], "key": pid + ext, "kind": kind,
                                         "expires": now + 3600}
            return self._json(200, {"mode": "direct", "id": pid, "put_url": s3_presign_put(pid + ext)})

        # Step 2: the phone finished uploading to the bucket; add the post
        if path == "/api/posts/complete":
            data = self._read_json() or {}
            pid = data.get("id") or ""
            with _db_lock:
                pend = _pending_uploads.get(pid)
            if not pend or pend["user_id"] != user["id"] or pend["expires"] < time.time():
                return self._json(400, {"error": "Upload expired, please try again"})
            try:
                size = s3_object_size(pend["key"])
            except Exception:
                return self._json(503, {"error": "Upload failed, please try again"})
            if size is None:
                return self._json(400, {"error": "Upload failed, please try again"})
            if size > MAX_UPLOAD:
                delete_stored_file(pend["key"])
                return self._json(413, {"error": "too_large"})
            text = (data.get("text") or "").strip()[:MAX_TEXT]
            post = {"id": pid, "type": pend["kind"], "text": text, "url": media_url(pend["key"]),
                    "filename": pend["key"], "user_id": user["id"], "created_at": int(time.time()),
                    "liked_by": []}
            with _db_lock:
                _pending_uploads.pop(pid, None)
                db["videos"].append(post)
            save_db(db)
            return self._json(201, {"ok": True, "post": public_post(db, post, user)})

        # Upload through this server (used when there's no bucket, or as a fallback)
        if path == "/api/posts/media":
            ctype = (self.headers.get("Content-Type") or "").split(";")[0].strip().lower()
            kind, ext = media_kind(ctype)
            if not kind:
                return self._json(400, {"error": "Only photos and videos"})
            n = int(self.headers.get("Content-Length") or 0)
            if n <= 0:
                return self._json(400, {"error": "Empty file"})
            if n > MAX_UPLOAD:
                return self._json(413, {"error": "too_large"})
            data = self.rfile.read(n)
            if len(data) != n:
                return self._json(400, {"error": "Upload interrupted, please try again"})
            text = unquote(self.headers.get("X-Caption") or "").strip()[:MAX_TEXT]
            pid = str(uuid.uuid4())[:12]
            try:
                url = store_file(pid + ext, data, ctype)
            except Exception:
                return self._json(503, {"error": "Upload failed, please try again"})
            del data
            post = {"id": pid, "type": kind, "text": text, "url": url, "filename": pid + ext,
                    "user_id": user["id"], "created_at": int(time.time()), "liked_by": []}
            with _db_lock:
                db["videos"].append(post)
            save_db(db)
            return self._json(201, {"ok": True, "post": public_post(db, post, user)})

        if path == "/api/posts/heart":
            data = self._read_json() or {}
            with _db_lock:
                post = next((p for p in db["videos"] if p["id"] == data.get("id")), None)
                if not post:
                    return self._json(404, {"error": "Post not found"})
                liked_by = post.setdefault("liked_by", [])
                if user["id"] in liked_by:
                    liked_by.remove(user["id"])
                else:
                    liked_by.append(user["id"])
            save_db(db)
            return self._json(200, {"ok": True, "post": public_post(db, post, user)})

        if path == "/api/posts/delete":
            data = self._read_json() or {}
            with _db_lock:
                post = next((p for p in db["videos"] if p["id"] == data.get("id")), None)
                if not post:
                    return self._json(404, {"error": "Post not found"})
                if post.get("user_id") != user["id"] and not user.get("is_admin"):
                    return self._json(403, {"error": "You can only delete your own posts"})
                db["videos"] = [p for p in db["videos"] if p["id"] != post["id"]]
            save_db(db)
            delete_stored_file(post.get("filename", ""))
            thumb = post.get("thumbnail") or ""
            if thumb:
                delete_stored_file(thumb.split("/")[-1])
            return self._json(200, {"ok": True})

        return self._json(404, {"error": "Not found"})


def main():
    load_db()  # load from bucket (or local) before accepting requests
    if _s3_enabled():
        threading.Thread(target=_uploader_loop, daemon=True).start()
        signal.signal(signal.SIGTERM, _on_shutdown)
        print(f"Cloud storage ON: bucket '{R2_BUCKET}'")
    else:
        print("Cloud storage OFF: files and DB are only on this server's disk")
    httpd = ThreadingHTTPServer(("0.0.0.0", PORT), Handler)
    print(f"Talya-Tube running at http://127.0.0.1:{PORT}  (data: {DATA}, uploads: {UPLOADS})")
    try:
        httpd.serve_forever()
    except KeyboardInterrupt:
        print("Stopped.")


if __name__ == "__main__":
    main()
