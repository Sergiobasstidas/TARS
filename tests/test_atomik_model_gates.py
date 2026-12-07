"""Model-mode gates of the Atomik wake word detector and their wiring in STT."""
import ast
from collections import deque
import json
from pathlib import Path
import sys
import types
import unittest
from unittest import mock

import numpy as np


sys.modules.setdefault(
    "modules.module_mic",
    types.SimpleNamespace(
        open_native_stream=None,
        make_resampling_callback=lambda callback: callback,
    ),
)

import modules.module_atomik as module_atomik
from modules.module_atomik import WakeWordSystem


ROOT = Path(__file__).resolve().parents[1]
SR = 16000
BLOCK = 186  # one 512-frame callback at 44.1 kHz, resampled to 16 kHz


class ConstantModel:
    def __init__(self, score):
        self.score = score
        self.calls = 0

    def predict(self, _feature):
        self.calls += 1
        return self.score


def use_constant_model(detector, score=0.99):
    detector.model = ConstantModel(score)
    detector._mode = detector.MODE_MODEL
    detector.mfcc_extractor._use_deltas = True
    return True


def model_detector(score=0.99):
    detector = WakeWordSystem("enzo", sample_rate=SR, threshold=0.6, mode="model")
    use_constant_model(detector, score)
    return detector


def room(seconds, level, seed=0):
    """Steady white background noise at the given RMS."""
    noise = np.random.default_rng(seed).standard_normal(int(seconds * SR)) * level
    return noise.astype(np.float32)


def quiet_word(level, noise_level=0.0, seed=0):
    """One second holding a two-syllable voiced burst at the given RMS."""
    t = np.arange(SR) / SR
    voiced = sum(np.sin(2 * np.pi * 180 * k * t) / k for k in range(1, 8))
    envelope = np.zeros(SR)
    envelope[2000:6000] = 1.0
    envelope[7500:12000] = 0.8
    word = voiced * envelope
    word *= level / np.sqrt(np.mean(word ** 2))
    return (word + room(1.0, noise_level, seed)).astype(np.float32)


def check(detector, audio):
    detector.buffer.extend(audio)
    detector.last_check_time = 0
    return detector.detect()


class FakeClock:
    """Stands in for the time module: time(), monotonic() and sleep()."""

    def __init__(self, start=1000.0):
        self.t = start

    def time(self):
        return self.t

    def monotonic(self):
        return self.t

    def sleep(self, seconds):
        self.t += seconds


