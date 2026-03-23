"""Rave sync — all phones play the same track in sync. No app, just a URL."""

import asyncio
import json
import sqlite3
import time
import os
from pathlib import Path

from aiohttp import web

HERE = Path(__file__).parent
TRACKS = HERE / "tracks"
TRACKS.mkdir(exist_ok=True)
COOKIES = HERE / "cookies.txt"
COVERS = HERE / "covers"
COVERS.mkdir(exist_ok=True)
DB_PATH = HERE / "tracks.db"

# ── track database ────────────────────────────────────────────
def init_db():
    db = sqlite3.connect(DB_PATH)
    db.execute("PRAGMA journal_mode=WAL")
    db.execute("""CREATE TABLE IF NOT EXISTS tracks (
        filename TEXT PRIMARY KEY,
        query    TEXT,
        source   TEXT,
        size     INTEGER,
        added    REAL DEFAULT (unixepoch())
    )""")
    db.commit()
    # index any files on disk not yet in db
    known = {r[0] for r in db.execute("SELECT filename FROM tracks").fetchall()}
    for f in TRACKS.iterdir():
        if f.is_file() and not f.name.startswith(".") and f.name not in known:
            db.execute("INSERT INTO tracks (filename, size) VALUES (?, ?)",
                       (f.name, f.stat().st_size))
    db.commit()
    # purge db rows whose files are gone
    for (name,) in db.execute("SELECT filename FROM tracks").fetchall():
        if not (TRACKS / name).exists():
            db.execute("DELETE FROM tracks WHERE filename=?", (name,))
    db.commit()
    return db

db = init_db()

def db_add(filename: str, query: str = "", source: str = ""):
    size = (TRACKS / filename).stat().st_size if (TRACKS / filename).exists() else 0
    db.execute(
        "INSERT OR REPLACE INTO tracks (filename, query, source, size) VALUES (?,?,?,?)",
        (filename, query, source, size),
    )
    db.commit()

def db_find(query: str) -> str | None:
    """Return filename if we already downloaded this query."""
    row = db.execute("SELECT filename FROM tracks WHERE query=?", (query,)).fetchone()
    if row and (TRACKS / row[0]).exists():
        return row[0]
    return None

def db_list() -> list[dict]:
    rows = db.execute(
        "SELECT filename, query, source, size, added FROM tracks ORDER BY added DESC"
    ).fetchall()
    return [{"name": r[0], "query": r[1] or "", "source": r[2] or "",
             "size": r[3] or 0, "added": r[4] or 0,
             "cover": has_cover(r[0])} for r in rows]

def db_remove(filename: str):
    db.execute("DELETE FROM tracks WHERE filename=?", (filename,))
    db.commit()
    p = TRACKS / filename
    if p.exists():
        p.unlink()

# client state: {cid: {ws, name}}
clients: dict[str, dict] = {}
host_id: str | None = None

# playback state — so late joiners can catch up
current_track: str | None = None
play_started_at: int | None = None  # server timestamp (ms) when track started
is_playing: bool = False

YT_DLP = [
    "yt-dlp",
    "--source-address", "192.168.0.104",
    *(["--cookies", str(COOKIES)] if COOKIES.exists() else []),
]


def has_cover(filename: str) -> bool:
    stem = Path(filename).stem
    return any((COVERS / f"{stem}.{ext}").exists() for ext in ("jpg", "webp", "png"))


def now_ms():
    return int(time.time() * 1000)


def peer_list():
    return [{"id": cid, "name": c["name"], "avatar": c.get("avatar", "⚡"), "is_host": cid == host_id} for cid, c in clients.items()]


async def broadcast(msg: dict, exclude: str | None = None):
    data = json.dumps(msg)
    for cid, c in list(clients.items()):
        if cid != exclude and not c["ws"].closed:
            try:
                await c["ws"].send_str(data)
            except Exception:
                clients.pop(cid, None)


async def index(request):
    return web.FileResponse(HERE / "sync.html")


async def list_tracks(request):
    return web.json_response(db_list())


