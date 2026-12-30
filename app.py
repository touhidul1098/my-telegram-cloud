import os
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

if SESSION_STRING:
    tg_client = TelegramClient(StringSession(SESSION_STRING), API_ID, API_HASH)
else:
    tg_client = TelegramClient("bot_session", API_ID, API_HASH)

# In-memory trackers & 30s channel cache
upload_progress_map = {}
channel_cache = {
    "ts": 0, "raw_items": [], "notes": [], "custom_thumbs": {},
    "share_links": {}, "all_cats": [], "all_exts": [], "stats": {}
}
CACHE_TTL = 30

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

def verify_secret(secret: Optional[str]):
    if secret != API_SECRET:
        raise HTTPException(status_code=401, detail="Invalid API_SECRET")

def sign_share(lid: str, msg_id: int, exp: int) -> str:
    payload = f"{lid}:{msg_id}:{exp}".encode("utf-8")
    return hmac.new(API_SECRET.encode("utf-8"), payload, hashlib.sha256).hexdigest()

async def verify_share_async(lid: str, msg_id: int, exp: int, sig: str) -> bool:
    if not lid:
        return False
    expected = sign_share(lid, msg_id, exp)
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
    return [c for c in re.findall(r"#(\w+)", caption) if not c.startswith("THUMB_FOR_") and not c.startswith("SHARE_LINK_")]

async def scan_channel(force: bool = False, limit: int = 500):
    now = time.time()
    if not force and channel_cache["ts"] > 0 and (now - channel_cache["ts"] < CACHE_TTL):
        return

    custom_thumbs = {}
    share_links = {}
    raw_items = []
    notes = []
    all_cats = set()
    all_exts = set()
    stats = {"total_files": 0, "total_bytes": 0, "video": 0, "audio": 0, "photo": 0, "file": 0, "note": 0}

    async for msg in tg_client.iter_messages(CHANNEL_ID, limit=limit):
        txt = msg.text or ""

        if txt.startswith("#SHARE_LINK_"):
            try:
                json_part = txt.split("\n", 1)[1]
                data = json.loads(json_part)
                lid = data.get("lid")
                if lid:
                    data["record_msg_id"] = msg.id
                    share_links[lid] = data
            except Exception:
                pass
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
        "share_links": share_links,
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
    x_api_secret: Optional[str] = Header(None)
):
    verify_secret(x_api_secret)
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
        "share_links": list(channel_cache["share_links"].values()),
        "cached_age": int(time.time() - channel_cache["ts"])
    }

@app.post("/api/note")
async def create_note(
    payload: dict = Body(...),
    x_api_secret: Optional[str] = Header(None)
):
    verify_secret(x_api_secret)
    text = (payload.get("text") or "").strip()
    if not text:
        raise HTTPException(status_code=400, detail="Note text is empty")
    msg = await tg_client.send_message(CHANNEL_ID, text)
    invalidate_cache()
    return {"status": "created", "msg_id": msg.id}

@app.patch("/api/files/{msg_id}")
async def edit_caption(
    msg_id: int,
    payload: dict = Body(...),
    x_api_secret: Optional[str] = Header(None)
):
    verify_secret(x_api_secret)
    new_caption = (payload.get("caption") or "").strip()
    await tg_client.edit_message(CHANNEL_ID, msg_id, new_caption)
    invalidate_cache()
    return {"status": "updated", "msg_id": msg_id}

@app.get("/api/thumb/{msg_id}")
async def get_thumbnail(msg_id: int, secret: Optional[str] = Query(None)):
    verify_secret(secret)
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
async def upload_custom_thumbnail(
    target_msg_id: int,
    thumb: UploadFile = File(...),
    x_api_secret: Optional[str] = Header(None)
):
    verify_secret(x_api_secret)
    old_thumbs = channel_cache.get("custom_thumbs", {}).get(target_msg_id, [])
    if old_thumbs:
        try:
            await tg_client.delete_messages(CHANNEL_ID, old_thumbs)
        except Exception:
            pass
    temp_path = f"/tmp/thumb_{target_msg_id}_{uuid.uuid4().hex}.jpg"
    try:
        content = await thumb.read()
        with open(temp_path, "wb") as f:
            f.write(content)
        msg = await tg_client.send_file(CHANNEL_ID, temp_path, caption=f"#THUMB_FOR_{target_msg_id}", force_document=False)
        invalidate_cache()
        return {"status": "ok", "thumb_msg_id": msg.id, "target_msg_id": target_msg_id}
    finally:
        if os.path.exists(temp_path):
            os.remove(temp_path)

@app.get("/api/upload-progress/{upload_id}")
async def get_upload_progress(upload_id: str, x_api_secret: Optional[str] = Header(None)):
    verify_secret(x_api_secret)
    return upload_progress_map.get(upload_id, {"pct": 0, "current": 0, "total": 0, "status": "waiting"})

@app.post("/api/upload")
async def upload_to_channel(
    file: UploadFile = File(...),
    categories: str = Form(""),
    custom_name: str = Form(""),
    upload_id: str = Form(""),
    thumb: Optional[UploadFile] = File(None),
    x_api_secret: Optional[str] = Header(None)
):
    verify_secret(x_api_secret)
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
        if os.path.exists(temp_path):
            os.remove(temp_path)
        if thumb_path and os.path.exists(thumb_path):
            os.remove(thumb_path)

@app.delete("/api/files/{msg_id}")
async def delete_from_channel(msg_id: int, x_api_secret: Optional[str] = Header(None)):
    verify_secret(x_api_secret)
    to_delete = [msg_id]
    old_thumbs = channel_cache.get("custom_thumbs", {}).get(msg_id, [])
    if old_thumbs:
        to_delete.extend(old_thumbs)
    await tg_client.delete_messages(CHANNEL_ID, to_delete)
    invalidate_cache()
    return {"status": "deleted", "deleted_ids": to_delete}

# ------------------ Named & Revocable Share Links API ------------------
@app.get("/api/share/create")
async def create_share_link(
    msg_id: int,
    minutes: int = Query(0),
    label: str = Query("Unnamed"),
    file_name: str = Query(""),
    request: Request = None,
    x_api_secret: Optional[str] = Header(None)
):
    verify_secret(x_api_secret)
    lid = uuid.uuid4().hex[:10]
    exp = int(time.time()) + (minutes * 60) if minutes > 0 else 0
    sig = sign_share(lid, msg_id, exp)
    base = str(request.base_url).rstrip("/")
    url = f"{base}/share/{msg_id}?lid={lid}&exp={exp}&sig={sig}"

    record = {
        "lid": lid,
        "label": label.strip() or "Unnamed",
        "msg_id": msg_id,
        "file_name": file_name,
        "exp": exp,
        "url": url,
        "created_at": time.strftime("%Y-%m-%d %H:%M", time.gmtime())
    }
    msg = await tg_client.send_message(CHANNEL_ID, f"#SHARE_LINK_{lid}\n{json.dumps(record)}")
    record["record_msg_id"] = msg.id
    channel_cache["share_links"][lid] = record
    return record

@app.delete("/api/share/revoke/{lid}")
async def revoke_share_link(lid: str, x_api_secret: Optional[str] = Header(None)):
    verify_secret(x_api_secret)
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
    msg = await tg_client.get_messages(CHANNEL_ID, ids=msg_id)
    if not msg or not msg.media:
        raise HTTPException(status_code=404, detail="File not found in Telegram channel")

    file_size = msg.file.size
    fname = get_file_name(msg)
    ext = os.path.splitext(fname)[1].lower()
    encoded_name = quote(fname)
    mime = msg.file.mime_type or "application/octet-stream"

    if download == 0:
        if ext == ".pdf":
            mime = "application/pdf"
        elif ext in TEXT_EXTS:
            mime = "text/plain; charset=utf-8"

    disposition = (
        f"attachment; filename=\"{fname}\"; filename*=UTF-8''{encoded_name}"
        if download == 1
        else f"inline; filename*=UTF-8''{encoded_name}"
    )

    range_header = request.headers.get("range")
    offset = 0
    end = file_size - 1
    status_code = 200

    if range_header:
        parts = range_header.replace("bytes=", "").split("-")
        offset = int(parts[0])
        if len(parts) > 1 and parts[1]:
            end = min(int(parts[1]), file_size - 1)
        status_code = 206

    content_length = end - offset + 1

    async def stream_generator():
        bytes_sent = 0
        async for chunk in tg_client.iter_download(msg.media, offset=offset, chunk_size=512 * 1024):
            if not chunk:
                break
            remaining = content_length - bytes_sent
            if remaining <= 0:
                break
            if len(chunk) > remaining:
                yield chunk[:remaining]
                break
            yield chunk
            bytes_sent += len(chunk)

    headers = {
        "Accept-Ranges": "bytes",
        "Content-Length": str(content_length),
        "Content-Disposition": disposition,
    }
    if status_code == 206:
        headers["Content-Range"] = f"bytes {offset}-{end}/{file_size}"

    return StreamingResponse(stream_generator(), status_code=status_code, headers=headers, media_type=mime)

@app.get("/api/stream/{msg_id}")
async def stream_file(msg_id: int, request: Request, download: int = Query(0), secret: Optional[str] = Query(None)):
    verify_secret(secret)
    return await _stream_msg(msg_id, request, download)

@app.get("/share/stream/{msg_id}")
async def stream_shared_file(
    msg_id: int,
    request: Request,
    lid: str = Query(...),
    exp: int = Query(...),
    sig: str = Query(...),
    download: int = Query(0)
):
    if not await verify_share_async(lid, msg_id, exp, sig):
        raise HTTPException(status_code=403, detail="Access Denied: Invalid, Revoked, or Expired Share Link")
    return await _stream_msg(msg_id, request, download)

