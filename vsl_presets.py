"""Read names from VSL's own exported program state; keep the payload unchanged."""
import ctypes as ct
from functools import lru_cache
import hashlib
import json
import os
from pathlib import Path
import re
import tempfile

from audio_preferences import factory_browser_state


@lru_cache(maxsize=1)
def _zstd():
    lib = ct.CDLL(str(Path(__file__).resolve().parent / "native/zstd/zstd.dll"))
    lib.ZSTD_getFrameContentSize.argtypes = [ct.c_void_p, ct.c_size_t]
    lib.ZSTD_getFrameContentSize.restype = ct.c_uint64
    lib.ZSTD_decompress.argtypes = [ct.c_void_p, ct.c_size_t, ct.c_void_p, ct.c_size_t]
    lib.ZSTD_decompress.restype = ct.c_size_t
    return lib


def factory_name(state):
    # Browser metadata is optional. Future formats can still be reopened verbatim.
    try:
        if state.startswith(b"\x28\xb5\x2f\xfd"):
            lib = _zstd()
            size = lib.ZSTD_getFrameContentSize(state, len(state))
            if not 0 < size <= 16 * 1024 * 1024:
                return None
            buf = ct.create_string_buffer(size)
            if lib.ZSTD_decompress(buf, size, state, len(state)) != size:
                return None
            state = buf.raw
        data = json.loads(state)["data"]
        name = data.get("currentPreset")
        if not data.get("currentPresetSystem") or not isinstance(name, str) or not name.strip():
            return None
        patch = data.get("custom", {}).get("sampler", {}).get("rootNode", {})
        while isinstance(patch, dict) and patch.get("nodes"):
            patch = patch["nodes"][0]
        entry = patch.get("patchEntry", "") if isinstance(patch, dict) else ""
        piano = entry.split(":", 1)[-1].removeprefix("//").split(":", 1)[0] if entry.startswith("vol://") else ""
        piano = piano or data.get("meta", {}).get("gui", {}).get("currentPianoId", "")
        return " / ".join(part for part in (piano.removeprefix("at.co.vsl.sy.pianos."), name) if part)
    except (OSError, ValueError, KeyError, TypeError, IndexError, AttributeError, RecursionError):
        return None


def remember_factory(state_path):
    data = state_path.read_bytes()
    label = factory_name(data)
    if not label:
        return
    folder = factory_browser_state().parent / "Factory"
    folder.mkdir(parents=True, exist_ok=True)
    digest = hashlib.sha256(label.encode("utf-8")).hexdigest()[:16]
    leaf = re.sub(r'[<>:"/\\|?*\x00-\x1f]', "_", label.rsplit("/", 1)[-1].strip())[:75]
    target = folder / f"{digest}-{leaf}.vsynpreset"
    with tempfile.TemporaryDirectory(dir=folder) as temp:
        staged = Path(temp) / "state"
        staged.write_bytes(data)
        os.replace(staged, target)


def factory_selections():
    folder = factory_browser_state().parent / "Factory"
    for path in sorted(folder.glob("*.vsynpreset")):
        try:
            if path.stat().st_size > 16 * 1024 * 1024:
                continue
            label = factory_name(path.read_bytes())
        except OSError:
            continue
        if label:
            yield "原厂 / " + label, path

