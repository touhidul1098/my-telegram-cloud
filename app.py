import os
import re
from urllib.parse import quote
from contextlib import asynccontextmanager
from typing import Optional

from fastapi import FastAPI, HTTPException, Request, Query, Header, UploadFile, File, Form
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

app = FastAPI(title="Personal Telegram Cloud (Pro Edition)", lifespan=lifespan)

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
    return re.findall(r"#(\w+)", caption)

# ------------------ Live Channel API ------------------
@app.get("/api/files")
async def list_channel_files(
    media_type: Optional[str] = None,
    category: Optional[str] = None,
    limit: int = 200,
    x_api_secret: Optional[str] = Header(None)
):
    verify_secret(x_api_secret)
    if not CHANNEL_ID:
        raise HTTPException(status_code=500, detail="CHANNEL_ID is not set")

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

        if media_type and media_type != "all":
            if media_type == "file" and mtype not in ["file", "pdf", "text"]:
                continue
            elif media_type != "file" and mtype != media_type:
                continue

        if category and category != "all":
            if category == "Uncategorized" and cats:
                continue
            elif category != "Uncategorized" and category not in cats:
                continue

        has_thumb = bool(msg.photo or (msg.document and getattr(msg.document, "thumbs", None)))

        files.append({
            "msg_id": msg.id,
            "name": fname,
            "extension": ext,
            "media_type": mtype,
            "categories": cats,
            "size_bytes": size_bytes,
            "size_str": format_size(size_bytes),
            "date": msg.date.strftime("%Y-%m-%d %H:%M") if msg.date else "",
            "caption": msg.text or "",
            "has_thumb": has_thumb
        })

    return {
        "files": files,
        "categories": sorted(list(all_cats)),
        "extensions": sorted(list(all_exts))
    }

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

    return Response(
        content=data,
        media_type="image/jpeg",
        headers={"Cache-Control": "public, max-age=86400"}
    )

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
  .container { max-width: 1180px; margin: 0 auto; }
  h1 { margin: 0 0 12px; font-size: 26px; }
  .bar { display: flex; gap: 10px; flex-wrap: wrap; align-items: center; margin-bottom: 18px; }
  input, select, button { background: #0f1220; border: 1px solid var(--border); color: var(--text); padding: 10px 14px; border-radius: 8px; font-size: 14px; }
  button { background: var(--accent); border: none; font-weight: 600; cursor: pointer; }
  button:hover { opacity: 0.9; }
  button:disabled { opacity: 0.5; cursor: not-allowed; }
  .card { background: var(--card); border: 1px solid var(--border); border-radius: 14px; padding: 18px; margin-bottom: 20px; }
  .grid { display: grid; grid-template-columns: repeat(auto-fill, minmax(250px, 1fr)); gap: 16px; }
  .file-card { background: #0f1220; border: 1px solid var(--border); border-radius: 12px; padding: 12px; display: flex; flex-direction: column; gap: 8px; overflow: hidden; }
  .thumb-box { width: 100%; height: 145px; background: #1a2035; border-radius: 9px; overflow: hidden; display: flex; align-items: center; justify-content: center; font-size: 38px; cursor: pointer; }
  .thumb-box img { width: 100%; height: 100%; object-fit: cover; display: block; }
  .badge { display: inline-block; background: #252b40; padding: 2px 8px; border-radius: 99px; font-size: 11px; margin-right: 4px; }
  .muted { color: var(--muted); font-size: 12px; }
  .btn-sm { padding: 6px 10px; font-size: 12px; background: #252b40; }
  .btn-del { background: #7f1d1d; }

  /* Progress Bar */
  .progress-wrap { display: none; margin-top: 12px; }
  .progress-wrap.active { display: block; }
  .progress-track { width: 100%; height: 10px; background: #0b0d17; border-radius: 99px; overflow: hidden; border: 1px solid var(--border); }
  .progress-fill { height: 100%; width: 0%; background: linear-gradient(90deg, #e50914, #ff4b2b); transition: width 0.2s ease; }

  /* Built-in File Viewer Modal */
  .modal { display: none; position: fixed; inset: 0; background: rgba(0,0,0,0.88); z-index: 1000; align-items: center; justify-content: center; padding: 20px; }
  .modal.open { display: flex; }
  .modal-box { background: var(--card); border: 1px solid var(--border); border-radius: 14px; width: 100%; max-width: 960px; max-height: 90vh; display: flex; flex-direction: column; overflow: hidden; }
  .modal-head { display: flex; justify-content: space-between; align-items: center; padding: 12px 16px; border-bottom: 1px solid var(--border); gap: 10px; }
  .modal-title { font-weight: 600; white-space: nowrap; overflow: hidden; text-overflow: ellipsis; }
  .modal-body { padding: 14px; overflow: auto; display: flex; justify-content: center; align-items: center; min-height: 220px; }
  .modal-body img { max-width: 100%; max-height: 75vh; border-radius: 8px; }
  .modal-body video { width: 100%; max-height: 75vh; border-radius: 8px; }
  .modal-body iframe { width: 100%; height: 75vh; border: none; border-radius: 8px; background: #fff; }
  .modal-body pre { width: 100%; max-height: 72vh; overflow: auto; background: #0b0d17; color: #e5e7eb; padding: 14px; border-radius: 8px; white-space: pre-wrap; word-break: break-word; font-family: Consolas, monospace; font-size: 13px; margin: 0; text-align: left; }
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
      <option value="file">Documents/Apps/Text</option>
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
      <input type="file" id="fileInput" onchange="showSelectedSize()">
      <span id="selectedSize" class="muted" style="font-weight:600; color:#fbbf24;"></span>
      <input type="text" id="catInput" placeholder="Tags (e.g. movie, apk, tutorial)" style="width:240px;">
      <button id="uploadBtn" onclick="uploadFile()">Upload</button>
      <button id="cancelBtn" class="btn-del" style="display:none;" onclick="cancelUpload()">✖ Cancel</button>
      <span id="uploadMsg" class="muted"></span>
    </div>
    <div id="progressWrap" class="progress-wrap">
      <div class="progress-track"><div id="progressFill" class="progress-fill"></div></div>
      <div id="progressText" class="muted" style="margin-top:6px;">0%</div>
    </div>
  </div>

  <div id="grid" class="grid"></div>
</div>

<!-- Viewer Modal -->
<div id="viewerModal" class="modal" onclick="if(event.target===this) closeViewer()">
  <div class="modal-box">
    <div class="modal-head">
      <div id="viewerTitle" class="modal-title">Preview</div>
      <div style="display:flex;gap:8px;">
        <a id="viewerDl" href="#" style="text-decoration:none;"><button class="btn-sm">⬇ Download</button></a>
        <button class="btn-sm" onclick="closeViewer()">✖ Close</button>
      </div>
    </div>
    <div id="viewerBody" class="modal-body"></div>
  </div>
</div>

<script>
let currentXhr = null;
const getSecret = () => document.getElementById('secret').value || localStorage.getItem('tg_cloud_secret') || '';

function formatBytes(b) {
  if (b < 1024) return b + ' B';
  if (b < 1024 * 1024) return (b / 1024).toFixed(1) + ' KB';
  if (b < 1024 * 1024 * 1024) return (b / (1024 * 1024)).toFixed(2) + ' MB';
  return (b / (1024 * 1024 * 1024)).toFixed(2) + ' GB';
}

function showSelectedSize() {
  const file = document.getElementById('fileInput').files[0];
  document.getElementById('selectedSize').innerText = file ? `📦 ${formatBytes(file.size)}` : '';
}

function iconFor(type) {
  if (type === 'video') return '🎬';
  if (type === 'audio') return '🎵';
  if (type === 'photo') return '🖼️';
  if (type === 'pdf') return '📕';
  if (type === 'text') return '📄';
  return '📁';
}

async function openViewer(id, name, type) {
  const s = getSecret();
  const url = `/api/stream/${id}?download=0&secret=${encodeURIComponent(s)}`;
  const dlUrl = `/api/stream/${id}?download=1&secret=${encodeURIComponent(s)}`;
  document.getElementById('viewerTitle').innerText = name;
  document.getElementById('viewerDl').href = dlUrl;
  const body = document.getElementById('viewerBody');
  document.getElementById('viewerModal').classList.add('open');

  if (type === 'video') {
    body.innerHTML = `<video src="${url}" controls autoplay></video>`;
  } else if (type === 'audio') {
    body.innerHTML = `<audio src="${url}" controls autoplay style="width:100%;"></audio>`;
  } else if (type === 'photo') {
    body.innerHTML = `<img src="${url}" alt="${name}">`;
  } else if (type === 'pdf') {
    body.innerHTML = `<iframe src="${url}"></iframe>`;
  } else if (type === 'text') {
    body.innerHTML = `<div class="muted">⏳ Loading file content...</div>`;
    const r = await fetch(url);
    const txt = await r.text();
    const pre = document.createElement('pre');
    pre.textContent = txt;
    body.innerHTML = '';
    body.appendChild(pre);
  }
}

function closeViewer() {
  document.getElementById('viewerModal').classList.remove('open');
  document.getElementById('viewerBody').innerHTML = '';
}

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
    const ico = iconFor(f.media_type);
    const safeName = f.name.replace(/'/g, "\\'");
    const canView = ['video','audio','photo','pdf','text'].includes(f.media_type);
    const viewAction = canView ? `onclick="openViewer(${f.msg_id}, '${safeName}', '${f.media_type}')"` : '';
    const thumbHtml = f.has_thumb
      ? `<img src="/api/thumb/${f.msg_id}?secret=${encodeURIComponent(s)}" loading="lazy" onerror="this.style.display='none'; this.parentElement.innerHTML='${ico}';">`
      : ico;
    const badges = f.categories.length ? f.categories.map(x => `<span class="badge">#${x}</span>`).join('') : '<span class="badge">Uncategorized</span>';
    const viewLabel = f.media_type==='video'||f.media_type==='audio' ? '▶ Play' : (f.media_type==='text' ? '📖 Read' : '👁 View');
    return `<div class="file-card">
      <div class="thumb-box" ${viewAction}>${thumbHtml}</div>
      <div style="font-weight:600;white-space:nowrap;overflow:hidden;text-overflow:ellipsis;" title="${f.name}">${f.name}</div>
      <div class="muted">${f.size_str} • ${f.extension} • ${f.date}</div>
      <div>${badges}</div>
      <div class="bar" style="margin:6px 0 0;">
        <a href="/api/stream/${f.msg_id}?download=1&secret=${encodeURIComponent(s)}" style="text-decoration:none;"><button class="btn-sm">⬇ Download</button></a>
        ${canView ? `<button class="btn-sm" ${viewAction}>${viewLabel}</button>` : ''}
        <button class="btn-sm btn-del" onclick="delFile(${f.msg_id})">🗑</button>
      </div>
    </div>`;
  }).join('');
}

function uploadFile() {
  const file = document.getElementById('fileInput').files[0];
  if (!file) return alert('Select a file first');

  const fd = new FormData();
  fd.append('file', file);
  fd.append('categories', document.getElementById('catInput').value);

  const uploadBtn = document.getElementById('uploadBtn');
  const cancelBtn = document.getElementById('cancelBtn');
  const uploadMsg = document.getElementById('uploadMsg');
  const wrap = document.getElementById('progressWrap');
  const fill = document.getElementById('progressFill');
  const text = document.getElementById('progressText');

  uploadBtn.disabled = true;
  cancelBtn.style.display = 'inline-block';
  wrap.classList.add('active');
  fill.style.width = '0%';
  text.innerText = '0% • Starting upload...';
  uploadMsg.innerText = '';

  currentXhr = new XMLHttpRequest();
  currentXhr.open('POST', '/api/upload', true);
  currentXhr.setRequestHeader('X-API-Secret', getSecret());

  currentXhr.upload.onprogress = (e) => {
    if (e.lengthComputable) {
      const pct = Math.round((e.loaded / e.total) * 100);
      fill.style.width = pct + '%';
      if (pct < 100) {
        text.innerText = `${pct}% • ${formatBytes(e.loaded)} / ${formatBytes(e.total)}`;
      } else {
        text.innerText = `100% • Sending to Telegram server, please wait...`;
      }
    }
  };

  currentXhr.onload = () => {
    uploadBtn.disabled = false;
    cancelBtn.style.display = 'none';
    if (currentXhr.status >= 200 && currentXhr.status < 300) {
      uploadMsg.innerText = '✅ Uploaded!';
      text.innerText = 'Done!';
      loadFiles();
    } else {
      uploadMsg.innerText = '❌ Upload Failed';
      text.innerText = `Error ${currentXhr.status}`;
    }
    currentXhr = null;
  };

  currentXhr.onerror = () => {
    uploadBtn.disabled = false;
    cancelBtn.style.display = 'none';
    uploadMsg.innerText = '❌ Network Error';
    currentXhr = null;
  };

  currentXhr.onabort = () => {
    uploadBtn.disabled = false;
    cancelBtn.style.display = 'none';
    uploadMsg.innerText = '⚠️ Upload Cancelled';
    text.innerText = 'Cancelled';
    fill.style.width = '0%';
    currentXhr = null;
  };

  currentXhr.send(fd);
}

function cancelUpload() {
  if (currentXhr) {
    currentXhr.abort();
  }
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