async def upload(request):
    reader = await request.multipart()
    field = await reader.next()
    if not field:
        return web.json_response({"error": "no file"}, status=400)
    name = Path(field.filename or "track.mp3").name
    dest = TRACKS / name
    with open(dest, "wb") as f:
        while True:
            chunk = await field.read_chunk()
            if not chunk:
                break
            f.write(chunk)
    db_add(name, source="upload")
    await broadcast({"type": "tracks_changed"})
    return web.json_response({"ok": True, "name": name})


async def grab(request):
    body = await request.json()
    q = body.get("q", "").strip()
    if not q:
        return web.json_response({"error": "empty"}, status=400)

    is_url = q.startswith("http://") or q.startswith("https://")
    is_spotify = "spotify" in q

    # cache check — already downloaded this exact query?
    cached = db_find(q)
    if cached:
        await broadcast({"type": "grab_status", "status": "done", "name": cached})
        return web.json_response({"ok": True, "name": cached, "cached": True})

    async def run():
        await broadcast({"type": "grab_status", "status": "downloading..."})
        try:
            if is_spotify:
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
                proc = await asyncio.create_subprocess_exec(
                    *YT_DLP,
                    "--extract-audio", "--audio-format", "opus", "--audio-quality", "0",
                    "--remux-video", "webm",
                    "-o", str(TRACKS / "%(title)s.%(ext)s"),
                    "--write-thumbnail", "--convert-thumbnails", "jpg",
                    "-o", f"thumbnail:{COVERS}/%(title)s.%(ext)s",
                    "--no-playlist", "--print", "after_move:filename",
                    search,
                    stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.STDOUT,
                )
                stdout, _ = await proc.communicate()
                output = stdout.decode(errors="replace").strip()
                if proc.returncode != 0:
                    raise RuntimeError(output[:300])
                name = Path(output.strip().split("\n")[-1]).name
                source = "youtube"
                # Optimize seek: move cues to front
                fpath = TRACKS / name
                tmp = fpath.with_suffix(".tmp.webm")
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
            await broadcast({"type": "grab_status", "status": "done", "name": name})
        except Exception as e:
            await broadcast({"type": "grab_status", "status": f"error: {str(e)[:200]}"})

    asyncio.create_task(run())
    return web.json_response({"ok": True})


async def cover(request):
    name = request.match_info["name"]
    stem = Path(name).stem
    for ext in ("jpg", "webp", "png"):
        p = COVERS / f"{stem}.{ext}"
        if p.exists():
            ct = {"jpg": "image/jpeg", "webp": "image/webp", "png": "image/png"}[ext]
            return web.FileResponse(p, headers={"Content-Type": ct, "Cache-Control": "public, max-age=86400"})
    return web.Response(status=404)


async def delete_track(request):
    name = request.match_info["name"]
    if not name or "/" in name:
        return web.json_response({"error": "bad name"}, status=400)
    db_remove(name)
    await broadcast({"type": "tracks_changed"})
    return web.json_response({"ok": True})


