import struct
import tempfile
import unittest
import wave
from pathlib import Path
from unittest.mock import Mock, patch

import numpy as np

import offline


class PortablePcmTest(unittest.TestCase):
    def test_missing_codec_keeps_stereo_pcm24_and_updates_length_across_blocks(self):
        with tempfile.TemporaryDirectory() as folder, patch.object(offline, "_codec_dir", return_value=None):
            path = Path(folder) / "测试.wav"
            with offline.audio_writer(path, ".wav", 44100) as write:
                write(np.array([[-1, 1], [0.5, -0.5]], dtype=np.float32))
                write(np.array([[0, 1 / 8388608]], dtype=np.float32))
            with wave.open(str(path)) as reader:
                self.assertEqual(reader.getparams()[:4], (2, 3, 44100, 3))
                raw = reader.readframes(3)
            values = [int.from_bytes(raw[i:i + 3], "little", signed=True) for i in range(0, len(raw), 3)]
            self.assertEqual(values, [-8388607, 8388607, 4194304, -4194304, 0, 1])

    def test_optional_codec_capabilities_are_checked_only_for_compressed_formats(self):
        with tempfile.TemporaryDirectory() as folder:
            path = Path(folder) / "out"
            with patch.object(offline, "_codec_dir", side_effect=AssertionError("unneeded codec lookup")):
                for ext in (".wav", ".aiff"):
                    with offline.audio_writer(path, ext, 48000) as write:
                        write(np.ones((2, 2), dtype=np.float32))
            for ext in (".flac", ".mp3"):
                with self.subTest(ext=ext), patch.object(offline, "_codec_dir", return_value=None):
                    with self.assertRaisesRegex(RuntimeError, ext), offline.audio_writer(path, ext, 48000):
                        pass
                for lib, error in [(None, OSError("bad image")), (object(), None)]:
                    with patch.object(offline, "_codec_dir", return_value=Path(folder)), \
                         patch.object(offline.ct, "CDLL", return_value=lib, side_effect=error):
                        with self.assertRaisesRegex(RuntimeError, ext), offline.audio_writer(path, ext, 48000):
                            pass
            codec = Mock()
            codec.sf_wchar_open.return_value = 1
            codec.sf_close.return_value = 0
            codec.sf_writef_float.return_value = 2
            with patch.object(offline, "_codec_dir", return_value=Path(folder)), \
                 patch.object(offline.ct, "CDLL", return_value=codec):
                with offline.audio_writer(path, ".flac", 48000) as write:
                    write(np.zeros((2, 2), dtype=np.float32))
            codec.sf_close.assert_called_once_with(1)

    def test_missing_codec_preserves_aiff_rate_and_big_endian_samples(self):
        with tempfile.TemporaryDirectory() as folder, patch.object(offline, "_codec_dir", return_value=None):
            for ext, rate in ((".aif", 44100), (".aiff", 48000), (".aiff", 96000)):
                with self.subTest(ext=ext, rate=rate):
                    path = Path(folder) / ("测试" + ext)
                    with offline.audio_writer(path, ext, rate) as write:
                        write(np.array([[-1, 1]], dtype=np.float32))
                        write(np.array([[0.5, -0.5]], dtype=np.float32))
                    raw = path.read_bytes()
                    self.assertEqual(raw[:4], b"FORM")
                    self.assertEqual(struct.unpack_from(">I", raw, 4)[0], len(raw) - 8)
                    self.assertEqual(raw[8:16], b"AIFFCOMM")
                    self.assertEqual(struct.unpack_from(">IHIH", raw, 16), (18, 2, 2, 24))
                    exp, mantissa = struct.unpack_from(">HQ", raw, 28)
                    self.assertEqual(mantissa * 2.0 ** (exp - 16383 - 63), rate)
                    self.assertEqual(raw[38:42], b"SSND")
                    self.assertEqual(struct.unpack_from(">III", raw, 42), (20, 0, 0))
                    values = [int.from_bytes(raw[i:i + 3], "big", signed=True) for i in range(54, len(raw), 3)]
                    self.assertEqual(values, [-8388607, 8388607, 4194304, -4194304])
