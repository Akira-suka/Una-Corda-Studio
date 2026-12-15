"""UI scheduling and materials. Audio configuration is independent of the display profile."""
import ctypes
from dataclasses import dataclass
import os
from pathlib import Path
from tempfile import NamedTemporaryFile


@dataclass(frozen=True)
class DisplayProfile:
    key: str
    label: str
    fps: int
    timer_ms: int
    poll_ms: int
    textured_notes: bool
    interpolate_waterfall: bool

    @property
    def period(self):
        return 1 / self.fps

    @property
    def frame_ms(self):
        return 1000 // self.fps


# A slightly earlier timer request for 60/30 Hz avoids missing a whole tick
# on Windows builds with coarse timers. The UI clock still uses actual elapsed time.
PROFILES = {profile.key: profile for profile in (
    DisplayProfile("ultra", "120 帧", 120, 8, 40, True, True),
    DisplayProfile("high", "60 帧", 60, 15, 40, True, True),
    DisplayProfile("medium", "中", 30, 32, 60, True, True),
    DisplayProfile("low", "低", 20, 50, 85, False, False),
)}
DEFAULT_PROFILE = PROFILES["medium"]


def preference_path():
    base = os.environ.get("LOCALAPPDATA") or os.environ.get("XDG_CONFIG_HOME") or Path.home() / ".config"
    return Path(base) / "Una Corda Studio" / "display-quality"


def save_profile(path, profile, gpu=False):
    path.parent.mkdir(parents=True, exist_ok=True)
    temp = NamedTemporaryFile(mode="w", encoding="ascii", dir=path.parent, delete=False)
    try:
        with temp:
            temp.write(("gpu:" if gpu else "") + profile.key)
        os.replace(temp.name, path)
    finally:
        Path(temp.name).unlink(missing_ok=True)


def load_display(path):
    try:
        value = path.read_text(encoding="ascii").strip()
        gpu = value.startswith("gpu:")
        key = value[4:] if gpu else value
        if key in PROFILES and (gpu or key != "ultra"):
            return PROFILES[key], gpu
    except FileNotFoundError:
        if path.with_name("low-graphics").is_file():
            return PROFILES["low"], False
    except (OSError, UnicodeError):
        pass
    return DEFAULT_PROFILE, False


def load_profile(path):
    return load_display(path)[0]


class AnimationTimer:
    """Hold a Windows timer request only while visible frames are moving."""
    def __init__(self):
        self._end = None
        self._unavailable = False

    def set_active(self, active):
        if not active and self._end is not None:
            end, self._end = self._end, None
            end(1)
        elif active and self._end is None and not self._unavailable:
            try:
                winmm = ctypes.windll.winmm
                end = winmm.timeEndPeriod
                if winmm.timeBeginPeriod(1) == 0:
                    self._end = end
                    return
            except (AttributeError, OSError):
                pass
            self._unavailable = True