class ModelGateTests(unittest.TestCase):
    def test_default_gate_settings(self):
        detector = model_detector()
        detector.configure_gates(energy_threshold=0.008)
        self.assertEqual(detector._min_snr, 3.0)
        self.assertEqual(detector.zcr_max, 0.20)
        # Nothing learned yet: the SNR gate starts level with the energy gate.
        self.assertAlmostEqual(detector._noise_floor, 0.008 / 3.0)

    def test_first_cycle_passes_quiet_word_that_clears_energy_gate(self):
        detector = model_detector()
        detector.configure_gates(energy_threshold=0.003, min_snr=1.5)
        self.assertAlmostEqual(detector._noise_floor, 0.002)

        check(detector, quiet_word(0.0035))

        self.assertEqual(detector.model.calls, 1)

    def test_carried_floor_is_kept_below_energy_gate(self):
        detector = model_detector()
        detector.configure_gates(energy_threshold=0.003, min_snr=1.5, noise_floor=0.0012)
        self.assertAlmostEqual(detector._noise_floor, 0.0012)

        detector.configure_gates(noise_floor=0.01)
        self.assertAlmostEqual(detector._noise_floor, 0.003)

    def test_snr_gate_follows_the_learned_floor(self):
        audio = quiet_word(0.004)

        noisy_room = model_detector()
        noisy_room.configure_gates(energy_threshold=0.003, min_snr=1.5, noise_floor=0.003)
        check(noisy_room, audio)
        self.assertEqual(noisy_room.model.calls, 0)
        self.assertEqual(noisy_room.gate_counts["snr"], 1)

        quiet_room = model_detector()
        quiet_room.configure_gates(energy_threshold=0.003, min_snr=1.5, noise_floor=0.0015)
        check(quiet_room, audio)
        self.assertEqual(quiet_room.model.calls, 1)

    def test_floor_is_learned_from_windows_below_energy_gate(self):
        detector = model_detector()
        detector.configure_gates(energy_threshold=0.003, min_snr=1.5, noise_floor=0.003)
        detector.buffer.extend(room(1.0, 0.0015))
        for k in range(50):  # five seconds of quiet room, checked every 0.1 s
            check(detector, room(0.1, 0.0015, seed=k + 1))

        self.assertLess(detector._noise_floor, 0.0022)
        self.assertGreater(detector._noise_floor, 0.0015)
        self.assertEqual(detector.gate_counts["energy"], 50)

        check(detector, quiet_word(0.004))
        self.assertEqual(detector.model.calls, 1)

    def test_zcr_ceiling_is_configurable_in_model_mode_only(self):
        audio = quiet_word(0.004, noise_level=0.0015)
        detector = model_detector()
        self.assertGreater(detector._zero_crossing_rate(audio), 0.20)

        detector.configure_gates(zcr_max=0.47)

        # Template mode keeps its fixed ceiling; model mode passes its own.
        self.assertFalse(detector._is_speech_like(audio))
        self.assertTrue(detector._is_speech_like(audio, detector.zcr_max))

    def test_zcr_exactly_at_the_ceiling_is_accepted(self):
        # 3200 sign changes in one second: a rate of exactly 0.20.
        lengths = [4] + [5] * 3199 + [1]
        audio = np.concatenate(
            [np.full(n, (-1.0) ** i, np.float32) for i, n in enumerate(lengths)]
        )
        self.assertFalse(WakeWordSystem._zero_crossing_rate(audio) > 0.20)

    def test_gate_settings_are_clamped_to_sensible_ranges(self):
        detector = model_detector()
        detector.configure_gates(energy_threshold=-0.01, min_snr=-2, zcr_max=5)
        self.assertEqual(detector.vad.energy_threshold, 0.0)
        self.assertEqual(detector._min_snr, 0.0)
        self.assertEqual(detector.zcr_max, 1.0)

        # A bad energy setting must not leave the detector deaf.
        check(detector, quiet_word(0.004))
        self.assertEqual(detector.model.calls, 1)

        detector.configure_gates(zcr_max=0)
        self.assertEqual(detector.zcr_max, 0.002)

    def test_hissy_quiet_word_wakes_with_tuned_gates(self):
        audio = quiet_word(0.004, noise_level=0.0015)
        detector = model_detector()
        detector.configure_gates(
            energy_threshold=0.003, min_snr=1.5, zcr_max=0.47, noise_floor=0.0015
        )

        first, _ = check(detector, audio)
        second, score = check(detector, audio)

        self.assertFalse(first)
        self.assertTrue(second)
        self.assertGreaterEqual(score, detector.threshold)
        self.assertEqual(dict(detector.gate_counts), {"model": 1, "woke": 1})
        self.assertIn("zcr", detector.last_detection_metrics)
        self.assertIn("noise_floor", detector.last_detection_metrics)

    def test_default_zcr_ceiling_rejects_hissy_quiet_word(self):
        audio = quiet_word(0.004, noise_level=0.0015)
        detector = model_detector()
        detector.configure_gates(energy_threshold=0.003, min_snr=1.5, noise_floor=0.0015)

        check(detector, audio)
        detected, _ = check(detector, audio)

        self.assertFalse(detected)
        self.assertEqual(dict(detector.gate_counts), {"model": 1, "speech_like": 1})

    def test_gate_stats_are_reset_after_reading(self):
        detector = model_detector(score=0.1)
        detector.configure_gates(energy_threshold=0.003, min_snr=1.5)
        check(detector, room(1.0, 0.001))
        check(detector, quiet_word(0.004))

        stats = detector.pop_gate_stats()

        self.assertEqual(stats["energy"], 1)
        self.assertEqual(stats["model"], 1)
        self.assertAlmostEqual(stats["max_rms"], 0.004, places=4)
        self.assertEqual(stats["max_score"], 0.1)
        again = detector.pop_gate_stats()
        self.assertNotIn("model", again)
        self.assertEqual((again["max_rms"], again["max_score"]), (0.0, 0.0))


