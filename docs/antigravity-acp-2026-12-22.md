# Antigravity ACP engine for GIDEON Windows

Recorded 22 December 2026 in worktree `antigravity-acp`; updated 23 December 2026 after rebasing the worktree onto latest `main` `6e602af` (local `main` itself untouched).
Antigravity CLI version on the machine: `agy 1.6.2` (auto-updated from 1.6.1 during the first probe).

## What shipped

- `acp_transport_win.py`: newline-delimited JSON-RPC 2.0 ACP transport over stdio with request correlation, inline ordered notification handling, inbound request handlers, EOF/error propagation, and process-tree teardown.
- `acp_engine_win.py`: `WinAgyAcpEngine` behind `daemon.agy` (engine id `agy`).
  - Spawns `agy acp --app-data-dir antigravity-acp --gemini-dir <LOCALAPPDATA>/gideon-win/antigravity --disable-telemetry --include-default-customizations=false` lazily on first use.
  - Authenticates with Google OAuth (`oauth-personal`, OS keyring) and creates one ACP session; the ACP server runs its language server in-process, so there is no Electron or WebView process.
  - Configures `configOptions`: `model=gemini-helium` and `thought_level=high` by default (`GIDEON_AGY_MODEL`, `GIDEON_AGY_EFFORT` override; low/medium exist but low effort was weak for real work). Model slugs are bare (`gemini-helium`), effort is a separate config option (`low|medium|high|xhigh`); the old `gemini-helium-low` style is accepted as an input alias.
  - Appends rendered `GIDEON_WIN.md` via `_meta.antigravity.systemPrompt.append` (6,930 chars of one-shot Windows tool guidance).
  - Streams `agent_message_chunk` text through `extract_tts_chunks` to Fish Audio, ignores `agent_thought_chunk`, maps `tool_call` / `tool_call_update` to the Windows HUD labels + `HudActivity`, auto-selects `allow_always`/`allow_once` on in-turn `session/request_permission`, and accepts inline ACP image blocks (`image` content with `mimeType` + base64 `data`).
  - Captures `usage_update._meta.antigravity.turnUsage` (`inputTokens`, `outputTokens`, `thoughtTokens`, `cachedReadTokens`, `totalTokens`) and context window `used`/`size` into `last_call_meta`, plus `first_token_s`, `elapsed_s`, `model`, `effort`, `stop_reason`, and `last_start_meta` (`init_s`, `auth_s`, `session_s`, `config_s`, `start_s`).
  - Cancels with `session/cancel` notification, waits `2.5s` for the prompt's terminal response, then resets the transport if the server does not acknowledge.
  - `shutdown()` sends `session/close`, closes stdin (clean exit observed), force-kills the tree via `taskkill /T /F` only as fallback, and leaves 0 MB. The engine can start again.
- Daemon routing in `gideon_win.py`:
  - `GIDEON_CONVERSATION_BACKEND=agy` (accepts `antigravity`/`acp`) routes conversation, desktop/agentic tasks, screen context (with screenshot image), music-online help, arbitrary audio control, web-search fallback, `_looks_like_local_agent_task`, Live `ask_codex`, Ask Gideon no-key fallback, and Hydrogen failure fallback through ACP. `codex` and `hydrogen` values keep the old paths.
  - `ask_agy` / hot-mic follow-up / `ask_antigravity` use the same engine; `ask_codex` in Live is redirected to the background Antigravity relay when the ACP backend is selected.
  - `GIDEON_AGY_TRANSPORT=stream-json` keeps the legacy `WinAgyEngine`.
  - Default `GIDEON_AGY_IDLE_TTL_S` is `90s`; the idle reaper skips active turns; `"bye bye"`, Unload Engines, Gaming Mode, daemon shutdown, and `forget_conversation` shut down the session/process.
  - Tray service status now reads `daemon.agy` / `is_warm` and `agy_idle_remaining_s`.
  - HUD labels for codex-domain tool activity show "Asking Antigravity" / "Antigravity cancelled" when `engine == "agy"`.
  - `gideon.env` on this machine has `GIDEON_CONVERSATION_BACKEND=agy` appended, so production Gideon uses ACP for reasoning while tests keep the default `codex` unless explicitly set.

## Cold vs warm TTFT, and Codex comparison

The first pass compared apples to oranges: the "cold" TTFT numbers were measured **after** the process had already started and authenticated, and on different prompts — and it benchmarked Helium at `low` effort, which was weak for real work. The actual cold path includes `start()` inside `send_prompt`, so the user waits through the ACP auth/session setup first. Same prompt twice ("In one short sentence, what is 17 * 23? Reply directly."), same machine, isolated profile, matched **high** effort:

