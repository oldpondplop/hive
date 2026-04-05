# hive

everyone hears the same thing at the same time. no app. no account. just a url.

someone shares a link. you open it. the music is already playing. you're in.

## What it is

single-page web app + FastAPI backend. one person is the dj, everyone else syncs.
shared over Tailscale Funnel — no installs, no signups.

## Architecture

```
sync.html          Single-page UI (vanilla JS, WebSocket, Web Audio API)
sync.py            FastAPI backend — WebSocket sync, yt-dlp/spotdl grab, file serving
tracks/            Downloaded audio (webm/opus)
covers/            Album art (jpg/webp/png)
tracks.db          SQLite — track metadata
cookies.txt        yt-dlp auth cookies (gitignored)
pyproject.toml     Dependencies: fastapi, uvicorn, spotdl
```

## Run

```bash
uv run uvicorn sync:app --host 0.0.0.0 --port 8090
```

Exposed via Tailscale Funnel for sharing.

## Current state (working)

- WebSocket-based sync: DJ plays, all clients start at the same time (5s countdown)
- Follower sync: late joiners catch up to current position
- yt-dlp grab: search or paste YouTube URL, downloads opus audio + cover art
- Spotify grab: spotdl integration for Spotify links
- File upload: drag or pick audio files
- Track library: SQLite-backed, list/delete
- Cover art: auto-fetched from YouTube thumbnails
- Audio-reactive UI: WebGL orb + canvas FX, CSS vars driven by frequency analysis
  - Bass/mid/high energy mapped to `--b`, `--m`, `--h`, `--e` CSS vars
  - Storm color system: `--cr`, `--cg`, `--cb` shift with the music
- Gate screen: avatar picker + name entry before joining
- Peer list: see who's connected, DJ badge, kick button
- Share modal: QR code generation for easy phone sharing
- Seek bar with time display
- BPM detection (tap or auto)
- Desktop + mobile responsive
- Space Grotesk + JetBrains Mono typography

## What needs to be done

### UI overhaul — Spotify-grade experience
- [x] **Full-bleed cover art**: cover as player card background with gradient overlay
- [x] **Wavy seek bar**: canvas sinusoidal wave, audio-reactive (Spotify Pixel lockscreen style)
- [x] **EQ visualizer**: 48-bar equalizer embedded in player card, storm-colored
- [x] **HUD stats**: single-line ticker with storm-colored values
- [ ] **Video playback**: if the source is a YouTube video, show the video as the background/visual instead of just audio — enhances the vibe
- [ ] Polish transitions, loading states, and micro-interactions

### Sync
- [x] **Buffer-first sync**: no countdown, clients calculate position from server timestamp
- [x] **Pause/resume**: proper pause at position, resume without reset
- [x] **Manual sync button**: one-shot resync from server truth, no auto-correction glitches
- [x] **DJ seek broadcast**: seek bar drags propagate to all followers

### Playlists & queue management
- [ ] **Playlists**: create, name, save, load playlists (persist in SQLite)
- [ ] **Queue**: proper queue with reorder (drag), add-next, add-to-end
- [x] **Auto-advance**: when a track ends, play the next one in queue
- [ ] **Queue sync**: queue state synced across all connected clients

### Storage & library
- [ ] **Proper metadata**: extract/store artist, title, duration, BPM from files
- [ ] **Search/filter** the track library
- [ ] **Favorites** or tags

### Audio recognition (third top button)
- [ ] **Shazam-like recognition**: the third button in the top bar should do music identification
- [ ] Problem: Shazam is bad at identifying techno/rave music — sets are remixed, BPM-shifted, layered
- [ ] Explore better models for electronic music fingerprinting
- [ ] Consider building a custom recognition pipeline (spectrogram matching, neural audio fingerprinting)
- [ ] Long-term: investigate tinygrad as the inference backend (tribute to geohot, learning opportunity)

### WebGPU visuals
- [ ] Replace WebGL orb with WebGPU compute shaders — particle systems, fluid sim, spectrograms
- [ ] Audio-reactive GPU pipeline: frequency data → compute shader → render
- [ ] Explore reaction-diffusion, flow fields, raymarched volumes

### WebAssembly
- [ ] Compile chromaprint or similar to WASM for client-side audio fingerprinting
- [ ] Client-side audio DSP: EQ, compression, effects (no server round-trip)
- [ ] Explore tinygrad → WASM for neural audio fingerprinting

### Security (for Funnel exposure)
- [x] DJ PIN: `DJ_PIN` env var — only PIN holders can control playback
- [ ] Rate limiting on `/grab` and `/upload`
- [ ] File size limits on upload
- [ ] Input validation on yt-dlp args (prevent `--` flag injection)

## Design system

- **Dark theme**: pure black `#000` background
- **Storm colors**: dynamic `--cr/cg/cb` driven by audio analysis
- **Fonts**: Space Grotesk (UI) + JetBrains Mono (code/stats)
- **Audio-reactive**: most UI elements respond to `--e` (energy), `--b` (bass), `--m` (mid), `--h` (high)
- **Glass morphism**: `backdrop-filter:blur()` + transparent backgrounds throughout
- **Transitions**: everything animates smoothly, no hard state changes

## Dependencies

- Python 3.13+, FastAPI, uvicorn
- yt-dlp (system) + cookies.txt for age-gated content
- spotdl (via uv) for Spotify
- ffmpeg (system) for audio optimization
- No JS build step — everything is vanilla in sync.html
