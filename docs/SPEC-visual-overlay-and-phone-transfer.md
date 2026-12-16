# GIDEON Windows — Companion Visual Overlay & Phone File-Transfer Roadmap

> **Core Idea:** Keep GIDEON's voice strictly punchy (1–2 spoken sentences) while pairing it with glanceable, interactive jet-black SF Pro cards below the Dynamic Island pill — plus zero-friction voice/one-click file sending to the phone.

---

## Priority 1 (TOP PRIORITY): Send Files to Phone via Voice & One-Click

**Pain point to eliminate:** Manually opening LocalSend every time to move a file from PC to phone.

### Why this is a quick, massive daily win
- **NectarLink** (`C:\Program Files\Nectarlink\nectarlink-agent.exe`, `--agent my-agent`) is always connected to the phone.
- The **phone's internal storage** is also connected to the PC directly.
- **Everything IPC** (`win_tools.everything_search`) already finds any file on the PC in ~12ms.

### Target Workflows
1. **Pure voice (single clear match):**
   - *"Jori, send my Lab 4 PDF to my phone."* / *"Send the latest screenshot to my phone."*
   - `gideon_win.py` resolves the file via Everything IPC (or latest screenshot/clipboard file) and transfers it immediately, confirming in 1 spoken sentence.
2. **Voice + Overlay card (multiple matches or browsing):**
   - *"Find my electrodynamics PDFs"* -> Everything Search card pops up with `Open` | `Folder` | **`Send to Phone`** on every row. One click sends it straight across.
3. **Transport Strategy (check in order during implementation):**
   - **Option A — NectarLink native action:** Inspect `nectarlink-agent.exe actions --agent my-agent` for built-in file push/send actions (respecting existing `CONFIRM_DENIED` / policy-denial handling in `win_tools.py`).
   - **Option B — Direct copy to mounted phone storage:** Copy directly into the connected phone's `Download/` (or `Gideon/`) folder when mounted — instant, zero UI friction.
   - **Option C — LocalSend automation fallback:** LocalSend local HTTP/CLI push if neither A nor B is available for a given case.

---

## Priority 2: Companion Visual Overlay ("1 Spoken Sentence + Glanceable Card")

### Architecture Decisions (Locked In)
- **Keep `hud_win.py` untouched & lean:** The 42px click-through Dynamic Island pill (`UpdateLayeredWindow` + Pillow/GDI+ + Plasma Thread) stays dedicated to real-time voice status.
- **Do NOT put this in Windhawk:** `windhawk/gideon-dynamic-island.wh.cpp` is pure C++ Direct2D. Do not cram WebView2 or React into `windhawk.exe`.
- **Use a lightweight companion WebView2 / Tauri window** launched by `gideon_win.py` (mirroring `_launch_hud_if_enabled`):
  - **Idle footprint:** Hidden (`SW_HIDE`) at ~0% CPU until a card is pushed.
  - **Window flags:** `WS_EX_TOPMOST | WS_EX_TOOLWINDOW | WS_EX_NOACTIVATE` — floats cleanly over fullscreen apps without stealing keyboard focus; only accepts input when clicked; dismisses via `Esc`, `✕`, or auto-TTL.
  - **Positioning:** Drops cleanly beneath `hud_win.py` using the existing `find_dynamic_island_hwnd()` / `y_offset` math (`hud_win.py`).
  - **Visual language:** Jet-black `#000000` translucent cards, installed **SF Pro Display / SF Pro Text**, matching GIDEON speaker accents (`#38BDF8` / `#34D399` Jori, `#FB923C` Gideon, `#FBBF24` Thinking/Approval, `#FB7185` Error).
  - **Bidirectional IPC:** Local WebSocket (or Named Pipe) between the WebView2 overlay and `gideon_win.py` so button clicks (`Open`, `Send to Phone`, `Reply`, `Copy`, follow-ups) execute directly in the daemon.

