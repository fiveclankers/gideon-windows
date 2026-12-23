"""Headless unit tests for answer_view_win schema, persistence, math, and HTML rendering."""
from __future__ import annotations

import json
from pathlib import Path
import sys
import tempfile
import threading
import types
import unittest
from unittest import mock

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

import answer_view_win as av


class _FakeWidget:
    def __init__(self, *args, **kwargs) -> None:
        self.args = args
        self.kwargs = dict(kwargs)
        self.config: dict = dict(kwargs)
        self.packed = False
        self.pack_kwargs: dict = {}
        self.children: list[_FakeWidget] = []
        self.bindings: dict = {}
        self.destroyed = False
        self.created_images: list = []
        self.created_windows: list = []
        if args and isinstance(args[0], _FakeWidget):
            args[0].children.append(self)

    def pack(self, *args, **kwargs) -> None:
        self.packed = True
        self.pack_kwargs = dict(kwargs)

    def pack_forget(self) -> None:
        self.packed = False
        self.pack_kwargs = {}

    def grid(self, *args, **kwargs) -> None:
        self.packed = True

    def columnconfigure(self, *args, **kwargs) -> None:
        pass

    def configure(self, **kwargs) -> None:
        self.config.update(kwargs)

    def bind(self, seq: str, fn) -> None:
        self.bindings[seq] = fn

    def bind_all(self, seq: str, fn) -> None:
        self.bindings[seq] = fn

    def winfo_children(self) -> list[_FakeWidget]:
        return list(self.children)

    def destroy(self) -> None:
        self.destroyed = True
        self.children.clear()

    def bbox(self, *args):
        return (0, 0, 100, 100)

    def create_window(self, *args, **kwargs):
        self.created_windows.append((args, kwargs))
        return 1

    def itemconfigure(self, *args, **kwargs) -> None:
        pass

    def yview(self, *args) -> None:
        pass

    def yview_scroll(self, *args) -> None:
        pass

    def yview_moveto(self, *args) -> None:
        pass

    def set(self, *args) -> None:
        pass


class _FakeStringVar:
    def __init__(self, value: str = "") -> None:
        self._value = value

    def get(self) -> str:
        return self._value

    def set(self, value: str) -> None:
        self._value = value


class _FakeTkRoot(_FakeWidget):
    def __init__(self) -> None:
        super().__init__()
        self.attrs: dict = {}
        self.protocols: dict = {}
        self.after_calls: list[tuple[int, int, object]] = []
        self.cancelled_ids: list[int] = []
        self.lift_count = 0
        self.topmost_history: list[bool] = []
        self.overrideredirect_calls: list[bool] = []
        self.geometries: list[str] = []
        self._next_after_id = 1

    def title(self, _t: str) -> None:
        pass

    def overrideredirect(self, flag: bool) -> None:
        self.overrideredirect_calls.append(bool(flag))

    def geometry(self, g: str) -> None:
        self.geometries.append(g)

    def minsize(self, _w: int, _h: int) -> None:
        pass

    def attributes(self, name: str, value=None):
        if value is None:
            return self.attrs.get(name)
        self.attrs[name] = value
        if name == "-topmost":
            self.topmost_history.append(bool(value))
        return None

    def lift(self) -> None:
        self.lift_count += 1

    def protocol(self, name: str, fn) -> None:
        self.protocols[name] = fn

    def after(self, ms: int, fn):
        aid = self._next_after_id
        self._next_after_id += 1
        self.after_calls.append((aid, ms, fn))
        return aid

    def after_cancel(self, aid) -> None:
        self.cancelled_ids.append(aid)

    def run_after(self, *, delay_ms=None) -> int:
        ran = 0
        pending = list(self.after_calls)
        self.after_calls.clear()
        for aid, ms, fn in pending:
            if aid in self.cancelled_ids:
                continue
            if delay_ms is not None and ms != delay_ms:
                self.after_calls.append((aid, ms, fn))
                continue
            fn()
            ran += 1
        return ran

    def mainloop(self) -> None:
        pass


