# Companion cards and phone transfer

Design exploration, revised 22 December 2026. The earlier proposal overstated the renderer decision. No host has been selected or shipped. See [implementation status](../TO_IMPLEMENT.md).

## Existing behaviour

The voice path already resolves a file and calls send_file_to_phone through the daemon and phone_transfer_win.py. Phone retrieval is separate. The proposed card button should reuse those handlers, including ambiguity and failure handling. Do not build another transfer service.

## Prototype before choosing a host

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
