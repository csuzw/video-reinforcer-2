"""Screen rotation (e.g. a portrait monitor), applied through the compositor.

The kiosk runs its own labwc with its own config, so it does not see the
layout chosen in the Raspberry Pi desktop's Screen Configuration tool. This
module reads that choice and applies the rotation with wlr-randr. Rotating
the whole output (rather than just the video in mpv) keeps the on-screen
error messages the right way up too.

Where the rotation for a monitor comes from, first match wins:

1. MONITOR_n_ROTATION in the hardware overrides file (src/hardware.py)
2. The desktop's kanshi config (~/.config/kanshi/config): Raspberry Pi OS
   with labwc
3. The desktop's wayfire.ini (~/.config/wayfire.ini): older Raspberry Pi OS
   with Wayfire

Only the rotation is taken from the desktop settings, matched per output
name, so it works whichever monitors happen to be plugged in.
"""
import configparser
import logging
import os
import shlex
import subprocess
from typing import Dict, List, Optional, Tuple

log = logging.getLogger(__name__)

# wlroots / kanshi / wayfire transform names
TRANSFORMS = (
    "normal", "90", "180", "270",
    "flipped", "flipped-90", "flipped-180", "flipped-270",
)
_ALIASES = {"0": "normal", "none": "normal"}

WLR_RANDR = "wlr-randr"
_WLR_RANDR_TIMEOUT = 5  # seconds


def normalize(value: str) -> Optional[str]:
    """Return the wlroots transform name for a setting, or None if invalid."""
    v = value.strip().lower()
    v = _ALIASES.get(v, v)
    return v if v in TRANSFORMS else None


def _config_home(home: Optional[str] = None) -> str:
    if home is None:
        xdg = os.environ.get("XDG_CONFIG_HOME")
        if xdg:
            return xdg
        home = os.path.expanduser("~")
    return os.path.join(home, ".config")


def kanshi_transforms(path: str) -> Dict[str, str]:
    """Output name -> transform, from a kanshi config. The first profile (or
    top-level output line) that mentions an output wins."""
    try:
        with open(path, encoding="utf-8") as f:
            text = f.read()
    except OSError:
        return {}
    result: Dict[str, str] = {}
    for raw in text.splitlines():
        line = raw.split("#", 1)[0].replace("{", " ").replace("}", " ")
        try:
            tokens = shlex.split(line)
        except ValueError:
            continue
        if len(tokens) < 2 or tokens[0] != "output":
            continue
        name = tokens[1]
        if "transform" in tokens[2:]:
            i = tokens.index("transform", 2)
            if i + 1 < len(tokens):
                result.setdefault(name, tokens[i + 1])
    return result


def wayfire_transforms(path: str) -> Dict[str, str]:
    """Output name -> transform, from wayfire.ini's [output:NAME] sections."""
    parser = configparser.ConfigParser(interpolation=None, strict=False)
    try:
        with open(path, encoding="utf-8") as f:
            parser.read_file(f)
    except (OSError, configparser.Error):
        return {}
    result: Dict[str, str] = {}
    for section in parser.sections():
        if section.startswith("output:") and parser.has_option(section, "transform"):
            result[section[len("output:"):].strip()] = parser.get(section, "transform").strip()
    return result


def desktop_transform(output: str, home: Optional[str] = None) -> Optional[Tuple[str, str]]:
    """(raw transform, file it came from) for an output, from the desktop's
    own screen settings, or None if the desktop doesn't set one."""
    config = _config_home(home)
    for path, reader in (
        (os.path.join(config, "kanshi", "config"), kanshi_transforms),
        (os.path.join(config, "wayfire.ini"), wayfire_transforms),
    ):
        value = reader(path).get(output)
        if value is not None:
            return value, path
    return None


def resolve(
    index: int,
    output: str,
    overrides: Dict[str, str],
    home: Optional[str] = None,
) -> Tuple[Optional[str], List[str]]:
    """Rotation for one monitor: (transform or None, problems to show on screen)."""
    key = f"MONITOR_{index}_ROTATION"
    if key in overrides:
        value = normalize(overrides[key])
        if value is None:
            return None, [
                f"Monitor {index} rotation \"{overrides[key]}\" is not valid.\n"
                f"Use 0, 90, 180 or 270 for {key}\n"
                "in video-reinforcer.conf."
            ]
        log.info("Monitor %d rotation %s (from %s)", index, value, key)
        return value, []

    found = desktop_transform(output, home)
    if found is None:
        return None, []
    raw, path = found
    value = normalize(raw)
    if value is None:
        return None, [
            f"Monitor {index}: the desktop's screen settings\n"
            f"have an unknown rotation \"{raw}\".\n"
            "Set it again in Screen Configuration."
        ]
    log.info("Monitor %d rotation %s (from %s)", index, value, path)
    return value, []


def apply(index: int, output: str, transform: Optional[str]) -> List[str]:
    """Rotate an output. Returns problems to show on screen (empty if fine)."""
    if transform is None or transform == "normal":
        return []  # labwc starts every output unrotated
    cmd = [WLR_RANDR, "--output", output, "--transform", transform]
    try:
        proc = subprocess.run(cmd, capture_output=True, text=True, timeout=_WLR_RANDR_TIMEOUT)
    except FileNotFoundError:
        log.error("wlr-randr is not installed; cannot rotate %s", output)
        return [
            f"Can't rotate monitor {index}: wlr-randr\n"
            "is not installed. Re-run setup.sh."
        ]
    except subprocess.TimeoutExpired:
        log.error("wlr-randr timed out rotating %s", output)
        return [f"Can't rotate monitor {index}:\nthe display did not respond."]
    if proc.returncode != 0:
        log.error("wlr-randr failed for %s: %s", output, (proc.stderr or proc.stdout).strip())
        return [f"Can't rotate monitor {index} ({output}).\nCheck the HDMI cable and rotation setting."]
    log.info("Monitor %d (%s) rotated %s", index, output, transform)
    return []
