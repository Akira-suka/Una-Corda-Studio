import os
from pathlib import Path
import shutil
import tempfile
import unittest
from unittest.mock import Mock, patch

import audio_preferences as prefs
import backend
import vsl_plugin as plugin


class VslPluginTest(unittest.TestCase):
    def setUp(self):
        self.root = Path(self.enterContext(tempfile.TemporaryDirectory()))
        fixture = self.root / "fixture.vsynpreset"
        fixture.write_bytes(b"synthetic preset for plug-in error tests")
        self.enterContext(patch.object(backend, "D274_PLAYER_STATE", fixture))
        self.enterContext(patch.dict(os.environ, LOCALAPPDATA=str(self.root), UNACORDA_VSL_DLL="",
                                     CommonProgramFiles=str(self.root / "common"), ProgramFiles=str(self.root)))
        self.enterContext(patch.object(plugin, "_registry_roots", return_value=[self.root / "custom"]))

    def check_auto(self, expected):
        [(path, origin)] = plugin.candidates()
        self.assertTrue(path.samefile(expected))
        self.assertEqual(origin, "自动发现")

    def candidate(self, folder, name=plugin.DLL_NAME):
        path = self.root / folder / name
        path.parent.mkdir(parents=True, exist_ok=True)
        # An actual x64 DLL without a VST2 entry, suitable for discovery and rejection tests.
        shutil.copyfile(backend.ROOT / "native" / "unacorda.dll", path)
        return path

    def test_stale_manual_and_environment_paths_fall_back_to_registered_vendor_folder(self):
        custom = self.candidate("custom/VSL")
        manual = self.candidate("任意目录")
        default = self.candidate("common/VST2")
        os.environ["UNACORDA_VSL_DLL"] = str(default)
        prefs.save_plugin_path(manual)
        self.assertTrue(backend._vsl_dll().samefile(manual))
        manual.unlink()
        self.assertTrue(backend._vsl_dll().samefile(default))
        default.write_bytes(b"invalid")
        self.check_auto(custom)
        prefs.save_plugin_path(None)
        self.assertIsNone(prefs.load_plugin_path())

    def test_vst3_only_and_precedence(self):
        vst3 = self.candidate("common/VST3", plugin.VST3_NAME)
        self.check_auto(vst3)
        with self.assertRaisesRegex(ValueError, "GetPluginFactory"):
            plugin.verify_choice(vst3)
        vst2 = self.candidate("common/VST2")
        self.assertTrue(backend._vsl_dll().samefile(vst2))
        prefs.save_plugin_path(vst3)
        self.assertTrue(backend._vsl_dll().samefile(vst3))
        prefs.save_plugin_path(vst2)
        vst2.unlink()
        self.assertTrue(backend._vsl_dll().samefile(vst3))

    def test_inaccessible_saved_vst3_location_does_not_block_automatic_discovery(self):
        vst3 = self.candidate("common/VST3", plugin.VST3_NAME)
        saved = self.candidate("manual", plugin.VST3_NAME)
        prefs.save_plugin_path(saved)
        locate = plugin.module_binary
        def accessible(path):
            if path.exists() and path.samefile(saved):
                raise PermissionError(str(path))
            return locate(path)
        with patch.object(plugin, "module_binary", side_effect=accessible):
            self.check_auto(vst3)

    def test_user_vst3_bundle_skips_surround_and_other_architectures(self):
        folder = Path("Programs/Common/VST3")
        self.candidate(folder, "Vienna Synchron Pianos Surround.vst3")
        bundle = folder / plugin.VST3_NAME
        self.candidate(bundle / "Contents/arm64-win", plugin.VST3_NAME)
        self.assertEqual(list(plugin.candidates()), [])
        binary = self.candidate(bundle / "Contents/x86_64-win", plugin.VST3_NAME)
        self.check_auto(binary)

    def test_missing_wrong_bitness_wrong_name_and_wrong_entry(self):
        with self.assertRaisesRegex(FileNotFoundError, "VSL 插件位置"):
            backend._vsl_dll()
        path = self.candidate("custom")
        with self.assertRaisesRegex(ValueError, "VSTPluginMain"):
            plugin.verify_choice(path)
        with self.assertRaisesRegex(ValueError, "立体声"):
            plugin.check_dll(path.with_name("Vienna Synchron Pianos Surround.dll"))
        with path.open("r+b") as f:
            f.seek(60)
            pe = int.from_bytes(f.read(4), "little")
            f.seek(pe + 4)
            f.write(b"L\x01")
        with self.assertRaisesRegex(ValueError, "x64"):
            plugin.verify_choice(path)

    def test_native_load_error_categories(self):
        lib = backend._native()
        incompatible = self.candidate("common/VST3", plugin.VST3_NAME)
        self.assertFalse(lib.synth_create(str(incompatible), str(backend.D274_PLAYER_STATE), 48000, 256))
        self.assertEqual(lib.synth_load_error_kind(), 1)
        broken = self.root / "broken.vsynpreset"
        broken.write_bytes(b"bad")
        self.assertFalse(lib.synth_create(str(incompatible), str(broken), 48000, 256))
        self.assertEqual(lib.synth_load_error_kind(), 2)

    def test_native_loader_falls_back_on_dll_failure_but_surfaces_preset_failure(self):
        first, second = self.candidate("common/VST2"), self.candidate("common/VST3", plugin.VST3_NAME)
        with patch.object(backend, "_native", return_value=Mock()) as native:
            lib = native.return_value
            lib.synth_create.side_effect = [None, 123]
            lib.synth_error.return_value = b"Missing VST3 audio processor"
            lib.synth_load_error_kind.return_value = 1
            synth = backend.NativeSynth(backend.D274_PLAYER_STATE, 48000, 256)
            self.assertTrue(synth.dll.samefile(second))
            self.assertEqual(lib.synth_create.call_count, 2)
            for call, expected in zip(lib.synth_create.call_args_list, [first, second]):
                self.assertTrue(Path(call.args[0]).samefile(expected))
            synth.close()
            lib.synth_create.reset_mock()
            lib.synth_create.side_effect = [None]
            lib.synth_load_error_kind.return_value = 2
            lib.synth_error.return_value = b"Cannot read this Synchron Pianos preset"
            with self.assertRaisesRegex(RuntimeError, "preset"):
                backend.NativeSynth(backend.D274_PLAYER_STATE, 48000, 256)
            self.assertEqual(lib.synth_create.call_count, 1)
