## graphify

(Applies ONLY when the user explicitly asks to inspect or edit code inside `/home/cat/gideon` — skip on desktop, browser, file, or music voice tasks.)

This project has a knowledge graph at graphify-out/ with god nodes, community structure, and cross-file relationships.

When the user types `/graphify`, use the installed graphify skill or instructions before doing anything else.

Query the graph on judgement, not as a mandatory first step:
- Reach for `graphify query "<question>"` when you do not yet know which file or symbol to look at, when a grep would return hundreds of hits, or when you need cross-file impact ("what calls this", "what breaks if I change it"). Use `graphify path "<A>" "<B>"` for relationships and `graphify explain "<concept>"` for focused concepts; these return a scoped subgraph, usually smaller than GRAPH_REPORT.md or raw grep output.
- Go straight to grep/glob/read when the target path or symbol is already known or inferable, when the answer is a specific function body or a literal value (the graph indexes symbols and call edges, not literals), or when the repo is small and well-named enough that one targeted grep beats a subgraph.
- Carry that judgement into subagent prompts: tell explorers to query the graph only when they don't know where to look, not unconditionally.

Maintenance:
- After modifying code, run `graphify update .` to keep the graph current (AST-only, no API cost).
- Dirty graphify-out/ files are expected after hooks or incremental updates; dirty graph files are not a reason to skip graphify. Only skip graphify if the task is about stale or incorrect graph output, or the user explicitly says not to use it.
- If graphify-out/wiki/index.md exists, use it for broad navigation instead of raw source browsing.
- Read graphify-out/GRAPH_REPORT.md only for broad architecture review or when query/path/explain do not surface enough context.
- A committed graphify-out/graph.json is rewritten whole on every build, so a large diff to it in a pull request is expected. Do not flag it as churn or suggest skipping the graph rebuild or its hooks.

## Contact Mappings
- When referring to Nihal or Sinha/Sina, map directly to Sinh / sinhzeva on Instagram.

## Instagram Automation Directives
When asked to send an Instagram DM:
1. Never wander through search bars, UI dialogs, or multiple exploratory clicks.
2. If messaging a known contact (e.g. Sinh / sinhzeva), navigate directly to their thread or open `/direct/inbox/` and click them from the list.
3. Target the chat input element (`contenteditable="true"[role="textbox"]`), click it once, and dispatch the message using `browser_type` with `press_enter=True`.
4. Never attempt synthetic JavaScript `execCommand` injections or duplicate keystroke events that cause duplicate sends.
5. Do not prompt for confirmation or pause for multi-turn verification unless explicitly requested.

## Music Playback Directives
- Never use generic `playerctl play` or `playerctl` toggles for music, never invoke `socat` on `/tmp/music-mpv.sock`, and never pass `ytdl://ytsearch:` to `mpv`. Execute `~/.local/bin/music` directly in ONE command — do NOT read `SKILL.md` or `.agents/rules/music.md`, and NEVER run `--help` first.
- For local music playback, use `~/.local/bin/music play --search "<query>"` (or `--artist`, `--genre`, `--mood`, `--playlist`). Add `--online` for local-first with YouTube Music fallback in one call.
- For non-local, unique, or vague online streams/queues, use `~/.local/bin/music online "<artist/song>" --json` (or `--count 3`, or up to 3 concrete track queries translated from the user's vibe). `music` manages `mpv`, unpauses, and verifies real playback before returning `0`.
- For music daemon control, use `~/.local/bin/music pause|resume|toggle|next|previous|stop|status`.

## gideon-doctor
- When tuning or fixing GIDEON's prompt, persona, voice rules, or behavioral quirks, invoke and follow the `gideon-doctor` skill at `~/.agents/skills/gideon-doctor/SKILL.md`.
- Strictly isolate changes to `GIDEON_VOICE_PREAMBLE` in `/home/cat/gideon/gideon.py`. Never touch or modify UI files, shaders, audio capture loops, or daemon infrastructure when addressing prompt requests.
- NEVER restart `gideon.service` automatically after editing prompt files. Always explicitly ask the user for permission before triggering any service restart so active voice sessions and child processes are never abruptly killed.

## Clipboard Directives
- Always copy directly to the Wayland clipboard (`wl-copy`), ensuring `WAYLAND_DISPLAY` (typically `wayland-1`) is set if in a subshell without inherited environment variables. Do not rely on X11 clipboard tools.

## Web Component & Modern SPA Interaction Directives
- Modern web frameworks (Polymer, React/Lexical, Lit, Angular, Shadow DOM components) often attach listeners to Pointer/Mouse events rather than basic DOM clicks.
- Never rely on simple synthetic `.click()` or raw text injection on dynamic modern apps (YouTube, Meta/Instagram, GitHub, etc.). Always dispatch the complete pointer/mouse sequence (`pointerdown`, `mousedown`, `pointerup`, `mouseup`, `click`) or use driver-level hardware typing (`browser_type` with key events) to ensure actions penetrate shadow roots and trigger framework state changes.

## GIDEON Windows — Permanent User Decisions (Do Not Re-Propose)
1. **Spoken PTT Voice Clips (`listen_start` / `listen_followup`) Stay:** Never propose replacing them with generic chime/earcon beeps; the human voice replies ("Yes?", "Listening", etc.) are an intentional personality choice.
2. **Speaker-Safe Hot-Mic VAD Threshold (`GIDEON_VAD_THRESHOLD=0.022`) Stays:** The user runs speakers at volume; never blindly lower the hot-mic RMS threshold into speaker-bleed territory. Prevent echo via real-time TTS-busy + post-TTS refractory gating and disarming hot-mic on music start instead.
3. **HUD / Windhawk Typography:** Always use the installed Apple **SF Pro** family (`SF Pro Display` / `SF Pro Text`, Semibold/Bold weights) with strong contrast and authentic Dynamic Island black styling — never weak Segoe UI defaults.
4. **HUD Fullscreen Visibility:** Show the GIDEON HUD over fullscreen apps by default (matching Dynamic Island); do not hide it over maximized/fullscreen apps unless explicitly opted in (`GIDEON_HUD_HIDE_FULLSCREEN=1`).
5. **Plasma Idle Behavior & Model/Tool Transparency:** Keep the plasma thread calm and straight when silent (no erratic idle bouncing), always show the exact active model badge (e.g., `2.5 FLASH`, `3.5 LITE`, `HYDROGEN`, `CODEX`), and surface live Codex tool calls in the pill.