| Measurement | Antigravity ACP (Helium high) | Codex (`gpt-6.1-terra` high) |
| --- | --- | --- |
| Process launch → ready | 2.97s (`init 0.20s`, `auth 2.64s`, `session 0.11s`, `config 0.02s`) | 0.30s |
| Cold first word from launch | 5.33s (2.97s startup + 2.36s answer) | 3.27s (0.30s startup + 2.97s answer) |
| Warm first word (second ask, same session) | 2.44s | 1.00s |
| Cold-after-start vs warm TTFT | 2.36s vs 2.44s (same within noise) | — |
| Warm memory (RSS, incl. helper) | 241 MB (private 177 MB) | 119 MB (private 31 MB) |
| Warm turn context tokens | 15,885 (2,412 new + 13,437 cached) | 16,399 (1,333 new + 15,054 cached) |
| Memory after shutdown | 0 MB | 0 MB |

Warm is **not** slower than cold in any meaningful sense: once the ACP process is running, a cold-session first prompt and a warm follow-up are equally fast (~2.4s here; ~1.7s on earlier low-effort runs); the earlier "warm 2.25s vs cold 1.48s" came from different prompts/runs plus network noise. The real cold penalty for ACP is the auth/boot before the prompt (2.5–3.9s across runs). At matched high effort Codex is still faster (~1.3s faster warm, ~2s faster cold from launch) and uses about half the RAM; ACP's win is using the Google AI Pro quota instead of Codex billing. Single sample each; jitter is ±0.3–0.5s.

## How ACP tools compare with Codex (integration fit)

- **Same daemon seam.** Both engines implement `send_prompt(text, speak, timeout_s, image_paths, effort) -> reply`, `interrupt()`/`cancel_active_turn()`, `shutdown()`, `is_running`, `is_turn_active`, `last_used_ts`, `last_call_meta`; both stream through the same TTS sentence chunker and HUD label/activity helpers, keep a warm process with idle TTL, reap on "bye bye"/Gaming Mode/Unload, and switch with `GIDEON_CONVERSATION_BACKEND`.
- **Tool event shapes differ.** Codex app-server emits typed `item/started` / `item/completed` items (`commandExecution`, `webSearch`, `fileChange`, `mcpToolCall`) with `command`/`query`/`changes`/`tool`; ACP emits `session/update` notifications with `sessionUpdate: tool_call` / `tool_call_update`, `toolCallId`, `title`, `kind` (`execute`, `read`, `edit`, `search`, `fetch`...), `status` (`pending`, `in_progress`, `completed`, `failed`, `cancelled`), `rawInput`, `rawOutput`. Real live shapes observed:
  - execute: `title: "python -c \"print('ACP_TOOL_OK')\""`, `rawInput: {"CommandLine": ..., "WaitMsBeforeAsync": 5000, "toolSummary": "Print test string"}`
  - read: `title: "File outside_secret.txt"`, `rawInput: {"Path": "<abs path>", "EndLine": 1}`
  - `session/request_permission` is an inbound request for commands; our client replies with the advertised allow option (`optionId: "allow"`). Reads did not ask permission.
- **HUD mapping.** ACP tool updates are normalized into the existing Codex-style labels/activity (`_describe_codex_tool_item` + `activity_for_codex_item`), so they show up as e.g. `Running python...`, `Reading outside_secret.txt...`, `Checking music library...`. ACP `rawInput` keys are inconsistent/capitalized (`Path`, `CommandLine`); our mapper handles both cases and dedupes repeated in-progress/pending/completed churn.
- **Verified live (Helium high, isolated profile).** A three-tool request ran `python -c "print('ACP_TOOL_OK')"`, read a file **outside the workspace** (`ORCHID-42`), and read `README.md` line 1 (`# Gideon for Windows`) — all returned correctly in one spoken sentence (`10.42s`, `10.234s` TTFT, `33,414` total turn tokens, 722 thought tokens). Inline PNG attachment returned `"Red."`; streaming TTS and clean shutdown verified earlier.
- **Codex-parity gaps / pain.**
  - More plumbing to build: stdio JSON-RPC transport, OAuth authenticate step, separate model/thought config options, permission round-trips, cancel acknowledgement wait, usage_update parsing.
  - Quirks hit during integration: `--app-data-dir` must be relative (absolute path fails language-server boot); per-launch auth costs 2.5–3.9s; `sessionCapabilities.close: {}` is falsy so capability check must test key presence; initial `config_option_update` raced and overwrote the desired effort; tool raw-input keys are capitalized/inconsistent (`Path` was initially missed — fixed); missing Codex native features: quota/usage-limit error taxonomy + cooldown, background `CodexJobState`/HUD jobs, per-turn effort (ACP changes session config), native Live `ask_codex` path (we redirect to the background Antigravity relay).
  - Permissions are auto-approved for the whole active turn; unlike Codex's sandbox/approval-policy config, there is no separate confirmation gate yet for destructive commands.