def stt_method(name, namespace):
    path = ROOT / "src/modules/module_stt.py"
    tree = ast.parse(path.read_text())
    cls = next(n for n in tree.body if isinstance(n, ast.ClassDef) and n.name == "STTManager")
    method = next(n for n in cls.body if isinstance(n, ast.FunctionDef) and n.name == name)
    module = ast.Module(body=[method], type_ignores=[])
    exec(compile(ast.fix_missing_locations(module), str(path), "exec"), namespace)
    return namespace[name]


def stt_config(**overrides):
    stt = {
        "sensitivity": "8",
        "atomik_mode": "model",
        "atomik_similarity_threshold": "0.6",
        "atomik_energy_threshold": 0.003,
        "atomik_min_snr": 1.5,
        "atomik_zcr_max": 0.47,
        "vad_transcript_verify": "False",
    }
    stt.update(overrides)
    return {"STT": stt}


def stt_manager():
    return types.SimpleNamespace(
        WAKE_WORD="enzo", MODEL_RATE=SR, DEBUG=False,
        _atomik_noise_floor=None, _atomik_logged_config=None,
        _run_wake_gates=lambda audio, transcript_verify_fn=None: True,
        _handle_wake_detected=mock.Mock(),
        _wake_phrase_words=lambda: (),
        _verify_wake_phrase=mock.Mock(return_value=True),
    )


class FakeDetector:
    MODE_MODEL = "model"
    MODE_TEMPLATE = "template"
    instances = []
    fall_back_to_templates = False
    clock = None
    # (detected, score, metrics, seconds since the previous callback)
    callbacks = []
    stats = {"max_rms": 0.0}

    def __init__(self, wake_word, rate, threshold, debug=False, mode=None):
        self.threshold = threshold
        self._mode = self.MODE_TEMPLATE if mode == self.MODE_TEMPLATE else self.MODE_MODEL
        self._noise_floor = 0.005
        self._min_snr = 3.0
        self.zcr_max = 0.20
        self._confirmation_count = 2
        self.vad = types.SimpleNamespace(energy_threshold=0.008)
        self.buffer = deque()
        self.last_detection_audio = np.zeros(SR, dtype=np.float32)
        self.last_detection_metrics = {}
        self.last_score = 0.9
        self.gate_settings = None
        FakeDetector.instances.append(self)

    def configure_gates(self, **settings):
        self.gate_settings = settings
        self.vad.energy_threshold = settings["energy_threshold"]
        self._min_snr = settings["min_snr"]
        self.zcr_max = settings["zcr_max"]

    def createModel(self):
        if FakeDetector.fall_back_to_templates:
            self._mode = self.MODE_TEMPLATE  # e.g. the ONNX file failed to load
        elif self._mode == self.MODE_MODEL:
            self.threshold = 0.85  # e.g. raised by a model's metadata
        return True

    def listenForWakeWord(self, score_callback=None):
        for detected, score, metrics, seconds in FakeDetector.callbacks:
            FakeDetector.clock.t += seconds
            score_callback(detected, score, metrics)
        self._noise_floor = 0.0012  # learned from the room while listening
        return True

    def pop_gate_stats(self):
        # Like the real detector, the counts are handed over only once.
        stats, FakeDetector.stats = FakeDetector.stats, {"max_rms": 0.0}
        return dict(stats)


