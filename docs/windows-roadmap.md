# GIDEON Windows roadmap | 17 December 2026

Planning only. Status reflects the Windows checkout through bf872a8, two commits ahead of the remote base ca0da30. Reconcile those commits before building on the local features. Keep one implementation PR active at a time.

## Tier 0 / Verify what already exists

- [ ] Try the existing company assistant bookmark by voice with its tab open and closed. Confirm it focuses or opens the intended space and fails safely if unavailable. Keep personal URLs and workspace configuration local.
- [ ] Establish a baseline with doctor_win.py --quick --json. Skipped probes mean unknown. Leave full probes explicit because they can consume quota.

## Tier 1 / Make health the first useful card

1. **Doctor snapshot.** Reuse the redacted report. Retain only service, state, check time and latency where available. Test stale, missing, partial and offline reports. Never put keys or raw exceptions on screen.
2. **One read-only card.** Use a separate on-demand WebView2 window, leaving the existing HUD alone. Show last checked time, failures first, and a dismiss action. Test with fixtures before connecting Doctor. Defer general OpenUI rendering.
3. **Voice shortcut.** Match “show health” and “health meter” locally on the transcript path. Show cached data immediately, then refresh quick checks asynchronously. Verify no reasoning agent starts. Direct Live audio may already reach the provider before transcription. Test that path separately and document the boundary.
4. **Reuse the window.** Try file matches as the second card. Add validated actions only once a real workflow needs them.

## Tier 2 / Durable project memory

- [ ] Start with one approved project archive and dated decisions. Store source, project, date and supersession links. Support correction and deletion.
- [ ] Compare keyword search with embeddings on the same questions, including outdated decisions and cross-project matches. Return source links and abstain on weak evidence.
- [ ] Measure added latency and retrieval quality before enabling automatic lookup. Keep simple commands independent of the database.

## Research queue / No migration implied

- Compare Gemini Live 1 and Live Duplex 1 with gemini-4-live on identical hold and locked turns. Record first audible response, interruption recovery, speaker echo, correct single tool execution, handoff silence and cost. Evaluate GPT-Live-1.1 separately with API billing.
- User notes report Laguna XS 2.1 at 74 ms and Qwen 4-35B at 274 ms to first token. Both and NeMoTron 3.5 Lightning 30B and NeMoTron 3 Nano Omni 30 were reported at 100% uptime. Provider, sample size and window are unknown. Verify IDs and measure p50/p95, failures and tool accuracy before routing traffic. Text timing cannot rank voice latency.
