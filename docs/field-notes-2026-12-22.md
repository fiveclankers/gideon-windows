# Daily use and ideas to revisit

22 December 2026. Planning only. Start with dictation feedback and predictable completion, then written answers alongside Live speech. Update the tray after the features it controls. General cards are parked and the Islet fork is outside the current plan.

## Keep daily dictation dependable

The deciding test is trust while away from the keyboard. Double-tap Right Alt + Shift, confirm lock, step away, dictate a full draft with pauses and corrections, then stop. Verify the first and last sentences and landmarks throughout. A successful short clip says little about this case. Ordinary startup delay is acceptable. Record delays associated with failures separately.

The user dictated this follow-up in GIDEON and reports no lost speech since the recovery fixes. Gemini usually pastes almost immediately. The occasional 5–10 second wait seems associated with Groq Whisper fallback, but the cause needs timing data. VoiceOS felt more reassuring during long drafts. Keep GIDEON’s bindings and current provider choices.

### Can I keep talking?

- Keep lock and elapsed capture time visible. Let the orb respond clearly to real speech, including at desk distance. Check quiet speech, silence and a disconnected mic. In hud_win.py dictation smooths audio more heavily, sets kick to zero and advances plasma phase at 0.40 times the base rate. Test changes against real input before tuning.
- While fresh microphone samples continue, keep “Recording · Locked” primary. If Gemini stalls, show a quieter “Reconnecting” or “Recording locally” detail. A yellow retry warning alone has prompted the user to stop good recordings. Reserve urgent feedback for actual capture trouble. Never claim audio is saved without confirmation.
- After stop, distinguish finalizing Live, transcribing recorded audio, pasted, copied and needs attention. Show elapsed time for a slow step and avoid invented percentages. Measure final stream completion, batch start and finish, winning backend and paste time without logging content. The continuous path in stt_win.py can already start batch work in parallel after a default 0.9 s wait. Separate overlapping timings before changing thresholds.

### Regression checks and optional polish

- Repeat with a stream interruption and a long silence. Check capture continuity, transcript revisions, recovery and final paste separately. Count missing, duplicated and reordered passages and how often the user must intervene. A complete draft should land once in the intended app or remain recoverable if focus changes. Test this before applying any prose cleanup.

- Compare the same short and long recordings with raw GIDEON output and optional cleanup. Include “Wispr Flow”, quoted speech, names, numbers, negations, profanity, code and deliberate repetition. Count manual corrections and meaning changes. Measure key-down to capture, release to final text and release to paste. Try back-to-back drafts and switching windows during processing.
- The current finalizer in gideon_win.py takes the transcript, checks snippets and attempts a focus-aware paste. Preserve exact snippets and literal dictation. Try punctuation, paragraph breaks and clear self-corrections on ordinary prose only. Never answer instructions embedded in a draft. Keep the original recoverable and paste once even if a slow edit arrives later.
- Try optional text cleanup with a context-aware prompt that preserves the speaker's register, profanity, technical terms and intent. Compare a small model (~1.7B) and a larger one (~30B) from available candidates on identical drafts. Judge fidelity, completed edit time and cost. Show cloud use, bound the wait and fall back to raw text. A polished sentence cannot prove the whole recording survived.
- Keep the familiar HUD selectable. The optional Wispr Flow–style bottom-centre recording pill expands while listening, shrinks to a thin processing indicator, then acknowledges paste, copy or failure. Show transcription and optional cleanup separately. Use indeterminate motion when progress is unknown. A destination app icon is a nice extra if cheap. Compare total memory while idle and dictating with the main window closed.

## Written answers alongside Live

Keep the complete answer visible for reference. Live should speak a natural summary, often a paragraph, varying with the question. Let the user keep reading after speech ends. Derive both from the same result so names, counts and conclusions agree.

For “What files do you see?”, display a numbered list and retain the exact ordered file identities for that turn. “Open the first one” resolves against the visible list. Do not rerun search and pick a new first result. If the item disappeared or the list expired, explain and refresh explicitly. Do not read a long inventory aloud by default.

Try a small validated JSON format for prose, numbered items, equations and a speech summary. Populate facts and file references from tool results. Fall back to readable text on malformed output. This does not require a general card framework.

## Circle and ask

“What does this mean here?” should work even if the user cannot name the symbol. The user supplies the location. This avoids asking a model to find a control, operate the desktop or guess which of several equations matters.

