import json
from pathlib import Path
from tempfile import TemporaryDirectory
import wave
import unittest

import numpy as np
import offline
from unittest.mock import Mock, patch

import audio_preferences as prefs
import backend


class AudioPreferencesTest(unittest.TestCase):
    def test_profiles_are_per_driver_and_invalid_or_missing_settings_follow_vsl(self):
        with TemporaryDirectory() as folder, patch.dict("os.environ", LOCALAPPDATA=folder):
            self.assertEqual(prefs.load_audio_profile("MiniFuse"), (-1, -1))
            prefs.save_audio_profile("MiniFuse", 48000, 512)
            prefs.save_audio_profile("Another ASIO", 0, -1)
            self.assertEqual(prefs.load_audio_profile("minifuse"), (48000, 512))
            self.assertEqual(prefs.load_audio_profile("Another ASIO"), (0, -1))
            with self.assertRaises(ValueError):
                prefs.save_audio_profile("MiniFuse", 1000, -1)
            file = next(p for p in Path(folder).rglob("*.json") if json.loads(p.read_text())["asio"] == "MiniFuse")
            file.write_text("{}")
            self.assertEqual(prefs.load_audio_profile("MiniFuse"), (-1, -1))

    def test_migrated_ini_produces_supported_wave_header(self):
        with TemporaryDirectory() as folder, patch.dict("os.environ", APPDATA=folder):
            ini = Path(folder) / "VSL/Vienna Synchron Pianos Standalone.ini"
            ini.parent.mkdir()
            host = object.__new__(backend.Backend)
            host.synth = None
            wav = Path(folder) / "out.wav"
            for raw, expected in [(None, 48000), ("", 48000), ("Automatic", 48000), ("NaN", 48000),
                                  ("inf", 48000), ("48000.0", 48000), ("96000", 96000), ("384000", 48000),
                                  ("8000", 48000), ("44100.5", 48000)]:
                with self.subTest(raw=raw):
                    ini.write_text("[General]\n" + ("" if raw is None else "samplerate=" + raw), "utf8")
                    rate = host.prepare_render_state(None, Path("piano.sf2"))
                    with offline.audio_writer(wav, ".wav", rate) as write:
                        write(np.array([[0.25, -0.25]], dtype=np.float32))
                    with wave.open(str(wav)) as src:
                        self.assertEqual(src.getparams()[:4], (2, 3, expected, 1))
                        self.assertTrue(any(src.readframes(1)))

    def test_driver_buffer_limits_include_non_power_of_two_sizes_and_bound_long_lists(self):
        choices = prefs.buffer_choices
        self.assertEqual(choices(dict(min=48, max=384, step=-1, preferred=96)), (48, 96, 192, 384))
        self.assertEqual(choices(dict(min=48, max=240, step=48, preferred=144)), (48, 96, 144, 192, 240))
        self.assertEqual(choices(dict(min=256, max=256, step=0, preferred=256)), (256,))
        sizes = choices(dict(min=16, max=32768, step=1, preferred=192))
        self.assertTrue({16, 192, 512, 32768}.issubset(sizes))
        self.assertLess(len(sizes), 32)

    def test_start_uses_standalone_only_for_matching_device_and_reports_live_values(self):
        cfg = {"audiodevice": "ASIO: MiniFuse", "samplerate": "48000", "latency": "-1"}
        lib = Mock()
        lib.live_rate.return_value, lib.live_block.return_value = 48000, 256
        lib.live_buffer_min.return_value, lib.live_buffer_max.return_value = 64, 1024
        lib.live_buffer_step.return_value, lib.live_buffer_preferred.return_value = -1, 256
        engine = {"streamthreadscount": "6", "globalprecache": "8192"}
        with patch.object(backend, "_settings", side_effect=lambda n: cfg if n.endswith(" Standalone") else engine), \
             patch.object(backend, "_native", return_value=lib), patch.object(backend, "NativeSynth") as synth, \
             TemporaryDirectory() as folder, patch.dict("os.environ", LOCALAPPDATA=folder):
            path = Path(folder) / "test.vsynpreset"
            path.write_bytes(b"test")
            host = backend.Backend()
            self.addCleanup(host.close)
            host.start("MiniFuse", "", path)
            lib.live_open_config.assert_called_once_with(b"MiniFuse", b"", 48000, 0)
            self.assertEqual(synth.call_args.args[1:], (48000, 256))
            info = host.audio_settings()
            self.assertEqual((info["active_rate"], info["active_frames"], info["stream_threads"],
                              info["preload_samples"]), (48000, 256, 6, 8192))
            self.assertEqual(info["buffer_limits"], dict(min=64, max=1024, step=-1, preferred=256))
            self.assertIsNone(info["multicore"])
            for saved, expected in (("true", True), ("false", False), ("unknown", None)):
                engine["multithreadingprocessing"] = saved
                self.assertIs(host.audio_settings()["multicore"], expected)
            host.start("Other", "", path)
            lib.live_open_config.assert_called_with(b"Other", b"", 0, 0)
            prefs.save_audio_profile("MiniFuse", 0, 512)
            host.start("MiniFuse", "", path)
            lib.live_open_config.assert_called_with(b"MiniFuse", b"", 0, 512)
