"""Rave sync — all phones play the same track in sync. No app, just a URL."""

import asyncio
import json
import os
import sqlite3
import time
from pathlib import Path

from fastapi import FastAPI, WebSocket, WebSocketDisconnect, UploadFile, File, Request
from fastapi.responses import FileResponse, JSONResponse
from starlette.staticfiles import StaticFiles

HERE = Path(__file__).parent
TRACKS = HERE / "tracks"
TRACKS.mkdir(exist_ok=True)
COVERS = HERE / "covers"
COVERS.mkdir(exist_ok=True)
COOKIES = HERE / "cookies.txt"
DB_PATH = HERE / "tracks.db"

DJ_PIN = os.environ.get("DJ_PIN", "")  # set to require PIN for DJ control

_src = os.environ.get("SOURCE_IP")
YT_DLP = [
    "/usr/bin/yt-dlp",
    *(["--source-address", _src] if _src else []),
    "--cookies-from-browser", "firefox",
]


# ── Database ──────────────────────────────────────────────────

def _init_db() -> sqlite3.Connection:
    conn = sqlite3.connect(DB_PATH)
    conn.execute("PRAGMA journal_mode=WAL")
    conn.execute("""CREATE TABLE IF NOT EXISTS tracks (
        filename TEXT PRIMARY KEY,
        query    TEXT,
        source   TEXT,
        size     INTEGER,
        added    REAL DEFAULT (unixepoch())
    )""")
    conn.commit()
    # index files on disk not yet in db
    known = {r[0] for r in conn.execute("SELECT filename FROM tracks")}
    for f in TRACKS.iterdir():
        if f.is_file() and not f.name.startswith(".") and f.name not in known:
            conn.execute("INSERT INTO tracks (filename, size) VALUES (?,?)",
                         (f.name, f.stat().st_size))
    # purge rows whose files are gone
    for (name,) in conn.execute("SELECT filename FROM tracks").fetchall():
        if not (TRACKS / name).exists():
            conn.execute("DELETE FROM tracks WHERE filename=?", (name,))
    conn.commit()
    return conn


db = _init_db()


def db_add(filename: str, query: str = "", source: str = ""):
    size = (TRACKS / filename).stat().st_size if (TRACKS / filename).exists() else 0
    db.execute("INSERT OR REPLACE INTO tracks (filename,query,source,size) VALUES (?,?,?,?)",
               (filename, query, source, size))
    db.commit()


def db_find(query: str) -> str | None:
    row = db.execute("SELECT filename FROM tracks WHERE query=?", (query,)).fetchone()
    return row[0] if row and (TRACKS / row[0]).exists() else None


def db_list() -> list[dict]:
    rows = db.execute(
        "SELECT filename,query,source,size,added FROM tracks ORDER BY added DESC"
    ).fetchall()
    return [{"name": r[0], "query": r[1] or "", "source": r[2] or "",
             "size": r[3] or 0, "added": r[4] or 0,
             "cover": _has_cover(r[0])} for r in rows]


def db_remove(filename: str):
    db.execute("DELETE FROM tracks WHERE filename=?", (filename,))
    db.commit()
    p = TRACKS / filename
    if p.exists():
        p.unlink()


def _has_cover(filename: str) -> bool:
    stem = Path(filename).stem
    return any((COVERS / f"{stem}.{ext}").exists() for ext in ("jpg", "webp", "png"))


# ── Sync state ────────────────────────────────────────────────

clients: dict[str, dict] = {}       # cid → {ws, name, avatar}
banned: set[str] = set()             # banned IPs
host_id: str | None = None
current_track: str | None = None
play_started_at: int | None = None   # server ms when pos was 0
is_playing: bool = False
pause_pos_ms: int = 0                # ms position when paused
BUFFER_MS = 2500                     # buffer window for new tracks


def now_ms() -> int:
    return int(time.time() * 1000)


def peer_list() -> list[dict]:
    return [{"id": cid, "name": c["name"], "avatar": c.get("avatar", "⚡"),
             "is_host": cid == host_id} for cid, c in clients.items()]


async def broadcast(msg: dict, exclude: str | None = None):
    data = json.dumps(msg)
    for cid, c in list(clients.items()):
        if cid == exclude:
            continue
        try:
            await c["ws"].send_text(data)
        except Exception:
            clients.pop(cid, None)


# ── App ───────────────────────────────────────────────────────

app = FastAPI(title="rave-sync", docs_url=None, redoc_url=None)