async def ws_handler(request):
    global host_id, current_track, play_started_at, is_playing
    ws = web.WebSocketResponse()
    await ws.prepare(request)

    cid = os.urandom(4).hex()
    clients[cid] = {"ws": ws, "name": f"node-{cid[:4]}", "avatar": "⚡"}

    is_host = host_id is None
    if is_host:
        host_id = cid

    hello = {
        "type": "hello",
        "id": cid,
        "is_host": is_host,
        "peers": peer_list(),
    }
    # Tell late joiners what's currently playing so they can sync in
    if is_playing and current_track and play_started_at:
        elapsed_ms = now_ms() - play_started_at
        hello["now_playing"] = {
            "track": current_track,
            "elapsed_ms": elapsed_ms,
        }
    await ws.send_str(json.dumps(hello))
    await broadcast({"type": "peers", "peers": peer_list()}, exclude=cid)

    try:
        async for msg in ws:
            if msg.type == web.WSMsgType.TEXT:
                data = json.loads(msg.data)
                t = data.get("type")

                if t == "ping":
                    await ws.send_str(json.dumps({
                        "type": "pong",
                        "client_ts": data["ts"],
                        "server_ts": now_ms(),
                    }))

                elif t == "set_name":
                    name = data.get("name", "").strip()[:20]
                    avatar = data.get("avatar", "").strip()
                    if cid in clients:
                        if name:
                            clients[cid]["name"] = name
                        if avatar:
                            clients[cid]["avatar"] = avatar[:2]
                        await broadcast({"type": "peers", "peers": peer_list()})

                elif t == "claim_dj":
                    # Anyone can claim DJ
                    host_id = cid
                    await broadcast({"type": "peers", "peers": peer_list()})
                    try:
                        await ws.send_str(json.dumps({"type": "you_are_host"}))
                    except Exception:
                        pass

                elif t == "play":
                    # DJ controls playback — if no DJ, anyone can play
                    if cid == host_id or host_id not in clients:
                        if host_id not in clients:
                            host_id = cid
                        track = data.get("track")
                        play_at = now_ms() + 5000
                        current_track = track
                        play_started_at = play_at
                        is_playing = True
                        await broadcast({
                            "type": "play",
                            "track": track,
                            "at": play_at,
                        })

                elif t == "sync_pos":
                    if cid == host_id and is_playing:
                        await broadcast({
                            "type": "sync_pos",
                            "track": current_track,
                            "pos_ms": data.get("pos_ms", 0),
                            "server_ts": now_ms(),
                        }, exclude=cid)

                elif t == "kick":
                    if cid == host_id:
                        target = data.get("target")
                        if target and target in clients and target != host_id:
                            try:
                                await clients[target]["ws"].send_str(
                                    json.dumps({"type": "kicked"})
                                )
                                await clients[target]["ws"].close()
                            except Exception:
                                pass
                            clients.pop(target, None)
                            await broadcast({"type": "peers", "peers": peer_list()})

                elif t == "stop":
                    if cid == host_id or host_id not in clients:
                        is_playing = False
                        current_track = None
                        play_started_at = None
                        await broadcast({"type": "stop"})

            elif msg.type == web.WSMsgType.ERROR:
                break
    finally:
        clients.pop(cid, None)
        if host_id == cid:
            host_id = next(iter(clients), None)
            if host_id:
                try:
                    await clients[host_id]["ws"].send_str(json.dumps({"type": "you_are_host"}))
                except Exception:
                    pass
        await broadcast({"type": "peers", "peers": peer_list()})

    return ws


async def stream_track(request):
    name = request.match_info["name"]
    if "/" in name or name.startswith("."):
        return web.Response(status=400)
    path = TRACKS / name
    if not path.exists():
        return web.Response(status=404)
    size = path.stat().st_size
    # Content type
    ext = Path(name).suffix.lower()
    ct = {".webm": "audio/webm", ".opus": "audio/ogg", ".ogg": "audio/ogg", ".mp3": "audio/mpeg"}.get(ext, "application/octet-stream")
    # Range request support
    rng = request.http_range
    if rng.start is not None:
        start = rng.start
        end = (rng.stop or size) - 1
        end = min(end, size - 1)
        length = end - start + 1
        resp = web.StreamResponse(
            status=206,
            headers={
                "Content-Type": ct,
                "Content-Length": str(length),
                "Content-Range": f"bytes {start}-{end}/{size}",
                "Accept-Ranges": "bytes",
                "Cache-Control": "public, max-age=3600",
            },
        )
        await resp.prepare(request)
        with open(path, "rb") as f:
            f.seek(start)
            remain = length
            while remain > 0:
                chunk = f.read(min(remain, 65536))
                if not chunk:
                    break
                await resp.write(chunk)
                remain -= len(chunk)
        await resp.write_eof()
        return resp
    else:
        return web.FileResponse(
            path,
            headers={
                "Content-Type": ct,
                "Accept-Ranges": "bytes",
                "Cache-Control": "public, max-age=3600",
            },
        )


app = web.Application(client_max_size=200 * 1024 * 1024)
app.router.add_get("/", index)
app.router.add_get("/tracks", list_tracks)
app.router.add_post("/upload", upload)
app.router.add_post("/grab", grab)
app.router.add_get("/cover/{name}", cover)
app.router.add_delete("/tracks/{name}", delete_track)
app.router.add_get("/ws", ws_handler)
app.router.add_get("/tracks/{name:.+}", stream_track)

if __name__ == "__main__":
    web.run_app(app, host="0.0.0.0", port=8090)