def _make_fake_tkinter_module():
    mod = types.ModuleType("tkinter")
    ttk = types.ModuleType("tkinter.ttk")
    created_roots: list[_FakeTkRoot] = []

    def _tk_factory():
        r = _FakeTkRoot()
        created_roots.append(r)
        return r

    mod.Tk = _tk_factory  # type: ignore[attr-defined]
    mod.Frame = _FakeWidget  # type: ignore[attr-defined]
    mod.Label = _FakeWidget  # type: ignore[attr-defined]
    mod.Canvas = _FakeWidget  # type: ignore[attr-defined]
    mod.Scrollbar = _FakeWidget  # type: ignore[attr-defined]
    mod.Entry = _FakeWidget  # type: ignore[attr-defined]
    mod.Button = _FakeWidget  # type: ignore[attr-defined]
    mod.StringVar = _FakeStringVar  # type: ignore[attr-defined]
    mod.ttk = ttk  # type: ignore[attr-defined]
    return mod, ttk, created_roots


class TestAnswerSchemaAndFallback(unittest.TestCase):
    def test_valid_payload_round_trip(self) -> None:
        raw = {
            "answer_id": "ans_test_1",
            "title": "Yesterday's downloads",
            "question": "What PDFs did I download yesterday?",
            "short_answer": "4 PDFs in Downloads yesterday",
            "prose": "Two look like physics assignments, one's an invoice and one's a research paper.",
            "items": [
                {"index": 1, "name": "Electrostatics Assignment.pdf", "size": "2.4 MB", "path": "C:/dl/1.pdf"},
                {"index": 2, "name": "Gauss Law Solutions.pdf", "size": "840 KB", "path": "C:/dl/2.pdf"},
            ],
            "equations": [{"latex": r"\nabla f = \frac{\partial f}{\partial x}\hat{i} + \frac{\partial f}{\partial y}\hat{j}", "display": True, "label": "Gradient"}],
            "note": "Filesystem timestamps may differ from browser history.",
            "speech_summary": "You downloaded two PDFs yesterday. I've put them on screen.",
            "attachment": {"kind": "Cropped selection", "provider": "Gemini"},
            "list_id": "list_1_abc123",
            "provider": "local_files",
            "domain": "pc_files",
            "revision": 7,
            "status": "ok",
            "created_ts": 1000.0,
            "expires_at": 2800.0,
        }
        valid, warnings, doc = av.validate_answer_payload(raw)
        self.assertTrue(valid, warnings)
        self.assertEqual(warnings, [])
        self.assertEqual(doc.answer_id, "ans_test_1")
        self.assertEqual(len(doc.items), 2)
        self.assertEqual(doc.items[1].size, "840 KB")
        self.assertEqual(len(doc.equations), 1)
        self.assertEqual(doc.domain, "pc_files")
        self.assertEqual(doc.revision, 7)
        dumped = doc.to_dict()
        self.assertEqual(dumped["list_id"], "list_1_abc123")
        self.assertEqual(dumped["domain"], "pc_files")
        self.assertEqual(dumped["revision"], 7)

        # Backward compatibility: omitted domain/revision default cleanly
        legacy_valid, legacy_warnings, legacy_doc = av.validate_answer_payload({"title": "Legacy"})
        self.assertTrue(legacy_valid, legacy_warnings)
        self.assertEqual(legacy_doc.domain, "")
        self.assertEqual(legacy_doc.revision, 0)

        # Bad revision type warns and falls back to 0 without raising
        bad_rev_valid, bad_rev_warnings, bad_rev_doc = av.validate_answer_payload(
            {"title": "BadRev", "revision": True}
        )
        self.assertFalse(bad_rev_valid)
        self.assertTrue(any("revision" in w for w in bad_rev_warnings))
        self.assertEqual(bad_rev_doc.revision, 0)

    def test_malformed_json_degrades_gracefully_without_raising(self) -> None:
        malformed = '{"title": "Oops", "items": [unclosed...'
        doc = av.parse_answer_payload(malformed)
        self.assertIsInstance(doc, av.AnswerDocument)
        self.assertEqual(doc.status, "fallback_text")
        self.assertEqual(doc.prose, malformed)
        self.assertTrue(doc.speech_summary)

        # Non-object JSON also falls back safely
        arr_doc = av.parse_answer_payload("[1, 2, 3]")
        self.assertEqual(arr_doc.status, "fallback_text")
        self.assertEqual(arr_doc.prose, "[1, 2, 3]")

        # Bad field types degrade without crashing
        valid, warnings, bad_doc = av.validate_answer_payload(
            {"title": 123, "items": "not-a-list", "equations": [42], "attachment": "nope"}
        )
        self.assertFalse(valid)
        self.assertGreaterEqual(len(warnings), 3)
        self.assertEqual(bad_doc.items, [])
        self.assertEqual(bad_doc.equations, [])
        self.assertIsNone(bad_doc.attachment)

        # Markdown-fenced JSON parses cleanly
        fenced = "```json\n" + json.dumps({"title": "Fenced", "short_answer": "Option C", "prose": "Derivation"}) + "\n```"
        fenced_doc = av.parse_answer_payload(fenced)
        self.assertEqual(fenced_doc.title, "Fenced")
        self.assertEqual(fenced_doc.short_answer, "Option C")


