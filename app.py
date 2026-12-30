import os
import re
from urllib.parse import quote
from contextlib import asynccontextmanager
from typing import Optional

from fastapi import FastAPI, HTTPException, Request, Query, Header, UploadFile, File, Form
from fastapi.responses import HTMLResponse, StreamingResponse, JSONResponse
from fastapi.middleware.cors import CORSMiddleware
from telethon import TelegramClient
from telethon.sessions import StringSession
from telethon.tl.types import DocumentAttributeFilename, DocumentAttributeVideo, DocumentAttributeAudio
import uvicorn

# ------------------ Configuration (Set in Render Env Vars) ------------------
API_ID = int(os.environ.get("API_ID", "0"))
API_HASH = os.environ.get("API_HASH", "")
BOT_TOKEN = os.environ.get("BOT_TOKEN", "")
CHANNEL_ID = int(os.environ.get("CHANNEL_ID", "0"))  # e.g. -1001234567890
API_SECRET = os.environ.get("API_SECRET", "admin123")
SESSION_STRING = os.environ.get("SESSION_STRING", "")  # Optional: Use User Session to read FULL channel history!

# ------------------ Telethon Client ------------------
# Note: Bot accounts can read recent/posted messages. To scan OLD history effortlessly,
# you can later add SESSION_STRING from your own account.
if SESSION_STRING:
    tg_client = TelegramClient(StringSession(SESSION_STRING), API_ID, API_HASH)
else:
    tg_client = TelegramClient("bot_session", API_ID, API_HASH)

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

app = FastAPI(title="Personal Telegram Cloud (No-JSON Edition)", lifespan=lifespan)

app.add_middleware(
    CORSMiddleware,
    allow_origins=["*"],
    allow_credentials=True,
    allow_methods=["*"],
    allow_headers=["*"],
)

# ------------------ Helpers ------------------
def verify_secret(secret: Optional[str]):
    if secret != API_SECRET:
        raise HTTPException(status_code=401, detail="Invalid API_SECRET")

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
    # Reads hashtags like #movie #tutorial #apk from Telegram caption
    return re.findall(r"#(\w+)", caption)

# ------------------ Live Channel API (Zero JSON) ------------------
@app.get("/api/files")
async def list_channel_files(
    media_type: Optional[str] = None,
    category: Optional[str] = None,
    limit: int = 200,
    x_api_secret: Optional[str] = Header(None)
):
    verify_secret(x_api_secret)
    if not CHANNEL_ID:
        raise HTTPException(status_code=500, detail="CHANNEL_ID is not set in Environment Variables")

    files = []
    all_cats = set()
    all_exts = set()

    async for msg in tg_client.iter_messages(CHANNEL_ID, limit=limit):
        if not msg.media or not (msg.document or msg.photo):
            continue

        fname = get_file_name(msg)
        ext = os.path.splitext(fname)[1].lower() or ".bin"
        size_bytes = msg.file.size if msg.file else 0
        mime = msg.file.mime_type if msg.file else "application/octet-stream"
        mtype = detect_media_type(mime, ext)
        cats = extract_categories(msg.text or "")

        all_exts.add(ext)
        for c in cats:
            all_cats.add(c)

        if media_type and media_type != "all" and mtype != media_type:
            continue
        if category and category != "all":
            if category == "Uncategorized" and cats:
                continue
            elif category != "Uncategorized" and category not in cats:
                continue

        files.append({
            "msg_id": msg.id,
            "name": fname,
            "extension": ext,
            "media_type": mtype,
            "categories": cats,
            "size_bytes": size_bytes,
            "size_str": format_size(size_bytes),
            "date": msg.date.strftime("%Y-%m-%d %H:%M") if msg.date else "",
            "caption": msg.text or ""
        })

    return {
        "files": files,
        "categories": sorted(list(all_cats)),
        "extensions": sorted(list(all_exts))
    }

@app.get("/api/stream/{msg_id}")
async def stream_file(
    msg_id: int,
    request: Request,
    download: int = Query(0),
    secret: Optional[str] = Query(None)
):
    verify_secret(secret)
    msg = await tg_client.get_messages(CHANNEL_ID, ids=msg_id)
    if not msg or not msg.media:
        raise HTTPException(status_code=404, detail="File not found in Telegram channel")

    file_size = msg.file.size
    fname = get_file_name(msg)
    encoded_name = quote(fname)
    mime = msg.file.mime_type or "application/octet-stream"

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