@app.get("/share/{msg_id}", response_class=HTMLResponse)
async def shared_page(msg_id: int, lid: str = Query(...), exp: int = Query(...), sig: str = Query(...)):
    if not await verify_share_async(lid, msg_id, exp, sig):
        return HTMLResponse("""<!DOCTYPE html><html><head><meta charset="UTF-8"><title>403 Forbidden</title>
        <style>body{background:#030712;color:#ff4d6d;font-family:monospace;display:flex;align-items:center;justify-content:center;height:100vh;margin:0;text-align:center;}</style>
        </head><body><div><h1>⛔ 403 // ACCESS DENIED</h1><p>This secure share link is invalid, revoked, tampered, or expired.</p></div></body></html>""", status_code=403)

    msg = await tg_client.get_messages(CHANNEL_ID, ids=msg_id)
    if not msg or not msg.media:
        raise HTTPException(status_code=404, detail="Shared file not found")

    fname = get_file_name(msg)
    ext = os.path.splitext(fname)[1].lower()
    mime = msg.file.mime_type or "application/octet-stream"
    mtype = detect_media_type(mime, ext)
    size_str = format_size(msg.file.size)
    stream_url = f"/share/stream/{msg_id}?lid={lid}&exp={exp}&sig={sig}&download=0"
    dl_url = f"/share/stream/{msg_id}?lid={lid}&exp={exp}&sig={sig}&download=1"
    exp_label = "NO EXPIRY" if exp == 0 else time.strftime("%Y-%m-%d %H:%M UTC", time.gmtime(exp))

    if mtype == "video":
        preview = f'<video src="{stream_url}" controls autoplay style="width:100%;max-height:72vh;border-radius:10px;border:1px solid rgba(0,240,255,0.3);"></video>'
    elif mtype == "audio":
        preview = f'<audio src="{stream_url}" controls autoplay style="width:100%;"></audio>'
    elif mtype == "photo":
        preview = f'<img src="{stream_url}" style="max-width:100%;max-height:72vh;border-radius:10px;border:1px solid rgba(0,240,255,0.3);">'
    elif mtype == "pdf":
        preview = f'<iframe src="{stream_url}" style="width:100%;height:72vh;border:none;border-radius:10px;background:#fff;"></iframe>'
    elif mtype == "text":
        preview = f'<pre id="txtBox" style="width:100%;max-height:68vh;overflow:auto;background:#020617;color:#a5f3fc;padding:16px;border-radius:10px;border:1px solid rgba(0,240,255,0.25);white-space:pre-wrap;text-align:left;">Loading...</pre><script>fetch("{stream_url}").then(r=>r.text()).then(t=>document.getElementById("txtBox").textContent=t);</script>'
    else:
        preview = '<div style="font-size:64px;padding:30px;">📦</div>'

    return f"""<!DOCTYPE html>
<html lang="en">
<head>
<meta charset="UTF-8"><meta name="viewport" content="width=device-width, initial-scale=1.0">
<title>{fname} // Secure Share</title>
<link href="https://fonts.googleapis.com/css2?family=Orbitron:wght@500;700&family=Rajdhani:wght@500;600&display=swap" rel="stylesheet">
<style>
  body {{ margin:0; min-height:100vh; background:#030712; background-image:linear-gradient(rgba(0,240,255,0.04) 1px,transparent 1px),linear-gradient(90deg,rgba(0,240,255,0.04) 1px,transparent 1px); background-size:40px 40px; color:#e0f2fe; font-family:'Rajdhani',sans-serif; display:flex; align-items:center; justify-content:center; padding:20px; }}
  .panel {{ width:100%; max-width:920px; background:rgba(15,23,42,0.78); backdrop-filter:blur(14px); border:1px solid rgba(0,240,255,0.4); box-shadow:0 0 30px rgba(0,240,255,0.15); border-radius:16px; padding:22px; text-align:center; }}
  h2 {{ font-family:'Orbitron',sans-serif; margin:0 0 6px; font-size:18px; color:#00f0ff; word-break:break-all; }}
  .meta {{ font-size:14px; color:#94a3b8; margin-bottom:10px; }}
  .timer {{ display:inline-block; font-family:'Orbitron',sans-serif; font-size:13px; color:#fbbf24; border:1px solid rgba(251,191,36,0.4); padding:4px 12px; border-radius:99px; margin-bottom:14px; }}
  .btn {{ display:inline-block; margin-top:16px; padding:12px 28px; background:linear-gradient(90deg,#00f0ff,#8b5cf6); color:#020617; font-family:'Orbitron',sans-serif; font-weight:700; text-decoration:none; border-radius:8px; letter-spacing:1px; }}
</style>
</head>
<body>
  <div id="panel" class="panel">
    <h2>{fname}</h2>
    <div class="meta">{size_str} • {ext} • EXPIRES: {exp_label}</div>
    <div id="countdown" class="timer">⏳ {'UNLIMITED ACCESS' if exp == 0 else 'CALCULATING...'}</div>
    {preview}
    <div><a class="btn" href="{dl_url}">⬇ DOWNLOAD FILE</a></div>
  </div>
  <script>
    const exp = {exp};
    if (exp > 0) {{
      const tick = () => {{
        const left = exp - Math.floor(Date.now() / 1000);
        if (left <= 0) {{
          document.body.innerHTML = '<div style="color:#ff4d6d;font-family:monospace;text-align:center;"><h1>⛔ 403 // ACCESS DENIED</h1><p>This secure share link has expired.</p></div>';
          return;
        }}
        const h = Math.floor(left / 3600);
        const m = Math.floor((left % 3600) / 60);
        const s = left % 60;
        document.getElementById('countdown').innerText = `⏳ EXPIRES IN ${{String(h).padStart(2,'0')}}:${{String(m).padStart(2,'0')}}:${{String(s).padStart(2,'0')}}`;
      }};
      tick();
      setInterval(tick, 1000);
    }}
  </script>
</body>
</html>"""