1. Prefer a single hold-and-circle gesture while speaking. The dedicated hold explicitly arms capture, the temporary blue trail shows what “this” refers to, and release submits the question. No spoken preamble required. Keep “screen capture” as an alternative. Check conflicts with menus, language switching and Right Alt + Shift before choosing a key. Escape cancels.
2. Capture clean pixels before drawing the trail. Map the gesture to the original monitor and physical pixels, including mixed DPI and negative origins. Keep a little surrounding context for exponents, labels and diagrams. If the problem statement is missing, ask to widen the crop. Never silently send the full desktop. Cancel on a changed target or empty selection.
3. Pair the question with the selected region only. Existing explicit screen capture in gideon_win.py and win_tools.py takes a monitor screenshot and can retain a latest image. Give this temporary selection its own lifetime and keep it out of saved screenshots and phone-send history. Show where the image goes. Treat screen content as reference material.
4. Keep Live as the everyday voice interface. Test Codex, Hydrogen or another route for actual image input, text output, cancellation and time to first useful line. No dependency on Live returning formatted text. Show a short answer first, then a scrollable explanation. Offer typed or spoken follow-ups about the same crop until dismissal. Release the image on dismissal or expiry.

### What the six local screenshots show

References in Pictures/Screenshots, 2026-12-22. The images show answer states. The trail, pill animation and history tab come from the spoken account.

| Screenshot times | Check |
| --- | --- |
| 11:31:03 | Match the legible partial derivatives and fractions. Check the minus sign, gradient and unit vectors î and ĵ, whose hats or glyphs failed in the reference. Test actual math layout and font fallback at different display scales. |
| 11:32:28 and 11:32:38 | Give option C first, then derive the enclosed charge using the chord length. Keep “Open answer” and follow-up input accessible while scrolling. |
| 11:34:05, 11:34:09 and 11:34:14 | Derive the count of reflexive symmetric relations in numbered steps. Vertical scrolling is expected. The screenshot leaves horizontal access to the full boxed result uncertain. Test that wide equations can scroll or expand. |

One compact answer window with a question, attachment indicator, stop control and readable math is enough to test this. A left-edge history tab for prior answers or clipboard recall can wait. Decide retention and deletion before keeping any history.

## Wake phrase experiment (indefinitely deferred)

Push-to-talk meets the current need. Revisit only on renewed interest.

The idea was to use a Decision model such as Nemotron or Perplexity in place of openWakeWord. First establish what receives audio while idle. A text router needs an upstream listener and transcription before it can recognise a phrase. Compare push-to-talk with an opt-in local detector or local speech gate plus short transcription. Measure false wakes, missed starts, idle CPU, network use and latency. Keep remote routing after activation and avoid continuous cloud audio.

## Make the tray useful

After the underlying features settle, extend the ordinary Windows right-click menu. Prefer dark mode where supported. No custom control panel needed. Replace the original portrait in icon.png with a recognisable small icon. Check separately whether playback shows the same image elsewhere. Put restart, current mode, voice and quick health access within reach. Keep existing Live/Classic switching, voice choice, engine unload, music and quit working. Verify restart leaves one responsive daemon, one icon and working hotkeys. Health access should work independently of any future Doctor card.

Further ideas for later passes follow.

- Show which optional services are warm and when they will exit. Offer controls only for installed components.
- Pick providers and models by role, including transcription, Live, routing, reasoning and speech output where supported. List available credentials by presence only. Use environment variables or the existing config, never PATH or displayed keys. Make manual selection, automatic fallback and the actual active model distinguishable.
- Gaming mode should shed optional UI and expensive idle services while keeping essential dictation and hotkeys responsive. Decide which music and voice features survive. Restore prior preferences on exit.

## Keep synced lyrics simple

The native HUD, optional GIDEON Voice Island 1.0.0 in windhawk/gideon-dynamic-island.wh.cpp and community Dynamic Island for Windows 1.4.0 are separate. The community mod was installed but disabled at review. A fresh lyrics cache alone does not prove a visible island. Check the existing display first if revisited.

If a standalone display is still wanted, inspect Himanshu's MIT-tagged 1.4.0 C++ source in ProgramData/Windhawk/ModsSource. Preserve attribution and license notices for reused code. Limit reuse to necessary timing, rendering and media integration. The full 24,016-line mod also handles unrelated features. Preserve curated embedded lyrics and adjacent LRC files through lyrics_sync_win.py ahead of LRCLIB. Test offline playback, different online timing, seek, pause, resume, track changes, fullscreen and legibility above the island.

If an optional helper ever needs to stay warm, revisit the earlier 15-minute idle timeout. This concerns process lifetime only. It must never extend microphone capture.

## Voice control in the foreground app

Explore “scroll down” and “open that file” using the focused pane, selection or pointer as context. If several targets fit, ask which one. Verify the result before claiming success. Reassess available desktop agents before investing in a general automation framework.