@app.post("/api/upload")
async def upload_to_channel(
    file: UploadFile = File(...),
    categories: str = Form(""),
    x_api_secret: Optional[str] = Header(None)
):
    verify_secret(x_api_secret)
    temp_path = f"/tmp/{file.filename}"
    try:
        with open(temp_path, "wb") as f:
            while chunk := await file.read(1024 * 1024):
                f.write(chunk)
        tags = " ".join([f"#{c.strip()}" for c in categories.split(",") if c.strip()])
        caption = f"{file.filename}\n{tags}".strip()
        msg = await tg_client.send_file(CHANNEL_ID, temp_path, caption=caption, supports_streaming=True)
        return {"status": "uploaded", "msg_id": msg.id, "name": file.filename}
    finally:
        if os.path.exists(temp_path):
            os.remove(temp_path)

@app.delete("/api/files/{msg_id}")
async def delete_from_channel(msg_id: int, x_api_secret: Optional[str] = Header(None)):
    verify_secret(x_api_secret)
    await tg_client.delete_messages(CHANNEL_ID, msg_id)
    return {"status": "deleted"}

# ------------------ Modern Dark Netflix/Drive UI ------------------
HTML_UI = """<!DOCTYPE html>
<html lang="en">
<head>
<meta charset="UTF-8">
<meta name="viewport" content="width=device-width, initial-scale=1.0">
<title>My Personal Cloud</title>
<style>
  :root { --bg: #0b0d17; --card: #141827; --accent: #e50914; --text: #f3f4f6; --muted: #9ca3af; --border: #252b40; }
  * { box-sizing: border-box; font-family: 'Segoe UI', system-ui, sans-serif; }
  body { margin: 0; background: var(--bg); color: var(--text); padding: 20px; }
  .container { max-width: 1150px; margin: 0 auto; }
  h1 { margin: 0 0 12px; font-size: 26px; }
  .bar { display: flex; gap: 10px; flex-wrap: wrap; align-items: center; margin-bottom: 18px; }
  input, select, button { background: #0f1220; border: 1px solid var(--border); color: var(--text); padding: 10px 14px; border-radius: 8px; font-size: 14px; }
  button { background: var(--accent); border: none; font-weight: 600; cursor: pointer; }
  button:hover { opacity: 0.9; }
  .card { background: var(--card); border: 1px solid var(--border); border-radius: 14px; padding: 18px; margin-bottom: 20px; }
  .grid { display: grid; grid-template-columns: repeat(auto-fill, minmax(240px, 1fr)); gap: 16px; }
  .file-card { background: #0f1220; border: 1px solid var(--border); border-radius: 12px; padding: 14px; display: flex; flex-direction: column; gap: 8px; }
  .icon { font-size: 36px; text-align: center; background: #1a2035; border-radius: 10px; padding: 18px; }
  .badge { display: inline-block; background: #252b40; padding: 2px 8px; border-radius: 99px; font-size: 11px; margin-right: 4px; }
  .muted { color: var(--muted); font-size: 12px; }
  .btn-sm { padding: 6px 10px; font-size: 12px; background: #252b40; }
  .btn-del { background: #7f1d1d; }
</style>
</head>
<body>
<div class="container">
  <h1>☁️ Personal Telegram Cloud</h1>
  <div class="bar">
    <input type="password" id="secret" placeholder="Enter API_SECRET" style="width:220px;">
    <select id="typeFilter" onchange="loadFiles()">
      <option value="all">All Media</option>
      <option value="video">Videos</option>
      <option value="audio">Audio</option>
      <option value="photo">Photos</option>
      <option value="file">Documents/Apps</option>
    </select>
    <select id="catFilter" onchange="loadFiles()">
      <option value="all">All Categories</option>
      <option value="Uncategorized">Uncategorized</option>
    </select>
    <button onclick="loadFiles()">🔄 Sync Channel</button>
    <span id="status" class="muted"></span>
  </div>

  <div class="card">
    <h3 style="margin-top:0;">📤 Upload Directly to Telegram (No Chunking, Up to 2GB)</h3>
    <div class="bar" style="margin-bottom:0;">
      <input type="file" id="fileInput">
      <input type="text" id="catInput" placeholder="Tags (e.g. movie, apk, tutorial)" style="width:250px;">
      <button onclick="uploadFile()">Upload</button>
      <span id="uploadMsg" class="muted"></span>
    </div>
  </div>

  <div id="grid" class="grid"></div>
</div>

<script>
const getSecret = () => document.getElementById('secret').value || localStorage.getItem('tg_cloud_secret') || '';

async function loadFiles() {
  const s = getSecret();
  localStorage.setItem('tg_cloud_secret', s);
  const t = document.getElementById('typeFilter').value;
  const c = document.getElementById('catFilter').value;
  document.getElementById('status').innerText = '⏳ Scanning Telegram channel...';

  const res = await fetch(`/api/files?media_type=${t}&category=${c}`, { headers: { 'X-API-Secret': s } });
  if (!res.ok) { document.getElementById('status').innerText = '❌ Wrong API_SECRET or Server Error'; return; }
  const data = await res.json();

  const catSel = document.getElementById('catFilter');
  const currentCat = catSel.value;
  catSel.innerHTML = '<option value="all">All Categories</option><option value="Uncategorized">Uncategorized</option>' +
    data.categories.map(x => `<option value="${x}">${x}</option>`).join('');
  catSel.value = currentCat;

  document.getElementById('status').innerText = `✅ Live | ${data.files.length} files`;
  document.getElementById('grid').innerHTML = data.files.map(f => {
    const ico = f.media_type==='video'?'🎬':f.media_type==='audio'?'🎵':f.media_type==='photo'?'🖼️':'📁';
    const badges = f.categories.length ? f.categories.map(x => `<span class="badge">#${x}</span>`).join('') : '<span class="badge">Uncategorized</span>';
    return `<div class="file-card">
      <div class="icon">${ico}</div>
      <div style="font-weight:600;white-space:nowrap;overflow:hidden;text-overflow:ellipsis;" title="${f.name}">${f.name}</div>
      <div class="muted">${f.size_str} • ${f.extension} • ${f.date}</div>
      <div>${badges}</div>
      <div class="bar" style="margin:6px 0 0;">
        <a href="/api/stream/${f.msg_id}?download=1&secret=${encodeURIComponent(s)}" style="text-decoration:none;"><button class="btn-sm">⬇ Download</button></a>
        ${f.media_type==='video'||f.media_type==='audio'?`<a href="/api/stream/${f.msg_id}?download=0&secret=${encodeURIComponent(s)}" target="_blank" style="text-decoration:none;"><button class="btn-sm">▶ Play</button></a>`:''}
        <button class="btn-sm btn-del" onclick="delFile(${f.msg_id})">🗑</button>
      </div>
    </div>`;
  }).join('');
}

async function uploadFile() {
  const file = document.getElementById('fileInput').files[0];
  if (!file) return alert('Select a file first');
  const fd = new FormData();
  fd.append('file', file);
  fd.append('categories', document.getElementById('catInput').value);
  document.getElementById('uploadMsg').innerText = '⏳ Uploading to Telegram...';
  const res = await fetch('/api/upload', { method: 'POST', headers: { 'X-API-Secret': getSecret() }, body: fd });
  document.getElementById('uploadMsg').innerText = res.ok ? '✅ Uploaded!' : '❌ Failed';
  loadFiles();
}

async function delFile(id) {
  if (!confirm('Delete this message from Telegram?')) return;
  await fetch(`/api/files/${id}`, { method: 'DELETE', headers: { 'X-API-Secret': getSecret() } });
  loadFiles();
}

window.onload = () => {
  const saved = localStorage.getItem('tg_cloud_secret');
  if (saved) { document.getElementById('secret').value = saved; loadFiles(); }
};
</script>
</body>
</html>
"""

@app.get("/", response_class=HTMLResponse)
async def home():
    return HTML_UI

if __name__ == "__main__":
    uvicorn.run(app, host="0.0.0.0", port=int(os.environ.get("PORT", 10000)))
