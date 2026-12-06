"""Turns that are not a request must not reach the assistant."""
import ast
import json
from pathlib import Path
import re
import types
import unittest
from unittest.mock import Mock


ROOT = Path(__file__).resolve().parents[1]
STT = ROOT / "src/modules/module_stt.py"


def load_emit_result(namespace):
    tree = ast.parse(STT.read_text())
    keep = []
    for node in tree.body:
        if isinstance(node, ast.Assign) and any(
            isinstance(t, ast.Name) and t.id in ("_NON_ALNUM_RE", "_LATIN_ALNUM_RE", "_NOISE_ARTIFACTS")
            for t in node.targets
        ):
            keep.append(node)
    cls = next(n for n in tree.body if isinstance(n, ast.ClassDef) and n.name == "STTManager")
    methods = [n for n in cls.body if isinstance(n, ast.FunctionDef)
               and n.name in ("_emit_result", "_is_meaningful_text")]
    holder = ast.ClassDef(name="Holder", bases=[], keywords=[], body=methods, decorator_list=[])
    module = ast.Module(body=keep + [holder], type_ignores=[])
    exec(compile(ast.fix_missing_locations(module), str(STT), "exec"), namespace)
    return namespace["Holder"]


class TranscriptFilterTests(unittest.TestCase):
    def setUp(self):
        self.messages = []
        self.namespace = dict(
            re=re, json=json, CONFIG={"STT": {"language": "spanish"}},
            queue_message=self.messages.append,
            voice_trace=types.SimpleNamespace(event=lambda *a, **k: None),
        )
        holder = load_emit_result(self.namespace)
        self.stt = holder()
        self.stt.WAKE_WORD = "enzo"
        self.stt._last_audio_float32 = None
        self.stt.utterance_callback = Mock()

    def test_request_in_spanish_is_dispatched(self):
        self.assertEqual(self.stt._emit_result("¿Qué hora es?"), {"text": "¿Qué hora es?"})
        self.stt.utterance_callback.assert_called_once()

    def test_transcript_in_another_script_is_dropped(self):
        self.assertIsNone(self.stt._emit_result("연서"))
        self.stt.utterance_callback.assert_not_called()

    def test_turn_holding_only_the_wake_word_is_dropped(self):
        self.assertIsNone(self.stt._emit_result("Enzo."))
        self.stt.utterance_callback.assert_not_called()

    def test_other_languages_keep_their_script(self):
        self.namespace["CONFIG"] = {"STT": {"language": "japanese"}}
        self.assertEqual(self.stt._emit_result("こんにちは"), {"text": "こんにちは"})


if __name__ == "__main__":
    unittest.main()