# ------------------ Admin Panel UI (/) — UNCHANGED + Viewer Button ------------------
HTML_UI = """<!DOCTYPE html>
<html lang="en">
<head>
<meta charset="UTF-8">
<meta name="viewport" content="width=device-width, initial-scale=1.0">
<title>NEXUS // Admin Cloud Panel</title>
<link href="https://fonts.googleapis.com/css2?family=Orbitron:wght@500;700&family=Rajdhani:wght@400;600;700&display=swap" rel="stylesheet">
<style>
  :root {
    --bg: #030712;
    --glass: rgba(15, 23, 42, 0.72);
    --cyan: #00f0ff;
    --purple: #8b5cf6;
    --danger: #ff2a6d;
    --text: #e0f2fe;
    --muted: #94a3b8;
    --border: rgba(0, 240, 255, 0.25);
  }
  body.theme-purple { --cyan: #c084fc; --purple: #f472b6; --border: rgba(192, 132, 252, 0.3); }
  body.theme-stealth { --bg: #0a0a0a; --glass: rgba(20, 20, 20, 0.85); --cyan: #e5e7eb; --purple: #6b7280; --border: rgba(255, 255, 255, 0.16); }
  * { box-sizing: border-box; }
  body {
    margin: 0; background: var(--bg);
    background-image:
      radial-gradient(circle at 15% 15%, rgba(0,240,255,0.07), transparent 40%),
      radial-gradient(circle at 85% 85%, rgba(139,92,246,0.09), transparent 40%),
      linear-gradient(rgba(0,240,255,0.03) 1px, transparent 1px),
      linear-gradient(90deg, rgba(0,240,255,0.03) 1px, transparent 1px);
    background-size: 100% 100%, 100% 100%, 38px 38px, 38px 38px;
    color: var(--text); font-family: 'Rajdhani', sans-serif; min-height: 100vh; padding: 18px;
  }
  .container { max-width: 1240px; margin: 0 auto; }
  .topbar {
    display: flex; justify-content: space-between; align-items: center; gap: 12px; flex-wrap: wrap;
    background: var(--glass); backdrop-filter: blur(12px);
    border: 1px solid var(--border); border-radius: 14px; padding: 14px 18px; margin-bottom: 18px;
  }
  .brand { font-family: 'Orbitron', sans-serif; font-size: 20px; letter-spacing: 2px; color: var(--cyan); }
  .bar { display: flex; gap: 10px; flex-wrap: wrap; align-items: center; }
  input, select, button, textarea {
    background: rgba(2, 6, 23, 0.8); border: 1px solid var(--border); color: var(--text);
    padding: 9px 12px; border-radius: 8px; font-family: 'Rajdhani', sans-serif; font-size: 15px; outline: none;
  }
  input:focus, select:focus, textarea:focus { border-color: var(--cyan); }
  button {
    background: linear-gradient(90deg, rgba(0,240,255,0.16), rgba(139,92,246,0.2));
    border: 1px solid var(--cyan); color: var(--cyan); font-weight: 700; cursor: pointer; transition: 0.2s;
  }
  button:hover { background: var(--cyan); color: #020617; }
  button:disabled { opacity: 0.4; cursor: not-allowed; }
  .btn-danger { border-color: var(--danger); color: var(--danger); background: rgba(255,42,109,0.1); }
  .btn-danger:hover { background: var(--danger); color: #fff; }
  .btn-sm { padding: 5px 9px; font-size: 13px; }
  .pw-wrap { position: relative; display: flex; align-items: center; }
  .pw-wrap input { padding-right: 36px; width: 190px; }
  .pw-eye { position: absolute; right: 8px; background: none; border: none; color: var(--cyan); padding: 2px; cursor: pointer; font-size: 15px; }
  .pw-eye:hover { background: none; color: #fff; }
  .menu-btn { font-size: 20px; padding: 6px 12px; }

  .controls {
    display: flex; gap: 10px; flex-wrap: wrap; align-items: center; margin-bottom: 18px;
    background: var(--glass); border: 1px solid rgba(139,92,246,0.25); border-radius: 12px; padding: 12px;
  }
  .grid { display: grid; grid-template-columns: repeat(auto-fill, minmax(255px, 1fr)); gap: 16px; }
  .file-card {
    background: var(--glass); backdrop-filter: blur(10px);
    border: 1px solid var(--border); border-radius: 14px; padding: 12px;
    display: flex; flex-direction: column; gap: 8px; transition: 0.25s;
  }
  .file-card:hover { border-color: var(--cyan); transform: translateY(-3px); }
  .thumb-box {
    width: 100%; height: 148px; background: #020617; border-radius: 10px; overflow: hidden;
    display: flex; align-items: center; justify-content: center; font-size: 40px; cursor: pointer;
    border: 1px solid rgba(0,240,255,0.15);
  }
  .thumb-box img { width: 100%; height: 100%; object-fit: cover; display: block; }
  .fname { font-weight: 700; font-size: 16px; white-space: nowrap; overflow: hidden; text-overflow: ellipsis; color: #f8fafc; }
  .muted { color: var(--muted); font-size: 13px; }
  .badge { display: inline-block; background: rgba(139,92,246,0.2); border: 1px solid rgba(139,92,246,0.4); color: #c4b5fd; padding: 1px 8px; border-radius: 99px; font-size: 11px; margin-right: 4px; }

  .drawer-backdrop { display: none; position: fixed; inset: 0; background: rgba(0,0,0,0.65); z-index: 900; }
  .drawer-backdrop.open { display: block; }
  .drawer {
    position: fixed; top: 0; right: -440px; width: 100%; max-width: 420px; height: 100vh;
    background: rgba(9, 14, 28, 0.96); backdrop-filter: blur(18px);
    border-left: 1px solid var(--cyan); z-index: 950; padding: 20px; overflow-y: auto; transition: right 0.28s ease;
  }
  .drawer.open { right: 0; }
  .drawer h3 { font-family: 'Orbitron', sans-serif; color: var(--cyan); margin: 0 0 12px; font-size: 14px; letter-spacing: 1px; }
  .drawer-sec { background: rgba(15,23,42,0.7); border: 1px solid var(--border); border-radius: 12px; padding: 14px; margin-bottom: 14px; }
  .stat-grid { display: grid; grid-template-columns: 1fr 1fr; gap: 8px; }
  .stat-box { background: #020617; border: 1px solid rgba(0,240,255,0.18); border-radius: 8px; padding: 10px; text-align: center; }
  .stat-val { font-family: 'Orbitron', sans-serif; font-size: 17px; color: var(--cyan); }
  .link-item { background: #020617; border: 1px solid rgba(0,240,255,0.2); border-radius: 8px; padding: 10px; margin-bottom: 8px; }

  .p-wrap { margin-top: 10px; display: none; }
  .p-wrap.active { display: block; }
  .p-label { display: flex; justify-content: space-between; font-size: 12px; color: var(--muted); margin: 6px 0 2px; }
  .p-track { width: 100%; height: 8px; background: #020617; border-radius: 99px; overflow: hidden; border: 1px solid rgba(0,240,255,0.2); }
  .p-fill { height: 100%; width: 0%; transition: width 0.2s; }
  .pf1 { background: linear-gradient(90deg, #00f0ff, #0284c7); }
  .pf2 { background: linear-gradient(90deg, #8b5cf6, #ec4899); }
  .pf3 { background: linear-gradient(90deg, #10b981, #00f0ff); }

  .modal { display: none; position: fixed; inset: 0; background: rgba(0,0,0,0.88); z-index: 1000; align-items: center; justify-content: center; padding: 18px; }
  .modal.open { display: flex; }
  .modal-box { background: rgba(15,23,42,0.95); border: 1px solid var(--cyan); border-radius: 14px; width: 100%; max-width: 960px; max-height: 90vh; display: flex; flex-direction: column; overflow: hidden; }
  .modal-sm { max-width: 460px; }
  .modal-head { display: flex; justify-content: space-between; align-items: center; padding: 12px 16px; border-bottom: 1px solid var(--border); gap: 10px; }
  .modal-title { font-family: 'Orbitron', sans-serif; color: var(--cyan); font-size: 14px; white-space: nowrap; overflow: hidden; text-overflow: ellipsis; }
  .modal-body { padding: 16px; overflow: auto; }
  .modal-body img, .modal-body video { max-width: 100%; max-height: 74vh; border-radius: 8px; display: block; margin: 0 auto; }
  .modal-body iframe { width: 100%; height: 74vh; border: none; border-radius: 8px; background: #fff; }
  .modal-body pre { width: 100%; max-height: 70vh; overflow: auto; background: #020617; color: #a5f3fc; padding: 14px; border-radius: 8px; white-space: pre-wrap; word-break: break-word; font-family: Consolas, monospace; font-size: 13px; margin: 0; }
</style>
</head>
<body>
<div class="container">
  <div class="topbar">
    <div class="brand">⚡ NEXUS // ADMIN</div>
    <div class="bar">
      <div class="pw-wrap">
        <input type="password" id="secret" placeholder="Enter API_SECRET">
        <button class="pw-eye" onclick="togglePw()" title="Show/Hide Password">👁</button>
      </div>
      <a href="/view" style="text-decoration:none;"><button type="button">👁 VIEWER</button></a>
      <button onclick="loadFiles(false)">🔄 SYNC</button>
      <button class="menu-btn" onclick="toggleDrawer(true)" title="Menu & Upload">☰</button>
    </div>
  </div>

  <div class="controls">
    <input type="text" id="searchBox" placeholder="🔍 Search files..." oninput="renderGrid()" style="flex:1; min-width:180px;">
    <select id="typeFilter" onchange="loadFiles(false)">
      <option value="all">All Media</option>
      <option value="video">Videos</option>
      <option value="audio">Audio</option>
      <option value="photo">Photos</option>
      <option value="file">Docs / Apps / Text</option>
      <option value="note">📝 Notes / Texts</option>
    </select>
    <select id="catFilter" onchange="loadFiles(false)">
      <option value="all">All Categories</option>
      <option value="Uncategorized">Uncategorized</option>
    </select>
    <select id="sortBy" onchange="renderGrid()">
      <option value="newest">Newest First</option>
      <option value="oldest">Oldest First</option>
      <option value="size_desc">Largest First</option>
      <option value="size_asc">Smallest First</option>
      <option value="name">Name (A-Z)</option>
    </select>
    <span id="status" class="muted"></span>
  </div>

  <div id="grid" class="grid"></div>
</div>

<input type="file" id="changeThumbInput" accept="image/*" style="display:none;" onchange="submitChangedThumb()">

<div id="drawerBackdrop" class="drawer-backdrop" onclick="toggleDrawer(false)"></div>
<div id="drawer" class="drawer">
  <div style="display:flex;justify-content:space-between;align-items:center;margin-bottom:14px;">
    <h3 style="margin:0;">CONTROL PANEL</h3>
    <button class="btn-sm" onclick="toggleDrawer(false)">✖</button>
  </div>

  <div class="drawer-sec">
    <h3>📤 MULTI-FILE UPLOAD</h3>
    <input type="file" id="fileInput" multiple onchange="onFilesSelected()" style="width:100%; margin-bottom:8px;">
    <div id="selectedSize" class="muted" style="color:var(--cyan); font-weight:700; margin-bottom:8px;"></div>
    <input type="text" id="renameInput" placeholder="Rename (only for single file)" style="width:100%; margin-bottom:8px;">
    <input type="text" id="catInput" placeholder="Tags for all (e.g. deathnote, work)" style="width:100%; margin-bottom:8px;">
    <label class="muted" style="display:block; margin-bottom:4px;">Custom Thumbnail (single video/file, optional):</label>
    <input type="file" id="thumbInput" accept="image/*" style="width:100%; margin-bottom:8px;">
    <div id="autoThumbPreview" style="margin-bottom:8px;"></div>
    <div class="bar">
      <button id="uploadBtn" onclick="startMultiUpload()" style="flex:1;">⬆ START UPLOAD</button>
      <button id="cancelBtn" class="btn-danger" style="display:none;" onclick="cancelUpload()">✖ CANCEL</button>
    </div>
    <div id="uploadMsg" class="muted" style="margin-top:8px;"></div>

    <div id="progressWrap" class="p-wrap">
      <div class="p-label"><span>1. Device → Render</span><span id="p1Txt">0%</span></div>
      <div class="p-track"><div id="p1Fill" class="p-fill pf1"></div></div>
      <div class="p-label"><span>2. Render → Telegram</span><span id="p2Txt">0%</span></div>
      <div class="p-track"><div id="p2Fill" class="p-fill pf2"></div></div>
      <div class="p-label"><span>3. Overall Progress</span><span id="p3Txt">0%</span></div>
      <div class="p-track"><div id="p3Fill" class="p-fill pf3"></div></div>
    </div>
  </div>

  <div class="drawer-sec">
    <h3>🔗 MANAGE SHARE LINKS</h3>
    <div id="shareLinksList" class="muted">No active share links yet.</div>
  </div>

  <div class="drawer-sec">
    <h3>📝 QUICK NOTE CREATOR</h3>
    <textarea id="quickNoteText" rows="3" placeholder="Write a note or paste a link to save in Telegram..." style="width:100%; margin-bottom:8px;"></textarea>
    <button onclick="saveQuickNote()" style="width:100%;">💾 SAVE NOTE</button>
  </div>

  <div class="drawer-sec">
    <h3>📊 CHANNEL STATS & CACHE</h3>
    <div class="stat-grid" style="margin-bottom:10px;">
      <div class="stat-box"><div id="stFiles" class="stat-val">0</div><div class="muted">Files</div></div>
      <div class="stat-box"><div id="stSize" class="stat-val">0 B</div><div class="muted">Total Size</div></div>
      <div class="stat-box"><div id="stVideo" class="stat-val">0</div><div class="muted">Videos</div></div>
      <div class="stat-box"><div id="stNotes" class="stat-val">0</div><div class="muted">Notes</div></div>
    </div>
    <button onclick="loadFiles(true); toggleDrawer(false);" style="width:100%;">⚡ FORCE FRESH SYNC</button>
  </div>

  <div class="drawer-sec">
    <h3>🎨 THEME</h3>
    <div class="bar">
      <button class="btn-sm" onclick="setTheme('')" style="flex:1;">Cyan</button>
      <button class="btn-sm" onclick="setTheme('theme-purple')" style="flex:1;">Purple</button>
      <button class="btn-sm" onclick="setTheme('theme-stealth')" style="flex:1;">Stealth</button>
    </div>
  </div>

  <div class="drawer-sec">
    <h3>🔒 SECURITY</h3>
    <label class="muted" style="display:flex;align-items:center;gap:8px;margin-bottom:10px;cursor:pointer;">
      <input type="checkbox" id="rememberPw" onchange="onRememberChange()"> Remember Password on this browser
    </label>
    <button class="btn-danger" style="width:100%;" onclick="lockCloud()">🔒 Clear Password & Lock Cloud</button>
  </div>
</div>

<div id="viewerModal" class="modal" onclick="if(event.target===this) closeViewer()">
  <div class="modal-box">
    <div class="modal-head">
      <div id="viewerTitle" class="modal-title">PREVIEW</div>
      <div style="display:flex;gap:8px;">
        <a id="viewerDl" href="#" style="text-decoration:none;"><button class="btn-sm">⬇ Download</button></a>
        <button class="btn-sm" onclick="closeViewer()">✖ Close</button>
      </div>
    </div>
    <div id="viewerBody" class="modal-body"></div>
  </div>
</div>

<div id="editModal" class="modal" onclick="if(event.target===this) closeEdit()">
  <div class="modal-box modal-sm">
    <div class="modal-head">
      <div class="modal-title">✏️ EDIT CAPTION / TAGS</div>
      <button class="btn-sm" onclick="closeEdit()">✖</button>
    </div>
    <div class="modal-body">
      <textarea id="editCaptionText" rows="4" style="width:100%; margin-bottom:10px;"></textarea>
      <button onclick="saveEditCaption()" style="width:100%;">💾 SAVE CHANGES</button>
    </div>
  </div>
</div>

<div id="shareModal" class="modal" onclick="if(event.target===this) closeShare()">
  <div class="modal-box modal-sm">
    <div class="modal-head">
      <div class="modal-title">🔗 CREATE NAMED SHARE LINK</div>
      <button class="btn-sm" onclick="closeShare()">✖</button>
    </div>
    <div class="modal-body">
      <div id="shareFileName" style="font-weight:700; margin-bottom:10px; word-break:break-all;"></div>
      <label class="muted">Recipient / Label Name:</label>
      <input type="text" id="shareLabel" placeholder="e.g. Rahim Bhai, Client Demo" style="width:100%; margin:6px 0 10px;">
      <label class="muted">Link Time Limit:</label>
      <select id="shareExpiry" style="width:100%; margin:6px 0 10px;" onchange="toggleCustomMin()">
        <option value="0">No Limit (Forever)</option>
        <option value="1">1 Minute (Test)</option>
        <option value="10">10 Minutes</option>
        <option value="60">1 Hour</option>
        <option value="1440">1 Day</option>
        <option value="10080">7 Days</option>
        <option value="custom">Custom (Minutes)</option>
      </select>
      <input type="number" id="shareCustomMin" placeholder="Enter minutes (e.g. 30)" style="width:100%; margin-bottom:10px; display:none;">
      <button onclick="generateShareLink()" style="width:100%;">⚡ GENERATE LINK</button>
      <div id="shareResultWrap" style="display:none; margin-top:12px;">
        <input type="text" id="shareResultUrl" readonly style="width:100%; margin-bottom:8px; color:var(--cyan);">
        <button onclick="copyShareUrl()" style="width:100%;">📋 COPY LINK</button>
      </div>
    </div>
  </div>
</div>

<script>
let allFiles = [];
let allShareLinks = [];
let currentXhr = null;
let pollTimer = null;
let uploadCancelled = false;
let autoThumbBlob = null;
let shareTargetId = null;
let shareTargetName = '';
let thumbTargetId = null;
let editTargetId = null;

const getSecret = () => document.getElementById('secret').value.trim();
function setTheme(cls) { document.body.className = cls; localStorage.setItem('tg_cloud_theme', cls); }
function togglePw() { const el = document.getElementById('secret'); el.type = el.type === 'password' ? 'text' : 'password'; }
function toggleDrawer(open) {
  document.getElementById('drawer').classList.toggle('open', open);
  document.getElementById('drawerBackdrop').classList.toggle('open', open);
}
function onRememberChange() {
  if (!document.getElementById('rememberPw').checked) localStorage.removeItem('tg_cloud_secret');
  else if (getSecret()) localStorage.setItem('tg_cloud_secret', getSecret());
}
function lockCloud() {
  localStorage.removeItem('tg_cloud_secret');
  document.getElementById('rememberPw').checked = false;
  document.getElementById('secret').value = '';
  allFiles = []; allShareLinks = [];
  document.getElementById('grid').innerHTML = '';
  renderShareLinks();
  document.getElementById('status').innerText = '🔒 Locked';
  toggleDrawer(false);
}
function formatBytes(b) {
  if (b < 1024) return b + ' B';
  if (b < 1024 * 1024) return (b / 1024).toFixed(1) + ' KB';
  if (b < 1024 * 1024 * 1024) return (b / (1024 * 1024)).toFixed(2) + ' MB';
  return (b / (1024 * 1024 * 1024)).toFixed(2) + ' GB';
}
function renderShareLinks() {
  const box = document.getElementById('shareLinksList');
  if (!allShareLinks.length) { box.innerHTML = '<div class="muted">No active share links yet.</div>'; return; }
  box.innerHTML = allShareLinks.map(l => {
    const expTxt = l.exp === 0 ? 'Forever' : new Date(l.exp * 1000).toLocaleString();
    const expired = l.exp !== 0 && Date.now() > l.exp * 1000;
    return `<div class="link-item">
      <div style="font-weight:700; color:var(--cyan);">${l.label} ${expired ? '<span style="color:var(--danger);font-size:11px;">(EXPIRED)</span>' : ''}</div>
      <div class="muted" style="white-space:nowrap;overflow:hidden;text-overflow:ellipsis;">📄 ${l.file_name || ('File #' + l.msg_id)}</div>
      <div class="muted" style="margin-bottom:6px;">⏳ ${expTxt}</div>
      <div class="bar" style="gap:6px;">
        <button class="btn-sm" onclick="navigator.clipboard.writeText('${l.url}'); alert('✅ Copied!')">📋 Copy</button>
        <button class="btn-sm btn-danger" onclick="revokeLink('${l.lid}')">🗑 Revoke</button>
      </div>
    </div>`;
  }).join('');
}
async function revokeLink(lid) {
  if (!confirm('Revoke & delete this share link?')) return;
  const res = await fetch(`/api/share/revoke/${lid}`, { method: 'DELETE', headers: { 'X-API-Secret': getSecret() } });
  if (res.ok) { allShareLinks = allShareLinks.filter(x => x.lid !== lid); renderShareLinks(); }
}
function onFilesSelected() {
  const files = Array.from(document.getElementById('fileInput').files);
  autoThumbBlob = null; document.getElementById('autoThumbPreview').innerHTML = '';
  if (!files.length) { document.getElementById('selectedSize').innerText = ''; return; }
  const totalBytes = files.reduce((acc, f) => acc + f.size, 0);
  document.getElementById('selectedSize').innerText = `📦 ${files.length} file(s) • TOTAL: ${formatBytes(totalBytes)}`;
  document.getElementById('renameInput').value = files.length === 1 ? files[0].name : '';
  document.getElementById('renameInput').disabled = files.length > 1;
  if (files.length === 1 && files[0].type.startsWith('video/')) {
    const vid = document.createElement('video'); vid.preload = 'metadata'; vid.muted = true; vid.playsInline = true;
    const objUrl = URL.createObjectURL(files[0]); vid.src = objUrl;
    vid.onloadedmetadata = () => {
      const targetTime = Math.min(Math.max(vid.duration * 0.15, 1.5), Math.min(4.5, vid.duration));
      vid.currentTime = isFinite(targetTime) && targetTime > 0 ? targetTime : 1;
    };
    vid.onseeked = () => {
      const canvas = document.createElement('canvas'); canvas.width = 480;
      canvas.height = Math.round((vid.videoHeight / (vid.videoWidth || 1)) * 480) || 270;
      canvas.getContext('2d').drawImage(vid, 0, 0, canvas.width, canvas.height);
      canvas.toBlob((blob) => {
        autoThumbBlob = blob;
        if (blob) document.getElementById('autoThumbPreview').innerHTML = `<img src="${URL.createObjectURL(blob)}" style="width:100%;max-height:100px;object-fit:cover;border-radius:8px;border:1px solid var(--border);">`;
        URL.revokeObjectURL(objUrl);
      }, 'image/jpeg', 0.85);
    };
  }
}
function iconFor(type) {
  return type==='video'?'🎬':type==='audio'?'🎵':type==='photo'?'🖼️':type==='pdf'?'📕':type==='text'?'📄':type==='note'?'📝':'📁';
}
async function loadFiles(force = false) {
  const s = getSecret();
  if (!s) { document.getElementById('status').innerText = '⚠ Enter API_SECRET first'; return; }
  const t = document.getElementById('typeFilter').value;
  const c = document.getElementById('catFilter').value;
  document.getElementById('status').innerText = force ? '⏳ Force scanning...' : '⏳ Syncing...';
  const res = await fetch(`/api/files?media_type=${t}&category=${c}&force=${force ? 1 : 0}`, { headers: { 'X-API-Secret': s } });
  if (!res.ok) { document.getElementById('status').innerText = '❌ Invalid API_SECRET or Error'; return; }
  if (document.getElementById('rememberPw').checked) localStorage.setItem('tg_cloud_secret', s);
  const data = await res.json();
  allFiles = data.files || []; allShareLinks = data.share_links || []; renderShareLinks();
  const catSel = document.getElementById('catFilter'); const cur = catSel.value;
  catSel.innerHTML = '<option value="all">All Categories</option><option value="Uncategorized">Uncategorized</option>' + data.categories.map(x => `<option value="${x}">${x}</option>`).join('');
  catSel.value = cur;
  if (data.stats) {
    document.getElementById('stFiles').innerText = data.stats.total_files;
    document.getElementById('stSize').innerText = data.stats.total_size_str;
    document.getElementById('stVideo').innerText = data.stats.video;
    document.getElementById('stNotes').innerText = data.stats.note;
  }
  document.getElementById('status').innerText = `✅ LIVE | ${allFiles.length} items`;
  renderGrid();
}
function renderGrid() {
  const s = getSecret(); const q = document.getElementById('searchBox').value.trim().toLowerCase(); const sort = document.getElementById('sortBy').value;
  let list = allFiles.filter(f => f.name.toLowerCase().includes(q) || (f.caption || '').toLowerCase().includes(q));
  if (sort === 'oldest') list.sort((a,b) => a.msg_id - b.msg_id);
  else if (sort === 'size_desc') list.sort((a,b) => b.size_bytes - a.size_bytes);
  else if (sort === 'size_asc') list.sort((a,b) => a.size_bytes - b.size_bytes);
  else if (sort === 'name') list.sort((a,b) => a.name.localeCompare(b.name));
  else list.sort((a,b) => b.msg_id - a.msg_id);
  document.getElementById('grid').innerHTML = list.map(f => {
    const ico = iconFor(f.media_type); const safeName = f.name.replace(/'/g, "\\'").replace(/"/g, '&quot;');
    const isNote = f.media_type === 'note'; const thumbId = f.custom_thumb_id || f.msg_id;
    const canView = ['video','audio','photo','pdf','text','note'].includes(f.media_type);
    const viewAction = canView ? `onclick="openViewer(${f.msg_id}, '${safeName}', '${f.media_type}')"` : '';
    const thumbHtml = isNote
      ? `<div style="font-size:13px;padding:12px;color:#cbd5e1;overflow:hidden;text-align:left;width:100%;height:100%;white-space:pre-wrap;">${(f.caption || '').replace(/</g,'&lt;')}</div>`
      : (f.has_thumb ? `<img src="/api/thumb/${thumbId}?secret=${encodeURIComponent(s)}" loading="lazy" onerror="this.style.display='none'; this.parentElement.innerHTML='${ico}';">` : ico);
    const badges = f.categories.length ? f.categories.map(x => `<span class="badge">#${x}</span>`).join('') : '<span class="badge">Uncategorized</span>';
    const viewLabel = (f.media_type==='video'||f.media_type==='audio') ? '▶' : ((f.media_type==='text'||isNote) ? '📖' : '👁');
    return `<div class="file-card">
      <div class="thumb-box" ${viewAction}>${thumbHtml}</div>
      <div class="fname" title="${safeName}">${f.name}</div>
      <div class="muted">${f.size_str} • ${f.extension} • ${f.date}</div>
      <div>${badges}</div>
      <div class="bar" style="margin-top:4px; gap:5px;">
        ${!isNote ? `<a href="/api/stream/${f.msg_id}?download=1&secret=${encodeURIComponent(s)}" style="text-decoration:none;"><button class="btn-sm" title="Download">⬇</button></a>` : ''}
        ${canView ? `<button class="btn-sm" ${viewAction} title="View/Play">${viewLabel}</button>` : ''}
        <button class="btn-sm" onclick="openEdit(${f.msg_id})" title="Edit Caption/Tags">✏️</button>
        ${!isNote ? `<button class="btn-sm" onclick="openShare(${f.msg_id}, '${safeName}')" title="Share Link">🔗</button>` : ''}
        ${!isNote ? `<button class="btn-sm" onclick="triggerChangeThumb(${f.msg_id})" title="Change Thumbnail">🖼</button>` : ''}
        <button class="btn-sm btn-danger" onclick="delFile(${f.msg_id})" title="Delete">🗑</button>
      </div>
    </div>`;
  }).join('');
}
async function saveQuickNote() {
  const txt = document.getElementById('quickNoteText').value.trim(); if (!txt) return alert('Write something first');
  const res = await fetch('/api/note', { method: 'POST', headers: { 'Content-Type': 'application/json', 'X-API-Secret': getSecret() }, body: JSON.stringify({ text: txt }) });
  if (res.ok) { document.getElementById('quickNoteText').value = ''; alert('✅ Note saved!'); loadFiles(true); }
}
function openEdit(msgId) { editTargetId = msgId; const item = allFiles.find(x => x.msg_id === msgId); document.getElementById('editCaptionText').value = item ? (item.caption || '') : ''; document.getElementById('editModal').classList.add('open'); }
function closeEdit() { document.getElementById('editModal').classList.remove('open'); }
async function saveEditCaption() {
  const res = await fetch(`/api/files/${editTargetId}`, { method: 'PATCH', headers: { 'Content-Type': 'application/json', 'X-API-Secret': getSecret() }, body: JSON.stringify({ caption: document.getElementById('editCaptionText').value }) });
  if (res.ok) { closeEdit(); loadFiles(true); }
}
async function openViewer(id, name, type) {
  const s = getSecret(); const body = document.getElementById('viewerBody'); document.getElementById('viewerTitle').innerText = name; document.getElementById('viewerModal').classList.add('open');
  if (type === 'note') {
    document.getElementById('viewerDl').style.display = 'none';
    const item = allFiles.find(x => x.msg_id === id); const pre = document.createElement('pre'); pre.textContent = item ? item.caption : ''; body.innerHTML = ''; body.appendChild(pre); return;
  }
  document.getElementById('viewerDl').style.display = 'inline-block';
  const url = `/api/stream/${id}?download=0&secret=${encodeURIComponent(s)}`;
  document.getElementById('viewerDl').href = `/api/stream/${id}?download=1&secret=${encodeURIComponent(s)}`;
  if (type === 'video') body.innerHTML = `<video src="${url}" controls autoplay></video>`;
  else if (type === 'audio') body.innerHTML = `<audio src="${url}" controls autoplay style="width:100%;"></audio>`;
  else if (type === 'photo') body.innerHTML = `<img src="${url}" alt="${name}">`;
  else if (type === 'pdf') body.innerHTML = `<iframe src="${url}"></iframe>`;
  else if (type === 'text') { body.innerHTML = `<div class="muted">⏳ Loading...</div>`; const pre = document.createElement('pre'); pre.textContent = await (await fetch(url)).text(); body.innerHTML = ''; body.appendChild(pre); }
}
function closeViewer() { document.getElementById('viewerModal').classList.remove('open'); document.getElementById('viewerBody').innerHTML = ''; }
function triggerChangeThumb(msgId) { thumbTargetId = msgId; document.getElementById('changeThumbInput').value = ''; document.getElementById('changeThumbInput').click(); }
async function submitChangedThumb() {
  const f = document.getElementById('changeThumbInput').files[0]; if (!f || !thumbTargetId) return;
  const fd = new FormData(); fd.append('thumb', f);
  const res = await fetch(`/api/thumb/${thumbTargetId}`, { method: 'POST', headers: { 'X-API-Secret': getSecret() }, body: fd });
  if (res.ok) loadFiles(true);
}
function openShare(id, name) { shareTargetId = id; shareTargetName = name; document.getElementById('shareFileName').innerText = name; document.getElementById('shareLabel').value = ''; document.getElementById('shareResultWrap').style.display = 'none'; document.getElementById('shareModal').classList.add('open'); }
function closeShare() { document.getElementById('shareModal').classList.remove('open'); }
function toggleCustomMin() { document.getElementById('shareCustomMin').style.display = document.getElementById('shareExpiry').value === 'custom' ? 'block' : 'none'; }
async function generateShareLink() {
  const sel = document.getElementById('shareExpiry').value; const minutes = sel === 'custom' ? (parseInt(document.getElementById('shareCustomMin').value) || 0) : parseInt(sel);
  const label = encodeURIComponent(document.getElementById('shareLabel').value.trim() || 'Unnamed'); const fname = encodeURIComponent(shareTargetName);
  const res = await fetch(`/api/share/create?msg_id=${shareTargetId}&minutes=${minutes}&label=${label}&file_name=${fname}`, { headers: { 'X-API-Secret': getSecret() } });
  if (!res.ok) return alert('Failed'); const rec = await res.json(); allShareLinks.unshift(rec); renderShareLinks();
  document.getElementById('shareResultUrl').value = rec.url; document.getElementById('shareResultWrap').style.display = 'block';
}
function copyShareUrl() { const inp = document.getElementById('shareResultUrl'); inp.select(); navigator.clipboard.writeText(inp.value); alert('✅ Secure Share Link Copied!'); }
function setBars(p1, p2) {
  const overall = Math.round((p1 * 0.5) + (p2 * 0.5));
  document.getElementById('p1Fill').style.width = p1 + '%'; document.getElementById('p1Txt').innerText = p1 + '%';
  document.getElementById('p2Fill').style.width = p2 + '%'; document.getElementById('p2Txt').innerText = p2 + '%';
  document.getElementById('p3Fill').style.width = overall + '%'; document.getElementById('p3Txt').innerText = overall + '%';
}
function uploadSinglePromise(file, idx, totalFiles, customThumb) {
  return new Promise((resolve, reject) => {
    const s = getSecret(); const uploadId = 'up_' + Date.now() + '_' + Math.random().toString(36).slice(2,7);
    const fd = new FormData(); fd.append('file', file); fd.append('categories', document.getElementById('catInput').value);
    if (totalFiles === 1) { fd.append('custom_name', document.getElementById('renameInput').value); if (customThumb) fd.append('thumb', customThumb); else if (autoThumbBlob) fd.append('thumb', autoThumbBlob, 'auto_thumb.jpg'); }
    fd.append('upload_id', uploadId);
    document.getElementById('uploadMsg').innerText = `⏳ [${idx + 1}/${totalFiles}] ${file.name} (Device → Render)...`; setBars(0, 0);
    currentXhr = new XMLHttpRequest(); currentXhr.open('POST', '/api/upload', true); currentXhr.setRequestHeader('X-API-Secret', s);
    currentXhr.upload.onprogress = (e) => {
      if (e.lengthComputable) {
        const p1 = Math.round((e.loaded / e.total) * 100); setBars(p1, 0);
        if (p1 === 100) {
          document.getElementById('uploadMsg').innerText = `⏳ [${idx + 1}/${totalFiles}] ${file.name} (Render → Telegram)...`;
          pollTimer = setInterval(async () => { try { const r = await fetch(`/api/upload-progress/${uploadId}`, { headers: { 'X-API-Secret': s } }); const d = await r.json(); setBars(100, d.pct || 0); } catch (_) {} }, 1200);
        }
      }
    };
    currentXhr.onload = () => { if (pollTimer) { clearInterval(pollTimer); pollTimer = null; } if (currentXhr.status >= 200 && currentXhr.status < 300) { setBars(100, 100); resolve(); } else reject(new Error('HTTP ' + currentXhr.status)); };
    currentXhr.onerror = () => { if (pollTimer) { clearInterval(pollTimer); pollTimer = null; } reject(new Error('Network error')); };
    currentXhr.onabort = () => { if (pollTimer) { clearInterval(pollTimer); pollTimer = null; } reject(new Error('Cancelled')); };
    currentXhr.send(fd);
  });
}
async function startMultiUpload() {
  const files = Array.from(document.getElementById('fileInput').files); if (!files.length) return alert('Select at least one file'); if (!getSecret()) return alert('Enter API_SECRET first');
  const customThumb = document.getElementById('thumbInput').files[0]; uploadCancelled = false;
  document.getElementById('uploadBtn').disabled = true; document.getElementById('cancelBtn').style.display = 'inline-block'; document.getElementById('progressWrap').classList.add('active');
  let doneCount = 0;
  for (let i = 0; i < files.length; i++) {
    if (uploadCancelled) break;
    try { await uploadSinglePromise(files[i], i, files.length, customThumb); doneCount++; }
    catch (err) { if (uploadCancelled || err.message === 'Cancelled') { document.getElementById('uploadMsg').innerText = '⚠ Upload Cancelled'; break; } document.getElementById('uploadMsg').innerText = `❌ Failed on ${files[i].name}`; }
  }
  document.getElementById('uploadBtn').disabled = false; document.getElementById('cancelBtn').style.display = 'none'; currentXhr = null;
  if (!uploadCancelled) { document.getElementById('uploadMsg').innerText = `✅ Uploaded ${doneCount}/${files.length}!`; loadFiles(true); }
}
function cancelUpload() { uploadCancelled = true; if (currentXhr) currentXhr.abort(); }
async function delFile(id) { if (!confirm('Delete permanently?')) return; await fetch(`/api/files/${id}`, { method: 'DELETE', headers: { 'X-API-Secret': getSecret() } }); loadFiles(true); }
window.onload = () => {
  const theme = localStorage.getItem('tg_cloud_theme'); if (theme) document.body.className = theme;
  const saved = localStorage.getItem('tg_cloud_secret');
  if (saved) { document.getElementById('rememberPw').checked = true; document.getElementById('secret').value = saved; loadFiles(false); }
};
</script>
</body>
</html>
"""

