"""Tests for screen rotation: reading desktop settings and calling wlr-randr."""
import subprocess
from unittest.mock import MagicMock, patch

from src import screen_rotation
from src.screen_rotation import (
    apply,
    desktop_transform,
    kanshi_transforms,
    normalize,
    resolve,
    wayfire_transforms,
)

# As written by Raspberry Pi OS's Screen Configuration (raindrop) on labwc
_KANSHI = """\
profile {
	output HDMI-A-1 enable mode 1920x1080@60.000 position 0,0 transform normal
	output HDMI-A-2 enable mode 1920x1080@60.000 position 1920,0 transform 90
}
"""

# As written by Screen Configuration on older Raspberry Pi OS (Wayfire)
_WAYFIRE = """\
[core]
plugins = autostart

[output:HDMI-A-1]
mode = 1920x1080@60000
position = 0,0
transform = 270

[output:HDMI-A-2]
mode = 1920x1080@60000
"""


def _home(tmp_path, kanshi=None, wayfire=None):
    config = tmp_path / ".config"
    config.mkdir(exist_ok=True)
    if kanshi is not None:
        (config / "kanshi").mkdir(exist_ok=True)
        (config / "kanshi" / "config").write_text(kanshi)
    if wayfire is not None:
        (config / "wayfire.ini").write_text(wayfire)
    return str(tmp_path)


class TestNormalize:
    def test_degrees(self):
        assert [normalize(v) for v in ("0", "90", "180", "270")] == ["normal", "90", "180", "270"]

    def test_names_and_case(self):
        assert normalize(" Normal ") == "normal"
        assert normalize("Flipped-90") == "flipped-90"

    def test_invalid(self):
        assert normalize("45") is None
        assert normalize("sideways") is None


class TestKanshi:
    def test_raindrop_profile(self, tmp_path):
        home = _home(tmp_path, kanshi=_KANSHI)
        assert kanshi_transforms(f"{home}/.config/kanshi/config") == {
            "HDMI-A-1": "normal", "HDMI-A-2": "90",
        }

    def test_quoted_names_comments_and_first_profile_wins(self, tmp_path):
        text = (
            "# my screens\n"
            "profile docked {\n"
            "  output \"HDMI-A-1\" transform 180  # upside down\n"
            "}\n"
            "profile other {\n"
            "  output HDMI-A-1 transform 90\n"
            "}\n"
        )
        home = _home(tmp_path, kanshi=text)
        assert kanshi_transforms(f"{home}/.config/kanshi/config") == {"HDMI-A-1": "180"}

    def test_output_without_transform_ignored(self, tmp_path):
        home = _home(tmp_path, kanshi="profile {\n output HDMI-A-1 enable\n}\n")
        assert kanshi_transforms(f"{home}/.config/kanshi/config") == {}

    def test_missing_file(self, tmp_path):
        assert kanshi_transforms(str(tmp_path / "nope")) == {}


class TestWayfire:
    def test_output_sections(self, tmp_path):
        home = _home(tmp_path, wayfire=_WAYFIRE)
        assert wayfire_transforms(f"{home}/.config/wayfire.ini") == {"HDMI-A-1": "270"}

    def test_unparseable_file(self, tmp_path):
        home = _home(tmp_path, wayfire="not an ini file\n")
        assert wayfire_transforms(f"{home}/.config/wayfire.ini") == {}


class TestDesktopTransform:
    def test_kanshi_preferred_over_wayfire(self, tmp_path):
        home = _home(tmp_path, kanshi=_KANSHI, wayfire=_WAYFIRE.replace("270", "180"))
        value, path = desktop_transform("HDMI-A-1", home)
        assert value == "normal"
        assert path.endswith("config")

    def test_falls_back_to_wayfire_per_output(self, tmp_path):
        home = _home(tmp_path, kanshi="profile {\n output HDMI-A-2 transform 90\n}\n", wayfire=_WAYFIRE)
        assert desktop_transform("HDMI-A-1", home)[0] == "270"

    def test_none_when_unset(self, tmp_path):
        assert desktop_transform("HDMI-A-1", _home(tmp_path)) is None

    def test_xdg_config_home(self, tmp_path, monkeypatch):
        _home(tmp_path, kanshi=_KANSHI)
        monkeypatch.setenv("XDG_CONFIG_HOME", str(tmp_path / ".config"))
        assert desktop_transform("HDMI-A-2")[0] == "90"


class TestResolve:
    def test_override_wins_over_desktop(self, tmp_path):
        home = _home(tmp_path, kanshi=_KANSHI)
        assert resolve(2, "HDMI-A-2", {"MONITOR_2_ROTATION": "270"}, home) == ("270", [])

    def test_override_zero_means_unrotated(self, tmp_path):
        home = _home(tmp_path, kanshi=_KANSHI)
        assert resolve(2, "HDMI-A-2", {"MONITOR_2_ROTATION": "0"}, home) == ("normal", [])

    def test_desktop_setting_used(self, tmp_path):
        home = _home(tmp_path, kanshi=_KANSHI)
        assert resolve(2, "HDMI-A-2", {}, home) == ("90", [])

    def test_nothing_set(self, tmp_path):
        assert resolve(1, "HDMI-A-1", {}, _home(tmp_path)) == (None, [])

    def test_invalid_override_is_a_problem(self, tmp_path):
        rotation, problems = resolve(1, "HDMI-A-1", {"MONITOR_1_ROTATION": "45"}, _home(tmp_path))
        assert rotation is None
        assert "MONITOR_1_ROTATION" in problems[0]

    def test_invalid_desktop_value_is_a_problem(self, tmp_path):
        home = _home(tmp_path, kanshi="profile {\n output HDMI-A-1 transform 45\n}\n")
        rotation, problems = resolve(1, "HDMI-A-1", {}, home)
        assert rotation is None
        assert "Screen Configuration" in problems[0]


class TestApply:
    def test_runs_wlr_randr(self):
        with patch("src.screen_rotation.subprocess.run",
                   return_value=MagicMock(returncode=0)) as run:
            assert apply(2, "HDMI-A-2", "90") == []
        assert run.call_args[0][0] == ["wlr-randr", "--output", "HDMI-A-2", "--transform", "90"]

    def test_unrotated_needs_nothing(self):
        with patch("src.screen_rotation.subprocess.run") as run:
            assert apply(1, "HDMI-A-1", None) == []
            assert apply(1, "HDMI-A-1", "normal") == []
        run.assert_not_called()

    def test_wlr_randr_missing(self):
        with patch("src.screen_rotation.subprocess.run", side_effect=FileNotFoundError):
            problems = apply(1, "HDMI-A-1", "90")
        assert "wlr-randr" in problems[0]

    def test_wlr_randr_fails(self):
        with patch("src.screen_rotation.subprocess.run",
                   return_value=MagicMock(returncode=1, stderr="unknown output", stdout="")):
            problems = apply(1, "HDMI-A-1", "90")
        assert "Can't rotate monitor 1" in problems[0]

    def test_wlr_randr_times_out(self):
        with patch("src.screen_rotation.subprocess.run",
                   side_effect=subprocess.TimeoutExpired("wlr-randr", 5)):
            assert apply(1, "HDMI-A-1", "90")