class TestAnswerStatePersistence(unittest.TestCase):
    def test_atomic_write_read_clear(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            state_path = Path(tmp) / "gideon-win" / "answer_view.json"
            self.assertIsNone(av.read_answer_state(path=state_path))

            doc = av.AnswerDocument(
                answer_id="ans_persist",
                title="Persistent",
                short_answer="Option C",
                prose="Still visible after speech ends.",
            )
            written = av.write_answer_state(doc, path=state_path)
            self.assertEqual(written, state_path)
            self.assertTrue(state_path.is_file())

            loaded = av.read_answer_state(path=state_path)
            self.assertIsNotNone(loaded)
            self.assertEqual(loaded.answer_id, "ans_persist")
            self.assertEqual(loaded.short_answer, "Option C")
            self.assertEqual(loaded.prose, "Still visible after speech ends.")
            self.assertGreater(loaded.revision, 0)
            first_rev = loaded.revision

            # Writing another doc with default revision==0 bumps monotonically
            av.write_answer_state(
                av.AnswerDocument(title="Second", domain="screen"),
                path=state_path,
            )
            loaded2 = av.read_answer_state(path=state_path)
            self.assertIsNotNone(loaded2)
            self.assertEqual(loaded2.domain, "screen")
            self.assertGreater(loaded2.revision, first_rev)

            # Explicit positive revision is preserved verbatim
            av.write_answer_state(
                av.AnswerDocument(title="Explicit", domain="reasoning", revision=999),
                path=state_path,
            )
            loaded3 = av.read_answer_state(path=state_path)
            self.assertIsNotNone(loaded3)
            self.assertEqual(loaded3.domain, "reasoning")
            self.assertEqual(loaded3.revision, 999)

            # Subsequent revision==0 write stays strictly monotonic past explicit revision
            av.write_answer_state(
                av.AnswerDocument(title="AfterExplicit", domain="pc_files"),
                path=state_path,
            )
            loaded4 = av.read_answer_state(path=state_path)
            self.assertIsNotNone(loaded4)
            self.assertEqual(loaded4.domain, "pc_files")
            self.assertEqual(loaded4.revision, 1000)

            # No leftover .tmp files
            self.assertEqual(list(state_path.parent.glob("*.tmp")), [])

            av.clear_answer_state(path=state_path)
            self.assertFalse(state_path.exists())
            self.assertIsNone(av.read_answer_state(path=state_path))

    def test_resolve_answer_state_path_and_crop_expiry(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            override = Path(tmp) / "custom_answer_view.json"
            with mock.patch.dict(av.os.environ, {"GIDEON_ANSWER_VIEW_PATH": str(override)}):
                self.assertEqual(av.resolve_answer_state_path(), override)
                av.write_answer_state(av.AnswerDocument(title="Env Path"))
                self.assertTrue(override.is_file())
                loaded = av.read_answer_state()
                self.assertIsNotNone(loaded)
                self.assertEqual(loaded.title, "Env Path")
                av.clear_answer_state()
                self.assertFalse(override.exists())

        now = av.time.time()
        fresh = av.AnswerDocument(
            title="Fresh",
            expires_at=now + 60.0,
            attachment={"label": "1 cropped region"},
        )
        expired_doc = av.AnswerDocument(
            title="ExpiredDoc",
            expires_at=now - 5.0,
            attachment={"label": "1 cropped region"},
        )
        expired_att = av.AnswerDocument(
            title="ExpiredAtt",
            expires_at=0.0,
            attachment={"label": "1 cropped region", "expires_at": now - 5.0},
        )
        self.assertTrue(av._has_active_circle_attachment(fresh))
        self.assertFalse(av._has_active_circle_attachment(expired_doc))
        self.assertFalse(av._has_active_circle_attachment(expired_att))

    def test_concurrent_write_answer_state_serializes_monotonic_revision(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            state_path = Path(tmp) / "concurrent_answer_view.json"
            errors: list[Exception] = []
            written_paths: list[Path] = []
            lock = threading.Lock()

            def _writer(idx: int) -> None:
                try:
                    for j in range(5):
                        p = av.write_answer_state(
                            av.AnswerDocument(answer_id=f"ans_{idx}_{j}", title=f"T-{idx}-{j}"),
                            path=state_path,
                        )
                        with lock:
                            written_paths.append(p)
                except Exception as exc:
                    with lock:
                        errors.append(exc)

            threads = [threading.Thread(target=_writer, args=(i,)) for i in range(4)]
            for th in threads:
                th.start()
            for th in threads:
                th.join(timeout=5.0)
            self.assertEqual(errors, [])
            self.assertEqual(len(written_paths), 20)
            self.assertTrue(all(p == state_path for p in written_paths))
            final_doc = av.read_answer_state(path=state_path)
            self.assertIsNotNone(final_doc)
            self.assertEqual(final_doc.revision, av._LAST_ANSWER_REVISION)

    def test_send_daemon_cmd_busy_pipe_checks_deadline_before_clamping(self) -> None:
        src = (ROOT / "answer_view_win.py").read_text(encoding="utf-8")
        idx = src.index("if err == _ERROR_PIPE_BUSY:")
        snippet = src[idx:idx + 350]
        self.assertLess(snippet.index("remaining_ms <= 0.0"), snippet.index("max(1.0, remaining_ms)"))


class TestMathAndHtmlRendering(unittest.TestCase):
    def test_unicode_and_mathml_formatting(self) -> None:
        expr = r"\nabla f = \frac{\partial f}{\partial x}\hat{i} - \frac{\partial f}{\partial y}\hat{j}"
        uni = av.format_latex_unicode(expr)
        self.assertIn("∇", uni)
        self.assertIn("∂", uni)
        self.assertIn("î", uni)
        self.assertIn("ĵ", uni)
        self.assertIn("−", uni)

        boxed = av.format_latex_unicode(r"\boxed{2^{\frac{n(n+1)}{2}}}")
        self.assertIn("[", boxed)
        self.assertIn("]", boxed)

        mml = av.latex_to_mathml(expr, display=True)
        self.assertIn("<math display=\"block\"", mml)
        self.assertIn("<mfrac>", mml)
        self.assertIn("∂", mml)
        self.assertIn("∇", mml)
        self.assertIn("<mover", mml)
        self.assertIn("<mo>−</mo>", mml)

        mml_box = av.latex_to_mathml(r"\boxed{Q = \lambda L}", display=True)
        self.assertIn("eq-boxed", mml_box)

    def test_render_answer_html_dark_table_math_scroll_and_escaping(self) -> None:
        doc = av.AnswerDocument(
            title="Test <script>alert(1)</script>",
            question="What does this mean here?",
            short_answer="Option C",
            prose="Step 1: Compute enclosed charge.\nStep 2: Apply Gauss's law.",
            items=[
                av.AnswerItem(index=1, name="Electrostatics Assignment.pdf", size="2.4 MB"),
                av.AnswerItem(index=2, name="Gauss Law Solutions.pdf", size="840 KB"),
            ],
            equations=[
                av.AnswerEquation(
                    latex=r"\boxed{E = \frac{\partial V}{\partial x}\hat{i} - \frac{\partial V}{\partial y}\hat{j}}",
                    display=True,
                    label="Electric field",
                )
            ],
            attachment={"kind": "Cropped selection", "provider": "Gemini"},
            note="Filesystem timestamps may differ from browser history.",
        )
        html_out = av.render_answer_html(doc)
        self.assertIn("color-scheme: dark", html_out)
        self.assertIn("overflow-x: auto", html_out)
        self.assertIn("Cropped selection → Gemini", html_out)
        self.assertIn("Option C", html_out)
        self.assertIn("Electrostatics Assignment.pdf", html_out)
        self.assertIn("2.4 MB", html_out)
        self.assertIn("840 KB", html_out)
        self.assertIn("<math display=\"block\"", html_out)
        self.assertIn("<mfrac>", html_out)
        self.assertIn("<mover", html_out)
        self.assertIn("−", html_out)
        self.assertIn("eq-boxed", html_out)
        # XSS escaped
        self.assertNotIn("<script>alert(1)</script>", html_out)
        self.assertIn("&lt;script&gt;alert(1)&lt;/script&gt;", html_out)


class TestPipeCallbacksAndAnswerViewUI(unittest.TestCase):
    def test_create_default_pipe_callbacks_dispatches_off_thread(self) -> None:
        caller_tid = threading.get_ident()
        seen: list[tuple[int, bool, dict]] = []
        followup_done = threading.Event()
        cancel_done = threading.Event()
        dismiss_done = threading.Event()
        results: list[dict] = []

        def fake_send(payload: dict) -> dict:
            cur = threading.current_thread()
            seen.append((threading.get_ident(), cur.daemon, dict(payload)))
            cmd = payload.get("cmd")
            if cmd == "circle_followup":
                if payload.get("question") == "expired":
                    return {"ok": False, "status": "crop_expired", "error": "Please circle a new region."}
                if payload.get("question") == "boom":
                    raise RuntimeError("pipe down")
                return {"ok": True, "status": "ok", "reply": "Done."}
            if cmd == "circle_cancel":
                cancel_done.set()
                return {"ok": True, "status": "cancelled"}
            if cmd == "circle_dismiss":
                dismiss_done.set()
                return {"ok": True, "status": "dismissed"}
            return {"ok": False, "error": "unknown"}

        def on_result(resp: dict) -> None:
            results.append(resp)
            followup_done.set()

        cbs = av.create_default_pipe_callbacks(send_fn=fake_send, on_followup_result=on_result)
        self.assertEqual(set(cbs.keys()), {"on_submit_followup", "on_stop", "on_dismiss"})

        # crop_expired follow-up
        followup_done.clear()
        cbs["on_submit_followup"]("expired")
        self.assertTrue(followup_done.wait(timeout=2.0))
        self.assertEqual(results[-1]["status"], "crop_expired")
        self.assertFalse(results[-1]["ok"])

        # transport error follow-up
        followup_done.clear()
        cbs["on_submit_followup"]("boom")
        self.assertTrue(followup_done.wait(timeout=2.0))
        self.assertEqual(results[-1]["status"], "error")
        self.assertIn("pipe down", results[-1]["error"])

        # stop -> circle_cancel
        cbs["on_stop"]()
        self.assertTrue(cancel_done.wait(timeout=2.0))

        # dismiss -> circle_dismiss
        cbs["on_dismiss"]()
        self.assertTrue(dismiss_done.wait(timeout=2.0))

        # Verify every command ran on a background daemon thread with exact payload
        self.assertEqual(len(seen), 4)
        for tid, is_daemon, _payload in seen:
            self.assertNotEqual(tid, caller_tid)
            self.assertTrue(is_daemon)
        self.assertEqual(seen[0][2], {"cmd": "circle_followup", "question": "expired"})
        self.assertEqual(seen[1][2], {"cmd": "circle_followup", "question": "boom"})
        self.assertEqual(seen[2][2], {"cmd": "circle_cancel"})
        self.assertEqual(seen[3][2], {"cmd": "circle_dismiss"})

    def test_answer_view_app_controls_topmost_crop_expired_and_dismiss(self) -> None:
        tk_mod, ttk_mod, created_roots = _make_fake_tkinter_module()
        dismiss_calls = 0

        def on_dismiss() -> None:
            nonlocal dismiss_calls
            dismiss_calls += 1

        with tempfile.TemporaryDirectory() as tmp:
            state_path = Path(tmp) / "answer_view.json"
            with mock.patch.dict(sys.modules, {"tkinter": tk_mod, "tkinter.ttk": ttk_mod}):
                plain_doc = av.AnswerDocument(
                    title="Downloads",
                    items=[av.AnswerItem(index=1, name="notes.pdf", size="1 MB")],
                    attachment=None,
                )
                app = av.AnswerViewApp(
                    doc=plain_doc,
                    state_path=state_path,
                    poll_state_ms=0,
                    on_submit_followup=lambda _q: None,
                    on_stop=lambda: None,
                    on_dismiss=on_dismiss,
                )
                root = created_roots[0]

                # Frameless obsidian popover aesthetics
                self.assertEqual(root.overrideredirect_calls, [True])
                self.assertTrue(root.geometries and root.geometries[0].startswith("460x540"))
                self.assertIsNone(app.scrollbar)
                self.assertEqual(av.AnswerViewApp.BG, "#0A0A0D")
                self.assertEqual(av.AnswerViewApp.ACCENT, "#38BDF8")

                # Startup raises briefly with -topmost True + lift(), then schedules False at 300ms
                self.assertEqual(root.topmost_history, [False, True])
                self.assertEqual(root.lift_count, 1)
                self.assertTrue(any(ms == 300 for _aid, ms, _fn in root.after_calls))
                root.run_after(delay_ms=300)
                self.assertEqual(root.topmost_history[-1], False)

                # Plain file list hides and disables circle controls
                self.assertFalse(app.circle_controls_frame.packed)
                self.assertEqual(app.followup_entry.config["state"], "disabled")
                self.assertEqual(app.ask_btn.config["state"], "disabled")
                self.assertEqual(app.stop_btn.config["state"], "disabled")

                # Active circle attachment shows and enables controls
                circle_doc = av.AnswerDocument(
                    title="Gradient",
                    short_answer="Option C",
                    attachment={"label": "1 cropped region", "provider": "Gemini", "ephemeral": True},
                )
                app.update_document(circle_doc)
                self.assertTrue(app.circle_controls_frame.packed)
                self.assertEqual(app.followup_entry.config["state"], "normal")
                self.assertEqual(app.ask_btn.config["state"], "normal")
                self.assertEqual(app.stop_btn.config["state"], "normal")

                # crop_expired response marshals via root.after(0, ...), displays message & collapses controls
                app.handle_followup_response(
                    {"ok": False, "status": "crop_expired", "error": "Please circle a new region."}
                )
                self.assertEqual(root.run_after(delay_ms=0), 1)
                self.assertTrue(app.status_lbl.packed)
                self.assertIn("circle a new region", app.status_lbl.config["text"].lower())
                self.assertFalse(app.circle_controls_frame.packed)
                self.assertEqual(app.followup_entry.config["state"], "disabled")

                # WM_DELETE_WINDOW triggers on_dismiss exactly once and destroys root
                self.assertIn("WM_DELETE_WINDOW", root.protocols)
                root.protocols["WM_DELETE_WINDOW"]()
                app.dismiss()
                self.assertEqual(dismiss_calls, 1)
                self.assertTrue(root.destroyed)


if __name__ == "__main__":
    unittest.main()
