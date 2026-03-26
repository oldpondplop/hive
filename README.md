```
                    ▁ ▂ ▅ ▇ █ ▇ ▅ ▂ ▁

                ██╗  ██╗ ██╗ ██╗   ██╗ ███████╗
                ██║  ██║ ██║ ██║   ██║ ██╔════╝
                ███████║ ██║ ██║   ██║ █████╗
                ██╔══██║ ██║ ╚██╗ ██╔╝ ██╔══╝
                ██║  ██║ ██║  ╚████╔╝  ███████╗
                ╚═╝  ╚═╝ ╚═╝  ╚═══╝   ╚══════╝

                    sync · share · ☮
```

someone shares a link. you open it. the music is already playing. you're in.

---

## why

because sharing a song by sending a spotify link is dead. nobody clicks it. nobody listens at the same time. the moment is gone before it started.

hive is a room. the dj plays, everyone rides. sync is measured in milliseconds. the countdown hits zero and 30 phones in a park start the same drop at the same instant. that's the whole thing.

## what it actually does

```
  ┌──────────┐    websocket     ┌──────────┐
  │  dj 🎧   │◄──────────────►│  server   │
  └──────────┘    sync + grab   └────┬─────┘
                                     │
                    ┌────────────────┼────────────────┐
                    │                │                │
               ┌────▼───┐     ┌────▼───┐      ┌────▼───┐
               │ phone  │     │ phone  │      │ laptop │
               │   🔊   │     │   🔊   │      │   🔊   │
               └────────┘     └────────┘      └────────┘

                      ▼ same track, same moment ▼
```

**sync** — websocket-based. dj hits play, server broadcasts a future timestamp, everyone's browser starts playback at exactly that moment. 5 second countdown. late joiners seek to catch up. it works.

**grab** — paste a youtube url, a spotify link, or just type "klangkuenstler outworld". server runs yt-dlp or spotdl, pulls opus audio + cover art, done. the track is in the library for everyone.

**the ui is alive** — webgl orb and canvas fx driven by realtime frequency analysis. bass hits, the whole screen breathes. colors shift with the music. every element reacts — seek bar, play button, peer list, everything pulses. it's not decoration, it's feedback.

**zero friction** — open a browser. pick an emoji. you're in. works on any phone, any laptop. qr code to share. no install, no signup, no bullshit.

## setup

you need:
- python 3.13+
- [uv](https://github.com/astral-sh/uv)
- [yt-dlp](https://github.com/yt-dlp/yt-dlp) (system)
- [ffmpeg](https://ffmpeg.org/) (system)

```bash
git clone git@github.com:oldpondplop/hive.git
cd hive
uv run uvicorn sync:app --host 0.0.0.0 --port 8090
```

open `http://localhost:8090`. you're the dj.

### share it

[tailscale funnel](https://tailscale.com/kb/1223/funnel) — expose to the internet, no port forwarding:

```bash
tailscale funnel --bg 8090
```

anyone with the url joins. no tailscale needed on their end.

### youtube cookies

some videos are age-gated. drop a `cookies.txt` (netscape format) in the root. yt-dlp picks it up.

## how it works

```
  ┌─────────────────────────────────────────────────────┐
  │                                                     │
  │   sync.html ─── the whole ui. one file.             │
  │                 vanilla js. websocket. webgl.       │
  │                 web audio api. no framework.        │
  │                                                     │
  │   sync.py ───── the whole server. one file.         │
  │                 fastapi. websocket sync.            │
  │                 yt-dlp/spotdl subprocess.           │
  │                 sqlite.                             │
  │                                                     │
  │   tracks/ ───── opus audio       ┐                  │
  │   covers/ ───── album art        ├── gitignored     │
  │   tracks.db ─── metadata         ┘                  │
  │                                                     │
  └─────────────────────────────────────────────────────┘

  two files. one html, one python. everything else is generated.
```

### sync protocol

```
  dj ──play──► server ──{track, at: now+5000}──► all clients
                                                      │
              5... 4... 3... 2... 1...               countdown
                                                      │
              ◄──────── audio starts ────────►     synchronized
                                                      │
  dj ──sync_pos──► server ──pos_ms──► followers    drift correction
```

1. dj hits play → server sends `{type: "play", track, at: now + 5000}`
2. all clients countdown from 5
3. at the target timestamp, every `<audio>` element starts
4. dj periodically sends `sync_pos` — followers correct drift
5. late joiner connects → server sends current track + elapsed ms → browser seeks

### grab pipeline

```
  "klangkuenstler outworld"
       │
       ▼
  POST /grab ──► yt-dlp --extract-audio --audio-format opus
                      │
                      ▼
                 ffmpeg (move cues to front for instant seek)
                      │
                      ▼
                 sqlite ← register track
                      │
                      ▼
                 websocket ──► all clients: "new track available"
```

## for agents

there's a `CLAUDE.md` in the repo with full context — architecture, design system, current state, roadmap. if you fork this and point claude code at it, the agent knows what's up immediately.

## roadmap

```
  ████████████████░░░░░░░░░░░░░░  where we are
  ▲
  │
  ├── [done] synced playback, grab, audio-reactive ui, peer system
  │
  ├── [ ] full-bleed cover art (spotify-style transparent wash)
  ├── [ ] video playback (youtube videos as visual background)
  ├── [ ] playlists (create, save, load)
  ├── [ ] queue (reorder, add-next, auto-advance, synced)
  ├── [ ] audio recognition (shazam but for techno)
  └── [ ] auth gate for public exposure
```

## license

do whatever you want. if you build something cool, share the link.
