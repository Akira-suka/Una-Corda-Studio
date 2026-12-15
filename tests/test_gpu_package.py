"""The launcher must reach the CPU fallback even if the optional GPU DLL is missing."""
from io import BytesIO
from pathlib import Path
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import patch
from zipfile import ZipFile

from tools import package_portable as package


class GpuPackageTest(unittest.TestCase):
    def test_direct2d_is_packaged_when_built_and_never_required_at_launch(self):
        with TemporaryDirectory() as folder, patch.object(package, "ROOT", Path(folder)):
            root = Path(folder)
            for name in ("piano_ui.py", "offline.py", "README.md"):
                (root / name).touch()
            for path in package.app_files():
                path.parent.mkdir(parents=True, exist_ok=True)
                path.touch()
            gpu = Path("native/ink_gpu.dll")
            for built in (False, True):
                with self.subTest(built=built):
                    if built:
                        (root / gpu).write_bytes(b"gpu")
                    data = BytesIO()
                    with ZipFile(data, "w") as archive:
                        package.write_app(archive)
                    with ZipFile(data) as archive:
                        self.assertEqual((package.BUNDLE / gpu).as_posix() in archive.namelist(), built)
                        manifest = archive.read((package.BUNDLE / "runtime/app-files.txt").as_posix())
                        required = {Path(line) for line in manifest.decode().splitlines()}
                        self.assertNotIn(gpu, required)
                        self.assertIn(Path("native/ink_blend.dll"), required)
                        self.assertIn(Path("native/unacorda.dll"), required)
                        self.assertIn(Path("piano_ui.py"), required)
