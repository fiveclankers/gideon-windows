# Leftover files

Status as of 2026-12-22. The Windows app runs from `gideon_win.py` and its `*_win.py` modules. The Linux daemon, BGE/ONNX intent pipeline, visualizers, Linux prompts, old docs/tests, and Linux helper scripts have been removed. No Linux runtime or third-party AGPL code remains.

## Removed on 2026-12-22

- `ai-visualizer/` (third-party AGPL-3.0 visualizer by Jared Rhodenizer) — no AGPL-3.0 code remains in the repo.
- `ui/` (Quickshell Orb), `audio/` (Silero/faster-whisper Linux wake), `signals/` runtime bus, `start_gideon.sh`.
- Unused Linux runtime modules: `gideon.py`, `acp_antigravity_engine.py`, `acp_transport.py`, `codex_engine.py`, `engine_base.py`, `selected_context.py`, `music_linux_ref.py`.
- Linux BGE/dispatch chain: `reflex_router.py`, `gideon_handler.py`, `gideon_shared.py`, `handlers_system.py`, `handlers_omarchy.py`, `handlers_study_passthrough.py`, `focus_mode.py`, `gideon_debug.py`, `intents_schema.json`.
  - `decision_router.py` now defaults to `intents_schema_win.json`, has no BGE/drop-in dispatch paths, and falls back cleanly to `conversation` on API failure.
- Stale root prompts: `AGENTS.md`, `AGY.md`, `GEMINI.md`, `GIDEON.md`, `plan_bgetraining.md`, `SYSTEM1_LYRA_BLUEPRINT.md`.
- Linux-era docs: `ARCHITECTURE.md`, `CHANGES-publish.md`, `gideon_operations_manual.md`, `gideon_unified_enhancements.patch`, `NOTES-subtitle-redesign.md`, `research_audit_vram_vectors.md`, `SPEC-selected-text-context.md`, `verification_decisions.md`, `verification_rubric.md`, `audit_and_hardening_log.md`.
- Linux-era scripts: `adversarial_burst_generator.py`, `benchmark_decision_vs_bge.py`, `benchmark_voice_pipeline.py`, `build_gideon_v8_master.py`, `export_and_calibrate.py`, `generate_atomic_data.py`, `live_benchmark.py`, `migrate_to_15_intents.py`, `overnight_generator.py`, `synthesize_target_intents.py`, `test_wake_mic.py`, `train_bge_classifier.py`.
- Legacy tests/data: `test_acp_antigravity_engine.py`, `test_acp_transport.py`, `test_agy_interruption.py`, `test_audio_wake.py`, `test_audit_regressions.py`, `test_browser_launch.py`, `test_codex_engine.py`, `test_engine_parity.py`, `test_engine_selection.py`, `test_focus_and_debug.py`, `test_gideon_reflex_integration.py`, `test_gideon_v2_contract.py`, `test_reflex_router.py`, `test_runtime_hardening.py`, `test_selected_context.py`, `test_startup.py`, `test_tts_lifecycle.py`, `test_tts_sanitizer.py`, `test_ui_transcript.py`, `test_voice_preamble.py`, `test_wake_lifecycle.py`, `test_watchdog_and_stt_prompt.py`, plus `eval_gideon_laya.py`, `gideon_battery.json`, `validate_system_post_deploy.sh`, `tests/conftest.py`.
- `requirements.txt` and `.gitignore` trimmed to Windows-only dependencies and ignores. `tests/test_decision_router.py` rewritten for the Windows schema and safe `conversation` fallback (no `numpy`/`onnxruntime`).

## Kept Windows pieces that look Linux-flavored

- `sounds/` (used by `tts_win.py` for acknowledgment clips).
- `scripts/generate_ack_clips.py`, `scripts/gideon-cmd.cmd`, `scripts/gideon_flux_cmd.py`, `scripts/install_windhawk_gideon.ps1`, `scripts/mpv_smtc_metadata.lua`.
- `GIDEON_WIN.md` (consumed by `engines_win.py`).
- `docs/SPEC-visual-overlay-and-phone-transfer.md` (Windows roadmap), `docs/LEFTOVERS.md`.
- `intents_schema_win.json` (used by `decision_win.py` / `decision_router.py`).