- **Dictation/audio & endpoint notes.** ACP `initialize` advertises `promptCapabilities: {image: true, audio: true, embeddedContext: true}` and sessions support `resume/load/list/fork/additionalDirectories/close`. Audio content blocks exist in the protocol spec but were not tested here; Gideon dictation stays upstream (Live/Groq/whisper) and sends text/audio-grounded text. The ACP process also runs an internal localhost HTTP language server on a random port and writes `<app-data>/daemon/cli_<port>.json`; its backend uses internal `daily-cloudcode-pa.googleapis.com` OAuth endpoints. Those are undocumented/internal and not worth targeting — the supported surface is the `agy acp` stdio protocol.

## Live smoke checks (real `agy acp`, isolated profile dir)

Earlier live checks below were run at Helium low before the default was raised; the high-effort tool/read probe is in the integration section above.

Used `WinAgyAcpEngine` with the production rendered preamble and worktree as session cwd.

| Check | Result |
| --- | --- |
| Initialize | `protocolVersion=1`, `Antigravity ACP Server 1.6.2`, prompt caps image/audio/embeddedContext, session caps `resume/close/load/list/additionalDirectories/fork`, `_meta.antigravity` system prompt append + turnUsage |
| Authenticate | `oauth-personal` via Google AI Pro tier, `3.84s` on a cold process (`init 0.23s`, `session/new 0.22s`, config `0.05s`, total `4.36s`) |
| Cold text turn | `first_token_s=1.484`, `elapsed=1.578s`, reply "Gideon is online and ready to roll." (`TTS` received it), tokens `15,659 in / 35 out / 25 thought = 15,694` |
| Warm text turn | `first_token_s=2.25`, `elapsed=2.44s`, tokens `2,389 new in + 13,457 cached / 42 out / 11 thought = 15,888` total |
| Warm image turn | `first_token_s=3.375`, `elapsed=3.48s`, reply "Red." for a 24×24 red PNG, tokens `3,582 new in + 13,460 cached / 19 out / 16 thought = 17,061` |
| Tool permission turn | "Use a terminal command to run `python -c \"print('ACP_TOOL_OK')\"`" auto-approved, HUD showed "Running python...", reply reported exact `ACP_TOOL_OK`; `first_token_s=5.547`, `total_tokens=32,241` across the internal tool loop (`context_used=16,153`) |
| Memory | steady `agy.exe` 228–229 MB RSS + `conhost.exe` 10.7 MB = ~238–240 MB RSS; private ~170–172 MB; transient `git.exe` (8–14 MB) during startup workspace scan exits; after `shutdown()` process tree is gone (0 MB) |
| Shutdown | `session/close` acknowledged, stdin close exited cleanly (rc 0), `taskkill /T /F` fallback not needed |

Repeat run with `scripts/bench_antigravity_acp.py` (isolated temp profile, production prompt, two short turns): `start 3.406s` (`init 0.219s`, `auth 3.0s`, `session 0.14s`, `config 0.047s`), cold TTFT `2.219s` (`15,247` input tokens), warm TTFT `1.875s` (`2,329` new + `13,048` cached), memory after start `234.3 MB` RSS / `149.4 MB` private → after warm `247.9 MB` / `178.2 MB`, after shutdown `0 MB`, total wall time `7.9s`.

## Light benchmark (bare preamble, isolated profile)

Earlier isolated probes without the full GIDEON prompt or repo workspace, same Helium low config:

| Run | TTFT | Elapsed | Input tokens | Output/thought | Total | Notes |
| --- | --- | --- | --- | --- | --- | --- |
| Cold text (2-word answer) | 1.578s | 1.672s | 12,384 | 18 / 14 | 12,402 | base ACP system+tools overhead |
| Warm text | 2.25s | 2.344s | 2,299 new + 10,185 cached | 18 / 14 | 12,502 | cache hits; one later warm sample hit 5.6s (noisy network) |
| Warm 2-sentence answer | 1.844s | 2.078s | 12,426 | 114 / 74 | 12,540 | Helium low |
| Warm follow-up | 5.609s | 5.765s | 2,395 new + 10,225 cached | 29 / 8 | 12,649 | outlier |
| Hydrogen low (after model switch) | 1.875s | 2.235s | 13,517 | 54 / 12 | 13,571 | cache invalidated by switch; one sample |