@app.get("/")
async def index():
    return FileResponse(HERE / "sync.html")


@app.get("/api/tracks")
async def list_tracks():
    return db_list()


@app.get("/api/suggest")
async def suggest(q: str = ""):
    """Proxy YouTube search suggestions to avoid CORS."""
    q = q.strip()
    if len(q) < 2:
        return []
    import urllib.request, urllib.parse
    url = "https://suggestqueries-clients6.youtube.com/complete/search?" + urllib.parse.urlencode(
        {"client": "youtube", "q": q, "ds": "yt", "hl": "en"}
    )
    try:
        req = urllib.request.Request(url, headers={"User-Agent": "Mozilla/5.0"})
        with urllib.request.urlopen(req, timeout=3) as r:
            # Response is JSONP: window.google.ac.h([...])
            raw = r.read().decode("utf-8", errors="replace")
            start = raw.index("(") + 1
            end = raw.rindex(")")
            data = json.loads(raw[start:end])
            return [s[0] for s in data[1]][:8]
    except Exception:
        return []


@app.post("/upload")
async def upload(file: UploadFile = File(...)):
    name = Path(file.filename or "track.mp3").name
    dest = TRACKS / name
    with open(dest, "wb") as f:
        while chunk := await file.read(65536):
            f.write(chunk)
    db_add(name, source="upload")
    await broadcast({"type": "tracks_changed"})
    return {"ok": True, "name": name}


@app.post("/grab")
async def grab(request: Request):
    body = await request.json()
    q = body.get("q", "").strip()
    if not q:
        return JSONResponse({"error": "empty"}, status_code=400)

    is_url = q.startswith("http://") or q.startswith("https://")
    is_spotify = "spotify" in q

    cached = db_find(q)
    if cached:
        await broadcast({"type": "grab_status", "status": "done", "name": cached})
        return {"ok": True, "name": cached, "cached": True}

    import re as _re

    async def _status(text: str, pct: int | None = None):
        msg = {"type": "grab_status", "status": text}
        if pct is not None:
            msg["pct"] = pct
        await broadcast(msg)

    async def _stream_ytdlp(proc, phase="downloading"):
        """Read yt-dlp stderr line by line, broadcast progress."""
        last_pct = 0
        while True:
            line = await proc.stderr.readline()
            if not line:
                break
            text = line.decode(errors="replace").strip()
            if not text:
                continue
            # Send raw log line for terminal display
            await broadcast({"type": "grab_log", "line": text[:120]})
            # Parse "[download]  45.2% of 50.00MiB"
            m = _re.search(r'\[download\]\s+([\d.]+)%', text)
            if m:
                pct = min(int(float(m.group(1))), 99)
                if pct > last_pct + 2:  # don't spam tiny increments
                    last_pct = pct
                    await _status(f"{phase} {pct}%", pct)
            elif "[ExtractAudio]" in text or "Post-process" in text:
                await _status("converting...", 95)
            elif "[download] Destination" in text:
                await _status("downloading...", 10)

    async def run():
        await _status("searching...", 5)
        try:
            if is_spotify:
                await _status("downloading from spotify...", 15)
                proc = await asyncio.create_subprocess_exec(
                    "uv", "run", "spotdl", "download", q,
                    "--output", str(TRACKS / "{title} - {artist}.{output-ext}"),
                    "--format", "opus",
                    stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.STDOUT,
                )
                stdout, _ = await proc.communicate()
                if proc.returncode != 0:
                    raise RuntimeError(stdout.decode(errors="replace")[:300])
                files = sorted(TRACKS.iterdir(), key=lambda f: f.stat().st_mtime)
                name = files[-1].name if files else "unknown"
                source = "spotify"
            else:
                search = q if is_url else f"ytsearch:{q}"
                cmd = [
                    *YT_DLP,
                    "--no-warnings", "--newline",
                    "-x", "--audio-format", "opus",
                    "-o", str(TRACKS / "%(title)s.%(ext)s"),
                    "--write-thumbnail", "--convert-thumbnails", "jpg",
                    "-o", f"thumbnail:{COVERS}/%(title)s.%(ext)s",
                    "--no-playlist", "--print", "after_move:filename",
                    search,
                ]
                print(f"[grab] {' '.join(cmd)}", flush=True)
                proc = await asyncio.create_subprocess_exec(
                    *cmd,
                    stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.PIPE,
                )
                # Stream stderr for progress, read stdout separately
                stdout_data, _ = await asyncio.gather(
                    proc.stdout.read(),
                    _stream_ytdlp(proc),
                )
                await proc.wait()
                output = stdout_data.decode(errors="replace").strip()
                if proc.returncode != 0:
                    raise RuntimeError(output[:300])
                await _status("finalizing...", 97)
                # --print gives .webm but -x converts to .opus; find actual file
                printed = Path(output.strip().split("\n")[-1])
                stem = printed.stem
                actual = None
                for ext in (".opus", ".webm", ".m4a", ".ogg", ".mp3"):
                    candidate = TRACKS / (stem + ext)
                    if candidate.exists():
                        actual = candidate
                        break
                name = actual.name if actual else printed.name
                source = "youtube"
                # Move cues to front for instant seek
                fpath = TRACKS / name
                tmp = fpath.with_suffix(".tmp" + fpath.suffix)
                opt = await asyncio.create_subprocess_exec(
                    "ffmpeg", "-y", "-i", str(fpath), "-c", "copy",
                    "-reserve_index_space", "50k", str(tmp),
                    stdout=asyncio.subprocess.DEVNULL, stderr=asyncio.subprocess.DEVNULL,
                )
                await opt.communicate()
                if opt.returncode == 0 and tmp.exists():
                    tmp.rename(fpath)

            db_add(name, query=q, source=source)
            await broadcast({"type": "tracks_changed"})
            await _status("done", 100)
            await broadcast({"type": "grab_status", "status": "done", "name": name})
        except Exception as e:
            import traceback; traceback.print_exc()
            await broadcast({"type": "grab_status", "status": f"error: {str(e)[:200]}"})

    asyncio.create_task(run())
    return {"ok": True}


