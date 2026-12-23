# Gideon for Windows

Gideon is a local-first Windows voice companion. She listens on a push-to-talk hotkey, routes short commands without a model, and hands real conversation to a live voice model and two coding agents. She speaks through Fish Audio and shows state in a native HUD. A separate Windhawk voice pill is optional.

See [implementation status and verification](TO_IMPLEMENT.md) and [dictation and screen question notes](docs/field-notes-2026-12-22.md).

## Features

- **Two-speaker voice.** Jori (`gemini-4-live`) handles live conversation, music, screen vision, and phone tools. Say "Ask Gideon" to hand the floor to the deeper reasoner, which speaks through Fish Audio TTS and stays warm for follow-ups.
- **Fast routing.** Tier-0 reflex literals run locally, a Gemini Decision router (`gemini-decision-2` with Decision 1 fallback) classifies natural-language commands, and only work that needs a model reaches an engine.
- **Reasoning engines.** Antigravity CLI ACP (`agy acp`) is the preferred reasoning engine when `GIDEON_CONVERSATION_BACKEND=agy` (Helium high, 90s warm idle TTL, isolated workspace, streaming tool/usage telemetry). Codex app-server remains available via `GIDEON_CONVERSATION_BACKEND=codex`; the legacy headless `agy` stream-json engine stays behind `GIDEON_AGY_TRANSPORT=stream-json`.
- **Speech input.** Gemini Live streaming transcription, Groq Whisper (`whisper-large-v3`) when `GROQ_API_KEY` is set, and local `whisper.cpp` as the offline fallback.
- **Speech output.** Fish Audio streaming TTS with per-turn acknowledgment clips.
- **Music DJ.** Tagged lossless FLAC library merged with YouTube Music through mpv, fuzzy search by mood, genre, or artist, queueing, opt-in Last.fm scrobbling, and lyrics sync to the Dynamic Island.
- **Local files.** Everything index search, working-memory context, and safe opening.
- **Phone bridge.** NectarLink notifications, ring, file and photo pull to desktop, and PC-to-phone transfer. A Baileys WhatsApp courier supports inbox lookup, document retrieval and sending to allowlisted contacts.
- **Desktop tools.** App launcher, audio and mic control, per-session ducking, screenshots, window control, workspace bookmarks, snippets, and dictation lock.
- **HUD.** Native Win32 click-through pill and a shared status registry. The optional GIDEON Voice Island mod displays voice status. The separate community Dynamic Island for Windows mod displays synced lyrics.
- **Doctor.** `doctor_win.py` probes services, keys, audio, and engines, then prints a redacted report.

## Setup

- Windows 10 or 11, Python 3.10 or newer.
- `python -m venv .venv` then `.venv\Scripts\python.exe -m pip install -r requirements.txt`.
- Optional binaries: Antigravity CLI `agy` (Windows `%LOCALAPPDATA%\agy\bin\agy.exe` or `PATH`; sign in once with `agy` or `agy acp --login`), `bin\whisper\whisper-cli.exe` with `ggml-base.en-q5_1.bin` for offline speech input, mpv for music, Node for `wa_courier/`, and the Windhawk mod from `windhawk/`.
- Config lives in `%USERPROFILE%\.config\gideon\gideon.env`. Keys in use: `FISH_API_KEY`, `GEMINI_API_KEY` or `GEMINI_API_KEYS`, optional `GROQ_API_KEY`, `GIDEON_LASTFM_API_KEY`, `GIDEON_LASTFM_API_SECRET`, `GIDEON_PTT_HOTKEY`, `GIDEON_MIC_DEVICE`; reasoning defaults include `GIDEON_CONVERSATION_BACKEND=agy`, `GIDEON_AGY_MODEL=gemini-helium`, `GIDEON_AGY_EFFORT=high`, `GIDEON_AGY_IDLE_TTL_S=90`.

## Run

```powershell
.\start_gideon_win.ps1 -Console    # console mode
.\start_gideon_win.ps1             # background
.\install_startup_task.ps1         # run at login
.\manage_gideon.ps1 -Action logs   # last five turns
```

Health check:

```powershell
.venv\Scripts\python.exe doctor_win.py --quick --json
```

Tests:

```powershell
.venv\Scripts\python.exe -m unittest discover -s tests -p "test_*.py"
```

## Project layout

| Path | Purpose |
| --- | --- |
| `gideon_win.py` | Main daemon, hotkeys, routing, HUD wiring |
| `live_engine_win.py` | Gemini 4 Live audio-to-audio engine |
| `decision_win.py`, `reflex_win.py` | Decision 1 router and Tier-0 reflexes |
| `engines_win.py` | Codex and legacy agy engine lifecycle |
| `acp_engine_win.py`, `acp_transport_win.py` | Antigravity ACP engine and stdio JSON-RPC transport |
| `stt_win.py`, `tts_win.py` | Speech input and Fish Audio output |
| `music_win.py`, `lyrics_sync_win.py`, `lastfm_win.py` | Music, lyrics cache, scrobbling |
| `local_files_win.py`, `win_tools.py` | File discovery, Everything search, desktop automation |
| `hud_win.py`, `hud_status_win.py` | Native pill HUD and status registry |
| `phone_pull_win.py`, `phone_transfer_win.py`, `whatsapp_win.py`, `wa_courier/` | Phone and WhatsApp bridges |
| `conversation_store_win.py`, `snippets_win.py`, `doctor_win.py` | Shared memory, snippets, health checks |
| `windhawk/` | Dynamic Island mod and lyrics cache integration |
| `tests/` | unittest suites |

## Legacy files

The Linux companion runtime, BGE/ONNX intent pipeline, visualizer (`ai-visualizer/`, AGPL-3.0), Quickshell overlay, old prompts, docs, and tests were removed on 2026-12-22. The repository now depends only on the Windows stack and the Python dependencies in `requirements.txt` plus the external tools used by enabled integrations. See [docs/LEFTOVERS.md](docs/LEFTOVERS.md) for the cleanup record.

## License

MIT. See [LICENSE](LICENSE).