class WakeLoopWiringTests(unittest.TestCase):
    def setUp(self):
        FakeDetector.instances = []
        FakeDetector.fall_back_to_templates = False
        FakeDetector.callbacks = []
        FakeDetector.stats = {"max_rms": 0.0}
        FakeDetector.clock = FakeClock()
        self.messages = []
        self.namespace = dict(
            CONFIG=stt_config(), WakeWordSystem=FakeDetector, is_tts_playing=lambda: False,
            time=FakeDetector.clock, queue_message=self.messages.append, json=json, np=np,
        )
        self.detect = stt_method("_detect_wake_word_atomik", self.namespace)
        self.manager = stt_manager()

    def logged(self, kind):
        prefix = kind + ": "
        return [json.loads(m[len(prefix):]) for m in self.messages if m.startswith(prefix)]

    def test_noise_floor_carries_over_to_next_wake_cycle(self):
        self.assertTrue(self.detect(self.manager))
        self.assertTrue(self.detect(self.manager))

        first, second = FakeDetector.instances
        self.assertIsNone(first.gate_settings["noise_floor"])
        self.assertEqual(second.gate_settings["noise_floor"], 0.0012)
        self.assertEqual(second.gate_settings["min_snr"], 1.5)
        self.assertEqual(second.gate_settings["zcr_max"], 0.47)
        self.assertEqual(second.gate_settings["energy_threshold"], 0.003)

    def test_logs_threshold_actually_in_use(self):
        self.detect(self.manager)

        self.assertEqual(self.logged("WAKE_CANDIDATE")[0]["threshold"], 0.85)

    def test_logs_gate_settings_once_while_unchanged(self):
        self.detect(self.manager)
        self.detect(self.manager)

        self.assertEqual(self.logged("WAKE_CONFIG"), [{
            "engine": "atomik-model", "threshold": 0.85, "energy": 0.003,
            "min_snr": 1.5, "zcr_max": 0.47, "confirmations": 2,
        }])

    def test_confirmations_come_from_config_in_model_mode_only(self):
        self.namespace["CONFIG"] = stt_config(atomik_confirmations=1)
        self.detect(self.manager)
        self.assertEqual(FakeDetector.instances[-1]._confirmation_count, 1)

        self.namespace["CONFIG"] = stt_config(atomik_confirmations=9)
        self.detect(self.manager)
        self.assertEqual(FakeDetector.instances[-1]._confirmation_count, 5)

        FakeDetector.fall_back_to_templates = True
        self.namespace["CONFIG"] = stt_config(atomik_confirmations=1)
        self.detect(self.manager)
        self.assertEqual(FakeDetector.instances[-1]._confirmation_count, 2)

    def test_phrase_check_runs_only_when_configured(self):
        self.detect(self.manager)
        self.manager._verify_wake_phrase.assert_not_called()

        self.manager._wake_phrase_words = lambda: ("estas", "me escuchas")
        self.detect(self.manager)
        self.manager._verify_wake_phrase.assert_called_once_with(
            FakeDetector.instances[-1], ("estas", "me escuchas"))
        self.assertEqual(self.logged("WAKE_CONFIG")[-1]["phrase_words"], ["estas", "me escuchas"])

    def test_missing_phrase_keeps_listening_without_the_beep(self):
        self.manager._wake_phrase_words = lambda: ("estas",)
        self.manager._verify_wake_phrase = mock.Mock(side_effect=[False, False, True])

        self.assertTrue(self.detect(self.manager))

        self.assertEqual(self.manager._verify_wake_phrase.call_count, 3)
        self.assertEqual(len(self.logged("WAKE_REJECTED")), 2)
        self.manager._handle_wake_detected.assert_called_once()

    def test_template_fallback_warns_and_uses_template_threshold(self):
        FakeDetector.fall_back_to_templates = True

        self.detect(self.manager)

        self.assertEqual(FakeDetector.instances[0].threshold, 0.45)  # sensitivity 8
        warnings = [m for m in self.messages if m.startswith("WARNING: Atomik wake model not loaded")]
        self.assertEqual(len(warnings), 1)
        self.assertEqual(self.logged("WAKE_CANDIDATE")[0]["threshold"], 0.45)
        self.assertEqual(self.logged("WAKE_CONFIG"), [
            {"engine": "atomik-template", "threshold": 0.45, "energy": 0.003},
        ])

    def test_logs_near_misses_and_gate_stats(self):
        FakeDetector.callbacks = [
            (False, 0.7, {"rms": 0.004, "zcr": 0.3}, 1.0),
            (False, 0.2, {"rms": 0.004}, 31.0),
        ]
        stats = {"model": 12, "speech_like": 1, "max_rms": 0.004, "max_score": 0.7,
                 "noise_floor": 0.0016}
        FakeDetector.stats = stats

        self.detect(self.manager)

        self.assertEqual(self.logged("WAKE_SCORE"), [{
            "engine": "atomik-model", "score": 0.7, "threshold": 0.85,
            "rms": 0.004, "zcr": 0.3,
        }])
        self.assertEqual(self.logged("WAKE_STATS"), [stats])

    def test_gate_stats_are_flushed_after_each_wake(self):
        FakeDetector.callbacks = [(False, 0.2, {"rms": 0.004}, 1.0)]
        stats = {"model": 3, "woke": 1, "max_rms": 0.005, "max_score": 0.95,
                 "noise_floor": 0.0016}
        FakeDetector.stats = stats

        self.detect(self.manager)

        self.assertEqual(self.logged("WAKE_STATS"), [stats])

    def test_sensitivity_below_one_is_treated_as_one(self):
        self.namespace["CONFIG"] = stt_config(sensitivity="0")
        self.assertTrue(self.detect(self.manager))
        self.assertEqual(FakeDetector.instances[-1].threshold, 0.85)

        self.namespace["CONFIG"] = stt_config(
            sensitivity="0", atomik_mode="template", atomik_similarity_threshold="")
        self.assertTrue(self.detect(self.manager))
        self.assertEqual(self.logged("WAKE_CANDIDATE")[-1]["threshold"], 0.70)

    def test_gate_stats_are_skipped_when_the_room_was_quiet(self):
        FakeDetector.callbacks = [(False, 0.0, {}, 31.0)]
        FakeDetector.stats = {"energy": 300, "max_rms": 0.001, "max_score": 0.0,
                              "noise_floor": 0.001}

        self.detect(self.manager)

        self.assertEqual(self.logged("WAKE_STATS"), [])


