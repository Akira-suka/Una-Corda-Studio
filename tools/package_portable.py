"""Build the Windows x64 ZIP from the installed CPython 3.11 and NumPy wheel."""
import argparse
import ast
import ctypes
from importlib import metadata
import os
from pathlib import Path
import re
import sys
import tempfile
from zipfile import ZIP_DEFLATED, ZipFile


ROOT = Path(__file__).resolve().parents[1]
BUNDLE = Path("UnaCorda-Studio")
RUNTIME = Path("runtime")
GPU_DLL = Path("native/ink_gpu.dll")


def app_files():
    # Follow project-local imports, including those inside the audio and export workers.
    pending = ["piano_ui", "offline"]
    visited = set()
    while pending:
        name = pending.pop()
        if name in visited:
            continue
        visited.add(name)
        path = ROOT / (name + ".py")
        yield path
        for node in ast.walk(ast.parse(path.read_text(encoding="utf-8-sig"))):
            if isinstance(node, ast.Import):
                modules = [alias.name for alias in node.names]
            elif isinstance(node, ast.ImportFrom) and node.module:
                modules = [node.module]
            else:
                continue
            pending.extend(module for module in modules if (ROOT / (module + ".py")).is_file())

    for name in ("run.cmd", "build.ps1", "README.md", "tools/package_portable.py",
                 "native/unacorda.dll", "native/ink_blend.dll"):
        yield ROOT / name
    if (ROOT / "native/zstd/zstd.dll").is_file():
        yield ROOT / "native/zstd/zstd.dll"
        yield ROOT / "native/zstd/LICENSE.txt"
    if (ROOT / GPU_DLL).is_file():
        yield ROOT / GPU_DLL
    for pattern in ("native/*.cpp", "native/*.h", "native/steinberg/LICENSE.txt",
                    "tests/test_*.py", "tests/test_*.cpp",
                    "assets/**/*.png", "assets/**/*.ico", "assets/**/*.svg"):
        yield from sorted(ROOT.glob(pattern))
    for doc in sorted(set(re.findall(r"\((docs/[\w.-]+\.png)\)", (ROOT / "README.md").read_text("utf-8")))):
        yield ROOT / doc


def write_app(archive):
    required = []
    for path in app_files():
        relative = path.relative_to(ROOT)
        archive.write(path, BUNDLE / relative)
        # run.cmd checks this list before Python can fall back to CPU rendering.
        if relative == GPU_DLL:
            continue
        if (relative.parent == Path(".") and path.suffix == ".py") or path.suffix == ".dll":
            required.append(str(relative))
    archive.writestr((BUNDLE / RUNTIME / "app-files.txt").as_posix(),
                     "\r\n".join(sorted(required)) + "\r\n")


def runtime_files():
    prefix = Path(sys.base_prefix)
    for name in ("python.exe", "pythonw.exe", "python311.dll", "python3.dll", "LICENSE.txt",
                 "vcruntime140.dll", "vcruntime140_1.dll"):
        yield prefix / name, RUNTIME / name

    # Select only the CPython libraries, avoiding sitecustomize, unrelated packages,
    # development tools, local bytecode, and files from the build user's profile.
    skip = {"site-packages", "test", "tests", "idlelib", "ensurepip", "distutils",
            "lib2to3", "venv", "turtledemo", "__pycache__", "demos"}
    for module in sorted((prefix / "Lib").iterdir()):
        if module.stem in sys.stdlib_module_names and module.name not in skip:
            for path in sorted(module.rglob("*.py")) if module.is_dir() else (module,):
                relative = path.relative_to(prefix / "Lib")
                if path.suffix == ".py" and not skip.intersection(relative.parts):
                    yield path, RUNTIME / "Lib" / relative

    for name in ("_ctypes.pyd", "libffi-8.dll", "_tkinter.pyd", "tcl86t.dll", "tk86t.dll",
                 "_multiprocessing.pyd", "_socket.pyd", "_overlapped.pyd", "_queue.pyd", "select.pyd",
                 "_decimal.pyd", "_lzma.pyd", "_bz2.pyd", "unicodedata.pyd", "_uuid.pyd",
                 "pyexpat.pyd", "_elementtree.pyd", "_sqlite3.pyd", "sqlite3.dll"):
        yield prefix / "DLLs" / name, RUNTIME / "DLLs" / name
    for folder in ("tcl8", "tcl8.6", "tk8.6"):
        for path in sorted((prefix / "tcl" / folder).rglob("*")):
            if path.is_file() and not skip.intersection(path.relative_to(prefix).parts):
                yield path, RUNTIME / path.relative_to(prefix)

    dist = metadata.distribution("numpy")
    if not dist.files:
        raise RuntimeError("Install NumPy from a wheel with a file manifest.")
    for entry in sorted(dist.files):
        if entry.parts[0] in ("numpy", "numpy.libs"):
            if skip.intersection(entry.parts) or entry.suffix in (".pyc", ".pyo"):
                continue
        elif (entry.parts[0].endswith(".dist-info") and len(entry.parts) >= 2
              and entry.parts[1] in {"METADATA", "WHEEL", "licenses", "LICENSE.txt"}):
            pass
        else:
            continue
        yield Path(dist.locate_file(entry)), RUNTIME / "Lib" / "site-packages" / entry


def publish(temporary, output):
    if output.exists():
        # Preserve Windows metadata and alternate streams of an existing release file.
        replace = ctypes.WinDLL("kernel32", use_last_error=True).ReplaceFileW
        replace.argtypes = [ctypes.c_wchar_p] * 3 + [ctypes.c_uint32, ctypes.c_void_p, ctypes.c_void_p]
        replace.restype = ctypes.c_int
        if not replace(str(output), str(temporary), None, 0, None, None):
            raise ctypes.WinError(ctypes.get_last_error())
    else:
        os.replace(temporary, output)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--output", type=Path, default=ROOT / "UnaCorda-Studio.zip")
    output = parser.parse_args().output.resolve()
    if os.name != "nt" or sys.version_info[:2] != (3, 11) or ctypes.sizeof(ctypes.c_void_p) != 8:
        parser.error("Use 64-bit CPython 3.11 on Windows.")
    with tempfile.NamedTemporaryFile(dir=output.parent, prefix=".unacorda-", suffix=".zip", delete=False) as f:
        temporary = Path(f.name)
    try:
        with ZipFile(temporary, "w", ZIP_DEFLATED, compresslevel=6) as archive:
            write_app(archive)
            for path, name in runtime_files():
                archive.write(path, BUNDLE / name)
            # A DLL-adjacent ._pth isolates both executables and their subprocesses.
            archive.writestr((BUNDLE / RUNTIME / "python311._pth").as_posix(),
                             "Lib\nDLLs\nLib\\site-packages\n..\n")
        with ZipFile(temporary) as archive:
            broken = archive.testzip()
            if broken:
                raise ValueError(f"Archive verification failed: {broken}")
        publish(temporary, output)
        print(f"{output} ({output.stat().st_size:,} bytes)")
    finally:
        temporary.unlink(missing_ok=True)


if __name__ == "__main__":
    main()
