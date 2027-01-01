import os
import asyncio
import re
import time
import json
import hmac
import hashlib
import uuid
from urllib.parse import quote
from contextlib import asynccontextmanager
from typing import Optional

from fastapi import FastAPI, HTTPException, Request, Query, Header, UploadFile, File, Form, Body
from fastapi.responses import HTMLResponse, StreamingResponse, Response
from fastapi.middleware.cors import CORSMiddleware
from telethon import TelegramClient
from telethon.errors import FileReferenceExpiredError
from telethon.sessions import StringSession
from telethon.tl.types import DocumentAttributeFilename
import uvicorn

# ------------------ Configuration (Set in Render Env Vars) ------------------
API_ID = int(os.environ.get("API_ID", "0"))
API_HASH = os.environ.get("API_HASH", "")
BOT_TOKEN = os.environ.get("BOT_TOKEN", "")
CHANNEL_ID = int(os.environ.get("CHANNEL_ID", "0"))
API_SECRET = os.environ.get("API_SECRET", "admin123")
SESSION_STRING = os.environ.get("SESSION_STRING", "")
ADMIN_HASH = "touhidul109810"

if SESSION_STRING:
    tg_client = TelegramClient(StringSession(SESSION_STRING), API_ID, API_HASH)
else:
    tg_client = TelegramClient("bot_session", API_ID, API_HASH)

# In-memory trackers & 30s channel cache
upload_progress_map = {}
channel_cache = {
    "ts": 0, "raw_items": [], "notes": [], "custom_thumbs": {},
    "playlist_banners": {}, "share_links": {}, "settings": {"dl_video": True, "dl_audio": True, "dl_photo": True, "dl_file": True},
    "settings_msg_id": None, "all_cats": [], "all_exts": [], "stats": {}
}
CACHE_TTL = 120
msg_object_cache = {}

@asynccontextmanager
async def lifespan(app: FastAPI):
    if API_ID and API_HASH:
        if SESSION_STRING:
            await tg_client.start()
        else:
            await tg_client.start(bot_token=BOT_TOKEN)
        print("✅ Telegram MTProto Connected Successfully!")
    yield
    await tg_client.disconnect()

app = FastAPI(title="NEXUS // Personal Telegram Cloud Pro", lifespan=lifespan)

app.add_middleware(
    CORSMiddleware,
    allow_origins=["*"],
    allow_credentials=True,
    allow_methods=["*"],
    allow_headers=["*"],
)

# ------------------ Helpers ------------------
TEXT_EXTS = {
    ".txt", ".json", ".py", ".js", ".ts", ".html", ".css", ".md",
    ".csv", ".log", ".xml", ".yaml", ".yml", ".ini", ".env", ".sh", ".sql"
}

def invalidate_cache():
    channel_cache["ts"] = 0

# Brute-force Protection: ৫ বার ভুল পাসওয়ার্ড দিলে ১৫ মিনিটের জন্য IP ব্লক
failed_attempts = {}  # ip -> {"count": int, "blocked_until": float}

