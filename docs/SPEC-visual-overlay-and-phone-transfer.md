# Companion cards and phone transfer

Parked on 22 December 2026. The ideas below are retained for later review. No card host has been selected or shipped. The [circle-and-ask proposal](field-notes-2026-12-22.md#circle-and-ask) can proceed independently if approved. See [implementation status](../TO_IMPLEMENT.md).

## Existing behaviour

The voice path already resolves a file and calls send_file_to_phone through the daemon and phone_transfer_win.py. Phone retrieval is separate. The proposed card button should reuse those handlers, including ambiguity and failure handling. Do not build another transfer service.

## Windhawk option for Doctor (parked)

Decision 1 could route a stats request to Doctor. Use actual diagnostic results for every value. A validated JSON response can select a supported layout and supply a spoken summary. The [written answer view](field-notes-2026-12-22.md#written-answers-alongside-live) could display the same results before a dedicated Windhawk panel exists.

“Show me your stats” could request a fixed, read-only health panel. A separate Windhawk C++ mod targeting windhawk.exe could reuse the window and Direct2D drawing approach in [GIDEON Voice Island](../windhawk/gideon-dynamic-island.wh.cpp). Have GIDEON publish a small redacted snapshot with timestamps and per-service states. Keep probes in GIDEON. Display the last result immediately, label stale or missing data, refresh on request and dismiss automatically without taking focus.

The existing pill passes mouse input through. If the panel later needs scrolling, pinning or buttons, give those regions explicit hit testing and check focus behaviour. Compare with drawing the same layout in the existing native HUD before adding a second mod to install. Rich mathematical answers have separate layout needs. Neither the tray nor circle-and-ask depends on this experiment.

## If card exploration resumes

Keep the current click-through HUD and Windhawk island intact. Test a separate window beneath the pill with one sentence of speech and a compact black card with SF Pro typography. Compare WebView2 with a native Windows implementation using identical data. Measure cold show time, warmed latency, idle memory and GPU use while hidden. Record actual measurements before setting budgets.

- Test keyboard focus before, during and after a click, including pin, copy and dismiss. Hover pauses expiry. A pinned card stays until dismissed.
- Try mixed DPI, monitor changes, task switching, fullscreen games, daemon restarts and renderer crashes.
- Start with typed data, escaped text and a narrow set of validated actions. Treat external content as data. Keep generative OpenUI optional.
- First trial shows timestamped cached Doctor results immediately, refreshes asynchronously and distinguishes stale, skipped and failed probes. Keep paid probes explicit.

## Candidate cards

| Card | Scope |
| --- | --- |
| Files | Ranked hits with size, path and date. Open, show folder, copy path, send to phone |
| Notifications | Read-only grouped NectarLink notifications. No inline replies |
| Comparison | Prices, specifications, vendors, sources and copyable rows |
| Reference | Pinnable instructions, shortcuts and notes |
| Music | Now playing, queue and transport controls |
| WhatsApp | Separate approval showing verified recipient, number and attachment |
| Agent | Progress and cancellation first. Diff review is optional |

Screen pointing is a separate experiment. A click-through annotation and a clickable card have different focus and input requirements.
