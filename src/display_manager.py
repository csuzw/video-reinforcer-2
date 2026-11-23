import logging
import threading
import time
from typing import Callable, Dict, List, Optional

from . import screen_rotation
from .hardware import Monitor, is_output_connected, load_overrides, resolve_monitors
from .video_player import VideoPlayer

log = logging.getLogger(__name__)


def _detect_connected_monitors(monitors: Dict[int, Monitor]) -> List[int]:
    """Return sorted list of monitor indices that have a display connected.

    Falls back to all known monitors if sysfs reports none connected.
    """
    connected = [idx for idx, m in monitors.items() if is_output_connected(m.output)]

    if not connected:
        log.warning("Could not detect connected monitors via sysfs — assuming all connected")
        return sorted(monitors.keys())

    return sorted(connected)


class DisplayManager:
    def __init__(
        self,
        on_player_error: Callable[[int, str], None],
        on_warning: Optional[Callable[[str], None]] = None,
    ):
        self._on_player_error = on_player_error
        self._on_warning = on_warning  # problems that don't stop playback (rotation)
        self._monitors: Dict[int, Monitor] = {}
        self._players: Dict[int, VideoPlayer] = {}
        self._lock = threading.Lock()
        self._playing_monitor: Optional[int] = None
        self._running = False
        # Rotation per monitor, and problems with it to show on screen
        self._rotations: Dict[int, Optional[str]] = {}
        self._rotation_setting_problems: Dict[int, List[str]] = {}
        self._rotation_problems: Dict[int, List[str]] = {}

    def start(self):
        self._monitors = resolve_monitors()
        overrides = load_overrides()
        for m in self._monitors.values():
            log.info("Monitor %d -> output %s, audio %s", m.index, m.output, m.audio_device or "default")
            rotation, problems = screen_rotation.resolve(m.index, m.output, overrides)
            self._rotations[m.index] = rotation
            self._rotation_setting_problems[m.index] = problems
        connected = _detect_connected_monitors(self._monitors)
        log.info("Connected monitors: %s", connected)

        # Rotate before mpv starts, so it goes fullscreen at the final size.
        for i in connected:
            self._rotate(i)

        with self._lock:
            self._players = {i: self._new_player(i) for i in connected}
        for player in self._players.values():
            player.start()

        self._running = True
        threading.Thread(target=self._hotplug_watcher, daemon=True, name="hotplug-watcher").start()

    def _new_player(self, monitor: int) -> VideoPlayer:
        m = self._monitors.get(monitor)
        return VideoPlayer(
            monitor,
            on_error=self._handle_player_error,
            output=m.output if m else None,
            audio_device=m.audio_device if m else None,
        )

    # ------------------------------------------------------------------
    # Playback control
    # ------------------------------------------------------------------

    def play(self, monitor: int, path: str) -> bool:
        """Stop anything currently playing, start video on target monitor.

        Returns False if the monitor is not connected.
        """
        with self._lock:
            if monitor not in self._players:
                log.warning("Monitor %d is not connected", monitor)
                return False
        self._stop_all_players()
        with self._lock:
            player = self._players.get(monitor)
        if player:
            self._playing_monitor = monitor
            player.play(path)
        return True

    def stop(self):
        self._stop_all_players()

    @property
    def playing_monitor(self) -> Optional[int]:
        return self._playing_monitor

    # ------------------------------------------------------------------
    # Rotation
    # ------------------------------------------------------------------

    def rotation_problems(self) -> List[str]:
        """Current rotation problems on connected monitors, to show on screen."""
        with self._lock:
            connected = set(self._players)
        return [p for idx in sorted(self._rotation_problems) if idx in connected
                for p in self._rotation_problems[idx]]

    def _rotate(self, monitor: int) -> List[str]:
        """Apply the monitor's rotation (labwc forgets it when a monitor is
        unplugged). Returns problems to show on screen."""
        m = self._monitors.get(monitor)
        if m is None:
            return []
        problems = list(self._rotation_setting_problems.get(monitor, []))
        problems += screen_rotation.apply(monitor, m.output, self._rotations.get(monitor))
        self._rotation_problems[monitor] = problems
        return problems

    # ------------------------------------------------------------------
    # Error screens
    # ------------------------------------------------------------------

    def show_error(self, message: str):
        """Display an error message on all connected monitors via OSD."""
        self._playing_monitor = None
        with self._lock:
            players = list(self._players.values())
        for player in players:
            player.show_error_text(message)

    def clear_error(self):
        """Remove error screens, return all monitors to blank."""
        with self._lock:
            players = list(self._players.values())
        for player in players:
            player.clear_error_text()

    # ------------------------------------------------------------------
    # Shutdown
    # ------------------------------------------------------------------

    def shutdown(self):
        self._running = False
        self._stop_all_players()
        with self._lock:
            players = list(self._players.values())
            self._players.clear()
        for player in players:
            player.shutdown()

    # ------------------------------------------------------------------
    # Internals
    # ------------------------------------------------------------------

    def _handle_player_error(self, monitor: int, message: str):
        """Called by VideoPlayer when mpv exits unexpectedly or a video fails."""
        log.error("Player error on monitor %d: %s", monitor, message)
        with self._lock:
            self._players.pop(monitor, None)
            if self._playing_monitor == monitor:
                self._playing_monitor = None
        self._on_player_error(monitor, message)

    def _hotplug_watcher(self):
        """Poll sysfs every second for HDMI connect/disconnect events.

        Under Wayland mpv does not exit when a monitor
        is unplugged (the compositor moves its window), so we cannot rely on
        the VideoPlayer watchdog alone.  This thread detects the physical
        connector state and explicitly stops/starts players as needed.
        """
        known: Dict[int, bool] = {}
        with self._lock:
            for idx in self._monitors:
                known[idx] = idx in self._players

        while self._running:
            time.sleep(1)
            for monitor_idx, m in list(self._monitors.items()):
                is_connected = is_output_connected(m.output)
                was_connected = known.get(monitor_idx, False)

                if was_connected and not is_connected:
                    known[monitor_idx] = False
                    log.info("Monitor %d disconnected", monitor_idx)
                    with self._lock:
                        player = self._players.pop(monitor_idx, None)
                        if self._playing_monitor == monitor_idx:
                            self._playing_monitor = None
                    if player:
                        player.shutdown()
                    self._on_player_error(
                        monitor_idx,
                        f"Monitor {monitor_idx} disconnected.\nCheck the HDMI cable.",
                    )

                elif not was_connected and is_connected:
                    known[monitor_idx] = True
                    log.info("Monitor %d connected", monitor_idx)
                    with self._lock:
                        already = monitor_idx in self._players
                    if not already:
                        # Brief pause lets the compositor register the new output
                        # before mpv asks to go fullscreen on it.
                        time.sleep(2)
                        problems = self._rotate(monitor_idx)
                        player = self._new_player(monitor_idx)
                        player.start()
                        with self._lock:
                            self._players[monitor_idx] = player
                        if problems and self._on_warning:
                            self._on_warning("\n\n".join(problems))

    def _stop_all_players(self):
        with self._lock:
            players = list(self._players.values())
        for player in players:
            player.stop()
        self._playing_monitor = None
