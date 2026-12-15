import json
import tempfile
import unittest
from pathlib import Path
from unittest.mock import Mock, patch

import backend
from audio_preferences import factory_browser_state, remember_external_preset
from vsl_presets import factory_name


class FactoryPianoTest(unittest.TestCase):
    volumes = ["Patches", "01_Close1-MKH8040", "02_Close2-SF24", "03_Close3-M149", "09_High"]

    def test_catalog_only_offers_player_with_installed_full_library(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            fixture = root / "fixture.vsynpreset"
            fixture.write_bytes(b"temporary test preset")
            self.enterContext(patch.object(backend, "D274_PLAYER_STATE", fixture))
            samples = root / "Pianos" / "D-274"
            samples.mkdir(parents=True)
            docs = root / "Documents"
            user = docs / "VSL/Vienna Synchron Pianos/Presets/my piano.vsynpreset"
            user.parent.mkdir(parents=True)
            user.touch()
            for name in self.volumes[:-1]:
                (samples / f"SY-Concert-D_{name}.syvolume").touch()
            paths = json.dumps([{"path": str(root / "stale")}, {"path": str(samples.parent)}])
            configs = {"Vienna Synchron": {"volumescanpaths": paths},
                       "Vienna Synchron Pianos": {"userdatafolder": str(docs)}}
            host = backend.Backend.__new__(backend.Backend)
            with patch.object(backend, "_settings", side_effect=lambda name: configs.get(name, {})):
                self.assertNotIn(backend.D274_PLAYER, host.presets())
                (samples / "SY-Concert-D_09_High.syvolume").touch()
                catalog = host.presets()
                default = host.defaults()["preset"]
                self.assertEqual(default, backend.D274_PLAYER)
                self.assertEqual(catalog[default], backend.D274_PLAYER_STATE)
                self.assertGreater(catalog[default].stat().st_size, 0)
                self.assertEqual(catalog["my piano"], user)

    def test_bad_config_and_essentials_only(self):
        for data in ("", "null", "{}", '"D:/Pianos"', '[null, {}, {"path": 3}]'):
            with self.subTest(data=data):
                self.assertFalse(backend._has_full_d274(data))
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            (root / "ConcertD274-Essentials_Patches.syvolume").touch()
            self.assertFalse(backend._has_full_d274(json.dumps([{"path": tmp}])))

    def test_user_locations_conflicts_and_external_references(self):
        with tempfile.TemporaryDirectory() as tmp, patch.dict("os.environ", LOCALAPPDATA=tmp):
            root = Path(tmp)
            docs = root / "自定义"
            current = docs / "VSL/Vienna Synchron Pianos/Presets/同名.vsynpreset"
            legacy = docs / "Presets/同名.vsynpreset"
            outside = root / "外部音色/另一个.vsynpreset"
            for path in (current, legacy, outside):
                path.parent.mkdir(parents=True)
                path.touch()
            remember_external_preset(outside)
            remember_external_preset(current)
            host = backend.Backend.__new__(backend.Backend)
            with patch.object(backend, "_settings", return_value={"userdatafolder": str(docs)}):
                paths = host.presets()
                self.assertTrue(paths["同名"].samefile(current))
                self.assertTrue(paths["同名 (2)"].samefile(legacy))
                self.assertTrue(paths["另一个"].samefile(outside))
                self.assertEqual(list(paths.values()).count(current), 1)
                outside.unlink()
                self.assertNotIn("另一个", host.presets())
            with patch.object(backend, "_settings", return_value={"userdatafolder": str(legacy.parent)}):
                self.assertTrue(host.presets()["同名"].samefile(legacy))

    def test_inaccessible_custom_folder_keeps_local_presets_and_can_retry(self):
        with tempfile.TemporaryDirectory() as tmp, patch.dict("os.environ", LOCALAPPDATA=tmp):
            home = Path(tmp)
            old = home / "旧目录"
            local = home / "Documents/VSL/Vienna Synchron Pianos/Presets/本地.vsynpreset"
            local.parent.mkdir(parents=True)
            local.touch()
            old.mkdir()
            (old / "旧音色.vsynpreset").touch()
            host = backend.Backend.__new__(backend.Backend)
            original = Path.is_dir

            def restricted(path):
                if path == old:
                    raise PermissionError(str(path))
                return original(path)

            with patch.object(Path, "home", return_value=home), \
                    patch.object(backend, "_settings", return_value={"userdatafolder": str(old)}):
                with patch.object(Path, "is_dir", restricted):
                    self.assertEqual(host.presets()["本地"], local)
                    self.assertIn("旧目录", host.preset_warning)
                self.assertIn("旧音色", host.presets())
                self.assertEqual(host.preset_warning, "")

    def test_factory_browser_without_seed_preset_then_archive_and_reopen(self):
        with tempfile.TemporaryDirectory() as tmp, patch.dict("os.environ", LOCALAPPDATA=tmp), \
             patch.object(backend, "_native", return_value=Mock()), patch.object(backend, "NativeSynth") as synth:
            host = backend.Backend()
            self.addCleanup(host.close)
            state = factory_browser_state()
            payload = json.dumps({"data": {"currentPreset": "Studio test",
                                           "currentPresetSystem": True}}).encode("utf-8")
            self.assertFalse(state.exists())
            with patch.object(host, "_write_state", side_effect=lambda dest, _: dest.write_bytes(payload)):
                host.editor(state)
                synth.assert_called_once_with(None, host._offline_rate(), 256, browser=True)
                host.lib.synth_editor_visible.return_value = 0
                host.idle()
                self.assertEqual(state.read_bytes(), payload)
                label = "原厂 / " + factory_name(payload)
                self.assertIn("Studio test", label)
                archived = host.presets()[label]
                self.assertEqual(archived.read_bytes(), payload)
                host.close_panel()
                host.editor(state)
                self.assertEqual(synth.call_args.args[0], state)
                dest = Path(tmp) / "export.vsynpreset"
                host.prepare_render_state(dest, state)
                self.assertEqual(dest.read_bytes(), payload)
                host.close_panel()
            self.assertEqual(host.presets()[label], archived)