`agy` cold boot on a cached profile was still ~3.4s to ready (`auth 2.98s`, `session/new 0.11s`); the auth/tier fetch happens per process launch, which is why keeping the process warm for a short TTL matters more than keeping a disk cache.

## Legacy / other CLI option (short answer)

Yes — the other CLI option is the old headless `agy -p "" --input-format stream-json --output-format stream-json` mode (`WinAgyEngine`). I tried it on the installed 1.6.2 CLI and it fails immediately with `stream input message is missing the "event" field` (it still sends the old `{"type": "user", ...}` input shape), so it is outdated and broken as-is. ACP (`agy acp`) is the current supported CLI mode. `agy --hub` is a local Web UI and the Antigravity Electron app is the full IDE — both heavier, not used. No separate `gemini` CLI is installed (only a leftover Gemini desktop app profile). The old engine remains behind `GIDEON_AGY_TRANSPORT=stream-json` for reference only.

## 23 December: native parity pass on latest main (`6e602af`)

- **Engine parity.** Default remains `gemini-helium` + `thought_level=high`. Added `last_tool_calls` parity (reset per turn, deduped labels; consumed by Circle and screen tools), ACP `locations` fallback for file labels, `mode` advert/mutation (`GIDEON_AGY_MODE`; `session/set_config_option` with `session/set_mode` fallback), `set_model`/`set_effort`/`set_mode`, and `AgyAcpError.is_quota` classification (`quota|usage limit|rate limit|429|credits|exhausted`). The daemon now has `_agy_in_cooldown` (180s after quota errors), hides idle remaining during active turns, and allows Hydrogen fallback through `_dispatch_to_reasoning`.
- **Clean workspace.** Default ACP workspace moved from the repo cwd to `%LOCALAPPDATA%\gideon-win\agy_workspace` (override `GIDEON_AGY_WORKSPACE`). This matches Codex's isolated workspace pattern, avoids repo `.agents/rules` prompt tax and `.gemini/.agents` workspace clutter, and keeps the isolated profile free of global MCP startup waits (official docs note a new session can wait up to 10s for profile MCP servers). `scripts/bench_antigravity_acp.py` now uses that clean workspace by default.
- **Native daemon routing.** `_dispatch_to_reasoning` routes conversation, desktop/agentic tasks, screen context, music-online help, arbitrary audio control, status follow-ups and local-agent tasks to ACP when `GIDEON_CONVERSATION_BACKEND=agy` (Codex/Hydrogen defaults unchanged). Circle-and-Ask defaults to ACP with the backend, sends the cropped PNG inline, reports `Antigravity` provider + model + `tools_used` and deletes the ephemeral file; Codex/Gemini logic is preserved for `codex`/`gemini-*` selections. Live `web_search` tool and `web_search` intent support backend `agy` (`antigravity_web_search`, direct DuckDuckGo fallback, no Codex call), `capture_screen` and `screen_context` attach the screenshot to ACP and mark tool calls, and Live `ask_codex` is redirected to the background Antigravity relay. Tray lists add Antigravity to Circle Vision and Web Search; `_collect_tray_provider_overrides` reports the ACP model when active; HUD labels read "Asking Antigravity"/"Antigravity cancelled".
- **Official docs + ecosystem patterns reviewed.**
  - Google Antigravity's own ACP docs (`antigravity.google/docs/cli/acp/` and `/docs/ide/extensions/acp`): `agy acp` is the supported stdio ACP v1 server; `--process-per-session`, `--sandbox`, `--dangerously-skip-permissions`, `--add-dir`, `--log-file`; auth methods `oauth-personal`, `gemini-api-key`, `agent-platform`, `terminal-login`; `model` + `thought_level` + `mode` pickers (`default`/`accept-edits`/`auto`/`plan`); sessions load/resume/list/fork/close (App/IDE conversations cannot load: `-32002`); `/usage` slash command; inline attachment limits 20 MiB per media / 30 MiB total; ACP server logs under `~/.gemini/antigravity-cli/log/acp-*.log`; CLI fine-grained permissions (Deny > Ask > Allow) apply to ACP.
  - T3 Code's provider docs: keep protocol quirks at the adapter boundary, declare only capabilities actually supported, pass native permission option IDs through, never fake modes, classify usage limits with reset time, avoid early-stop races, strip ambient credentials, keep health probes passive, and do not rely on undocumented vendor endpoints. T3 Code runs Antigravity as a first-party provider with isolated per-instance args/env/auth, exposes its model/thinking pickers, maps its runtime modes to Supervised/Auto-accept/Auto/Full access, and notes Antigravity may still send native approval prompts in Full access. T3 Code's `--process-per-session` registry isolation is intentionally NOT used here to keep one lean warm voice process.
  - OrcaRouter (`docs.orcarouter.ai`) is an OpenAI-compatible model router (including `-free` ids and `orcarouter/free`), not an ACP client; the closest "Orca" comparison is the Orca IDE, which mostly launches CLI agents in terminals/bypass flags and isn't an ACP permission model. We followed T3 Code's strict ACP + explicit permission semantics instead.
  - User-reception notes: Antigravity CLI `agy acp --agent <custom-agent>` was reported to consume 4x Gemini quota per token in 1.5.17 vs 1.5.16 (issue #1890) — we never pass `--agent`; `/usage` via `agy -p /usage --output-format json --print-timeout 20s` returns `num_turns: 0` without consuming a model turn (OpenBot uses this for quota polling; Antigravity ACP does not push plan usage itself); the CLI auto-updated 1.6.1 → 1.6.2 mid-session, so ACP `_meta` fields may drift; OpenBot avoids internal `cloudcode-pa`/`v1internal` endpoints and OAuth shims, matching our supported-surface-only choice. Antigravity's Terms of Service allow the unmodified CLI over ACP/headless but prohibit token extraction, raw completion proxying, and personal-subscription pooling.
- **Verification.** `tests/test_antigravity_acp_win.py` now has 15 hermetic tests (tool history, locations, modes, quota classification, Hydrogen fallback, Circle ACP attribution, Live web search, tray overrides, plus the earlier transport/streaming/cancel/restart suite). Targeted ACP run: 15/15 passing. Full discovery suite final run: **659 tests, 0 failures, 0 errors, 3 skipped** (the earlier timing-sensitive `test_gemini_live_win` caption flake passed immediately in isolation and was green in the final run; fixed a race in the audio-ducker deferred-restore test by waiting for state cleanup).

## Still worth checking live

- Permission confirmation gate for destructive voice-requested actions (all in-turn ACP permission requests are currently auto-allowed, matching Codex's default `approvalPolicy=never`; official Antigravity permissions can still ask outside `auto` mode/workspace rules).
- Doctor: `doctor_win.probe_codex_engine` remains Codex-only; add a passive ACP readiness probe if desired.
- Real desk-distance microphone follow-up and barge-in against real `agy acp`.

## Token-overhead notes and ideas

- Base ACP overhead with a tiny preamble: ~12.4k input tokens cold; warm turns send ~2.4k new tokens plus ~10.2k cached context.
- Production GIDEON overhead: ~15.7k cold input (~3.2k more than bare) because of the 6,930-char `GIDEON_WIN.md` append plus workspace rules auto-loaded from the repo cwd (`.agents/rules/...`). Warm follow-ups are ~2.4k new + ~13.5k cached.
- Tool turns can make several internal model calls; Antigravity reports cumulative `turnUsage` (32k total tokens on the `ACP_TOOL_OK` test) while `context_used` stayed ~16.2k. Keep an eye on tool-loop usage in `last_call_meta`.
- Possible trims if token budget matters: point the ACP session at a clean workspace dir (avoids repo `.agents` rules) or shorten the appended preamble; keep `thought_level=low`; keep `--include-default-customizations=false`; 90s idle TTL is configurable (`GIDEON_AGY_IDLE_TTL_S`).

## Verification

- New hermetic tests: `tests/test_antigravity_acp_win.py` (12 tests) uses a fake ACP subprocess for streaming TTS, tool HUD labels, permission selection, usage metadata, image blocks, error recovery, cancel, restart, config mapping, transport errors/EOF, daemon routing, Live `ask_codex` redirect, idle reaper, tray remaining, HUD labels, and transport toggle.
- Full discovery suite in the worktree: `612 tests, 0 failures, 0 errors` after linking gitignored `.venv`, `bin`, `sounds/acks`, and `wa_courier/node_modules` from the main checkout (see final run log).

## Still worth checking live

- Real microphone/desk-distance follow-up turn to confirm TTS chunk pacing + barge-in cancel against the real ACP server.
- End-to-end Check-screen question through the daemon with ACP image input (engine image block itself returned "Red.").
- Whether Antigravity's auto-approval of tool permissions is acceptable for every voice-requested action; if not, add a confirmation gate before permission responses.
- Doctor: `doctor_win.probe_codex_engine` still only reports Codex; add an ACP readiness check if desired.
