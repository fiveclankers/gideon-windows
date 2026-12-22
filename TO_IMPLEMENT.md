# Windows implementation status

Reviewed 22 December 2026. This is the current backlog. Update it in the same commit whenever a capability ships, changes or is retired. Record what was tested separately from what exists in code. Keep private URLs, message content and runtime logs outside Git.

## Implemented

| Area | Current behaviour | Verification still worth doing |
| --- | --- | --- |
| Voice | Live, local reflexes, Decision routing, Ask Gideon, Codex delegation and cancellation, locked dictation and focus-aware paste | Long pauses, revised transcripts, interruption and audio restoration on real devices |
| Desktop | Win32 control, snippets, workspace bookmarks, native HUD and Windhawk pill | Check focus after switching from a game or elevated window |
| Music | Local shuffle, online playback, queue, Last.fm, synced lyrics and mpv controls | Distinguish stopped playback from an exited process |
| Files | Everything search, recent downloads, contextual references and opening files | Check ambiguous results and a stopped indexer |
| Phone | NectarLink send and pull, notifications, WhatsApp inbox and document tools | Check freshness against the phone and confirm recipient and attachment before sending |
| Diagnostics | Doctor quick and full probes, redacted JSON | Skipped probes are unknown. Full probes can consume quota |
| Memory | Recent conversation and session objects | Durable decisions and cross-project retrieval belong to the separate GIDEON Second Brain project |

## Repeatable checks

1. Say “Open AF Enterprises Muse” with the business profile closed, then with it open. Confirm Chat — Muse appears under the business profile. A profile name can exist without an open task space. Inspect the launch_app result in %LOCALAPPDATA%/gideon-win/logs/gideon_win.log if it fails. A bookmark opens the assistant. It grants no access to billing records.
2. Say “Stop the music” and check playback. Then say “Close mpv” and check Task Manager → Details for mpv.exe or mpv.com. An IPC acknowledgement alone cannot establish exit. A surviving player or failed process check must not produce a success report.
3. Ask for the latest WhatsApp document, compare its date with the phone and repeat after a new arrival. Record stale first answers separately from successful refreshes.
4. Run the suite and Doctor commands in [README](README.md). Keep live device checks separate from unit tests.

## Open work

- Recheck attachment handling, sender identity and tool boundaries from the Windows audit before expanding write actions.
- Evaluate screen guidance against real controls, DPI changes and ambiguous targets. Prefer accessibility bounds when available. Keep annotations click-through, temporary and fullscreen-aware.
- Prototype a cached Doctor health card and local voice reflex after the [overlay feasibility checks](docs/SPEC-visual-overlay-and-phone-transfer.md). File actions follow if the host passes.
- Deferred ideas include contextual follow-up switching, explicit keyboard injection with safeguards and an optional native orb. Existing dictation, Groq support and mouse hotkey configuration already ship.
- Keep model comparisons as experiments until latency and correctness are measured on the same requests.

For removed Linux components see [the cleanup record](docs/LEFTOVERS.md).