### Phased Card Engine (No Framework Bloat on Day 1)

#### Phase 1 — Deterministic Typed JSON Cards (0 extra LLM tokens, <15ms render)
Start with clean, hardcoded card renderers fed directly by structured dicts from `gideon_win.py` / `win_tools.py` / `music_win.py`:

1. **Everything Search Card (`search_files`)** — *High Priority*
   - Ranked file hits (filename, path, size, modified time).
   - One-click buttons: `Open`, `Folder`, `Copy Path`, **`Send to Phone`**.
2. **Phone Notifications Card (`check_notifications` via NectarLink)** — *High Priority*
   - Grouped unread notifications (Instagram, WhatsApp, delivery alerts, etc.).
   - Inline quick-reply input + `Send` and `Dismiss` buttons without touching the phone.
3. **Price / Spec / Vendor Comparison Card (`web_search` / `ask_gideon`)** — *High Priority*
   - Compact comparison table, vendor/price breakdown (expandable with vendor links/sources), optional horizontal bar chart.
   - `Copy Table` and one-click follow-up buttons while Gideon speaks the 1–2 sentence takeaway aloud.
4. **Pin-to-Screen Reference Card (`pin_card`)** — *High Priority*
   - *"Gideon, pin this on screen"* — shortcut cheat sheets, CLI commands, regexes, formulas, quick notes.
   - Stays pinned until manually dismissed (`Esc` / `✕`), with a `Copy` button.
5. **Music Queue / Now Playing Card (`music_win.py`)** — *Medium Priority*
   - Now Playing + Up Next queue (FLAC / YouTube Music badges), `Pause`, `Next`, `Play`, `Remove`. Auto-hides after ~8s.
6. **Codex Diff / Approval Card (`ask_codex`)** — *Low Priority / Nice-to-Have*
   - Compact diff preview + `Open Diff`, `Revert`, `Keep & Restart`. Keep optional; not a core target.

#### Phase 2 (Optional Later) — Generative OpenUI Card (`kind: "openui"`)
- **Do NOT install OpenUI upfront.**
- Only bolt **Thesys OpenUI** (`@openuidev/react-lang`) into the *same* WebView2 page later if Gideon (`gemini-4-hydrogen`) regularly needs to freestyle hybrid charts/breakdowns beyond the Phase 1 card templates.
- Because the companion window is already WebView2/HTML, adding OpenUI later is a drop-in card type — zero rewrite.

---

## Explicit Non-Goals (Anti-Slop Guardrails)
- **No desktop forms / mini-apps** (trip planners, multi-step wizards, surveys) inside a HUD overlay.
- **No always-on status widgets** (clock, weather, CPU) — Windhawk's Dynamic Island already owns that space.
- **No raw LLM HTML/CSS generation** for live HUD cards (too slow, inconsistent styling).
- **No WebView2 inside Windhawk** and **no bloating `hud_win.py`**.

---

## Quick Implementation Checklist (When Ready to Build)
- [ ] **Step 1 (Phone Send):** Inspect `nectarlink-agent.exe actions --agent my-agent` + verify mounted phone storage path; wire `send_file_to_phone` tool in `win_tools.py`, `live_engine_win.py`, and `gideon_win.py`.
- [ ] **Step 2 (Overlay Shell):** Spin up minimal hidden WebView2/Tauri overlay window with `WS_EX_TOPMOST | WS_EX_TOOLWINDOW | WS_EX_NOACTIVATE` + local WebSocket bridge to `gideon_win.py`.
- [ ] **Step 3 (Core Cards):** Implement Phase 1 cards in order: `Everything Search` (with `Send to Phone`), `Phone Notifications` (with inline reply), `Price/Spec Comparison`, and `Pin-to-Screen`.
- [ ] **Step 4 (Polish):** Add `Music Queue`, tune TTL/pinning/hover-pause-dismiss behavior, and evaluate whether Phase 2 (`@openuidev/react-lang`) is even needed.