# ------------------ NEW: Clean Sci-Fi Viewer Portal (/view) ------------------
VIEWER_UI = """<!DOCTYPE html>
<html lang="en">
<head>
<meta charset="UTF-8">
<meta name="viewport" content="width=device-width, initial-scale=1.0">
<title>NEXUS // Media Viewer</title>
<link href="https://fonts.googleapis.com/css2?family=Orbitron:wght@500;700&family=Rajdhani:wght@400;600;700&display=swap" rel="stylesheet">
<style>
  :root { --bg:#030712; --glass:rgba(15,23,42,0.75); --cyan:#00f0ff; --purple:#8b5cf6; --text:#e0f2fe; --muted:#94a3b8; --border:rgba(0,240,255,0.25); }
  body.theme-purple { --cyan:#c084fc; --purple:#f472b6; --border:rgba(192,132,252,0.3); }
  body.theme-stealth { --bg:#0a0a0a; --glass:rgba(20,20,20,0.88); --cyan:#e5e7eb; --purple:#6b7280; --border:rgba(255,255,255,0.16); }
  * { box-sizing:border-box; }
  body {
    margin:0; background:var(--bg); color:var(--text); font-family:'Rajdhani',sans-serif;
    background-image:
      radial-gradient(circle at 15% 10%, rgba(0,240,255,0.08), transparent 40%),
      radial-gradient(circle at 85% 90%, rgba(139,92,246,0.09), transparent 40%),
      linear-gradient(rgba(0,240,255,0.025) 1px, transparent 1px),
      linear-gradient(90deg, rgba(0,240,255,0.025) 1px, transparent 1px);
    background-size:100% 100%, 100% 100%, 38px 38px, 38px 38px;
    min-height:100vh; padding:18px 18px 96px;
  }
  .container { max-width:1260px; margin:0 auto; }
  .topbar {
    display:flex; justify-content:space-between; align-items:center; gap:10px; flex-wrap:wrap;
    background:var(--glass); backdrop-filter:blur(12px); border:1px solid var(--border);
    border-radius:14px; padding:12px 18px; margin-bottom:16px;
  }
  .brand { font-family:'Orbitron',sans-serif; font-size:19px; letter-spacing:2px; color:var(--cyan); }
  .bar { display:flex; gap:8px; flex-wrap:wrap; align-items:center; }
  input, select, button {
    background:rgba(2,6,23,0.85); border:1px solid var(--border); color:var(--text);
    padding:8px 12px; border-radius:8px; font-family:'Rajdhani',sans-serif; font-size:15px; outline:none;
  }
  button { background:linear-gradient(90deg, rgba(0,240,255,0.14), rgba(139,92,246,0.18)); border:1px solid var(--cyan); color:var(--cyan); font-weight:700; cursor:pointer; transition:0.2s; }
  button:hover, button.active { background:var(--cyan); color:#020617; }
  .btn-sm { padding:5px 10px; font-size:13px; }
  .tabs { display:flex; gap:8px; flex-wrap:wrap; margin-bottom:14px; }
  .tabs button { padding:9px 18px; font-family:'Orbitron',sans-serif; font-size:12px; letter-spacing:1px; }
  .search-bar { display:flex; gap:10px; flex-wrap:wrap; margin-bottom:16px; background:var(--glass); border:1px solid var(--border); border-radius:12px; padding:10px; align-items:center; }
  .grid { display:grid; grid-template-columns:repeat(auto-fill, minmax(255px, 1fr)); gap:16px; }
  .card {
    background:var(--glass); border:1px solid var(--border); border-radius:14px; padding:11px;
    display:flex; flex-direction:column; gap:7px; transition:0.22s; cursor:pointer;
  }
  .card:hover { border-color:var(--cyan); transform:translateY(-3px); box-shadow:0 0 18px rgba(0,240,255,0.18); }
  .card.playing { border-color:var(--cyan); box-shadow:0 0 22px rgba(0,240,255,0.4); }
  .thumb {
    width:100%; height:148px; background:#020617; border-radius:10px; overflow:hidden;
    display:flex; align-items:center; justify-content:center; font-size:40px; position:relative;
    border:1px solid rgba(0,240,255,0.14);
  }
  .thumb img { width:100%; height:100%; object-fit:cover; display:block; }
  .pill { position:absolute; top:8px; right:8px; background:rgba(2,6,23,0.82); border:1px solid var(--cyan); color:var(--cyan); font-family:'Orbitron',sans-serif; font-size:10px; padding:2px 7px; border-radius:99px; }
  .ep-num { position:absolute; top:8px; left:8px; background:rgba(139,92,246,0.9); color:#fff; font-family:'Orbitron',sans-serif; font-size:10px; padding:2px 7px; border-radius:6px; }
  .title { font-weight:700; font-size:16px; white-space:nowrap; overflow:hidden; text-overflow:ellipsis; color:#f8fafc; }
  .muted { color:var(--muted); font-size:13px; }
  .sec-title { font-family:'Orbitron',sans-serif; font-size:13px; color:var(--cyan); letter-spacing:1.5px; margin:16px 0 10px; }

  /* Video Player Panel */
  .player-panel { display:none; background:var(--glass); border:1px solid var(--cyan); border-radius:16px; padding:16px; margin-bottom:20px; box-shadow:0 0 28px rgba(0,240,255,0.15); }
  .player-panel.open { display:block; }
  .player-panel.cinema { position:fixed; inset:14px; z-index:900; overflow-y:auto; margin:0; background:rgba(3,7,18,0.98); }
  .player-panel video { width:100%; max-height:68vh; background:#000; border-radius:10px; border:1px solid rgba(0,240,255,0.25); outline:none; }

  /* Persistent Bottom Audio Mini-Player */
  .mini-player {
    display:none; position:fixed; left:0; right:0; bottom:0; z-index:850;
    background:rgba(9,14,28,0.94); backdrop-filter:blur(16px); border-top:1px solid var(--cyan);
    padding:10px 18px; align-items:center; justify-content:space-between; gap:12px; flex-wrap:wrap;
  }
  .mini-player.open { display:flex; }

  /* Modals / Lightbox */
  .modal { display:none; position:fixed; inset:0; background:rgba(0,0,0,0.92); z-index:1000; align-items:center; justify-content:center; padding:18px; }
  .modal.open { display:flex; }
  .modal-box { background:rgba(15,23,42,0.96); border:1px solid var(--cyan); border-radius:14px; width:100%; max-width:980px; max-height:92vh; display:flex; flex-direction:column; overflow:hidden; }
  .modal-head { display:flex; justify-content:space-between; align-items:center; padding:10px 16px; border-bottom:1px solid var(--border); gap:10px; flex-wrap:wrap; }
  .modal-body { padding:14px; overflow:auto; text-align:center; }
  .modal-body img { max-width:100%; max-height:74vh; border-radius:8px; transition:transform 0.15s; }
  .modal-body iframe { width:100%; height:75vh; border:none; border-radius:8px; background:#fff; }
  .modal-body pre { width:100%; max-height:72vh; overflow:auto; background:#020617; color:#a5f3fc; padding:14px; border-radius:8px; white-space:pre-wrap; text-align:left; font-family:Consolas,monospace; font-size:13px; margin:0; }
</style>
</head>
<body>
<div class="container">
  <div class="topbar">
    <div class="brand">⚡ NEXUS // VIEWER</div>
    <div class="bar">
      <input type="password" id="secret" placeholder="Enter API_SECRET" style="width:170px;">
      <button onclick="loadAll(true)">🔄 LOAD</button>
      <a href="/" style="text-decoration:none;"><button type="button">⚙ ADMIN</button></a>
    </div>
  </div>

  <div class="tabs">
    <button id="tab-video" class="active" onclick="switchTab('video')">🎬 VIDEOS</button>
    <button id="tab-audio" onclick="switchTab('audio')">🎵 AUDIO</button>
    <button id="tab-photo" onclick="switchTab('photo')">🖼️ IMAGES</button>
    <button id="tab-file" onclick="switchTab('file')">📁 DOCS / APPS</button>
  </div>

  <div class="search-bar">
    <input type="text" id="searchBox" placeholder="🔍 Search playlists or files..." oninput="renderTab()" style="flex:1; min-width:180px;">
    <span id="status" class="muted"></span>
  </div>

  <!-- Video Playlist Player Panel -->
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
    <div id="vpEpisodes" class="grid"></div>
  </div>

  <!-- Dynamic Content Area -->
  <div id="contentArea"></div>
</div>

<!-- Persistent Audio Mini-Player -->
<div id="miniPlayer" class="mini-player">
  <div style="min-width:160px; max-width:300px;">
    <div id="mpTitle" class="title" style="font-size:14px;">No track</div>
    <div id="mpMeta" class="muted" style="font-size:11px;"></div>
  </div>
  <audio id="mpAudio" controls style="flex:1; min-width:200px; max-width:520px; height:36px;"></audio>
  <div class="bar">
    <button class="btn-sm" onclick="audioStep(-1)">⏮</button>
    <button class="btn-sm" onclick="audioStep(1)">⏭</button>
    <a id="mpDownload" href="#" style="text-decoration:none;"><button class="btn-sm">⬇</button></a>
  </div>
</div>

<!-- Lightbox / Docs Modal -->
<div id="viewerModal" class="modal" onclick="if(event.target===this) closeModal()">
  <div class="modal-box">
    <div class="modal-head">
      <div id="mTitle" style="font-weight:700; color:var(--cyan); white-space:nowrap; overflow:hidden; text-overflow:ellipsis;">Preview</div>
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
let allFiles = [];
let currentTab = 'video';
let activePlaylist = [];
let activeVideoIdx = -1;
let activePlaylistName = '';
let audioQueue = [];
let activeAudioIdx = -1;
let imageList = [];
let activeImgIdx = -1;
let imgZoom = 1;

const getSecret = () => document.getElementById('secret').value.trim() || localStorage.getItem('tg_cloud_secret') || '';
const getFavs = () => JSON.parse(localStorage.getItem('nexus_favs') || '[]');
const saveFavs = (arr) => localStorage.setItem('nexus_favs', JSON.stringify(arr));
const getProgressMap = () => JSON.parse(localStorage.getItem('nexus_progress') || '{}');
const saveProgress = (id, sec) => { const m = getProgressMap(); m[id] = Math.floor(sec); localStorage.setItem('nexus_progress', JSON.stringify(m)); };

function switchTab(tab) {
  currentTab = tab;
  ['video','audio','photo','file'].forEach(t => document.getElementById('tab-'+t).classList.toggle('active', t === tab));
  if (tab !== 'video') document.getElementById('videoPlayerPanel').classList.remove('open');
  renderTab();
}

async function loadAll(force = false) {
  const s = getSecret();
  if (!s) { document.getElementById('status').innerText = '⚠ Enter API_SECRET'; return; }
  document.getElementById('status').innerText = '⏳ Loading library...';
  const res = await fetch(`/api/files?media_type=all&force=${force ? 1 : 0}`, { headers: { 'X-API-Secret': s } });
  if (!res.ok) { document.getElementById('status').innerText = '❌ Invalid API_SECRET'; return; }
  const data = await res.json();
  allFiles = data.files || [];
  document.getElementById('status').innerText = `✅ ${allFiles.length} files`;
  renderTab();
}

function groupByPlaylist(items) {
  const groups = {};
  items.forEach(f => {
    const tags = f.categories && f.categories.length ? f.categories : ['Uncategorized'];
    tags.forEach(t => { if (!groups[t]) groups[t] = []; groups[t].push(f); });
  });
  Object.keys(groups).forEach(k => groups[k].sort((a,b) => a.name.localeCompare(b.name)));
  return groups;
}

function renderTab() {
  const s = getSecret();
  const q = document.getElementById('searchBox').value.trim().toLowerCase();
  const area = document.getElementById('contentArea');

  if (currentTab === 'video') {
    const vids = allFiles.filter(f => f.media_type === 'video' && (f.name.toLowerCase().includes(q) || (f.caption||'').toLowerCase().includes(q)));
    const groups = groupByPlaylist(vids);
    const favs = getFavs();
    const favItems = vids.filter(f => favs.includes(f.msg_id));
    let html = '';

    if (favItems.length && !q) {
      html += `<div class="sec-title">⭐ FAVORITES</div><div class="grid">` + favItems.map(f => {
        const tid = f.custom_thumb_id || f.msg_id;
        return `<div class="card" onclick="openSingleVideo(${f.msg_id})">
          <div class="thumb">${f.has_thumb ? `<img src="/api/thumb/${tid}?secret=${encodeURIComponent(s)}" loading="lazy">` : '🎬'}<span class="pill">⭐</span></div>
          <div class="title">${f.name}</div>
          <div class="muted">${f.size_str}</div>
        </div>`;
      }).join('') + `</div>`;
    }

    const keys = Object.keys(groups).sort();
    html += `<div class="sec-title">🎬 PLAYLISTS (${keys.length})</div><div class="grid">` + keys.map(k => {
      const list = groups[k];
      const cover = list.find(x => x.has_thumb) || list[0];
      const tid = cover ? (cover.custom_thumb_id || cover.msg_id) : 0;
      return `<div class="card" onclick="openPlaylist('${k.replace(/'/g,"\\'")}')">
        <div class="thumb">${cover && cover.has_thumb ? `<img src="/api/thumb/${tid}?secret=${encodeURIComponent(s)}" loading="lazy">` : '🎬'}<span class="pill">${list.length} Videos</span></div>
        <div class="title">#${k}</div>
        <div class="muted">Click to watch playlist</div>
      </div>`;
    }).join('') + `</div>`;
    area.innerHTML = html || '<div class="muted">No videos found.</div>';
  }
  else if (currentTab === 'audio') {
    const tracks = allFiles.filter(f => f.media_type === 'audio' && f.name.toLowerCase().includes(q));
    audioQueue = tracks;
    area.innerHTML = `<div class="sec-title">🎵 AUDIO TRACKS (${tracks.length})</div><div class="grid">` + tracks.map((f, i) => `
      <div class="card ${i===activeAudioIdx?'playing':''}" onclick="playAudioAt(${i})">
        <div class="thumb">🎵<span class="pill">${f.extension}</span></div>
        <div class="title">${f.name}</div>
        <div class="bar" style="justify-content:space-between;">
          <span class="muted">${f.size_str}</span>
          <a href="/api/stream/${f.msg_id}?download=1&secret=${encodeURIComponent(s)}" onclick="event.stopPropagation()" style="text-decoration:none;"><button class="btn-sm">⬇</button></a>
        </div>
      </div>`).join('') + `</div>`;
  }
  else if (currentTab === 'photo') {
    const imgs = allFiles.filter(f => f.media_type === 'photo' && f.name.toLowerCase().includes(q));
    imageList = imgs;
    area.innerHTML = `<div class="sec-title">🖼️ IMAGES GALLERY (${imgs.length})</div><div class="grid">` + imgs.map((f, i) => {
      const tid = f.custom_thumb_id || f.msg_id;
      return `<div class="card" onclick="openLightbox(${i})">
        <div class="thumb"><img src="/api/thumb/${tid}?secret=${encodeURIComponent(s)}" loading="lazy"></div>
        <div class="title">${f.name}</div>
        <div class="bar" style="justify-content:space-between;">
          <span class="muted">${f.size_str}</span>
          <a href="/api/stream/${f.msg_id}?download=1&secret=${encodeURIComponent(s)}" onclick="event.stopPropagation()" style="text-decoration:none;"><button class="btn-sm">⬇</button></a>
        </div>
      </div>`;
    }).join('') + `</div>`;
  }
  else if (currentTab === 'file') {
    const docs = allFiles.filter(f => ['pdf','text','file'].includes(f.media_type) && f.name.toLowerCase().includes(q));
    area.innerHTML = `<div class="sec-title">📁 DOCS / APPS (${docs.length})</div><div class="grid">` + docs.map(f => {
      const ico = f.media_type==='pdf'?'📕':f.media_type==='text'?'📄':'📦';
      const canRead = ['pdf','text'].includes(f.media_type);
      return `<div class="card" ${canRead?`onclick="openDoc(${f.msg_id})"`:''}>
        <div class="thumb">${ico}<span class="pill">${f.extension.toUpperCase()}</span></div>
        <div class="title">${f.name}</div>
        <div class="bar" style="justify-content:space-between;">
          <span class="muted">${f.size_str}</span>
          <div class="bar">
            ${canRead ? `<button class="btn-sm" onclick="event.stopPropagation(); openDoc(${f.msg_id})">📖 Read</button>` : ''}
            <a href="/api/stream/${f.msg_id}?download=1&secret=${encodeURIComponent(s)}" onclick="event.stopPropagation()" style="text-decoration:none;"><button class="btn-sm">⬇</button></a>
          </div>
        </div>
      </div>`;
    }).join('') + `</div>`;
  }
}

function openPlaylist(name) {
  const vids = allFiles.filter(f => f.media_type === 'video');
  const groups = groupByPlaylist(vids);
  activePlaylist = groups[name] || [];
  activePlaylistName = '#' + name;
  if (!activePlaylist.length) return;
  playVideoAt(0);
}

function openSingleVideo(msgId) {
  const f = allFiles.find(x => x.msg_id === msgId);
  if (!f) return;
  const tag = f.categories && f.categories.length ? f.categories[0] : 'Uncategorized';
  openPlaylist(tag);
  const idx = activePlaylist.findIndex(x => x.msg_id === msgId);
  if (idx >= 0) playVideoAt(idx);
}

function playVideoAt(idx) {
  if (idx < 0 || idx >= activePlaylist.length) return;
  activeVideoIdx = idx;
  const s = getSecret();
  const f = activePlaylist[idx];
  const panel = document.getElementById('videoPlayerPanel');
  panel.classList.add('open');
  document.getElementById('vpPlaylistName').innerText = `PLAYLIST: ${activePlaylistName} (${idx+1}/${activePlaylist.length})`;
  document.getElementById('vpTitle').innerText = f.name;
  document.getElementById('vpDownload').href = `/api/stream/${f.msg_id}?download=1&secret=${encodeURIComponent(s)}`;
  document.getElementById('vpFavLbl').innerText = getFavs().includes(f.msg_id) ? 'Saved' : 'Fav';

  const vid = document.getElementById('vpVideo');
  vid.src = `/api/stream/${f.msg_id}?download=0&secret=${encodeURIComponent(s)}`;
  vid.playbackRate = parseFloat(document.getElementById('vpSpeed').value) || 1;
  const savedTime = getProgressMap()[f.msg_id];
  vid.onloadedmetadata = () => { if (savedTime && savedTime > 3 && savedTime < vid.duration - 10) vid.currentTime = savedTime; };
  vid.ontimeupdate = () => { if (vid.currentTime > 3) saveProgress(f.msg_id, vid.currentTime); };
  vid.onended = () => { if (document.getElementById('autoNextChk').checked && activeVideoIdx < activePlaylist.length - 1) playStep(1); };
  vid.play().catch(()=>{});

  document.getElementById('vpEpisodes').innerHTML = activePlaylist.map((ep, i) => {
    const tid = ep.custom_thumb_id || ep.msg_id;
    return `<div class="card ${i===idx?'playing':''}" onclick="playVideoAt(${i})">
      <div class="thumb">${ep.has_thumb ? `<img src="/api/thumb/${tid}?secret=${encodeURIComponent(s)}" loading="lazy">` : '🎬'}<span class="ep-num">EP ${i+1}</span></div>
      <div class="title" style="font-size:14px;">${ep.name}</div>
      <div class="muted">${ep.size_str}</div>
    </div>`;
  }).join('');
  panel.scrollIntoView({ behavior: 'smooth', block: 'start' });
}

function playStep(delta) {
  const next = activeVideoIdx + delta;
  if (next >= 0 && next < activePlaylist.length) playVideoAt(next);
}
function toggleCinema() { document.getElementById('videoPlayerPanel').classList.toggle('cinema'); }
function closeVideoPlayer() {
  const vid = document.getElementById('vpVideo'); vid.pause(); vid.src = '';
  const panel = document.getElementById('videoPlayerPanel'); panel.classList.remove('open'); panel.classList.remove('cinema');
}
function toggleFavCurrent() {
  if (activeVideoIdx < 0) return;
  const id = activePlaylist[activeVideoIdx].msg_id;
  let favs = getFavs();
  if (favs.includes(id)) favs = favs.filter(x => x !== id); else favs.push(id);
  saveFavs(favs);
  document.getElementById('vpFavLbl').innerText = favs.includes(id) ? 'Saved' : 'Fav';
}

function playAudioAt(idx) {
  if (idx < 0 || idx >= audioQueue.length) return;
  activeAudioIdx = idx;
  const s = getSecret(); const f = audioQueue[idx];
  document.getElementById('miniPlayer').classList.add('open');
  document.getElementById('mpTitle').innerText = f.name;
  document.getElementById('mpMeta').innerText = `${f.size_str} • Track ${idx+1}/${audioQueue.length}`;
  document.getElementById('mpDownload').href = `/api/stream/${f.msg_id}?download=1&secret=${encodeURIComponent(s)}`;
  const aud = document.getElementById('mpAudio');
  aud.src = `/api/stream/${f.msg_id}?download=0&secret=${encodeURIComponent(s)}`;
  aud.onended = () => { if (activeAudioIdx < audioQueue.length - 1) audioStep(1); };
  aud.play().catch(()=>{});
  if (currentTab === 'audio') renderTab();
}
function audioStep(delta) {
  const next = activeAudioIdx + delta;
  if (next >= 0 && next < audioQueue.length) playAudioAt(next);
}

function openLightbox(idx) {
  activeImgIdx = idx; imgZoom = 1;
  const s = getSecret(); const f = imageList[idx];
  document.getElementById('mTitle').innerText = `${f.name} (${idx+1}/${imageList.length})`;
  document.getElementById('mDl').href = `/api/stream/${f.msg_id}?download=1&secret=${encodeURIComponent(s)}`;
  ['mPrevBtn','mNextBtn','mZoomOut','mZoomIn'].forEach(id => document.getElementById(id).style.display = 'inline-block');
  document.getElementById('mBody').innerHTML = `<img id="lbImg" src="/api/stream/${f.msg_id}?download=0&secret=${encodeURIComponent(s)}">`;
  document.getElementById('viewerModal').classList.add('open');
}
function imgStep(delta) {
  const next = activeImgIdx + delta;
  if (next >= 0 && next < imageList.length) openLightbox(next);
}
function zoomImg(delta) {
  imgZoom = Math.min(Math.max(0.5, imgZoom + delta), 3);
  const el = document.getElementById('lbImg'); if (el) el.style.transform = `scale(${imgZoom})`;
}
async function openDoc(msgId) {
  const s = getSecret(); const f = allFiles.find(x => x.msg_id === msgId); if (!f) return;
  ['mPrevBtn','mNextBtn','mZoomOut','mZoomIn'].forEach(id => document.getElementById(id).style.display = 'none');
  document.getElementById('mTitle').innerText = f.name;
  const url = `/api/stream/${f.msg_id}?download=0&secret=${encodeURIComponent(s)}`;
  document.getElementById('mDl').href = `/api/stream/${f.msg_id}?download=1&secret=${encodeURIComponent(s)}`;
  const body = document.getElementById('mBody');
  document.getElementById('viewerModal').classList.add('open');
  if (f.media_type === 'pdf') body.innerHTML = `<iframe src="${url}"></iframe>`;
  else {
    body.innerHTML = '<div class="muted">Loading...</div>';
    const pre = document.createElement('pre'); pre.textContent = await (await fetch(url)).text();
    body.innerHTML = ''; body.appendChild(pre);
  }
}
function closeModal() { document.getElementById('viewerModal').classList.remove('open'); document.getElementById('mBody').innerHTML = ''; }

// Keyboard Shortcuts (5s seek on Left/Right!)
document.addEventListener('keydown', (e) => {
  if (['INPUT','TEXTAREA','SELECT'].includes(document.activeElement.tagName)) return;
  if (document.getElementById('viewerModal').classList.contains('open') && activeImgIdx >= 0) {
    if (e.key === 'ArrowRight') imgStep(1);
    else if (e.key === 'ArrowLeft') imgStep(-1);
    else if (e.key === 'Escape') closeModal();
    return;
  }
  const panelOpen = document.getElementById('videoPlayerPanel').classList.contains('open');
  if (!panelOpen) return;
  const vid = document.getElementById('vpVideo');
  if (e.key === 'ArrowRight') { e.preventDefault(); vid.currentTime = Math.min(vid.duration || 99999, vid.currentTime + 5); }
  else if (e.key === 'ArrowLeft') { e.preventDefault(); vid.currentTime = Math.max(0, vid.currentTime - 5); }
  else if (e.key === ' ') { e.preventDefault(); if (vid.paused) vid.play(); else vid.pause(); }
  else if (e.key.toLowerCase() === 'f') { e.preventDefault(); if (!document.fullscreenElement) vid.requestFullscreen(); else document.exitFullscreen(); }
  else if (e.key.toLowerCase() === 'n') { e.preventDefault(); playStep(1); }
});

window.onload = () => {
  const theme = localStorage.getItem('tg_cloud_theme'); if (theme) document.body.className = theme;
  const saved = localStorage.getItem('tg_cloud_secret');
  if (saved) { document.getElementById('secret').value = saved; loadAll(false); }
};
</script>
</body>
</html>
"""

@app.get("/", response_class=HTMLResponse)
async def home():
    return HTML_UI

@app.get("/view", response_class=HTMLResponse)
async def viewer_portal():
    return VIEWER_UI

if __name__ == "__main__":
    uvicorn.run(app, host="0.0.0.0", port=int(os.environ.get("PORT", 10000)))
