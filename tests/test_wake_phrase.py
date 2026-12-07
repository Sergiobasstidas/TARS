"""Enzo only wakes when the follow-up phrase («¿estás?») was said."""
import ast
import json
from pathlib import Path
import re
import types
import unicodedata
import unittest
from collections import deque

import numpy as np


ROOT = Path(__file__).resolve().parents[1]
STT = ROOT / "src/modules/module_stt.py"
NAMES = ("_normalize_phrase_text", "_wake_phrase_words", "_phrase_matches", "_verify_wake_phrase",
         "_record_wake_phrase_tail", "_transcribe_wake_clip")


def load_holder(namespace):
    tree = ast.parse(STT.read_text())
    cls = next(n for n in tree.body if isinstance(n, ast.ClassDef) and n.name == "STTManager")
    methods = [n for n in cls.body if isinstance(n, ast.FunctionDef) and n.name in NAMES]
    holder = ast.ClassDef(name="Holder", bases=[], keywords=[], body=methods, decorator_list=[])
    module = ast.Module(body=[holder], type_ignores=[])
    exec(compile(ast.fix_missing_locations(module), str(STT), "exec"), namespace)
    return namespace["Holder"]


class WakePhraseTests(unittest.TestCase):
    def setUp(self):
        self.messages = []
        self.config = {"STT": {"wake_phrase_words": "Estás, estás ahí, ¿me escuchas?, me oyes"}}
        self.mic_chunks = []
        test = self

        class FakeMic:
            def __init__(self, dtype):
                self.dtype = dtype

            def __enter__(self):
                return self

            def __exit__(self, *exc):
                return False

            def read(self, frames):
                level = test.mic_chunks.pop(0) if test.mic_chunks else 0.0
                return np.full((frames, 1), level, np.float32), False

        self.FakeMic = FakeMic
        namespace = dict(re=re, json=json, np=np, unicodedata=unicodedata,
                         CONFIG=self.config, queue_message=self.messages.append,
                         ResamplingInputStream=FakeMic)
        self.namespace = namespace
        self.stt = load_holder(namespace)()
        self.stt.MODEL_RATE = 16000
        self.stt.shutdown_event = types.SimpleNamespace(is_set=lambda: False)
        self.stt.is_paused = lambda: False
        self.words = self.stt._wake_phrase_words()

    def test_words_are_normalized_and_deduplicated(self):
        self.assertEqual(self.words, ("estas", "estas ahi", "me escuchas", "me oyes"))

    def test_blank_setting_turns_the_check_off(self):
        self.config["STT"]["wake_phrase_words"] = " , "
        self.assertEqual(self.stt._wake_phrase_words(), ())
        del self.config["STT"]["wake_phrase_words"]
        self.assertEqual(self.stt._wake_phrase_words(), ())

    def test_phrase_after_the_name_is_accepted(self):
        for text in ("Enzo, ¿estás?", "Enzo ¿Estás ahí?", "ENZO, ¿me escuchas?", "Enzo me oyes"):
            self.assertTrue(self.stt._phrase_matches(text, self.words), text)

    def test_background_talk_is_rejected(self):
        for text in ("Aprovechando que el portero está descansando", "Enzo", "",
                     "Testas no cuentan", "me escuchaste ayer"):
            self.assertFalse(self.stt._phrase_matches(text, self.words), text)

    def _detector(self):
        return types.SimpleNamespace(buffer=deque(np.full(48000, 0.1, np.float32)),
                                     _noise_floor=0.0025)

    def test_verify_joins_detector_audio_with_the_tail(self):
        seen = {}
        self.stt._record_wake_phrase_tail = lambda floor: np.zeros(8000, np.float32)

        def transcribe(audio):
            seen["audio"] = audio
            return "Enzo, ¿estás?"
        self.stt._transcribe_wake_clip = transcribe
        self.assertTrue(self.stt._verify_wake_phrase(self._detector(), self.words))
        self.assertEqual(len(seen["audio"]), 24000 + 8000)
        self.assertIn('"accepted":true', self.messages[-1])

    def test_verify_rejects_other_speech_and_failures(self):
        self.stt._record_wake_phrase_tail = lambda floor: np.zeros(1600, np.float32)
        self.stt._transcribe_wake_clip = lambda audio: "el portero está descansando"
        self.assertFalse(self.stt._verify_wake_phrase(self._detector(), self.words))
        self.stt._transcribe_wake_clip = lambda audio: None
        self.assertFalse(self.stt._verify_wake_phrase(self._detector(), self.words))

        def boom(audio):
            raise TimeoutError()
        self.stt._transcribe_wake_clip = boom
        self.assertFalse(self.stt._verify_wake_phrase(self._detector(), self.words))
        self.assertIn("WARNING", self.messages[-1])


    def test_tail_stops_after_a_short_quiet_once_speech_was_heard(self):
        self.mic_chunks = [0.05] * 4 + [0.0] * 20
        tail = self.stt._record_wake_phrase_tail(0.0025)
        self.assertEqual(len(tail), 10 * 1600)  # 4 with voice + 6 quiet

    def test_tail_gives_up_soon_when_nothing_follows(self):
        self.mic_chunks = []
        self.assertEqual(len(self.stt._record_wake_phrase_tail(0.0025)), 12 * 1600)

    def test_tail_never_runs_past_two_and_a_half_seconds(self):
        self.mic_chunks = [0.05] * 100
        self.assertEqual(len(self.stt._record_wake_phrase_tail(0.0025)), 25 * 1600)

    def test_openai_clip_is_sent_as_spanish_wav(self):
        calls = {}

        class FakeClient:
            def __init__(self, api_key, timeout):
                calls["timeout"] = timeout
                self.audio = types.SimpleNamespace(transcriptions=types.SimpleNamespace(
                    create=lambda **req: calls.update(req) or types.SimpleNamespace(text=" Enzo, ¿estás? ")))

        self.config["STT"].update(language="spanish", stt_processor="openai",
                                  openai_stt_model="gpt-4o-mini-transcribe")
        self.config["TTS"] = {"openai_api_key": "k"}
        self.namespace["OpenAI"] = FakeClient
        self.stt.config = self.config
        self.stt._chunks_to_wav_buffer = lambda chunks, rate: __import__("io").BytesIO(b"RIFF")
        self.assertEqual(self.stt._transcribe_wake_clip(np.zeros(1600, np.float32)), "Enzo, ¿estás?")
        self.assertEqual(calls["language"], "es")
        self.assertEqual(calls["model"], "gpt-4o-mini-transcribe")
        self.assertEqual(calls["file"][0], "wake.wav")
        self.assertLessEqual(calls["timeout"], 10)
        self.assertIsNone(self.stt._transcribe_wake_clip(np.zeros(0, np.float32)))


if __name__ == "__main__":
    unittest.main()
