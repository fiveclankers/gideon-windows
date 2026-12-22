"""Headless unit tests for answer_view_win schema, persistence, math, and HTML rendering."""
from __future__ import annotations

import json
from pathlib import Path
import sys
import tempfile
import unittest

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

import answer_view_win as av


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
        self.assertEqual(doc.to_dict()["list_id"], "list_1_abc123")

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

            # No leftover .tmp files
            self.assertEqual(list(state_path.parent.glob("*.tmp")), [])

            av.clear_answer_state(path=state_path)
            self.assertFalse(state_path.exists())
            self.assertIsNone(av.read_answer_state(path=state_path))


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


if __name__ == "__main__":
    unittest.main()