@app.get("/cover/{name:path}")
async def cover(name: str):
    stem = Path(name).stem
    for ext in ("jpg", "webp", "png"):
        p = COVERS / f"{stem}.{ext}"
        if p.exists():
            return FileResponse(p, headers={"Cache-Control": "public, max-age=86400"})
    return JSONResponse({"error": "not found"}, status_code=404)


@app.delete("/tracks/{name:path}")
async def delete_track(name: str):
    if not name or "/" in name:
        return JSONResponse({"error": "bad name"}, status_code=400)
    db_remove(name)
    await broadcast({"type": "tracks_changed"})
    return {"ok": True}


# ── Recognition ───────────────────────────────────────────────

async def _recognize_clip(path: Path, offset_s: float = 0, duration_s: float = 12) -> dict:
    """Extract clip, fingerprint with shazamio algorithm, query Shazam API."""
    import array, struct, uuid, urllib.request, urllib.parse

    # 1. Extract 16kHz mono s16le PCM with ffmpeg
    cmd = ["ffmpeg", "-y", "-ss", str(offset_s), "-t", str(duration_s),
           "-i", str(path), "-ar", "16000", "-ac", "1", "-f", "s16le", "-"]
    proc = await asyncio.create_subprocess_exec(
        *cmd, stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.DEVNULL)
    pcm, _ = await proc.communicate()
    if not pcm:
        return {"error": "ffmpeg failed to extract audio"}

    # 2. Convert to list of signed 16-bit ints
    samples = list(array.array("h", pcm))

    # 3. Generate signature using pure Python algorithm (extracted from shazamio)
    from shazam.algorithm import SignatureGenerator
    sg = SignatureGenerator()
    sg.feed_input(samples)
    sg.MAX_TIME_SECONDS = 12
    # Skip to middle of clip for better fingerprint
    if len(samples) > 16000 * 24:
        sg.samples_processed = 16000 * (len(samples) // 16000 // 2 - 6)
    sig = sg.get_next_signature()
    if sig is None:
        return {"error": "no signature generated"}

    # 4. Build Shazam API request
    uri = sig.encode_to_uri()
    samplems = int(sig.number_samples / sig.sample_rate_hz * 1000)
    ts = int(time.time() * 1000)
    body = json.dumps({
        "timezone": "Europe/Berlin",
        "signature": {"uri": uri, "samplems": samplems},
        "timestamp": ts, "context": {}, "geolocation": {},
    }).encode()

    u1, u2 = str(uuid.uuid4()).upper(), str(uuid.uuid4()).upper()
    url = (f"https://amp.shazam.com/discovery/v5/en/GB/iphone/-/tag/{u1}/{u2}"
           "?sync=true&webv3=true&sampling=true&connected=&shazamapiversion=v3"
           "&sharehub=true&hubv5minorversion=v5.1&hidelb=true&video=v3")

    req = urllib.request.Request(url, data=body, method="POST", headers={
        "Content-Type": "application/json",
        "X-Shazam-Platform": "IPHONE",
        "X-Shazam-AppVersion": "14.1.0",
        "User-Agent": "com.shazam.iphone/14.1.0 (iPhone; iOS 17.0; Scale/3.00)",
    })
    try:
        with urllib.request.urlopen(req, timeout=10) as r:
            return json.loads(r.read())
    except Exception as e:
        return {"error": f"shazam api: {e}"}


@app.post("/api/recognize")
async def recognize(request: Request):
    """Recognize current track at given position."""
    body = await request.json()
    track = body.get("track", current_track)
    pos_s = body.get("pos_s", 0)
    if not track:
        return JSONResponse({"error": "no track"}, status_code=400)
    path = TRACKS / track
    if not path.exists():
        return JSONResponse({"error": "track not found"}, status_code=404)
    # Take 12s clip starting 5s before requested position for context
    start = max(0, pos_s - 5)
    result = await _recognize_clip(path, offset_s=start, duration_s=12)
    # Parse result
    matches = result.get("matches", [])
    track_info = result.get("track", {})
    if track_info:
        return {"found": True, "title": track_info.get("title", ""),
                "artist": track_info.get("subtitle", ""),
                "album": track_info.get("sections", [{}])[0].get("metadata", [{}])[0].get("text", "") if track_info.get("sections") else "",
                "cover": track_info.get("images", {}).get("coverart", ""),
                "url": track_info.get("url", ""),
                "shazam": track_info}
    return {"found": False, "matches": len(matches), "raw": result.get("error", "")}


@app.post("/api/capture")
async def capture(request: Request):
    """Record phone screen via scrcpy for N seconds, return download URL."""
    body = await request.json()
    secs = min(body.get("seconds", 15), 60)
    out = HERE / "capture.mp4"
    proc = await asyncio.create_subprocess_exec(
        "scrcpy", "--no-window", f"--record={out}", f"--time-limit={secs}",
        "--audio-source=output",
        stdout=asyncio.subprocess.DEVNULL, stderr=asyncio.subprocess.DEVNULL)
    await proc.communicate()
    if out.exists():
        # Compress for sharing
        compressed = HERE / "capture_share.mp4"
        opt = await asyncio.create_subprocess_exec(
            "ffmpeg", "-y", "-i", str(out), "-c:v", "libx264", "-crf", "26",
            "-preset", "fast", "-vf", "scale=720:-2", "-c:a", "aac", "-b:a", "128k",
            "-movflags", "+faststart", str(compressed),
            stdout=asyncio.subprocess.DEVNULL, stderr=asyncio.subprocess.DEVNULL)
        await opt.communicate()
        final = compressed if compressed.exists() else out
        return {"ok": True, "url": f"/capture/{final.name}", "size": final.stat().st_size}
    return JSONResponse({"error": "recording failed"}, status_code=500)


@app.get("/capture/{name}")
async def get_capture(name: str):
    p = HERE / name
    if p.exists() and p.suffix == ".mp4":
        return FileResponse(p, media_type="video/mp4",
                           headers={"Content-Disposition": f'attachment; filename="{name}"'})
    return JSONResponse({"error": "not found"}, status_code=404)


# ── WebSocket sync ────────────────────────────────────────────

@app.websocket("/ws")
async def ws_endpoint(ws: WebSocket):
    global host_id, current_track, play_started_at, is_playing, pause_pos_ms
    await ws.accept()

    cid = os.urandom(4).hex()
    client_ip = ws.client.host if ws.client else ""
    if client_ip in banned:
        await ws.close(1008, "banned")
        return
    clients[cid] = {"ws": ws, "name": f"node-{cid[:4]}", "avatar": "⚡", "ip": client_ip}

    first_host = host_id is None and not DJ_PIN
    if first_host:
        host_id = cid

    hello = {"type": "hello", "id": cid, "is_host": first_host, "needs_pin": bool(DJ_PIN), "peers": peer_list()}
    if current_track:
        if is_playing and play_started_at:
            hello["now_playing"] = {"track": current_track, "elapsed_ms": now_ms() - play_started_at}
        elif not is_playing and pause_pos_ms > 0:
            hello["paused"] = {"track": current_track, "pos_ms": pause_pos_ms}
    await ws.send_text(json.dumps(hello))
    await broadcast({"type": "peers", "peers": peer_list()}, exclude=cid)

    try:
        while True:
            data = json.loads(await ws.receive_text())
            t = data.get("type")

            if t == "ping":
                await ws.send_text(json.dumps({
                    "type": "pong", "client_ts": data["ts"], "server_ts": now_ms(),
                }))

            elif t == "set_name":
                if cid in clients:
                    name = data.get("name", "").strip()[:20]
                    avatar = data.get("avatar", "").strip()
                    if name:
                        clients[cid]["name"] = name
                    if avatar:
                        clients[cid]["avatar"] = avatar[:2]
                    await broadcast({"type": "peers", "peers": peer_list()})

            elif t == "claim_dj":
                if DJ_PIN and data.get("pin") != DJ_PIN:
                    await ws.send_text(json.dumps({"type": "pin_fail"}))
                    continue
                host_id = cid
                clients[cid]["admin"] = True
                await broadcast({"type": "peers", "peers": peer_list()})
                await ws.send_text(json.dumps({"type": "you_are_host"}))

            # ── play: new track or resume ──
            elif t == "play":
                if cid == host_id or host_id not in clients:
                    if host_id not in clients:
                        host_id = cid
                    track = data.get("track")
                    from_ms = data.get("pos_ms", 0)
                    new_track = track != current_track or from_ms == 0
                    current_track = track
                    pause_pos_ms = 0
                    is_playing = True
                    if new_track:
                        # new track / restart → future start with buffer
                        play_started_at = now_ms() + BUFFER_MS
                    else:
                        # resume from position → instant
                        play_started_at = now_ms() - from_ms
                    await broadcast({"type": "play", "track": track,
                                     "start_ts": play_started_at})

            # ── pause: freeze at position ──
            elif t == "pause":
                if cid == host_id or host_id not in clients:
                    pause_pos_ms = data.get("pos_ms", 0)
                    is_playing = False
                    await broadcast({"type": "pause", "track": current_track,
                                     "pos_ms": pause_pos_ms})

            # ── seek: DJ moved the playhead ──
            elif t == "seek":
                if cid == host_id and current_track:
                    pos = data.get("pos_ms", 0)
                    if is_playing:
                        play_started_at = now_ms() - pos
                    else:
                        pause_pos_ms = pos
                    await broadcast({"type": "seek", "pos_ms": pos}, exclude=cid)

            # ── sync: follower asks "where are we?" ──
            elif t == "sync":
                if is_playing and current_track and play_started_at:
                    elapsed = now_ms() - play_started_at
                    await ws.send_text(json.dumps({
                        "type": "sync", "track": current_track,
                        "pos_ms": elapsed, "server_ts": now_ms()}))
                elif not is_playing and current_track:
                    await ws.send_text(json.dumps({
                        "type": "sync", "track": current_track,
                        "pos_ms": pause_pos_ms, "paused": True,
                        "server_ts": now_ms()}))

            elif t == "kick":
                if cid == host_id:
                    target = data.get("target")
                    if target and target in clients and target != host_id:
                        tip = clients[target].get("ip", "")
                        if tip:
                            banned.add(tip)
                        try:
                            await clients[target]["ws"].send_text(
                                json.dumps({"type": "kicked"}))
                            await clients[target]["ws"].close()
                        except Exception:
                            pass
                        clients.pop(target, None)
                        await broadcast({"type": "peers", "peers": peer_list()})

            elif t == "unban":
                if cid == host_id:
                    banned.clear()
                    await ws.send_text(json.dumps({"type": "info", "msg": "bans cleared"}))

            elif t == "stop":
                if cid == host_id or host_id not in clients:
                    is_playing = False
                    current_track = None
                    play_started_at = None
                    pause_pos_ms = 0
                    await broadcast({"type": "stop"})

    except (WebSocketDisconnect, RuntimeError):
        pass
    finally:
        clients.pop(cid, None)
        if host_id == cid:
            # If PIN mode, only pass to another admin; otherwise next in line
            if DJ_PIN:
                host_id = next((k for k, v in clients.items() if v.get("admin")), None)
            else:
                host_id = next(iter(clients), None)
            if host_id:
                try:
                    await clients[host_id]["ws"].send_text(json.dumps({"type": "you_are_host"}))
                except Exception:
                    pass
        await broadcast({"type": "peers", "peers": peer_list()})


# Starlette FileResponse handles Range requests natively
app.mount("/tracks", StaticFiles(directory=str(TRACKS)), name="tracks")

if __name__ == "__main__":
    import uvicorn
    uvicorn.run(app, host="0.0.0.0", port=8090)