class RealWakeLoopTests(unittest.TestCase):
    """Real detector in the real wake loop; the microphone, model and clock are fake."""

    def test_learned_floor_is_carried_into_the_next_cycle(self):
        clock = FakeClock()
        detectors = []
        cycles = [
            np.concatenate([room(4.0, 0.0015, 1), quiet_word(0.004, 0.0015, 2), room(1.0, 0.0015, 3)]),
            np.concatenate([room(1.5, 0.0015, 4), quiet_word(0.0035, 0.0015, 5), room(1.0, 0.0015, 6)]),
        ]

        class Stream:
            def __init__(self, callback):
                self.callback = callback

            def __enter__(self):
                audio, detector = cycles.pop(0), detectors[-1]
                for start in range(0, len(audio) - BLOCK + 1, BLOCK):
                    clock.t += BLOCK / SR
                    self.callback(audio[start:start + BLOCK], BLOCK, None, None)
                    if detector.last_detection_audio is not None:
                        return self
                raise AssertionError("the wake word was not detected")

            def __exit__(self, *exc):
                return False

        def make_detector(*args, **kwargs):
            detector = WakeWordSystem(*args, **kwargs)
            detector._load_model = lambda filename=None: use_constant_model(detector)
            configure = detector.configure_gates

            def configure_and_record(**settings):
                configure(**settings)
                detector.start_floor = detector._noise_floor

            detector.configure_gates = configure_and_record
            detectors.append(detector)
            return detector

        namespace = dict(
            CONFIG=stt_config(), WakeWordSystem=make_detector, is_tts_playing=lambda: False,
            time=clock, queue_message=lambda message: None, json=json, np=np,
        )
        detect = stt_method("_detect_wake_word_atomik", namespace)
        manager = stt_manager()
        with mock.patch.object(module_atomik, "time", clock), \
                mock.patch.object(module_atomik, "open_native_stream",
                                  lambda callback, blocksize: Stream(callback)), \
                mock.patch.object(module_atomik, "make_resampling_callback", lambda cb: cb):
            self.assertTrue(detect(manager))
            learned = manager._atomik_noise_floor
            self.assertTrue(detect(manager))

        first, second = detectors
        self.assertAlmostEqual(first.start_floor, 0.002)  # nothing learned yet
        self.assertLess(learned, 0.0019)
        self.assertGreater(learned, 0.0015)
        self.assertEqual(second.start_floor, learned)


if __name__ == "__main__":
    unittest.main()