def verify_secret(secret: Optional[str], request: Optional[Request] = None):
    ip = request.client.host if request and request.client else "unknown"
    now = time.time()
    rec = failed_attempts.get(ip, {"count": 0, "blocked_until": 0})
    if now < rec["blocked_until"]:
        mins_left = int((rec["blocked_until"] - now) // 60) + 1
        raise HTTPException(status_code=429, detail=f"Too many wrong attempts. Try again in {mins_left} min.")
    if secret != API_SECRET:
        rec["count"] += 1
        if rec["count"] >= 5:
            rec["blocked_until"] = now + 900  # 15 minutes
            rec["count"] = 0
        failed_attempts[ip] = rec
        raise HTTPException(status_code=401, detail="Invalid API_SECRET")
    failed_attempts.pop(ip, None)

def sign_share(lid: str, target: str, exp: int) -> str:
    payload = f"{lid}:{target}:{exp}".encode("utf-8")
    return hmac.new(API_SECRET.encode("utf-8"), payload, hashlib.sha256).hexdigest()

async def verify_share_async(lid: str, target: str, exp: int, sig: str) -> bool:
    if not lid:
        return False
    expected = sign_share(lid, str(target), exp)
    if not hmac.compare_digest(expected, sig or ""):
        return False
    if exp != 0 and time.time() > exp:
        return False
    await scan_channel(force=False)
    if lid not in channel_cache["share_links"]:
        await scan_channel(force=True)
        if lid not in channel_cache["share_links"]:
            return False
    return True

def format_size(b: int) -> str:
    for unit in ["B", "KB", "MB", "GB"]:
        if b < 1024:
            return f"{b:.2f} {unit}" if unit in ["MB", "GB"] else f"{b:.0f} {unit}"
        b /= 1024
    return f"{b:.2f} TB"

def detect_media_type(mime: str, ext: str) -> str:
    mime = (mime or "").lower()
    ext = (ext or "").lower()
    if mime.startswith("video/") or ext in [".mp4", ".mkv", ".mov", ".avi", ".webm", ".m4v"]:
        return "video"
    if mime.startswith("audio/") or ext in [".mp3", ".wav", ".m4a", ".flac", ".ogg", ".aac"]:
        return "audio"
    if mime.startswith("image/") or ext in [".jpg", ".jpeg", ".png", ".webp", ".gif"]:
        return "photo"
    if mime == "application/pdf" or ext == ".pdf":
        return "pdf"
    if mime.startswith("text/") or ext in TEXT_EXTS:
        return "text"
    return "file"

def get_file_name(msg) -> str:
    if msg.document:
        for attr in msg.document.attributes:
            if isinstance(attr, DocumentAttributeFilename):
                return attr.file_name
        ext = msg.file.ext or ".bin"
        return f"file_{msg.id}{ext}"
    if msg.photo:
        return f"photo_{msg.id}.jpg"
    return f"media_{msg.id}"

def extract_categories(caption: str):
    if not caption:
        return []
    return [
        c for c in re.findall(r"#(\w+)", caption)
        if not c.startswith(("THUMB_", "SHARE_LINK_", "PL_BANNER_", "NEXUS_SETTINGS", "CLOUD_INDEX"))
    ]

async def scan_channel(force: bool = False, limit: int = 500):
    now = time.time()
    if not force and channel_cache["ts"] > 0 and (now - channel_cache["ts"] < CACHE_TTL):
        return

    custom_thumbs = {}
    playlist_banners = {}
    share_links = {}
    settings = {"dl_video": True, "dl_audio": True, "dl_photo": True, "dl_file": True}
    settings_msg_id = None
    raw_items = []
    notes = []
    all_cats = set()
    all_exts = set()
    stats = {"total_files": 0, "total_bytes": 0, "video": 0, "audio": 0, "photo": 0, "file": 0, "note": 0}

    async for msg in tg_client.iter_messages(CHANNEL_ID, limit=limit):
        txt = msg.text or ""

        if txt.startswith("#NEXUS_SETTINGS"):
            if settings_msg_id is None:
                try:
                    settings = json.loads(txt.split("\n", 1)[1])
                    settings_msg_id = msg.id
                except Exception:
                    pass
            continue

        if txt.startswith("#SHARE_LINK_"):
            try:
                data = json.loads(txt.split("\n", 1)[1])
                lid = data.get("lid")
                if lid:
                    data["record_msg_id"] = msg.id
                    share_links[lid] = data
            except Exception:
                pass
            continue

        m_banner = re.search(r"#PL_BANNER_(\w+)", txt)
        if m_banner and msg.media:
            pl_name = m_banner.group(1)
            playlist_banners.setdefault(pl_name, msg.id)
            continue

        m_thumb = re.search(r"#THUMB_FOR_(\d+)", txt)
        if m_thumb and msg.media:
            target_id = int(m_thumb.group(1))
            custom_thumbs.setdefault(target_id, []).append(msg.id)
            continue

        if not msg.media or not (msg.document or msg.photo):
            if txt.strip():
                notes.append({
                    "msg_id": msg.id,
                    "name": f"Note #{msg.id}",
                    "extension": ".note",
                    "media_type": "note",
                    "categories": extract_categories(txt),
                    "size_bytes": len(txt.encode("utf-8")),
                    "size_str": f"{len(txt)} chars",
                    "date": msg.date.strftime("%Y-%m-%d %H:%M") if msg.date else "",
                    "caption": txt,
                    "has_thumb": False,
                    "custom_thumb_id": None
                })
                stats["note"] += 1
            continue

        fname = get_file_name(msg)
        ext = os.path.splitext(fname)[1].lower() or ".bin"
        size_bytes = msg.file.size if msg.file else 0
        mime = msg.file.mime_type if msg.file else "application/octet-stream"
        mtype = detect_media_type(mime, ext)
        cats = extract_categories(txt)

        all_exts.add(ext)
        for c in cats:
            all_cats.add(c)

        stats["total_files"] += 1
        stats["total_bytes"] += size_bytes
        if mtype in stats:
            stats[mtype] += 1
        else:
            stats["file"] += 1

        has_tg_thumb = bool(msg.photo or (msg.document and getattr(msg.document, "thumbs", None)))
        raw_items.append({
            "msg_id": msg.id,
            "name": fname,
            "extension": ext,
            "media_type": mtype,
            "categories": cats,
            "size_bytes": size_bytes,
            "size_str": format_size(size_bytes),
            "date": msg.date.strftime("%Y-%m-%d %H:%M") if msg.date else "",
            "caption": txt,
            "has_thumb": has_tg_thumb,
            "custom_thumb_id": None
        })

    for item in raw_items:
        tlist = custom_thumbs.get(item["msg_id"])
        if tlist:
            item["custom_thumb_id"] = tlist[0]
            item["has_thumb"] = True

    stats["total_size_str"] = format_size(stats["total_bytes"])
    channel_cache.update({
        "ts": now,
        "raw_items": raw_items,
        "notes": notes,
        "custom_thumbs": custom_thumbs,
        "playlist_banners": playlist_banners,
        "share_links": share_links,
        "settings": settings,
        "settings_msg_id": settings_msg_id,
        "all_cats": sorted(list(all_cats)),
        "all_exts": sorted(list(all_exts)),
        "stats": stats
    })

# ------------------ Live Channel API ------------------
@app.get("/api/files")
async def list_channel_files(
    media_type: Optional[str] = None,
    category: Optional[str] = None,
    force: int = Query(0),
    request: Request = None,
    x_api_secret: Optional[str] = Header(None)
):
    verify_secret(x_api_secret, request)
    if not CHANNEL_ID:
        raise HTTPException(status_code=500, detail="CHANNEL_ID is not set")

    await scan_channel(force=bool(force))

    if media_type == "note":
        result = channel_cache["notes"]
    else:
        result = []
        for item in channel_cache["raw_items"]:
            if media_type and media_type != "all":
                if media_type == "file" and item["media_type"] not in ["file", "pdf", "text"]:
                    continue
                elif media_type != "file" and item["media_type"] != media_type:
                    continue
            if category and category != "all":
                if category == "Uncategorized" and item["categories"]:
                    continue
                elif category != "Uncategorized" and category not in item["categories"]:
                    continue
            result.append(item)

    return {
        "files": result,
        "categories": channel_cache["all_cats"],
        "extensions": channel_cache["all_exts"],
        "stats": channel_cache["stats"],
        "playlist_banners": channel_cache["playlist_banners"],
        "settings": channel_cache["settings"],
        "share_links": list(channel_cache["share_links"].values()),
        "cached_age": int(time.time() - channel_cache["ts"])
    }

@app.post("/api/settings")
async def update_settings(payload: dict = Body(...), request: Request = None, x_api_secret: Optional[str] = Header(None)):
    verify_secret(x_api_secret, request)
    await scan_channel(force=False)
    new_settings = {
        "dl_video": bool(payload.get("dl_video", True)),
        "dl_audio": bool(payload.get("dl_audio", True)),
        "dl_photo": bool(payload.get("dl_photo", True)),
        "dl_file": bool(payload.get("dl_file", True)),
    }
    text = f"#NEXUS_SETTINGS\n{json.dumps(new_settings)}"
    sid = channel_cache.get("settings_msg_id")
    if sid:
        try:
            await tg_client.edit_message(CHANNEL_ID, sid, text)
        except Exception:
            m = await tg_client.send_message(CHANNEL_ID, text)
            channel_cache["settings_msg_id"] = m.id
    else:
        m = await tg_client.send_message(CHANNEL_ID, text)
        channel_cache["settings_msg_id"] = m.id
    channel_cache["settings"] = new_settings
    return {"status": "ok", "settings": new_settings}

@app.post("/api/playlist-banner/{playlist_name}")
async def upload_playlist_banner(
    playlist_name: str,
    banner: UploadFile = File(...),
    request: Request = None,
    x_api_secret: Optional[str] = Header(None)
):
    verify_secret(x_api_secret, request)
    safe_pl = re.sub(r"[^a-zA-Z0-9_]", "", playlist_name)
    if not safe_pl:
        raise HTTPException(status_code=400, detail="Invalid playlist name")
    temp_path = f"/tmp/plbanner_{safe_pl}_{uuid.uuid4().hex}.jpg"
    try:
        with open(temp_path, "wb") as f:
            f.write(await banner.read())
        msg = await tg_client.send_file(CHANNEL_ID, temp_path, caption=f"#PL_BANNER_{safe_pl}", force_document=False)
        channel_cache["playlist_banners"][safe_pl] = msg.id
        invalidate_cache()
        return {"status": "ok", "playlist": safe_pl, "banner_msg_id": msg.id}
    finally:
        if os.path.exists(temp_path):
            os.remove(temp_path)

@app.post("/api/note")
async def create_note(payload: dict = Body(...), request: Request = None, x_api_secret: Optional[str] = Header(None)):
    verify_secret(x_api_secret, request)
    text = (payload.get("text") or "").strip()
    if not text:
        raise HTTPException(status_code=400, detail="Note text is empty")
    msg = await tg_client.send_message(CHANNEL_ID, text)
    invalidate_cache()
    return {"status": "created", "msg_id": msg.id}

@app.patch("/api/files/{msg_id}")
async def edit_caption(msg_id: int, payload: dict = Body(...), request: Request = None, x_api_secret: Optional[str] = Header(None)):
    verify_secret(x_api_secret, request)
    new_caption = (payload.get("caption") or "").strip()
    await tg_client.edit_message(CHANNEL_ID, msg_id, new_caption)
    invalidate_cache()
    return {"status": "updated", "msg_id": msg_id}

@app.get("/api/thumb/{msg_id}")
async def get_thumbnail(msg_id: int, request: Request = None, secret: Optional[str] = Query(None)):
    verify_secret(secret, request)
    msg = await tg_client.get_messages(CHANNEL_ID, ids=msg_id)
    if not msg or not msg.media:
        raise HTTPException(status_code=404, detail="No media")
    data = await tg_client.download_media(msg.media, file=bytes, thumb=-1)
    if not data:
        data = await tg_client.download_media(msg.media, file=bytes, thumb=0)
    if not data:
        raise HTTPException(status_code=404, detail="No thumbnail available")
    return Response(content=data, media_type="image/jpeg", headers={"Cache-Control": "public, max-age=86400"})

@app.post("/api/thumb/{target_msg_id}")
async def upload_custom_thumbnail(target_msg_id: int, thumb: UploadFile = File(...), request: Request = None, x_api_secret: Optional[str] = Header(None)):
    verify_secret(x_api_secret, request)
    old_thumbs = channel_cache.get("custom_thumbs", {}).get(target_msg_id, [])
    if old_thumbs:
        try:
            await tg_client.delete_messages(CHANNEL_ID, old_thumbs)
        except Exception:
            pass
    temp_path = f"/tmp/thumb_{target_msg_id}_{uuid.uuid4().hex}.jpg"
    try:
        with open(temp_path, "wb") as f:
            f.write(await thumb.read())
        msg = await tg_client.send_file(CHANNEL_ID, temp_path, caption=f"#THUMB_FOR_{target_msg_id}", force_document=False)
        invalidate_cache()
        return {"status": "ok", "thumb_msg_id": msg.id, "target_msg_id": target_msg_id}
    finally:
        if os.path.exists(temp_path):
            os.remove(temp_path)

@app.get("/api/upload-progress/{upload_id}")
async def get_upload_progress(upload_id: str, request: Request = None, x_api_secret: Optional[str] = Header(None)):
    verify_secret(x_api_secret, request)
    return upload_progress_map.get(upload_id, {"pct": 0, "current": 0, "total": 0, "status": "waiting"})

@app.post("/api/upload")
async def upload_to_channel(
    file: UploadFile = File(...),
    categories: str = Form(""),
    custom_name: str = Form(""),
    upload_id: str = Form(""),
    thumb: Optional[UploadFile] = File(None),
    request: Request = None,
    x_api_secret: Optional[str] = Header(None)
):
    verify_secret(x_api_secret, request)
    final_name = (custom_name.strip() or file.filename or "uploaded_file")
    orig_ext = os.path.splitext(file.filename or "")[1]
    if orig_ext and not os.path.splitext(final_name)[1]:
        final_name += orig_ext
    uid = upload_id or uuid.uuid4().hex
    safe_name = os.path.basename(final_name)
    temp_path = f"/tmp/{uid}_{safe_name}"
    thumb_path = None
    try:
        total_written = 0
        with open(temp_path, "wb") as f:
            while chunk := await file.read(1024 * 1024):
                f.write(chunk)
                total_written += len(chunk)
        if thumb and thumb.filename:
            thumb_bytes = await thumb.read()
            if thumb_bytes:
                thumb_path = f"/tmp/thumb_{uid}.jpg"
                with open(thumb_path, "wb") as tf:
                    tf.write(thumb_bytes)
        upload_progress_map[uid] = {"pct": 0, "current": 0, "total": total_written, "status": "uploading_tg"}
        def progress_cb(current, total):
            pct = int((current / total) * 100) if total else 0
            upload_progress_map[uid] = {"pct": pct, "current": current, "total": total, "status": "uploading_tg"}
        tags = " ".join([f"#{c.strip()}" for c in categories.split(",") if c.strip()])
        caption = f"{safe_name}\n{tags}".strip()
        msg = await tg_client.send_file(
            CHANNEL_ID, temp_path, caption=caption, supports_streaming=True,
            thumb=thumb_path, progress_callback=progress_cb,
            attributes=[DocumentAttributeFilename(safe_name)]
        )
        if thumb_path and os.path.exists(thumb_path):
            await tg_client.send_file(CHANNEL_ID, thumb_path, caption=f"#THUMB_FOR_{msg.id}", force_document=False)
        upload_progress_map[uid] = {"pct": 100, "current": total_written, "total": total_written, "status": "done"}
        invalidate_cache()
        return {"status": "uploaded", "msg_id": msg.id, "name": safe_name}
    except Exception as e:
        upload_progress_map[uid] = {"pct": 0, "current": 0, "total": 0, "status": f"error: {str(e)}"}
        raise HTTPException(status_code=500, detail=str(e))
    finally:
        if os.path.exists(temp_path): os.remove(temp_path)
        if thumb_path and os.path.exists(thumb_path): os.remove(thumb_path)

@app.delete("/api/files/{msg_id}")
async def delete_from_channel(msg_id: int, request: Request = None, x_api_secret: Optional[str] = Header(None)):
    verify_secret(x_api_secret, request)
    to_delete = [msg_id]
    old_thumbs = channel_cache.get("custom_thumbs", {}).get(msg_id, [])
    if old_thumbs: to_delete.extend(old_thumbs)
    await tg_client.delete_messages(CHANNEL_ID, to_delete)
    invalidate_cache()
    return {"status": "deleted", "deleted_ids": to_delete}

# ------------------ Named & Revocable Share Links (Files + Playlists) ------------------
@app.get("/api/share/create")
async def create_share_link(
    msg_id: int,
    minutes: int = Query(0),
    label: str = Query("Unnamed"),
    file_name: str = Query(""),
    request: Request = None,
    x_api_secret: Optional[str] = Header(None)
):
    verify_secret(x_api_secret, request)
    lid = uuid.uuid4().hex[:10]
    exp = int(time.time()) + (minutes * 60) if minutes > 0 else 0
    sig = sign_share(lid, str(msg_id), exp)
    base = str(request.base_url).rstrip("/")
    url = f"{base}/share/{msg_id}?lid={lid}&exp={exp}&sig={sig}"
    record = {
        "lid": lid, "type": "file", "label": label.strip() or "Unnamed",
        "msg_id": msg_id, "file_name": file_name, "exp": exp, "url": url,
        "created_at": time.strftime("%Y-%m-%d %H:%M", time.gmtime())
    }
    msg = await tg_client.send_message(CHANNEL_ID, f"#SHARE_LINK_{lid}\n{json.dumps(record)}")
    record["record_msg_id"] = msg.id
    channel_cache["share_links"][lid] = record
    return record

@app.get("/api/share/playlist/create")
async def create_playlist_share_link(
    playlist: str,
    minutes: int = Query(0),
    label: str = Query("Unnamed"),
    request: Request = None,
    x_api_secret: Optional[str] = Header(None)
):
    verify_secret(x_api_secret, request)
    lid = uuid.uuid4().hex[:10]
    exp = int(time.time()) + (minutes * 60) if minutes > 0 else 0
    sig = sign_share(lid, playlist, exp)
    base = str(request.base_url).rstrip("/")
    url = f"{base}/share-playlist/{quote(playlist)}?lid={lid}&exp={exp}&sig={sig}"
    record = {
        "lid": lid, "type": "playlist", "label": label.strip() or "Unnamed",
        "playlist": playlist, "file_name": f"Playlist: #{playlist}", "exp": exp, "url": url,
        "created_at": time.strftime("%Y-%m-%d %H:%M", time.gmtime())
    }
    msg = await tg_client.send_message(CHANNEL_ID, f"#SHARE_LINK_{lid}\n{json.dumps(record)}")
    record["record_msg_id"] = msg.id
    channel_cache["share_links"][lid] = record
    return record

@app.delete("/api/share/revoke/{lid}")
async def revoke_share_link(lid: str, request: Request = None, x_api_secret: Optional[str] = Header(None)):
    verify_secret(x_api_secret, request)
    await scan_channel(force=False)
    rec = channel_cache["share_links"].get(lid)
    if not rec:
        await scan_channel(force=True)
        rec = channel_cache["share_links"].get(lid)
    if not rec:
        raise HTTPException(status_code=404, detail="Share link not found")
    await tg_client.delete_messages(CHANNEL_ID, rec["record_msg_id"])
    channel_cache["share_links"].pop(lid, None)
    return {"status": "revoked", "lid": lid}

async def _stream_msg(msg_id: int, request: Request, download: int):
    msg = msg_object_cache.get(msg_id)
    if not msg:
        msg = await tg_client.get_messages(CHANNEL_ID, ids=msg_id)
        if msg and msg.media:
            if len(msg_object_cache) > 150:
                msg_object_cache.clear()
            msg_object_cache[msg_id] = msg
    if not msg or not msg.media:
        raise HTTPException(status_code=404, detail="File not found in Telegram channel")
    file_size = msg.file.size
    fname = get_file_name(msg)
    ext = os.path.splitext(fname)[1].lower()
    encoded_name = quote(fname)
    mime = msg.file.mime_type or "application/octet-stream"
    if download == 0:
        if ext == ".pdf": mime = "application/pdf"
        elif ext in TEXT_EXTS: mime = "text/plain; charset=utf-8"
    disposition = (
        f"attachment; filename=\"{fname}\"; filename*=UTF-8''{encoded_name}"
        if download == 1 else f"inline; filename*=UTF-8''{encoded_name}"
    )
    range_header = request.headers.get("range")
    offset, end, status_code = 0, file_size - 1, 200
    if range_header:
        parts = range_header.replace("bytes=", "").split("-")
        offset = int(parts[0])
        if len(parts) > 1 and parts[1]: end = min(int(parts[1]), file_size - 1)
        status_code = 206
    content_length = end - offset + 1
    async def stream_generator():
        nonlocal msg
        bytes_sent = 0
        cur_offset = offset
        for attempt in range(2):
            try:
                async for chunk in tg_client.iter_download(
                    msg.media,
                    offset=cur_offset,
                    request_size=512 * 1024,
                    chunk_size=512 * 1024,
                ):
                    if not chunk:
                        break
                    remaining = content_length - bytes_sent
                    if remaining <= 0:
                        break
                    if len(chunk) > remaining:
                        yield chunk[:remaining]
                        return
                    yield chunk
                    bytes_sent += len(chunk)
                    cur_offset += len(chunk)
                return
            except FileReferenceExpiredError:
                if attempt == 0:
                    msg = await tg_client.get_messages(CHANNEL_ID, ids=msg.id)
                    msg_object_cache[msg.id] = msg
                    continue
                raise
    headers = {
        "Accept-Ranges": "bytes",
        "Content-Length": str(content_length),
        "Content-Disposition": disposition,
        "Cache-Control": "public, max-age=1800"
    }
    if status_code == 206: headers["Content-Range"] = f"bytes {offset}-{end}/{file_size}"
    return StreamingResponse(stream_generator(), status_code=status_code, headers=headers, media_type=mime)

@app.get("/api/stream/{msg_id}")
async def stream_file(msg_id: int, request: Request, download: int = Query(0), secret: Optional[str] = Query(None)):
    verify_secret(secret, request)
    return await _stream_msg(msg_id, request, download)

@app.get("/share/stream/{msg_id}")
async def stream_shared_file(msg_id: int, request: Request, lid: str = Query(...), exp: int = Query(...), sig: str = Query(...), download: int = Query(0)):
    if not await verify_share_async(lid, str(msg_id), exp, sig):
        raise HTTPException(status_code=403, detail="Access Denied")
    return await _stream_msg(msg_id, request, download)

@app.get("/share-pl/stream/{playlist}/{msg_id}")
async def stream_shared_pl_file(playlist: str, msg_id: int, request: Request, lid: str = Query(...), exp: int = Query(...), sig: str = Query(...), download: int = Query(0)):
    if not await verify_share_async(lid, playlist, exp, sig):
        raise HTTPException(status_code=403, detail="Access Denied")
    return await _stream_msg(msg_id, request, download)

@app.get("/share/{msg_id}", response_class=HTMLResponse)
async def shared_page(msg_id: int, lid: str = Query(...), exp: int = Query(...), sig: str = Query(...)):
    if not await verify_share_async(lid, str(msg_id), exp, sig):
        return HTMLResponse("<body style='background:#030712;color:#ff4d6d;font-family:monospace;text-align:center;padding-top:20vh;'><h1>⛔ 403 // ACCESS DENIED</h1><p>Invalid, revoked, or expired link.</p></body>", status_code=403)
    msg = await tg_client.get_messages(CHANNEL_ID, ids=msg_id)
    if not msg or not msg.media: raise HTTPException(status_code=404, detail="Not found")
    fname = get_file_name(msg)
    stream_url = f"/share/stream/{msg_id}?lid={lid}&exp={exp}&sig={sig}&download=0"
    dl_url = f"/share/stream/{msg_id}?lid={lid}&exp={exp}&sig={sig}&download=1"
    mtype = detect_media_type(msg.file.mime_type or "", os.path.splitext(fname)[1].lower())
    if mtype == "video": prev = f'<video src="{stream_url}" controls autoplay style="width:100%;max-height:70vh;border-radius:10px;"></video>'
    elif mtype == "audio": prev = f'<audio src="{stream_url}" controls autoplay style="width:100%;"></audio>'
    elif mtype == "photo": prev = f'<img src="{stream_url}" style="max-width:100%;max-height:70vh;border-radius:10px;">'
    else: prev = f'<div style="font-size:64px;padding:30px;">📦</div>'
    return f"""<!DOCTYPE html><html><head><meta charset="UTF-8"><meta name="viewport" content="width=device-width,initial-scale=1"><title>{fname}</title>
    <style>body{{margin:0;background:#030712;color:#e0f2fe;font-family:sans-serif;display:flex;align-items:center;justify-content:center;min-height:100vh;padding:20px;}}.box{{max-width:900px;width:100%;background:rgba(15,23,42,.85);border:1px solid #00f0ff;border-radius:14px;padding:20px;text-align:center;}}.btn{{display:inline-block;margin-top:14px;padding:10px 24px;background:#00f0ff;color:#020617;text-decoration:none;font-weight:700;border-radius:8px;}}</style>
    </head><body><div class="box"><h2 style="color:#00f0ff;">{fname}</h2>{prev}<div><a class="btn" href="{dl_url}">⬇ DOWNLOAD</a></div></div></body></html>"""

@app.get("/share-playlist/{playlist}", response_class=HTMLResponse)
async def shared_playlist_page(playlist: str, lid: str = Query(...), exp: int = Query(...), sig: str = Query(...)):
    if not await verify_share_async(lid, playlist, exp, sig):
        return HTMLResponse("<body style='background:#030712;color:#ff4d6d;font-family:monospace;text-align:center;padding-top:20vh;'><h1>⛔ 403 // ACCESS DENIED</h1><p>Invalid, revoked, or expired playlist link.</p></body>", status_code=403)
    items = [x for x in channel_cache["raw_items"] if x["media_type"] == "video" and (playlist in x["categories"] or (playlist == "Uncategorized" and not x["categories"]))]
    items.sort(key=lambda x: x["name"])
    items_json = json.dumps(items)
    return f"""<!DOCTYPE html><html><head><meta charset="UTF-8"><meta name="viewport" content="width=device-width,initial-scale=1"><title>#{playlist} // Shared Playlist</title>
    <link href="https://fonts.googleapis.com/css2?family=Orbitron:wght@600&family=Rajdhani:wght@600&display=swap" rel="stylesheet">
    <style>body{{margin:0;background:#030712;color:#e0f2fe;font-family:'Rajdhani',sans-serif;padding:18px;}}.wrap{{max-width:1100px;margin:0 auto;}}h2{{font-family:'Orbitron',sans-serif;color:#00f0ff;}}video{{width:100%;max-height:66vh;background:#000;border-radius:10px;border:1px solid #00f0ff;}}.grid{{display:grid;grid-template-columns:repeat(6,1fr);gap:8px;margin-top:14px;}}@media(max-width:900px){{.grid{{grid-template-columns:repeat(3,1fr);}}}}@media(max-width:520px){{.grid{{grid-template-columns:repeat(2,1fr);}}}}.ep{{background:#0f172a;border:1px solid rgba(0,240,255,.3);border-radius:8px;padding:8px;cursor:pointer;font-size:13px;overflow:hidden;text-overflow:ellipsis;white-space:nowrap;}}.ep.active{{border-color:#00f0ff;background:#00f0ff;color:#020617;font-weight:700;}}</style>
    </head><body><div class="wrap"><h2>🎬 #{playlist} ({len(items)} Videos)</h2><video id="v" controls></video><div id="g" class="grid"></div></div>
    <script>const items={items_json};let cur=0;function play(i){{cur=i;document.getElementById('v').src=`/share-pl/stream/${{encodeURIComponent('{playlist}')}}/${{items[i].msg_id}}?lid={lid}&exp={exp}&sig={sig}&download=0`;document.getElementById('v').play().catch(()=>{{}});document.getElementById('g').innerHTML=items.map((x,k)=>`<div class="ep ${{k===i?'active':''}}" onclick="play(${{k}})">EP ${{k+1}}: ${{x.name}}</div>`).join('');}}if(items.length)play(0);document.getElementById('v').onended=()=>{{if(cur<items.length-1)play(cur+1);}};</script></body></html>"""

# ------------------ Viewer Portal (/v-portal-84k2) ------------------
VIEWER_UI = """<!DOCTYPE html>
<html lang="en">
<head>
<meta charset="UTF-8">
<meta name="viewport" content="width=device-width, initial-scale=1.0">
<title>NEXUS // Media Viewer</title>
<link href="https://fonts.googleapis.com/css2?family=Orbitron:wght@500;700&family=Rajdhani:wght@400;600;700&display=swap" rel="stylesheet">
<style>
  :root { --bg:#030712; --glass:rgba(15,23,42,0.75); --cyan:#00f0ff; --purple:#8b5cf6; --text:#e0f2fe; --muted:#94a3b8; --border:rgba(0,240,255,0.25); }
  * { box-sizing:border-box; }
  body {
    margin:0; background:var(--bg); color:var(--text); font-family:'Rajdhani',sans-serif;
    background-image:radial-gradient(circle at 15% 10%, rgba(0,240,255,0.08), transparent 40%), linear-gradient(rgba(0,240,255,0.025) 1px, transparent 1px), linear-gradient(90deg, rgba(0,240,255,0.025) 1px, transparent 1px);
    background-size:100% 100%, 38px 38px, 38px 38px; min-height:100vh; padding:18px 18px 120px;
  }
  .container { max-width:1280px; margin:0 auto; }
  .topbar { display:flex; justify-content:space-between; align-items:center; gap:10px; flex-wrap:wrap; background:var(--glass); backdrop-filter:blur(12px); border:1px solid var(--border); border-radius:14px; padding:12px 18px; margin-bottom:16px; }
  .brand { font-family:'Orbitron',sans-serif; font-size:19px; letter-spacing:2px; color:var(--cyan); }
  .bar { display:flex; gap:8px; flex-wrap:wrap; align-items:center; }
  input, select, button { background:rgba(2,6,23,0.85); border:1px solid var(--border); color:var(--text); padding:8px 12px; border-radius:8px; font-family:'Rajdhani',sans-serif; font-size:15px; outline:none; }
  button { background:linear-gradient(90deg, rgba(0,240,255,0.14), rgba(139,92,246,0.18)); border:1px solid var(--cyan); color:var(--cyan); font-weight:700; cursor:pointer; transition:0.2s; }
  button:hover, button.active { background:var(--cyan); color:#020617; }
  .btn-sm { padding:5px 10px; font-size:13px; }
  .pw-wrap { position:relative; display:flex; align-items:center; }
  .pw-wrap input { padding-right:34px; width:190px; }
  .pw-eye { position:absolute; right:6px; background:none; border:none; color:var(--cyan); padding:2px; cursor:pointer; }
  .pw-eye:hover { background:none; color:#fff; }
  .tabs { display:flex; gap:8px; flex-wrap:wrap; margin-bottom:14px; }
  .tabs button { padding:9px 18px; font-family:'Orbitron',sans-serif; font-size:12px; letter-spacing:1px; }
  .search-bar { display:flex; gap:10px; flex-wrap:wrap; margin-bottom:16px; background:var(--glass); border:1px solid var(--border); border-radius:12px; padding:10px; align-items:center; }
  .grid { display:grid; grid-template-columns:repeat(auto-fill, minmax(230px, 1fr)); gap:14px; }
  .ep-grid { display:grid; grid-template-columns:repeat(6, 1fr); gap:10px; }
  @media (max-width: 1024px) { .ep-grid { grid-template-columns:repeat(4, 1fr); } }
  @media (max-width: 640px) { .ep-grid { grid-template-columns:repeat(2, 1fr); } }
  .card { background:var(--glass); border:1px solid var(--border); border-radius:12px; padding:9px; display:flex; flex-direction:column; gap:6px; transition:0.2s; cursor:pointer; }
  .card:hover { border-color:var(--cyan); transform:translateY(-2px); }
  .card.playing { border-color:var(--cyan); box-shadow:0 0 18px rgba(0,240,255,0.45); }
  .thumb { width:100%; height:136px; background:#020617; border-radius:8px; overflow:hidden; display:flex; align-items:center; justify-content:center; font-size:36px; position:relative; border:1px solid rgba(0,240,255,0.14); }
  .ep-grid .thumb { height:88px; font-size:26px; }
  .thumb img { width:100%; height:100%; object-fit:cover; display:block; }
  .pill { position:absolute; top:6px; right:6px; background:rgba(2,6,23,0.85); border:1px solid var(--cyan); color:var(--cyan); font-family:'Orbitron',sans-serif; font-size:9px; padding:2px 6px; border-radius:99px; }
  .ep-num { position:absolute; top:5px; left:5px; background:rgba(139,92,246,0.9); color:#fff; font-family:'Orbitron',sans-serif; font-size:9px; padding:1px 5px; border-radius:4px; }
  .title { font-weight:700; font-size:15px; white-space:nowrap; overflow:hidden; text-overflow:ellipsis; color:#f8fafc; }
  .ep-grid .title { font-size:12px; }
  .muted { color:var(--muted); font-size:12px; }
  .badge { display:inline-block; background:rgba(139,92,246,0.2); border:1px solid rgba(139,92,246,0.4); color:#c4b5fd; padding:1px 7px; border-radius:99px; font-size:10px; margin-right:4px; margin-top:2px; }
  .sec-title { font-family:'Orbitron',sans-serif; font-size:12px; color:var(--cyan); letter-spacing:1.5px; margin:14px 0 8px; display:flex; align-items:center; justify-content:space-between; flex-wrap:wrap; gap:8px; }
  .player-panel { display:none; background:var(--glass); border:1px solid var(--cyan); border-radius:16px; padding:16px; margin-bottom:20px; }
  .player-panel.open { display:block; }
  .player-panel.cinema { position:fixed; inset:14px; z-index:900; overflow-y:auto; margin:0; background:rgba(3,7,18,0.98); }
  .player-panel video { width:100%; max-height:66vh; background:#000; border-radius:10px; border:1px solid rgba(0,240,255,0.25); outline:none; }
  .mini-player { display:none; position:fixed; left:0; right:0; bottom:0; z-index:850; background:rgba(9,14,28,0.96); backdrop-filter:blur(16px); border-top:1px solid var(--cyan); padding:10px 18px; align-items:center; justify-content:space-between; gap:12px; flex-wrap:wrap; }
  .mini-player.open { display:flex; }
  .modal { display:none; position:fixed; inset:0; background:rgba(0,0,0,0.92); z-index:1000; align-items:center; justify-content:center; padding:18px; }
  .modal.open { display:flex; }
  .modal-box { background:rgba(15,23,42,0.96); border:1px solid var(--cyan); border-radius:14px; width:100%; max-width:980px; max-height:92vh; display:flex; flex-direction:column; overflow:hidden; }
  .modal-head { display:flex; justify-content:space-between; align-items:center; padding:10px 16px; border-bottom:1px solid var(--border); gap:10px; flex-wrap:wrap; }
  .modal-body { padding:14px; overflow:auto; text-align:center; }
  .modal-body img { max-width:100%; max-height:74vh; border-radius:8px; transition:transform 0.15s; }
  .modal-body iframe { width:100%; height:75vh; border:none; border-radius:8px; background:#fff; }
  .modal-body pre { width:100%; max-height:72vh; overflow:auto; background:#020617; color:#a5f3fc; padding:14px; border-radius:8px; white-space:pre-wrap; text-align:left; font-family:Consolas,monospace; font-size:13px; margin:0; }

  /* MX Player-style Floating Resume Play Button */
  .fab-resume {
    display:none; position:fixed; right:24px; bottom:28px; z-index:840;
    width:58px; height:58px; border-radius:50%;
    background:linear-gradient(135deg, #00f0ff, #8b5cf6);
    border:2px solid #fff; color:#020617; font-size:24px;
    align-items:center; justify-content:center;
    box-shadow:0 0 22px rgba(0,240,255,0.65); cursor:pointer;
    transition:transform 0.2s, bottom 0.2s;
  }
  .fab-resume.show { display:flex; }
  .fab-resume.lifted { bottom:92px; }
  .fab-resume:hover { transform:scale(1.1); }
</style>
</head>
<body>
<div class="container">
  <div class="topbar">
    <div class="brand">⚡ NEXUS // VIEWER</div>
    <div class="bar">
      <div class="pw-wrap">
        <input type="password" id="secret" placeholder="Enter API_SECRET" autocomplete="off">
        <button class="pw-eye" onclick="togglePw()" title="Show/Hide Password">👁</button>
      </div>
      <button onclick="loadAll(true)">🔄 LOAD</button>
    </div>
  </div>

  <div class="tabs">
    <button id="tab-video" class="active" onclick="switchTab('video')">🎬 VIDEOS</button>
    <button id="tab-audio" onclick="switchTab('audio')">🎵 AUDIO</button>
    <button id="tab-photo" onclick="switchTab('photo')">🖼️ IMAGES</button>
    <button id="tab-file" onclick="switchTab('file')">📁 DOCS / APPS</button>
    <button id="tab-fav" onclick="switchTab('fav')">⭐ FAVORITES</button>
  </div>

  <div class="search-bar">
    <input type="text" id="searchBox" placeholder="🔍 Search across all albums/playlists in this tab..." oninput="renderTab()" style="flex:1; min-width:180px;">
    <select id="sortSelect" onchange="renderTab()">
      <option value="name_asc">Sort: Name (A–Z)</option>
      <option value="name_desc">Sort: Name (Z–A)</option>
      <option value="newest">Sort: Newest</option>
      <option value="oldest">Sort: Oldest</option>
      <option value="size_desc">Sort: Largest</option>
      <option value="size_asc">Sort: Smallest</option>
    </select>
    <span id="status" class="muted">Enter password manually & click LOAD</span>
  </div>

  <div id="videoPlayerPanel" class="player-panel">
    <div class="bar" style="justify-content:space-between; margin-bottom:10px;">
      <div>
        <div id="vpPlaylistName" class="muted" style="color:var(--cyan); font-family:'Orbitron',sans-serif; font-size:11px;"></div>
        <div id="vpTitle" style="font-size:19px; font-weight:700;">Select a video</div>
      </div>
      <div class="bar">
        <button class="btn-sm" onclick="toggleFavCurrent()">⭐ <span id="vpFavLbl">Fav</span></button>
        <button class="btn-sm" onclick="toggleCinema()">🎭 Cinema</button>
        <button class="btn-sm" onclick="closeVideoPlayer()">✖ Close</button>
      </div>
    </div>
    <video id="vpVideo" controls playsinline></video>
    <div class="bar" style="justify-content:space-between; margin-top:10px;">
      <div class="bar">
        <button class="btn-sm" onclick="playStep(-1)">⏮ Prev</button>
        <button class="btn-sm" onclick="playStep(1)">⏭ Next</button>
        <label class="muted" style="display:flex;align-items:center;gap:5px;cursor:pointer;">
          <input type="checkbox" id="autoNextChk" checked> Auto Next
        </label>
        <select id="vpSpeed" onchange="document.getElementById('vpVideo').playbackRate=parseFloat(this.value)" class="btn-sm">
          <option value="1">1x</option><option value="1.25">1.25x</option><option value="1.5">1.5x</option><option value="2">2x</option>
        </select>
      </div>
      <a id="vpDownload" href="#" style="text-decoration:none;"><button class="btn-sm">⬇ Download</button></a>
    </div>
    <div class="sec-title">PLAYLIST EPISODES</div>
    <div id="vpEpisodes" class="ep-grid"></div>
  </div>

  <div id="contentArea"></div>
</div>

<!-- MX Player-style Floating Resume Play Button -->
<button id="fabResume" class="fab-resume" onclick="resumeLastWatched()" title="Resume Last Played Video">▶</button>

<div id="miniPlayer" class="mini-player">
  <div style="min-width:140px; max-width:260px;">
    <div id="mpTitle" class="title" style="font-size:14px;">No track</div>
    <div id="mpMeta" class="muted" style="font-size:11px;"></div>
  </div>
  <audio id="mpAudio" controls style="flex:1; min-width:180px; max-width:480px; height:36px;"></audio>
  <div class="bar">
    <button id="mpLoopBtn" class="btn-sm" onclick="toggleAudioLoop()" title="Loop">🔁</button>
    <button id="mpShuffleBtn" class="btn-sm" onclick="toggleAudioShuffle()" title="Shuffle">🔀</button>
    <button class="btn-sm" onclick="audioStep(-1)">⏮</button>
    <button class="btn-sm" onclick="audioStep(1)">⏭</button>
    <a id="mpDownload" href="#" style="text-decoration:none;"><button class="btn-sm">⬇</button></a>
    <button class="btn-sm" onclick="closeAudioPlayer()" title="Close Player" style="border-color:#ff2a6d;color:#ff2a6d;">✖</button>
  </div>
</div>

<div id="viewerModal" class="modal" onclick="if(event.target===this) closeModal()">
  <div class="modal-box">
    <div class="modal-head">
      <div id="mTitle" style="font-weight:700; color:var(--cyan);">Preview</div>
      <div class="bar">
        <button id="mPrevBtn" class="btn-sm" style="display:none;" onclick="imgStep(-1)">◀</button>
        <button id="mNextBtn" class="btn-sm" style="display:none;" onclick="imgStep(1)">▶</button>
        <button id="mZoomOut" class="btn-sm" style="display:none;" onclick="zoomImg(-0.25)">➖</button>
        <button id="mZoomIn" class="btn-sm" style="display:none;" onclick="zoomImg(0.25)">➕</button>
        <a id="mDl" href="#" style="text-decoration:none;"><button class="btn-sm">⬇ Download</button></a>
        <button class="btn-sm" onclick="closeModal()">✖</button>
      </div>
    </div>
    <div id="mBody" class="modal-body"></div>
  </div>
</div>

<script>
// Secret hash redirect to Admin Panel!
function checkAdminHash() {
  if (window.location.hash === '#touhidul109810') {
    window.location.href = '/nx-ctrl-91x7';
  }
}
checkAdminHash();
window.addEventListener('hashchange', checkAdminHash);

let allFiles = [];
let playlistBanners = {};
let dlSettings = { dl_video: true, dl_audio: true, dl_photo: true, dl_file: true };
let currentTab = 'video';
let currentAlbum = null; // null = showing album grid, string = inside album
let activePlaylist = [];
let activeVideoIdx = -1;
let activePlaylistName = '';
let audioQueue = [];
let activeAudioIdx = -1;
let audioLoop = false;
let audioShuffle = false;
let imageList = [];
let activeImgIdx = -1;
let imgZoom = 1;

const getSecret = () => document.getElementById('secret').value.trim();
function togglePw() { const el = document.getElementById('secret'); el.type = el.type === 'password' ? 'text' : 'password'; }
const getFavs = () => JSON.parse(localStorage.getItem('nexus_favs') || '[]');
const saveFavs = (arr) => localStorage.setItem('nexus_favs', JSON.stringify(arr));
const getProgressMap = () => JSON.parse(localStorage.getItem('nexus_progress') || '{}');
const saveProgress = (id, sec, name, pl) => {
  const m = getProgressMap();
  m[id] = Math.floor(sec);
  localStorage.setItem('nexus_progress', JSON.stringify(m));
  localStorage.setItem('nexus_last_played', JSON.stringify({ msg_id: id, name: name || '', playlist: pl || 'Uncategorized', time: Math.floor(sec), ts: Date.now() }));
  updateFabResume();
};

function updateFabResume() {
  const fab = document.getElementById('fabResume');
  const last = JSON.parse(localStorage.getItem('nexus_last_played') || 'null');
  const exists = last && allFiles.some(f => f.msg_id === last.msg_id);
  fab.classList.toggle('show', !!exists);
  fab.classList.toggle('lifted', document.getElementById('miniPlayer').classList.contains('open'));
  if (last && exists) fab.title = `Resume: ${last.name} (${formatSec(last.time)})`;
}

function formatSec(s) {
  s = Math.floor(s || 0);
  const m = Math.floor(s / 60), r = s % 60;
  return `${m}:${r < 10 ? '0' : ''}${r}`;
}

function resumeLastWatched() {
  const last = JSON.parse(localStorage.getItem('nexus_last_played') || 'null');
  if (!last) return;
  const f = allFiles.find(x => x.msg_id === last.msg_id);
  if (!f) return alert('Last played video not found in library.');
  currentTab = 'video';
  ['video','audio','photo','file','fav'].forEach(t => document.getElementById('tab-'+t).classList.toggle('active', t === 'video'));
  const vids = allFiles.filter(x => x.media_type === 'video');
  const groups = groupByTag(vids);
  const plKey = (f.categories && f.categories.length) ? f.categories[0] : 'Uncategorized';
  activePlaylist = groups[plKey] || [f];
  activePlaylistName = '#' + plKey;
  const idx = activePlaylist.findIndex(x => x.msg_id === f.msg_id);
  playVideoAt(idx >= 0 ? idx : 0);
}

function switchTab(tab) {
  currentTab = tab;
  currentAlbum = null;
  ['video','audio','photo','file','fav'].forEach(t => document.getElementById('tab-'+t).classList.toggle('active', t === tab));
  document.getElementById('searchBox').value = '';
  if (tab !== 'video') document.getElementById('videoPlayerPanel').classList.remove('open');
  renderTab();
}

async function loadAll(force = false) {
  const s = getSecret();
  if (!s) { document.getElementById('status').innerText = '⚠ Enter API_SECRET first'; return; }
  document.getElementById('status').innerText = '⏳ Loading library...';
  const res = await fetch(`/api/files?media_type=all&force=${force ? 1 : 0}`, { headers: { 'X-API-Secret': s } });
  if (!res.ok) {
    const err = await res.json().catch(()=>({detail:'Invalid API_SECRET'}));
    document.getElementById('status').innerText = `❌ ${err.detail || 'Invalid API_SECRET'}`;
    return;
  }
  const data = await res.json();
  allFiles = data.files || [];
  playlistBanners = data.playlist_banners || {};
  dlSettings = data.settings || dlSettings;
  document.getElementById('status').innerText = `✅ ${allFiles.length} files loaded`;
  renderTab();
  updateFabResume();
}

function sortItems(items) {
  const mode = document.getElementById('sortSelect').value;
  const arr = [...items];
  if (mode === 'name_asc') arr.sort((a,b) => a.name.localeCompare(b.name));
  else if (mode === 'name_desc') arr.sort((a,b) => b.name.localeCompare(a.name));
  else if (mode === 'newest') arr.sort((a,b) => b.msg_id - a.msg_id);
  else if (mode === 'oldest') arr.sort((a,b) => a.msg_id - b.msg_id);
  else if (mode === 'size_desc') arr.sort((a,b) => b.size_bytes - a.size_bytes);
  else if (mode === 'size_asc') arr.sort((a,b) => a.size_bytes - b.size_bytes);
  return arr;
}

function groupByTag(items) {
  const groups = {};
  items.forEach(f => {
    const tags = f.categories && f.categories.length ? f.categories : ['Uncategorized'];
    tags.forEach(t => { if (!groups[t]) groups[t] = []; groups[t].push(f); });
  });
  Object.keys(groups).forEach(k => groups[k] = sortItems(groups[k]));
  return groups;
}

function renderTags(cats) {
  return (cats || []).map(c => `<span class="badge">#${c}</span>`).join('');
}

function getTabItems(tab) {
  if (tab === 'video') return allFiles.filter(f => f.media_type === 'video');
  if (tab === 'audio') return allFiles.filter(f => f.media_type === 'audio');
  if (tab === 'photo') return allFiles.filter(f => f.media_type === 'photo');
  if (tab === 'file') return allFiles.filter(f => ['pdf','text','file'].includes(f.media_type));
  if (tab === 'fav') {
    const favs = getFavs();
    return allFiles.filter(f => favs.includes(f.msg_id));
  }
  return [];
}

function renderFileCard(f, idx, s, type) {
  const tagsHtml = renderTags(f.categories);
  if (type === 'audio') {
    return `<div class="card ${idx===activeAudioIdx?'playing':''}" onclick="playAudioAt(${idx})">
      <div class="thumb">🎵<span class="pill">${f.extension.toUpperCase()}</span></div>
      <div class="title" title="${f.name}">${f.name}</div>
      <div>${tagsHtml}</div>
      <div class="bar" style="justify-content:space-between;">
        <span class="muted">${f.size_str}</span>
        ${dlSettings.dl_audio ? `<a href="/api/stream/${f.msg_id}?download=1&secret=${encodeURIComponent(s)}" onclick="event.stopPropagation()" style="text-decoration:none;"><button class="btn-sm">⬇</button></a>` : ''}
      </div>
    </div>`;
  }
  if (type === 'photo') {
    const tid = f.custom_thumb_id || f.msg_id;
    return `<div class="card" onclick="openLightbox(${idx})">
      <div class="thumb"><img src="/api/thumb/${tid}?secret=${encodeURIComponent(s)}" loading="lazy"></div>
      <div class="title" title="${f.name}">${f.name}</div>
      <div>${tagsHtml}</div>
      <div class="bar" style="justify-content:space-between;">
        <span class="muted">${f.size_str}</span>
        ${dlSettings.dl_photo ? `<a href="/api/stream/${f.msg_id}?download=1&secret=${encodeURIComponent(s)}" onclick="event.stopPropagation()" style="text-decoration:none;"><button class="btn-sm">⬇</button></a>` : ''}
      </div>
    </div>`;
  }
  if (type === 'video') {
    const tid = f.custom_thumb_id || f.msg_id;
    const prog = getProgressMap()[f.msg_id];
    return `<div class="card" onclick="playSingleVideo(${f.msg_id})">
      <div class="thumb">${f.has_thumb ? `<img src="/api/thumb/${tid}?secret=${encodeURIComponent(s)}" loading="lazy">` : '🎬'}${prog ? `<span class="ep-num">▶ ${formatSec(prog)}</span>` : ''}<span class="pill">${f.extension.toUpperCase()}</span></div>
      <div class="title" title="${f.name}">${f.name}</div>
      <div>${tagsHtml}</div>
      <div class="bar" style="justify-content:space-between;">
        <span class="muted">${f.size_str}</span>
        ${dlSettings.dl_video ? `<a href="/api/stream/${f.msg_id}?download=1&secret=${encodeURIComponent(s)}" onclick="event.stopPropagation()" style="text-decoration:none;"><button class="btn-sm">⬇</button></a>` : ''}
      </div>
    </div>`;
  }
  const ico = f.media_type==='pdf'?'📕':f.media_type==='text'?'📄':'📦';
  const canRead = ['pdf','text'].includes(f.media_type);
  return `<div class="card" ${canRead?`onclick="openDoc(${f.msg_id})"`:''}>
    <div class="thumb">${ico}<span class="pill">${f.extension.toUpperCase()}</span></div>
    <div class="title" title="${f.name}">${f.name}</div>
    <div>${tagsHtml}</div>
    <div class="bar" style="justify-content:space-between;">
      <span class="muted">${f.size_str}</span>
      <div class="bar">
        ${canRead ? `<button class="btn-sm" onclick="event.stopPropagation(); openDoc(${f.msg_id})">📖 Read</button>` : ''}
        ${dlSettings.dl_file ? `<a href="/api/stream/${f.msg_id}?download=1&secret=${encodeURIComponent(s)}" onclick="event.stopPropagation()" style="text-decoration:none;"><button class="btn-sm">⬇</button></a>` : ''}
      </div>
    </div>
  </div>`;
}

function renderTab() {
  const s = getSecret();
  const q = document.getElementById('searchBox').value.trim().toLowerCase();
  const area = document.getElementById('contentArea');
  const baseItems = getTabItems(currentTab);

  // Smart Global Search inside current tab (bypasses album view!)
  if (q || currentTab === 'fav') {
    const filtered = sortItems(baseItems.filter(f =>
      !q || f.name.toLowerCase().includes(q) || (f.caption||'').toLowerCase().includes(q) || (f.categories||[]).some(c => c.toLowerCase().includes(q))
    ));
    if (currentTab === 'audio') audioQueue = filtered;
    if (currentTab === 'photo') imageList = filtered;
    const label = q ? `🔍 SEARCH RESULTS (${filtered.length})` : `⭐ FAVORITES (${filtered.length})`;
    area.innerHTML = `<div class="sec-title"><span>${label}</span></div>` +
      (filtered.length ? `<div class="grid">${filtered.map((f, i) => renderFileCard(f, i, s, f.media_type === 'video' ? 'video' : (f.media_type === 'audio' ? 'audio' : (f.media_type === 'photo' ? 'photo' : 'file')))).join('')}</div>`
      : `<div class="muted">No items found.</div>`);
    return;
  }

  // Album / Folder View for ALL tabs (video, audio, photo, file)
  if (currentAlbum === null) {
    const groups = groupByTag(baseItems);
    const keys = Object.keys(groups).sort();
    const icon = currentTab==='video'?'🎬':currentTab==='audio'?'🎵':currentTab==='photo'?'🖼️':'📁';
    const tabTitle = currentTab==='video'?'VIDEO PLAYLISTS':currentTab==='audio'?'AUDIO ALBUMS':currentTab==='photo'?'IMAGE ALBUMS':'DOCS / APPS FOLDERS';
    area.innerHTML = `<div class="sec-title"><span>${icon} ${tabTitle} (${keys.length})</span></div>` +
      (keys.length ? `<div class="grid">` + keys.map(k => {
        const list = groups[k];
        const bannerId = playlistBanners[k];
        const cover = list.find(x => x.has_thumb) || list[0];
        const tid = bannerId || (cover ? (cover.custom_thumb_id || cover.msg_id) : 0);
        const showImg = bannerId || (cover && cover.has_thumb);
        return `<div class="card" onclick="openAlbum('${k.replace(/'/g,"\\'")}')">
          <div class="thumb">${showImg ? `<img src="/api/thumb/${tid}?secret=${encodeURIComponent(s)}" loading="lazy">` : icon}<span class="pill">${list.length} items</span></div>
          <div class="title">#${k}</div>
          <div class="muted">Click to open album</div>
        </div>`;
      }).join('') + `</div>` : `<div class="muted">No files in this tab yet.</div>`);
    return;
  }

  // Inside selected Album
  const groups = groupByTag(baseItems);
  const items = groups[currentAlbum] || [];
  if (currentTab === 'audio') audioQueue = items;
  if (currentTab === 'photo') imageList = items;
  area.innerHTML = `<div class="sec-title">
    <span>📂 #${currentAlbum} (${items.length} items)</span>
    <button class="btn-sm" onclick="currentAlbum=null;renderTab();">⬅ Back to Albums</button>
  </div><div class="grid">` + items.map((f, i) => renderFileCard(f, i, s, currentTab)).join('') + `</div>`;
}

function openAlbum(name) {
  if (currentTab === 'video') {
    const vids = allFiles.filter(f => f.media_type === 'video');
    const groups = groupByTag(vids);
    activePlaylist = groups[name] || [];
    activePlaylistName = '#' + name;
    if (!activePlaylist.length) return;
    playVideoAt(0);
    return;
  }
  currentAlbum = name;
  renderTab();
}

function playSingleVideo(msgId) {
  const f = allFiles.find(x => x.msg_id === msgId);
  if (!f) return;
  const vids = allFiles.filter(x => x.media_type === 'video');
  const groups = groupByTag(vids);
  const plKey = (f.categories && f.categories.length) ? f.categories[0] : 'Uncategorized';
  activePlaylist = groups[plKey] || [f];
  activePlaylistName = '#' + plKey;
  const idx = activePlaylist.findIndex(x => x.msg_id === msgId);
  playVideoAt(idx >= 0 ? idx : 0);
}

function playVideoAt(idx) {
  if (idx < 0 || idx >= activePlaylist.length) return;
  activeVideoIdx = idx;
  const s = getSecret(); const f = activePlaylist[idx];
  const panel = document.getElementById('videoPlayerPanel');
  panel.classList.add('open');
  document.getElementById('vpPlaylistName').innerText = `PLAYLIST: ${activePlaylistName} (${idx+1}/${activePlaylist.length})`;
  document.getElementById('vpTitle').innerText = f.name;
  const vpDl = document.getElementById('vpDownload');
  vpDl.style.display = dlSettings.dl_video ? 'inline-block' : 'none';
  vpDl.href = `/api/stream/${f.msg_id}?download=1&secret=${encodeURIComponent(s)}`;
  document.getElementById('vpFavLbl').innerText = getFavs().includes(f.msg_id) ? 'Saved' : 'Fav';
  const vid = document.getElementById('vpVideo');
  vid.src = `/api/stream/${f.msg_id}?download=0&secret=${encodeURIComponent(s)}`;
  vid.playbackRate = parseFloat(document.getElementById('vpSpeed').value) || 1;
  const savedTime = getProgressMap()[f.msg_id];
  vid.onloadedmetadata = () => { if (savedTime && savedTime > 3 && savedTime < vid.duration - 10) vid.currentTime = savedTime; };
  vid.ontimeupdate = () => { if (vid.currentTime > 3) saveProgress(f.msg_id, vid.currentTime, f.name, activePlaylistName); };
  vid.onended = () => { if (document.getElementById('autoNextChk').checked && activeVideoIdx < activePlaylist.length - 1) playStep(1); };
  vid.play().catch(()=>{});
  document.getElementById('vpEpisodes').innerHTML = activePlaylist.map((ep, i) => {
    const tid = ep.custom_thumb_id || ep.msg_id;
    return `<div class="card ${i===idx?'playing':''}" onclick="playVideoAt(${i})">
      <div class="thumb">${ep.has_thumb ? `<img src="/api/thumb/${tid}?secret=${encodeURIComponent(s)}" loading="lazy">` : '🎬'}<span class="ep-num">EP ${i+1}</span></div>
      <div class="title" title="${ep.name}">${ep.name}</div>
      <div class="muted">${ep.size_str}</div>
    </div>`;
  }).join('');
  panel.scrollIntoView({ behavior: 'smooth', block: 'start' });
}

function playStep(delta) { const n = activeVideoIdx + delta; if (n >= 0 && n < activePlaylist.length) playVideoAt(n); }
function toggleCinema() { document.getElementById('videoPlayerPanel').classList.toggle('cinema'); }
function closeVideoPlayer() { const vid = document.getElementById('vpVideo'); vid.pause(); vid.src = ''; document.getElementById('videoPlayerPanel').classList.remove('open','cinema'); }
function toggleFavCurrent() {
  if (activeVideoIdx < 0) return; const id = activePlaylist[activeVideoIdx].msg_id; let favs = getFavs();
  if (favs.includes(id)) favs = favs.filter(x => x !== id); else favs.push(id);
  saveFavs(favs); document.getElementById('vpFavLbl').innerText = favs.includes(id) ? 'Saved' : 'Fav';
}

function playAudioAt(idx) {
  if (idx < 0 || idx >= audioQueue.length) return;
  activeAudioIdx = idx; const s = getSecret(); const f = audioQueue[idx];
  document.getElementById('miniPlayer').classList.add('open');
  document.getElementById('mpTitle').innerText = f.name;
  document.getElementById('mpMeta').innerText = `${f.size_str} • Track ${idx+1}/${audioQueue.length}`;
  const mpDl = document.getElementById('mpDownload');
  mpDl.style.display = dlSettings.dl_audio ? 'inline-block' : 'none';
  mpDl.href = `/api/stream/${f.msg_id}?download=1&secret=${encodeURIComponent(s)}`;
  const aud = document.getElementById('mpAudio');
  aud.src = `/api/stream/${f.msg_id}?download=0&secret=${encodeURIComponent(s)}`;
  aud.loop = audioLoop;
  aud.onended = () => {
    if (audioLoop) return;
    if (audioShuffle && audioQueue.length > 1) {
      let n = Math.floor(Math.random() * audioQueue.length);
      playAudioAt(n);
    } else if (activeAudioIdx < audioQueue.length - 1) audioStep(1);
  };
  aud.play().catch(()=>{});
  updateFabResume();
  if (currentTab === 'audio') renderTab();
}
function audioStep(delta) { const n = activeAudioIdx + delta; if (n >= 0 && n < audioQueue.length) playAudioAt(n); }
function toggleAudioLoop() {
  audioLoop = !audioLoop;
  document.getElementById('mpAudio').loop = audioLoop;
  document.getElementById('mpLoopBtn').classList.toggle('active', audioLoop);
}
function toggleAudioShuffle() {
  audioShuffle = !audioShuffle;
  document.getElementById('mpShuffleBtn').classList.toggle('active', audioShuffle);
}
function closeAudioPlayer() {
  const aud = document.getElementById('mpAudio');
  aud.pause(); aud.src = '';
  document.getElementById('miniPlayer').classList.remove('open');
  activeAudioIdx = -1;
  updateFabResume();
  if (currentTab === 'audio') renderTab();
}

function openLightbox(idx) {
  activeImgIdx = idx; imgZoom = 1; const s = getSecret(); const f = imageList[idx];
  document.getElementById('mTitle').innerText = `${f.name} (${idx+1}/${imageList.length})`;
  const mDl = document.getElementById('mDl');
  mDl.style.display = dlSettings.dl_photo ? 'inline-block' : 'none';
  mDl.href = `/api/stream/${f.msg_id}?download=1&secret=${encodeURIComponent(s)}`;
  ['mPrevBtn','mNextBtn','mZoomOut','mZoomIn'].forEach(id => document.getElementById(id).style.display = 'inline-block');
  document.getElementById('mBody').innerHTML = `<img id="lbImg" src="/api/stream/${f.msg_id}?download=0&secret=${encodeURIComponent(s)}">`;
  document.getElementById('viewerModal').classList.add('open');
}
function imgStep(delta) { const n = activeImgIdx + delta; if (n >= 0 && n < imageList.length) openLightbox(n); }
function zoomImg(delta) { imgZoom = Math.min(Math.max(0.5, imgZoom + delta), 3); const el = document.getElementById('lbImg'); if (el) el.style.transform = `scale(${imgZoom})`; }
async function openDoc(msgId) {
  const s = getSecret(); const f = allFiles.find(x => x.msg_id === msgId); if (!f) return;
  ['mPrevBtn','mNextBtn','mZoomOut','mZoomIn'].forEach(id => document.getElementById(id).style.display = 'none');
  document.getElementById('mTitle').innerText = f.name;
  const url = `/api/stream/${f.msg_id}?download=0&secret=${encodeURIComponent(s)}`;
  const mDl = document.getElementById('mDl');
  mDl.style.display = dlSettings.dl_file ? 'inline-block' : 'none';
  mDl.href = `/api/stream/${f.msg_id}?download=1&secret=${encodeURIComponent(s)}`;
  const body = document.getElementById('mBody'); document.getElementById('viewerModal').classList.add('open');
  if (f.media_type === 'pdf') body.innerHTML = `<iframe src="${url}"></iframe>`;
  else { body.innerHTML = '<div class="muted">Loading...</div>'; const pre = document.createElement('pre'); pre.textContent = await (await fetch(url)).text(); body.innerHTML = ''; body.appendChild(pre); }
}
function closeModal() { document.getElementById('viewerModal').classList.remove('open'); document.getElementById('mBody').innerHTML = ''; }

document.addEventListener('keydown', (e) => {
  if (['INPUT','TEXTAREA','SELECT'].includes(document.activeElement.tagName)) return;
  if (document.getElementById('viewerModal').classList.contains('open') && activeImgIdx >= 0) {
    if (e.key === 'ArrowRight') imgStep(1);
    else if (e.key === 'ArrowLeft') imgStep(-1);
    else if (e.key === 'Escape') closeModal();
    return;
  }
  if (!document.getElementById('videoPlayerPanel').classList.contains('open')) return;
  const vid = document.getElementById('vpVideo');
  if (e.key === 'ArrowRight') { e.preventDefault(); vid.currentTime = Math.min(vid.duration || 99999, vid.currentTime + 5); }
  else if (e.key === 'ArrowLeft') { e.preventDefault(); vid.currentTime = Math.max(0, vid.currentTime - 5); }
  else if (e.key === ' ') { e.preventDefault(); if (vid.paused) vid.play(); else vid.pause(); }
  else if (e.key.toLowerCase() === 'f') { e.preventDefault(); if (!document.fullscreenElement) vid.requestFullscreen(); else document.exitFullscreen(); }
  else if (e.key.toLowerCase() === 'n') { e.preventDefault(); playStep(1); }
});
</script>
</body>
</html>
"""

# ------------------ Admin Panel UI (/nx-ctrl-91x7) ------------------
ADMIN_UI = """<!DOCTYPE html>
<html lang="en">
<head>
<meta charset="UTF-8">
<meta name="viewport" content="width=device-width, initial-scale=1.0">
<title>NEXUS // Admin Cloud Panel</title>
<link href="https://fonts.googleapis.com/css2?family=Orbitron:wght@500;700&family=Rajdhani:wght@400;600;700&display=swap" rel="stylesheet">
<style>
  :root { --bg:#030712; --glass:rgba(15,23,42,0.72); --cyan:#00f0ff; --purple:#8b5cf6; --danger:#ff2a6d; --text:#e0f2fe; --muted:#94a3b8; --border:rgba(0,240,255,0.25); }
  body.theme-purple { --cyan:#c084fc; --purple:#f472b6; --border:rgba(192,132,252,0.3); }
  body.theme-stealth { --bg:#0a0a0a; --glass:rgba(20,20,20,0.85); --cyan:#e5e7eb; --purple:#6b7280; --border:rgba(255,255,255,0.16); }
  * { box-sizing:border-box; }
  body { margin:0; background:var(--bg); color:var(--text); font-family:'Rajdhani',sans-serif; min-height:100vh; padding:18px; background-image:linear-gradient(rgba(0,240,255,0.03) 1px, transparent 1px), linear-gradient(90deg, rgba(0,240,255,0.03) 1px, transparent 1px); background-size:38px 38px; }
  .container { max-width:1240px; margin:0 auto; }
  .topbar { display:flex; justify-content:space-between; align-items:center; gap:12px; flex-wrap:wrap; background:var(--glass); backdrop-filter:blur(12px); border:1px solid var(--border); border-radius:14px; padding:14px 18px; margin-bottom:14px; }
  .brand { font-family:'Orbitron',sans-serif; font-size:20px; letter-spacing:2px; color:var(--cyan); }
  .bar { display:flex; gap:10px; flex-wrap:wrap; align-items:center; }
  .stats-bar { display:flex; gap:10px; flex-wrap:wrap; margin-bottom:14px; }
  .stat-pill { background:var(--glass); border:1px solid var(--border); border-radius:10px; padding:8px 14px; font-size:14px; }
  .stat-pill b { color:var(--cyan); }
  input, select, button, textarea { background:rgba(2,6,23,0.8); border:1px solid var(--border); color:var(--text); padding:9px 12px; border-radius:8px; font-family:'Rajdhani',sans-serif; font-size:15px; outline:none; }
  button { background:linear-gradient(90deg, rgba(0,240,255,0.16), rgba(139,92,246,0.2)); border:1px solid var(--cyan); color:var(--cyan); font-weight:700; cursor:pointer; }
  button:hover { background:var(--cyan); color:#020617; }
  .btn-danger { border-color:var(--danger); color:var(--danger); background:rgba(255,42,109,0.1); }
  .btn-danger:hover { background:var(--danger); color:#fff; }
  .btn-sm { padding:5px 9px; font-size:13px; }
  .pw-wrap { position:relative; display:flex; align-items:center; }
  .pw-wrap input { padding-right:36px; width:190px; }
  .pw-eye { position:absolute; right:8px; background:none; border:none; color:var(--cyan); padding:2px; cursor:pointer; }
  .controls { display:flex; gap:10px; flex-wrap:wrap; align-items:center; margin-bottom:12px; background:var(--glass); border:1px solid rgba(139,92,246,0.25); border-radius:12px; padding:12px; }
  .bulk-bar { display:none; gap:10px; flex-wrap:wrap; align-items:center; margin-bottom:14px; background:rgba(139,92,246,0.15); border:1px solid var(--purple); border-radius:12px; padding:10px 14px; }
  .bulk-bar.open { display:flex; }
  .grid { display:grid; grid-template-columns:repeat(auto-fill, minmax(255px, 1fr)); gap:16px; }
  .file-card { background:var(--glass); border:1px solid var(--border); border-radius:14px; padding:12px; display:flex; flex-direction:column; gap:8px; position:relative; }
  .file-card.selected { border-color:var(--purple); box-shadow:0 0 14px rgba(139,92,246,0.45); }
  .chk-sel { position:absolute; top:16px; left:16px; width:18px; height:18px; cursor:pointer; z-index:2; accent-color:var(--cyan); }
  .thumb-box { width:100%; height:148px; background:#020617; border-radius:10px; overflow:hidden; display:flex; align-items:center; justify-content:center; font-size:40px; cursor:pointer; }
  .thumb-box img { width:100%; height:100%; object-fit:cover; }
  .fname { font-weight:700; font-size:16px; white-space:nowrap; overflow:hidden; text-overflow:ellipsis; }
  .muted { color:var(--muted); font-size:13px; }
  .badge { display:inline-block; background:rgba(139,92,246,0.2); border:1px solid rgba(139,92,246,0.4); color:#c4b5fd; padding:1px 8px; border-radius:99px; font-size:11px; margin-right:4px; }
  .drawer-backdrop { display:none; position:fixed; inset:0; background:rgba(0,0,0,0.65); z-index:900; }
  .drawer-backdrop.open { display:block; }
  .drawer { position:fixed; top:0; right:-440px; width:100%; max-width:420px; height:100vh; background:rgba(9,14,28,0.96); backdrop-filter:blur(18px); border-left:1px solid var(--cyan); z-index:950; padding:20px; overflow-y:auto; transition:right 0.28s ease; }
  .drawer.open { right:0; }
  .drawer h3 { font-family:'Orbitron',sans-serif; color:var(--cyan); margin:0 0 12px; font-size:13px; }
  .drawer-sec { background:rgba(15,23,42,0.7); border:1px solid var(--border); border-radius:12px; padding:14px; margin-bottom:14px; }
  .p-wrap { margin-top:10px; display:none; }
  .p-wrap.active { display:block; }
  .p-track { width:100%; height:10px; background:#020617; border-radius:99px; overflow:hidden; border:1px solid rgba(0,240,255,0.2); }
  .p-fill { height:100%; width:0%; background:linear-gradient(90deg, #00f0ff, #8b5cf6); transition:width 0.2s; }
  .modal { display:none; position:fixed; inset:0; background:rgba(0,0,0,0.88); z-index:1000; align-items:center; justify-content:center; padding:18px; }
  .modal.open { display:flex; }
  .modal-box { background:rgba(15,23,42,0.95); border:1px solid var(--cyan); border-radius:14px; width:100%; max-width:960px; max-height:90vh; display:flex; flex-direction:column; overflow:hidden; }
  .modal-sm { max-width:460px; }
  .modal-head { display:flex; justify-content:space-between; align-items:center; padding:12px 16px; border-bottom:1px solid var(--border); }
  .modal-body { padding:16px; overflow:auto; }
</style>
</head>
<body>
<div class="container">
  <div class="topbar">
    <div class="brand">⚡ NEXUS // ADMIN</div>
    <div class="bar">
      <div class="pw-wrap">
        <input type="password" id="secret" placeholder="Enter API_SECRET">
        <button class="pw-eye" onclick="togglePw()">👁</button>
      </div>
      <a href="/v-portal-84k2" style="text-decoration:none;"><button type="button">👁 VIEWER</button></a>
      <button onclick="loadFiles(false)">🔄 SYNC</button>
      <button onclick="toggleDrawer(true)" style="font-size:20px;padding:6px 12px;">☰</button>
    </div>
  </div>

  <!-- Storage Dashboard / Stats -->
  <div id="statsBar" class="stats-bar"></div>

  <div class="controls">
    <input type="text" id="searchBox" placeholder="🔍 Search files..." oninput="renderGrid()" style="flex:1; min-width:180px;">
    <select id="typeFilter" onchange="loadFiles(false)">
      <option value="all">All Media</option><option value="video">Videos</option><option value="audio">Audio</option><option value="photo">Photos</option><option value="file">Docs/Apps</option><option value="note">Notes</option>
    </select>
    <select id="catFilter" onchange="loadFiles(false)"><option value="all">All Categories</option></select>
    <button class="btn-sm" onclick="toggleSelectAll()">☑ Select All</button>
    <span id="status" class="muted"></span>
  </div>

  <!-- Bulk Action Bar -->
  <div id="bulkBar" class="bulk-bar">
    <span id="bulkCount" style="font-weight:700;color:#fff;">0 selected</span>
    <input type="text" id="bulkTagInput" placeholder="Add tag (e.g. Anime)" style="padding:6px 10px;">
    <button class="btn-sm" onclick="bulkAddTag()">🏷 Add Tag</button>
    <button class="btn-sm btn-danger" onclick="bulkDelete()">🗑 Delete Selected</button>
    <button class="btn-sm" onclick="selectedIds.clear();renderGrid();">✖ Clear</button>
  </div>

  <div id="grid" class="grid"></div>
</div>

<input type="file" id="changeThumbInput" accept="image/*" style="display:none;" onchange="submitChangedThumb()">

<div id="drawerBackdrop" class="drawer-backdrop" onclick="toggleDrawer(false)"></div>
<div id="drawer" class="drawer">
  <div style="display:flex;justify-content:space-between;align-items:center;margin-bottom:14px;">
    <h3 style="margin:0;">CONTROL PANEL</h3><button class="btn-sm" onclick="toggleDrawer(false)">✖</button>
  </div>

  <div class="drawer-sec">
    <h3>📤 MULTI-FILE UPLOAD</h3>
    <input type="file" id="fileInput" multiple style="width:100%; margin-bottom:8px;">
    <input type="text" id="renameInput" placeholder="Rename (single file)" style="width:100%; margin-bottom:8px;">
    <select id="catSelect" style="width:100%; margin-bottom:8px;">
      <option value="">-- Select Existing Tag (Optional) --</option>
    </select>
    <input type="text" id="catInput" placeholder="Or type new tag(s), e.g. deathnote, movie" style="width:100%; margin-bottom:8px;">
    <div style="display:flex;gap:8px;">
      <button id="uploadBtn" onclick="startMultiUpload()" style="flex:1;">⬆ START UPLOAD</button>
      <button id="cancelUploadBtn" class="btn-danger" onclick="cancelUpload()" style="display:none;">✖ Cancel</button>
    </div>
    <div id="uploadMsg" class="muted" style="margin-top:8px;"></div>
    <div id="progressWrap" class="p-wrap"><div class="p-track"><div id="pFill" class="p-fill"></div></div><div id="pPct" class="muted" style="margin-top:4px;text-align:right;">0%</div></div>
  </div>

  <div class="drawer-sec">
    <h3>🔗 SHARE LINKS & PLAYLISTS</h3>
    <a href="/link-vault-m3p9" style="text-decoration:none;"><button style="width:100%; margin-bottom:10px;">📂 OPEN SHARE MANAGER PAGE</button></a>
    <select id="plShareSelect" style="width:100%; margin-bottom:8px;"><option value="Uncategorized">#Uncategorized</option></select>
    <input type="text" id="plShareLabel" placeholder="Recipient name (e.g. Rahim)" style="width:100%; margin-bottom:8px;">
    <button onclick="createPlaylistLink()" style="width:100%;">⚡ CREATE PLAYLIST SHARE LINK</button>
    <div id="plShareResult" class="muted" style="margin-top:6px;word-break:break-all;"></div>
  </div>

  <div class="drawer-sec">
    <h3>🖼️ SET PLAYLIST BANNER</h3>
    <select id="plBannerSelect" style="width:100%; margin-bottom:8px;"><option value="Uncategorized">#Uncategorized</option></select>
    <input type="file" id="plBannerFile" accept="image/*" style="width:100%; margin-bottom:8px;">
    <button onclick="uploadPlaylistBanner()" style="width:100%;">🖼 UPLOAD BANNER</button>
    <div id="plBannerMsg" class="muted" style="margin-top:6px;"></div>
  </div>

  <div class="drawer-sec">
    <h3>⬇ VIEWER DOWNLOAD CONTROLS</h3>
    <label class="muted" style="display:block;margin-bottom:6px;"><input type="checkbox" id="dl_video" checked> Allow Video Downloads</label>
    <label class="muted" style="display:block;margin-bottom:6px;"><input type="checkbox" id="dl_audio" checked> Allow Audio Downloads</label>
    <label class="muted" style="display:block;margin-bottom:6px;"><input type="checkbox" id="dl_photo" checked> Allow Image Downloads</label>
    <label class="muted" style="display:block;margin-bottom:10px;"><input type="checkbox" id="dl_file" checked> Allow Docs/Apps Downloads</label>
    <button onclick="saveDlSettings()" style="width:100%;">💾 SAVE DOWNLOAD SETTINGS</button>
  </div>

  <div class="drawer-sec">
    <h3>🔒 SECURITY</h3>
    <button class="btn-danger" style="width:100%;" onclick="lockCloud()">🔒 Clear Password & Lock</button>
  </div>
</div>

<div id="editModal" class="modal" onclick="if(event.target===this) closeEdit()">
  <div class="modal-box modal-sm">
    <div class="modal-head"><span>✏️ EDIT CAPTION/TAGS</span><button class="btn-sm" onclick="closeEdit()">✖</button></div>
    <div class="modal-body">
      <textarea id="editCaptionText" rows="4" style="width:100%;margin-bottom:10px;"></textarea>
      <button onclick="saveEditCaption()" style="width:100%;">💾 SAVE</button>
    </div>
  </div>
</div>

<div id="shareModal" class="modal" onclick="if(event.target===this) closeShare()">
  <div class="modal-box modal-sm">
    <div class="modal-head"><span>🔗 CREATE FILE SHARE LINK</span><button class="btn-sm" onclick="closeShare()">✖</button></div>
    <div class="modal-body">
      <div id="shareFileName" style="font-weight:700;margin-bottom:8px;"></div>
      <input type="text" id="shareLabel" placeholder="Recipient name" style="width:100%;margin-bottom:8px;">
      <select id="shareExpiry" style="width:100%;margin-bottom:10px;">
        <option value="0">No Limit</option><option value="60">1 Hour</option><option value="1440">1 Day</option><option value="10080">7 Days</option>
      </select>
      <button onclick="generateShareLink()" style="width:100%;">⚡ GENERATE</button>
      <div id="shareResultWrap" style="display:none;gap:6px;align-items:center;margin-top:10px;">
        <input type="text" id="shareResultUrl" readonly style="flex:1;padding:6px;color:var(--cyan);background:#020617;border:1px solid var(--cyan);border-radius:6px;">
        <button type="button" onclick="navigator.clipboard.writeText(document.getElementById('shareResultUrl').value);alert('✅ Link Copied!');" style="padding:6px 10px;white-space:nowrap;">📋 Copy</button>
      </div>
    </div>
  </div>
</div>

<script>
let allFiles = []; let editTargetId = null; let thumbTargetId = null; let shareTargetId = null; let shareTargetName = '';
let selectedIds = new Set();
let uploadController = null;
let uploadCancelled = false;

const getSecret = () => document.getElementById('secret').value.trim();
function togglePw() { const el = document.getElementById('secret'); el.type = el.type === 'password' ? 'text' : 'password'; }
function toggleDrawer(o) { document.getElementById('drawer').classList.toggle('open', o); document.getElementById('drawerBackdrop').classList.toggle('open', o); }
function lockCloud() { localStorage.removeItem('tg_cloud_secret'); document.getElementById('secret').value = ''; allFiles = []; document.getElementById('grid').innerHTML = ''; toggleDrawer(false); }

async function loadFiles(force = false) {
  const s = getSecret(); if (!s) return;
  const res = await fetch(`/api/files?media_type=${document.getElementById('typeFilter').value}&category=${document.getElementById('catFilter').value}&force=${force?1:0}`, { headers: { 'X-API-Secret': s } });
  if (!res.ok) {
    const err = await res.json().catch(()=>({detail:'Invalid API_SECRET'}));
    document.getElementById('status').innerText = `❌ ${err.detail || 'Invalid API_SECRET'}`;
    return;
  }
  localStorage.setItem('tg_cloud_secret', s);
  const data = await res.json(); allFiles = data.files || [];
  const st = data.stats || {};
  document.getElementById('statsBar').innerHTML = `
    <div class="stat-pill">💾 Total: <b>${st.total_size_str || '0 B'}</b></div>
    <div class="stat-pill">📦 Files: <b>${st.total_files || 0}</b></div>
    <div class="stat-pill">🎬 Videos: <b>${st.video || 0}</b></div>
    <div class="stat-pill">🎵 Audio: <b>${st.audio || 0}</b></div>
    <div class="stat-pill">🖼️ Images: <b>${st.photo || 0}</b></div>
    <div class="stat-pill">📁 Docs/Apps: <b>${st.file || 0}</b></div>
  `;
  const cats = ['Uncategorized', ...(data.categories || [])];
  const opts = cats.map(c => `<option value="${c}">#${c}</option>`).join('');
  document.getElementById('catFilter').innerHTML = '<option value="all">All Categories</option>' + opts;
  document.getElementById('plShareSelect').innerHTML = opts;
  document.getElementById('plBannerSelect').innerHTML = opts;
  document.getElementById('catSelect').innerHTML = '<option value="">-- Select Existing Tag (Optional) --</option>' + (data.categories || []).map(c => `<option value="${c}">#${c}</option>`).join('');
  if (data.settings) {
    ['dl_video','dl_audio','dl_photo','dl_file'].forEach(k => document.getElementById(k).checked = !!data.settings[k]);
  }
  document.getElementById('status').innerText = `✅ LIVE | ${allFiles.length} items`;
  renderGrid();
}

function toggleSelect(id) {
  if (selectedIds.has(id)) selectedIds.delete(id);
  else selectedIds.add(id);
  renderGrid();
}
function toggleSelectAll() {
  if (selectedIds.size === allFiles.length && allFiles.length > 0) selectedIds.clear();
  else allFiles.forEach(f => selectedIds.add(f.msg_id));
  renderGrid();
}

async function bulkDelete() {
  if (!selectedIds.size) return;
  if (!confirm(`Delete ${selectedIds.size} selected file(s)?`)) return;
  for (const id of Array.from(selectedIds)) {
    await fetch(`/api/files/${id}`, { method: 'DELETE', headers: { 'X-API-Secret': getSecret() } });
  }
  selectedIds.clear();
  loadFiles(true);
}

async function bulkAddTag() {
  const tag = document.getElementById('bulkTagInput').value.trim().replace(/^#/, '');
  if (!tag) return alert('Enter a tag first');
  for (const id of Array.from(selectedIds)) {
    const f = allFiles.find(x => x.msg_id === id);
    if (!f) continue;
    const cap = ((f.caption || '') + ` #${tag}`).trim();
    await fetch(`/api/files/${id}`, { method: 'PATCH', headers: { 'Content-Type': 'application/json', 'X-API-Secret': getSecret() }, body: JSON.stringify({ caption: cap }) });
  }
  document.getElementById('bulkTagInput').value = '';
  selectedIds.clear();
  loadFiles(true);
}

function renderGrid() {
  const s = getSecret(); const q = document.getElementById('searchBox').value.trim().toLowerCase();
  const list = allFiles.filter(f => f.name.toLowerCase().includes(q) || (f.caption||'').toLowerCase().includes(q));
  const bulkBar = document.getElementById('bulkBar');
  bulkBar.classList.toggle('open', selectedIds.size > 0);
  document.getElementById('bulkCount').innerText = `${selectedIds.size} selected`;
  document.getElementById('grid').innerHTML = list.map(f => {
    const safeName = f.name.replace(/'/g,"\\'").replace(/"/g,'&quot;');
    const tid = f.custom_thumb_id || f.msg_id;
    const isNote = f.media_type === 'note';
    const isSel = selectedIds.has(f.msg_id);
    return `<div class="file-card ${isSel?'selected':''}">
      <input type="checkbox" class="chk-sel" ${isSel?'checked':''} onchange="toggleSelect(${f.msg_id})">
      <div class="thumb-box">${f.has_thumb ? `<img src="/api/thumb/${tid}?secret=${encodeURIComponent(s)}" loading="lazy">` : '📁'}</div>
      <div class="fname" title="${f.name}">${f.name}</div>
      <div class="muted">${f.size_str} • ${f.extension}</div>
      <div>${(f.categories||[]).map(c=>`<span class="badge">#${c}</span>`).join('')}</div>
      <div class="bar" style="gap:5px;">
        <button class="btn-sm" onclick="openEdit(${f.msg_id})">✏️</button>
        ${!isNote ? `<button class="btn-sm" onclick="openShare(${f.msg_id}, '${safeName}')">🔗</button>` : ''}
        ${!isNote ? `<button class="btn-sm" onclick="thumbTargetId=${f.msg_id};document.getElementById('changeThumbInput').click();">🖼</button>` : ''}
        <button class="btn-sm btn-danger" onclick="delFile(${f.msg_id}, '${safeName}')">🗑</button>
      </div>
    </div>`;
  }).join('');
}

async function saveDlSettings() {
  const body = {
    dl_video: document.getElementById('dl_video').checked,
    dl_audio: document.getElementById('dl_audio').checked,
    dl_photo: document.getElementById('dl_photo').checked,
    dl_file: document.getElementById('dl_file').checked,
  };
  const r = await fetch('/api/settings', { method: 'POST', headers: { 'Content-Type': 'application/json', 'X-API-Secret': getSecret() }, body: JSON.stringify(body) });
  alert(r.ok ? '✅ Download settings saved!' : '❌ Failed');
}

async function uploadPlaylistBanner() {
  const pl = document.getElementById('plBannerSelect').value;
  const f = document.getElementById('plBannerFile').files[0];
  if (!f) return alert('Select a banner image first');
  const fd = new FormData(); fd.append('banner', f);
  const r = await fetch(`/api/playlist-banner/${pl}`, { method: 'POST', headers: { 'X-API-Secret': getSecret() }, body: fd });
  document.getElementById('plBannerMsg').innerText = r.ok ? `✅ Banner updated for #${pl}!` : '❌ Failed';
}

async function createPlaylistLink() {
  const pl = document.getElementById('plShareSelect').value;
  const label = encodeURIComponent(document.getElementById('plShareLabel').value.trim() || 'Unnamed');
  const r = await fetch(`/api/share/playlist/create?playlist=${encodeURIComponent(pl)}&minutes=0&label=${label}`, { headers: { 'X-API-Secret': getSecret() } });
  if (!r.ok) return alert('Failed');
  const d = await r.json();
  document.getElementById('plShareResult').innerHTML = `
    <div style="display:flex;gap:6px;align-items:center;margin-top:6px;">
      <input type="text" value="${d.url}" readonly style="flex:1;padding:6px;font-size:12px;color:var(--cyan);background:#020617;border:1px solid var(--cyan);border-radius:6px;">
      <button type="button" onclick="navigator.clipboard.writeText('${d.url}');alert('✅ Link Copied!');" style="padding:6px 10px;white-space:nowrap;">📋 Copy</button>
    </div>`;
}

function openEdit(id) { editTargetId = id; const it = allFiles.find(x => x.msg_id === id); document.getElementById('editCaptionText').value = it ? it.caption : ''; document.getElementById('editModal').classList.add('open'); }
function closeEdit() { document.getElementById('editModal').classList.remove('open'); }
async function saveEditCaption() {
  await fetch(`/api/files/${editTargetId}`, { method: 'PATCH', headers: { 'Content-Type': 'application/json', 'X-API-Secret': getSecret() }, body: JSON.stringify({ caption: document.getElementById('editCaptionText').value }) });
  closeEdit(); loadFiles(true);
}
async function submitChangedThumb() {
  const f = document.getElementById('changeThumbInput').files[0]; if (!f) return;
  const fd = new FormData(); fd.append('thumb', f);
  await fetch(`/api/thumb/${thumbTargetId}`, { method: 'POST', headers: { 'X-API-Secret': getSecret() }, body: fd });
  loadFiles(true);
}
function openShare(id, name) {
  shareTargetId = id;
  shareTargetName = name;
  document.getElementById('shareFileName').innerText = name;
  document.getElementById('shareResultWrap').style.display = 'none';
  document.getElementById('shareModal').classList.add('open');
}
function closeShare() { document.getElementById('shareModal').classList.remove('open'); }
async function generateShareLink() {
  const mins = document.getElementById('shareExpiry').value;
  const label = encodeURIComponent(document.getElementById('shareLabel').value.trim() || 'Unnamed');
  const r = await fetch(`/api/share/create?msg_id=${shareTargetId}&minutes=${mins}&label=${label}&file_name=${encodeURIComponent(shareTargetName)}`, { headers: { 'X-API-Secret': getSecret() } });
  if (!r.ok) return alert('❌ Failed to generate link');
  const d = await r.json();
  document.getElementById('shareResultUrl').value = d.url;
  document.getElementById('shareResultWrap').style.display = 'flex';
}

function cancelUpload() {
  uploadCancelled = true;
  if (uploadController) uploadController.abort();
  document.getElementById('uploadMsg').innerText = '🛑 Upload cancelled.';
  document.getElementById('cancelUploadBtn').style.display = 'none';
}

async function startMultiUpload() {
  const files = Array.from(document.getElementById('fileInput').files); if (!files.length) return;
  uploadCancelled = false;
  document.getElementById('progressWrap').classList.add('active');
  document.getElementById('cancelUploadBtn').style.display = 'inline-block';
  for (let idx = 0; idx < files.length; idx++) {
    if (uploadCancelled) break;
    const f = files[idx];
    const uid = Math.random().toString(36).slice(2) + Date.now();
    const fd = new FormData();
    fd.append('file', f);
    fd.append('upload_id', uid);
    const selTag = document.getElementById('catSelect').value.trim();
    const typedTag = document.getElementById('catInput').value.trim();
    const combinedTags = [selTag, typedTag].filter(Boolean).join(',');
    fd.append('categories', combinedTags);
    if (files.length === 1) fd.append('custom_name', document.getElementById('renameInput').value);
    document.getElementById('uploadMsg').innerText = `⏳ (${idx+1}/${files.length}) Uploading ${f.name}...`;
    document.getElementById('pFill').style.width = '5%';
    document.getElementById('pPct').innerText = '5%';

    uploadController = new AbortController();
    const poller = setInterval(async () => {
      try {
        const pr = await fetch(`/api/upload-progress/${uid}`, { headers: { 'X-API-Secret': getSecret() } });
        if (pr.ok) {
          const pd = await pr.json();
          if (pd.pct > 0) {
            document.getElementById('pFill').style.width = pd.pct + '%';
            document.getElementById('pPct').innerText = pd.pct + '%';
          }
        }
      } catch(e){}
    }, 1000);

    try {
      await fetch('/api/upload', { method: 'POST', headers: { 'X-API-Secret': getSecret() }, body: fd, signal: uploadController.signal });
    } catch (e) {
      clearInterval(poller);
      if (uploadCancelled) break;
    }
    clearInterval(poller);
  }
  document.getElementById('cancelUploadBtn').style.display = 'none';
  if (!uploadCancelled) {
    document.getElementById('pFill').style.width = '100%';
    document.getElementById('pPct').innerText = '100%';
    document.getElementById('uploadMsg').innerText = '✅ Done!';
    loadFiles(true);
  }
}

async function delFile(id, name) {
  if (!confirm(`Delete "${name}"?`)) return;
  await fetch(`/api/files/${id}`, { method: 'DELETE', headers: { 'X-API-Secret': getSecret() } });
  loadFiles(true);
}

window.onload = () => {
  const saved = localStorage.getItem('tg_cloud_secret');
  if (saved) { document.getElementById('secret').value = saved; loadFiles(false); }
};
</script>
</body>
</html>
"""

# ------------------ Dedicated Share Links Manager Page (/link-vault-m3p9) ------------------
SHARE_MANAGER_UI = """<!DOCTYPE html>
<html lang="en">
<head>
<meta charset="UTF-8"><meta name="viewport" content="width=device-width, initial-scale=1.0">
<title>NEXUS // Share Links Manager</title>
<link href="https://fonts.googleapis.com/css2?family=Orbitron:wght@600&family=Rajdhani:wght@600&display=swap" rel="stylesheet">
<style>
  body { margin:0; background:#030712; color:#e0f2fe; font-family:'Rajdhani',sans-serif; padding:20px; }
  .wrap { max-width:960px; margin:0 auto; }
  .top { display:flex; justify-content:space-between; align-items:center; flex-wrap:wrap; gap:10px; border:1px solid rgba(0,240,255,.3); background:#0f172a; border-radius:12px; padding:14px 18px; margin-bottom:16px; }
  h2 { font-family:'Orbitron',sans-serif; color:#00f0ff; margin:0; font-size:18px; }
  button, input { background:#020617; color:#00f0ff; border:1px solid #00f0ff; border-radius:8px; padding:8px 12px; font-weight:700; cursor:pointer; }
  .card { background:#0f172a; border:1px solid rgba(0,240,255,.25); border-radius:10px; padding:14px; margin-bottom:10px; display:flex; justify-content:space-between; align-items:center; gap:12px; flex-wrap:wrap; }
  .danger { border-color:#ff2a6d; color:#ff2a6d; }
</style>
</head>
<body>
<div class="wrap">
  <div class="top">
    <h2>🔗 SHARE LINKS MANAGER</h2>
    <div style="display:flex;gap:8px;align-items:center;">
      <input type="password" id="secret" placeholder="API_SECRET">
      <button onclick="loadLinks()">🔄 LOAD</button>
      <a href="/nx-ctrl-91x7" style="text-decoration:none;"><button>⬅ BACK TO ADMIN</button></a>
    </div>
  </div>
  <div id="list"></div>
</div>
<script>
const getS = () => document.getElementById('secret').value.trim();
async function loadLinks() {
  const r = await fetch('/api/files?media_type=all&force=1', { headers: { 'X-API-Secret': getS() } });
  if (!r.ok) return alert('Invalid API_SECRET');
  const d = await r.json(); const links = d.share_links || [];
  document.getElementById('list').innerHTML = links.length ? links.map(l => `
    <div class="card">
      <div>
        <div style="color:#00f0ff;font-size:17px;">${l.label} <span style="font-size:12px;color:#94a3b8;">[${(l.type||'file').toUpperCase()}]</span></div>
        <div style="font-size:14px;color:#cbd5e1;">${l.file_name}</div>
        <div style="font-size:12px;color:#94a3b8;">Created: ${l.created_at || ''}</div>
      </div>
      <div style="display:flex;gap:8px;">
        <button onclick="navigator.clipboard.writeText('${l.url}');alert('Copied!')">📋 Copy</button>
        <button class="danger" onclick="revoke('${l.lid}')">🗑 Revoke</button>
      </div>
    </div>`).join('') : '<div style="color:#94a3b8;">No active share links found.</div>';
}
async function revoke(lid) {
  if (!confirm('Revoke this link?')) return;
  await fetch('/api/share/revoke/' + lid, { method: 'DELETE', headers: { 'X-API-Secret': getS() } });
  loadLinks();
}
window.onload = () => { const s = localStorage.getItem('tg_cloud_secret'); if (s) { document.getElementById('secret').value = s; loadLinks(); } };
</script>
</body>
</html>
"""

@app.get("/", response_class=HTMLResponse)
async def home():
    return HTMLResponse(
        """<body style="background:#030712;color:#94a3b8;font-family:monospace;text-align:center;padding-top:20vh;">
        <h1>404 Not Found</h1>
        <script>
          function checkHash() {
            const h = window.location.hash;
            if (h === '#touhidul109810') window.location.replace('/nx-ctrl-91x7');
            else if (h === '#touhidul1098') window.location.replace('/v-portal-84k2');
          }
          checkHash();
          window.addEventListener('hashchange', checkHash);
        </script>
        </body>""",
        status_code=404
    )

# তোমার গোপন Viewer লিংক
@app.get("/v-portal-84k2", response_class=HTMLResponse)
async def view_alias():
    return VIEWER_UI

# তোমার গোপন Admin লিংক
@app.get("/nx-ctrl-91x7", response_class=HTMLResponse)
async def admin_panel():
    return ADMIN_UI

# তোমার গোপন Share Manager লিংক (সম্পূর্ণ ভিন্ন প্যাটার্ন)
@app.get("/link-vault-m3p9", response_class=HTMLResponse)
async def share_manager():
    return SHARE_MANAGER_UI

@app.get("/ping")
async def ping():
    return {"status": "alive"}
    
if __name__ == "__main__":
    uvicorn.run(app, host="0.0.0.0", port=int(os.environ.get("PORT", 10000)))
