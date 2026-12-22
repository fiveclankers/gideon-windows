# GIDEON Windows roadmap and implementation status

Reviewed 22 December 2026. This is the current backlog. Update it in the same commit whenever a capability ships, changes or is retired. Record what was tested separately from what exists in code. Keep private URLs, message content and runtime logs outside Git.

## Start here for the next implementation session

Read [Open work](#open-work) and the [December field notes](docs/field-notes-2026-12-22.md). Priorities 1–6 (locked dictation feedback & content-free timing, persistent Answer View & yesterday PDF walkthrough, hold-to-circle screen questions with isolated subprocess overlay, voice bridge & wired pipe controls, opt-in transcript cleanup & redesigned matte-obsidian selectable compact bottom pill, synced lyrics hardening & Windhawk probe, and refreshed dark Windows tray menu & square `icon.png`) plus the December 22 codebase audit remediation pass (Critical/High security boundary hardening, agent env scrubbing, WS `?key=` redaction, daemon overlapped-I/O & AI-slop cleanup, GDI+ compact-bottom parity, and hermetic test isolation) have shipped. Full discovery suite (`unittest discover -s tests -p "test_*.py"`) is verified green (**600 tests ran, 0 failures, 0 errors, 3 skips**, zero live network calls, live `answer_view.json` untouched). Live desktop, microphone, multi-monitor, Windhawk, and real-model checks remain recorded separately below. Explicitly deferred features (general companion cards, Windhawk Doctor card, wake-phrase detection, Islet fork, answer history tab, desktop UI pointing/automation) were left untouched.

## Implemented

| Area | Current behaviour | Verification still worth doing |
| --- | --- | --- |
| Voice | Live, local reflexes, Decision routing, Ask Gideon, Codex delegation and cancellation, locked dictation with elapsed capture timer, responsive plasma orb, retry-resilient capture status (`Reconnecting` / `Recording locally` sub-status while mic capture stays primary in purple, red reserved for `Mic stalled` / confirmed failure), distinct post-stop phases (`Finalizing Live`, `Transcribing recorded audio`, `Pasted`, `Copied`, `Needs attention`, confirmed `Audio saved`), content-free `[DictationTiming]` telemetry, and focus-aware paste | Live microphone check at desk distance (quiet speech, silence, disconnected mic), live network interruption during a long locked draft, real stop-to-paste timing samples before tuning thresholds, interruption and audio restoration on real devices |
| Desktop | Win32 control, snippets, workspace bookmarks, native HUD (selectable `plasma` top pill and `compact_bottom` / `wispr` bottom-centre pill), optional Windhawk pill, persistent Answer View (`answer_view_win.py`), hold-to-circle screen questions (`circle_ask_win.py` + dedicated ephemeral `WinGeminiAPIEngine.ask_with_ephemeral_image`, `LCtrl+LAlt` conflict-checked chord, pre-trail clean capture, mixed-DPI/negative-origin cropping, `circle_followup`/`circle_cancel`/`circle_dismiss` IPC), and refreshed dark-styled Windows tray menu (`tray_menu_win.py`, crisp 256×256 square `icon.png`, Restart GIDEON, off-thread Quick Health Check, HUD Style, Dictation Cleanup, Gaming Mode, presence-only Providers & Models, installed-only Optional Services) | Check focus after switching from a game or elevated window; verify live multi-monitor mixed-DPI circle overlay, `LCtrl+LAlt` key-release feel, browser/Tk MathML rendering of `î`/`ĵ` and wide boxed equations, live `pystray` dark menu rendering and `icon.png` legibility, single-daemon survival after tray Restart, and Gaming Mode live round-trip |
| Music | Local shuffle, online playback, queue, Last.fm, synced lyrics (adjacent `.lrc` -> embedded -> LRCLIB precedence, global `[offset:...]` clamping, thread-safe atomic `DIWLC 1` cache writes, pre-`loadlist` active-track sync, read-only `probe_dynamic_island_lyrics_status()`) and mpv controls | Distinguish stopped playback from an exited process; enable community Dynamic Island for Windows 1.4.0 in Windhawk (currently `Disabled=1` in HKLM despite 352 cached `.lrc` files) and check live seek/pause/resume/track-change timing and fullscreen legibility |
| Files | Everything search, recent downloads (full local calendar day for `"yesterday"` / explicit dates with timestamp caveat, uncapped >3 matches, non-PDF exclusion), pinned ordered displayed references with TTL and strict modification revalidation, multi-ordinal batch phone transfer with per-item partial success, honest local document reader (`read_local_document`), persistent validated Answer View (`answer_view_win.py`) paired with single-source Live `speech_summary`, and safe opening | Check ambiguous results, a stopped indexer, live Gemini Live PDF walkthrough voice cadence, and optional `pypdf` install for reading real PDF contents |
| Phone | NectarLink send and pull (`SAFE_OPEN_EXTS` on `open_after`, sanitized device paths), notifications, WhatsApp inbox and document tools (hard-denied sensitive/config/app-state paths, `same_turn_confirm_blocked`, strict bool parsing, `prepare_whatsapp_send` always stages confirmation) | Check freshness against the phone and confirm recipient and attachment before sending |
| Diagnostics | Doctor quick and full probes, recursively secret-redacted JSON | Skipped probes are unknown. Full probes can consume quota |
| Memory | Recent conversation and session objects | Durable decisions and cross-project retrieval belong to the separate GIDEON Second Brain project |

## Repeatable checks

1. Say “Open AF Enterprises Muse” with the business profile closed, then with it open. Confirm Chat — Muse appears under the business profile. A profile name can exist without an open task space. Inspect the launch_app result in %LOCALAPPDATA%/gideon-win/logs/gideon_win.log if it fails. A bookmark opens the assistant. It grants no access to billing records.
2. Say “Stop the music” and check playback. Then say “Close mpv” and check Task Manager → Details for mpv.exe or mpv.com. An IPC acknowledgement alone cannot establish exit. A surviving player or failed process check must not produce a success report.
3. Ask for the latest WhatsApp document, compare its date with the phone and repeat after a new arrival. Record stale first answers separately from successful refreshes.
4. Run the suite and Doctor commands in [README](README.md). Keep live device checks separate from unit tests.

## Open work

### Implementation order

Planning only. See the [December field notes](docs/field-notes-2026-12-22.md) for the VoiceOS examples, open questions and checks.

1. **Shipped (automated tests passing; live mic/desk-distance check pending):** Locked dictation UX, responsive dictation plasma orb, retry-resilient primary capture status (`Recording · Locked · M:SS` + quieter `Reconnecting`/`Recording locally` sub-status), distinct post-stop phases with elapsed seconds, confirmed-only `Audio saved`, and content-free stop-to-paste timing instrumentation (`[DictationTiming]` + `dictation_timing` diagnostic event). Default hedge thresholds (`0.9s` / `1.35s`) and Gemini/Groq/WAV recovery paths preserved.
2. **Shipped (automated tests passing; live Gemini Live & desktop Tk check pending):** Persistent Answer View (`answer_view_win.py`) with validated JSON schema and readable-text fallback paired with single-source Live `speech_summary`, full-day yesterday PDF Downloads filtering (midnight boundaries, >3 matches, 0 matches, non-PDF exclusion, timestamp caveat), pinned ordered file references with TTL and strict change revalidation, `"open the second one"`, multi-ordinal `"send the first two to my phone"` with per-item partial success and NectarLink `CONFIRM_DENIED` non-retry, and `"what does the fourth one talk about?"` (`read_local_document` with honest `unreadable_pdf` fallback). End-to-end PDF walkthrough verified across both direct tools and spoken daemon routing (`tests/test_daily_driver_workflows_win.py`).
3. **Shipped (automated tests passing; live multi-monitor desktop check pending):** Hold-to-circle screen questions (`circle_ask_win.py`), ephemeral in-memory `image_bytes` support on a dedicated `WinGeminiAPIEngine` (`engines_win.py`), conflict-checked `LCtrl+LAlt` hotkey wired off the hotkey callback worker in `gideon_win.py` (`Escape` cancels; existing `"screen capture"` preserved), mixed-DPI/negative-origin cropping strictly on pre-trail clean pixels, zero leakage into `CAPTURES_DIR`/`latest_capture.png`, scrollable Answer View with MathML/Unicode math (`\partial`, `\frac`, `\nabla`, `\hat{i}`/`\hat{j}`, `-`, wide horizontally scrollable `\boxed{...}`), and `circle_followup`/`circle_cancel`/`circle_dismiss` IPC.
4. **Shipped (automated tests passing; live model benchmark & visual desktop check pending):** Opt-in transcript cleanup (`transcript_cleanup_win.py`, default `"off"`, selectable `"off"`/`"local"`/`"cloud"`/`"auto"`, snippet/code/literal bypasses, anti-hijack & profanity/number/negation fidelity validator, bounded wait + `SinglePasteGuard`, 10-case comparison harness, content-free cleanup telemetry) and selectable Wispr Flow–style bottom-centre pill (`GIDEON_HUD_STYLE=compact_bottom` / `"wispr"`, keeping existing top plasma HUD default & selectable, expanding while listening, shrinking to a thin indeterminate processing pill distinguishing transcription vs `Cleaning up` / `Cleaning up · Cloud`, optional `destination_app` chip).
5. **Shipped (automated tests passing; live Windhawk enablement & fullscreen legibility check pending):** Kept existing Windhawk integration and community Dynamic Island for Windows 1.4.0 with no new host/migration. Hardened `lyrics_sync_win.py` (strict adjacent `.lrc` -> embedded -> LRCLIB precedence, global `[offset:...]` handling, UTF-16/CRLF/empty-tag fallbacks, thread-safe atomic `DIWLC 1` writes, read-only `probe_dynamic_island_lyrics_status()` / `--probe` distinguishing fresh cache from disabled mod) and fixed `music_win.py` to pre-sync the active local track before `loadlist` unpauses playback. Live `--probe` confirmed 352 cached files with `dynamic-island-for-windows` 1.4.0 installed but currently disabled in HKLM.
6. **Shipped (automated tests passing; live Windows tray click & dark styling check pending):** Refreshed ordinary Windows `pystray` right-click menu (`tray_menu_win.py` + `_start_tray` in `gideon_win.py`) with best-effort `uxtheme.dll` dark styling, crisp 256×256 RGBA square `icon.png` (20.3 KB, replacing the squashed 2.26 MB portrait), clean detached Restart (`manage_gideon.ps1 -Action restart`), off-thread Quick Health Check publishing redacted `doctor_win.run_doctor(quick=True)` to Answer View (independent of any future Doctor card), HUD Style (`Plasma Pill` / `Compact Bottom Pill`), Dictation Cleanup (`Off` / `Local` / `Cloud` / `Auto`), Gaming Mode toggle (shedding optional UI/idle engines while keeping dictation and hotkeys active, restoring exact prior preferences on exit), presence-only Providers & Models submenu (never leaking keys or scanning PATH), and installed-only Optional Services submenu (including Windhawk lyrics probe status). Preserves Live/Classic switching, Live Voice selection, Unload Engines, Open Music Folder, and Quit.

### PDF walkthrough

The user endorsed this interaction. The following names and sizes are illustrative test data.

**User:** “GIDEON, what PDFs did I download yesterday?”

**Live:** “You downloaded four PDFs yesterday. Two look like physics assignments, one’s an invoice and one’s a research paper. I’ve put them on screen.”

| # | Yesterday’s downloads | Size |
| --- | --- | --- |
| 1 | Electrostatics Assignment.pdf | 2.4 MB |
| 2 | Gauss Law Solutions.pdf | 840 KB |
| 3 | December Invoice.pdf | 186 KB |
| 4 | Research Paper.pdf | 4.1 MB |

Keep the list visible after speech ends. Exercise these follow-ups against the same displayed results.

- “Open the second one” opens Gauss Law Solutions.
- “Send the first two to my phone” selects exactly rows 1 and 2. Respect NectarLink approvals and report each outcome, including partial success. Use simulated transfers in automated tests.
- “What does the fourth one talk about?” refers to Research Paper. Only summarize contents if they can be read. Document reading can follow the initial open/send workflow.

Use yesterday’s full local calendar day in Downloads. Test both midnight boundaries, more than three matches, no matches and a non-PDF. Explain the limits of filesystem timestamps when download history is uncertain. Generate the display and Live summary from one tool result. Preserve ordered file references even when a newer download arrives. If the list expires or a selected file disappears or is replaced, ask before substituting anything.

Start with [local file references](local_files_win.py), [Live tools](live_engine_win.py), [daemon routing](gideon_win.py) and [phone transfer](phone_transfer_win.py). Extend the existing [ordinal and download tests](tests/test_local_files_win.py) and [workflow tests](tests/test_daily_driver_workflows_win.py). Verify the spoken path as well as direct tool calls. The general card framework can stay parked.

### Later or independent work

- **Audit remediation shipped (verified in 600-test hermetic suite):** Hardened attachment, bookmark, app-launch, and secret-path boundaries (`win_tools.py`, `local_files_win.py`, `whatsapp_win.py`, `phone_transfer_win.py`, `phone_pull_win.py`, `doctor_win.py`), scrubbed subprocess credentials & tightened default Codex/Agy sandbox posture (`engines_win.py`), redacted `?key=` in Live/STT WebSocket logs (`live_engine_win.py`, `stt_win.py`), added Decision 401/403 key rotation (`decision_router.py`), added GDI+ compact-bottom rendering (`hud_win.py`), fixed overlapped-I/O cancel drainage & removed test-mock/broad-`TypeError` daemon hacks (`gideon_win.py`), and made the test suite hermetic (`GIDEON_NO_ENV_FILE`, `GIDEON_ANSWER_VIEW_PATH`). Re-check write-action trust boundaries before adding new destructive desktop or messaging tools.
- GIDEON pointing out controls is a separate, later experiment. Prefer accessibility bounds when available. Keep annotations click-through, temporary and fullscreen-aware.
- [Companion cards](docs/SPEC-visual-overlay-and-phone-transfer.md), including the possible Windhawk Doctor display, are parked. History remains exploratory. Wake detection is deferred indefinitely. Push-to-talk is sufficient.
- Deferred ideas include broader contextual follow-up switching and explicit keyboard injection with safeguards. The native plasma HUD, dictation, Groq support and mouse hotkey configuration already ship.
- Keep model comparisons as experiments until latency and correctness are measured on the same requests.

For removed Linux components see [the cleanup record](docs/LEFTOVERS.md).
