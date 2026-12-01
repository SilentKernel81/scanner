#!/usr/bin/env python3
"""
Camera Station AppImage launcher with a Linux system tray icon (Open Setup Page, Open Server,
Restart, Quit).

Started by packaging/AppRun.station (or directly from a checkout:
venv/bin/python packaging/tray/station_launch.py).
Runs `station.py` as a supervised child process so that:
  - Open Setup Page opens http://localhost:<setup-port> in the browser (also on tray left-click)
  - Open Server appears in the menu whenever a server URL is configured (refreshed on AboutToShow
    so saving a server on the setup page shows it immediately)
  - On first run (no server configured yet), the setup page opens automatically in the browser;
    once configured, subsequent launches stay quietly in the tray
  - Restart cleanly stops the station (SIGTERM -> camera release) and starts it again
  - Quit cleanly stops the station and removes the tray icon
  - A second launch while already running opens the setup page in the browser and exits without
    flashing a duplicate tray icon
  - --quit stops the running station cleanly from the command line
"""
from __future__ import annotations

import json
import os
import re
import signal
import socket
import subprocess
import sys
import threading
import time
import webbrowser
from pathlib import Path
from urllib.parse import urlparse

try:
    import fcntl
except ImportError:
    fcntl = None

HERE = Path(__file__).resolve().parent
if str(HERE) not in sys.path:
    sys.path.insert(0, str(HERE))

from dbus_sni import MenuItem, TrayIcon, render_station_icon_argb  # noqa: E402

DEFAULT_SETUP_PORT = 8080
STOP_TIMEOUT_SECONDS = 15.0
LAUNCHER_FLAGS = {'--no-tray', '--no-browser', '--quit'}


def find_station_paths() -> tuple[Path, Path]:
    """Return `(app_dir, icon_dir)` for either an AppImage or a repository checkout."""
    appdir = os.environ.get('APPDIR')
    if appdir:
        base = Path(appdir).resolve()
        candidate = base / 'usr' / 'app'
        if (candidate / 'station.py').is_file():
            return candidate, base
    repo = HERE.parent.parent
    return repo, repo / 'packaging'


def is_packaged(app_dir: Path) -> bool:
    appdir = os.environ.get('APPDIR')
    return bool(appdir) and Path(appdir).resolve() in app_dir.resolve().parents


def resolve_user_dir(app_dir: Path) -> Path:
    """
    Where the camera station keeps its data/ and station_captures/:
      - MTG_SCANNER_HOME if explicitly set
      - ~/.mtg-scanner-station when packaged in an AppImage (separate from a local server's ~/.mtg-scanner)
      - the repository root in a checkout
    """
    override = os.environ.get('MTG_SCANNER_HOME')
    if override:
        return Path(override).expanduser().absolute()
    if is_packaged(app_dir):
        return Path.home() / '.mtg-scanner-station'
    return app_dir


def _extract_option(args: list[str], name: str) -> str | None:
    """Extract the last value of `--name VALUE` or `--name=VALUE` from an argv list."""
    value = None
    prefix = name + '='
    i = 0
    while i < len(args):
        arg = args[i]
        if arg == name and i + 1 < len(args):
            value = args[i + 1]
            i += 2
            continue
        if arg.startswith(prefix):
            value = arg[len(prefix):]
        i += 1
    return value


def resolve_setup_port(passthrough_args: list[str], env: dict[str, str] | None = None) -> int:
    """Setup page port: --setup-port > SCANNER_SETUP_PORT > 8080 (0 disables the setup page)."""
    env = os.environ if env is None else env
    raw = _extract_option(passthrough_args, '--setup-port')
    if raw is None:
        raw = env.get('SCANNER_SETUP_PORT')
    if raw is None or not str(raw).strip():
        return DEFAULT_SETUP_PORT
    try:
        return max(0, int(str(raw).strip()))
    except ValueError:
        return DEFAULT_SETUP_PORT


def normalize_server_url(raw: str | None) -> str:
    text = str(raw or '').strip().rstrip('/')
    if not text:
        return ''
    if not re.match(r'^https?://', text, re.IGNORECASE):
        text = 'http://' + text
    return text


def resolve_server_url(
    user_dir: Path,
    passthrough_args: list[str],
    env: dict[str, str] | None = None,
) -> str:
    """Configured server URL: --server > SCANNER_SERVER > data/station.json ('' when not set up yet)."""
    env = os.environ if env is None else env
    cli_val = _extract_option(passthrough_args, '--server')
    if cli_val is not None and cli_val.strip():
        return normalize_server_url(cli_val)
    env_val = env.get('SCANNER_SERVER')
    if env_val and env_val.strip():
        return normalize_server_url(env_val)
    settings_file = user_dir / 'data' / 'station.json'
    if settings_file.is_file():
        try:
            saved = json.loads(settings_file.read_text(encoding='utf-8'))
            if isinstance(saved, dict) and saved.get('server'):
                return normalize_server_url(saved['server'])
        except Exception:
            pass
    return ''


def server_label(url: str) -> str:
    """Short human-readable host[:port] for tooltips."""
    parsed = urlparse(url)
    return parsed.netloc or url


def port_answers(host: str, port: int) -> bool:
    if port <= 0:
        return False
    try:
        with socket.create_connection((host, port), timeout=0.5):
            return True
    except OSError:
        return False


class InstanceLock:
    """Advisory lock on `<user_dir>/data/station.lock` holding the running supervisor's PID."""

    def __init__(self, user_dir: Path) -> None:
        self.path = user_dir / 'data' / 'station.lock'
        self._handle = None

    def acquire(self) -> bool:
        self.path.parent.mkdir(parents=True, exist_ok=True)
        handle = open(self.path, 'a+')
        if fcntl is not None:
            try:
                fcntl.flock(handle, fcntl.LOCK_EX | fcntl.LOCK_NB)
            except OSError:
                handle.close()
                return False
        handle.seek(0)
        handle.truncate()
        handle.write(f'{os.getpid()}\n')
        handle.flush()
        self._handle = handle
        return True

    def read_pid(self) -> int | None:
        try:
            text = self.path.read_text(encoding='utf-8').strip()
            return int(text) if text else None
        except (OSError, ValueError):
            return None

    def is_held(self) -> bool:
        if fcntl is None or not self.path.is_file():
            return False
        try:
            with open(self.path, 'r+') as handle:
                try:
                    fcntl.flock(handle, fcntl.LOCK_EX | fcntl.LOCK_NB)
                except OSError:
                    return True
                fcntl.flock(handle, fcntl.LOCK_UN)
                return False
        except OSError:
            return False

    def release(self) -> None:
        if self._handle is None:
            return
        try:
            if fcntl is not None:
                fcntl.flock(self._handle, fcntl.LOCK_UN)
        except OSError:
            pass
        try:
            self._handle.close()
        except OSError:
            pass
        self._handle = None


def stop_running_instance(user_dir: Path, timeout: float = STOP_TIMEOUT_SECONDS) -> int:
    """Stop an already-running station supervisor via station.lock (--quit)."""
    lock = InstanceLock(user_dir)
    if not lock.is_held():
        print("Card Scanner Station is not running.")
        return 0
    pid = lock.read_pid()
    if not pid:
        print("Card Scanner Station is running, but its PID could not be read.", file=sys.stderr)
        return 1
    try:
        os.kill(pid, signal.SIGTERM)
    except ProcessLookupError:
        return 0
    except OSError as e:
        print(f"Could not stop Card Scanner Station (pid {pid}): {e}", file=sys.stderr)
        return 1
    deadline = time.monotonic() + timeout
    while lock.is_held() and time.monotonic() < deadline:
        time.sleep(0.1)
    if lock.is_held():
        print(f"Card Scanner Station (pid {pid}) did not stop within {timeout:.0f}s.", file=sys.stderr)
        return 1
    return 0


class StationSupervisor:
    """Supervises `station.py` and exposes Setup / Server / Restart / Quit via a system tray icon."""

    def __init__(
        self,
        app_dir: Path,
        icon_dir: Path,
        passthrough_args: list[str],
        use_tray: bool = True,
        no_browser: bool = False,
    ) -> None:
        self.app_dir = app_dir
        self.icon_dir = icon_dir
        self.user_dir = resolve_user_dir(app_dir)
        self.passthrough_args = list(passthrough_args)
        self.use_tray = use_tray
        self.no_browser = no_browser

        self._lock = threading.RLock()
        self._process: subprocess.Popen | None = None
        self._restart_requested = False
        self._quit_requested = False
        self._wake = threading.Event()
        self._tray: TrayIcon | None = None

    def setup_port(self) -> int:
        return resolve_setup_port(self.passthrough_args)

    def setup_url(self) -> str | None:
        port = self.setup_port()
        return f'http://localhost:{port}' if port > 0 else None

    def server_url(self) -> str:
        return resolve_server_url(self.user_dir, self.passthrough_args)

    def _command(self) -> list[str]:
        return [sys.executable, '-B', str(self.app_dir / 'station.py')] + list(self.passthrough_args)

    def _child_env(self) -> dict[str, str]:
        env = dict(os.environ)
        # Keep packaged station data in ~/.mtg-scanner-station (or MTG_SCANNER_HOME) without leaking
        # MTG_SCANNER_HOME into any browser opened by webbrowser.open().
        if is_packaged(self.app_dir) or 'MTG_SCANNER_HOME' in os.environ:
            env['MTG_SCANNER_HOME'] = str(self.user_dir)
        return env

    def open_setup(self) -> None:
        url = self.setup_url()
        if url:
            webbrowser.open(url)

    def open_server(self) -> None:
        url = self.server_url()
        if url:
            webbrowser.open(url)

    def open_primary(self) -> None:
        url = self.setup_url() or self.server_url()
        if url:
            webbrowser.open(url)

    def _tooltip_text(self) -> str:
        srv = self.server_url()
        has_setup = self.setup_url() is not None
        if srv:
            host = server_label(srv)
            return f'Server: {host} — click for setup' if has_setup else f'Server: {host}'
        return 'Not configured — click to set up' if has_setup else 'Running'

    def _build_menu(self) -> list[MenuItem]:
        items: list[MenuItem] = []
        if self.setup_url() is not None:
            items.append(MenuItem(id=1, label='Open Setup Page', callback=self.open_setup))
        if self.server_url():
            items.append(MenuItem(id=2, label='Open Server', callback=self.open_server))
        if items:
            items.append(MenuItem(id=3, separator=True))
        items.append(MenuItem(id=4, label='Restart', callback=self.request_restart))
        items.append(MenuItem(id=5, label='Quit', callback=self.request_quit))
        return items

    def refresh_tray(self) -> None:
        """Re-read station.json and refresh menu items + tooltip (called on AboutToShow & start)."""
        if self._tray is None:
            return
        self._tray.set_menu_items(self._build_menu())
        if not self._quit_requested and not self._restart_requested:
            self._tray.set_tooltip(self._tooltip_text())

    def request_restart(self) -> None:
        with self._lock:
            if self._quit_requested:
                return
            self._restart_requested = True
            proc = self._process
        if self._tray is not None:
            self._tray.set_tooltip('Restarting...')
        self._terminate_child(proc)
        self._wake.set()

    def request_quit(self) -> None:
        with self._lock:
            self._quit_requested = True
            self._restart_requested = False
            proc = self._process
        if self._tray is not None:
            self._tray.set_tooltip('Stopping...')
        self._terminate_child(proc)
        self._wake.set()

    @staticmethod
    def _terminate_child(proc: subprocess.Popen | None) -> None:
        if proc is None or proc.poll() is not None:
            return
        try:
            proc.send_signal(signal.SIGTERM)
        except OSError:
            pass

    def _wait_for_child_exit(self, proc: subprocess.Popen, timeout: float = STOP_TIMEOUT_SECONDS) -> int:
        try:
            return proc.wait(timeout=timeout)
        except subprocess.TimeoutExpired:
            try:
                proc.kill()
            except OSError:
                pass
            return proc.wait()

    def _start_tray(self) -> None:
        if not self.use_tray or self._tray is not None:
            return
        tray = TrayIcon(
            app_id='mtg-scanner-station',
            title='Card Scanner Station',
            tooltip=self._tooltip_text(),
            icon_name='mtg-scanner-station',
            icon_theme_path=self.icon_dir,
            icon_pixmaps=[render_station_icon_argb(32), render_station_icon_argb(64)],
            on_activate=self.open_primary,
            on_about_to_show=self.refresh_tray,
            menu_items=self._build_menu(),
        )
        if tray.start():
            self._tray = tray

    def _stop_tray(self) -> None:
        if self._tray is not None:
            self._tray.stop()
            self._tray = None

    def run(self) -> int:
        lock = InstanceLock(self.user_dir)
        if not lock.acquire():
            # Already running: open the setup page for the user and exit without a second tray icon
            if not self.no_browser:
                self.open_primary()
            return 0

        def handle_signal(signum, frame):
            self.request_quit()

        signal.signal(signal.SIGTERM, handle_signal)
        signal.signal(signal.SIGINT, handle_signal)

        first_launch = True
        exit_code = 0
        try:
            while True:
                unconfigured_at_start = not self.server_url()
                proc = subprocess.Popen(self._command(), env=self._child_env())
                with self._lock:
                    self._process = proc
                    self._restart_requested = False

                port = self.setup_port()
                deadline = time.monotonic() + (5.0 if (first_launch and unconfigured_at_start) else 2.0)
                setup_ready = False
                while proc.poll() is None and not self._quit_requested and not self._restart_requested:
                    if port > 0 and port_answers('127.0.0.1', port):
                        setup_ready = True
                        break
                    if time.monotonic() >= deadline:
                        break
                    self._wake.wait(timeout=0.1)
                    self._wake.clear()

                if proc.poll() is None and not self._quit_requested:
                    self._start_tray()
                    self.refresh_tray()
                    # Auto-open the setup page only on first run when no server is configured yet
                    if first_launch and unconfigured_at_start and not self.no_browser and (setup_ready or port > 0):
                        self.open_setup()
                first_launch = False

                while proc.poll() is None:
                    if self._quit_requested or self._restart_requested:
                        self._wait_for_child_exit(proc)
                        break
                    self._wake.wait(timeout=0.25)
                    self._wake.clear()

                exit_code = proc.returncode if proc.returncode is not None else 0
                with self._lock:
                    self._process = None
                    should_restart = self._restart_requested and not self._quit_requested

                if should_restart:
                    continue
                break
        finally:
            with self._lock:
                proc = self._process
            if proc is not None and proc.poll() is None:
                self._terminate_child(proc)
                self._wait_for_child_exit(proc)
            self._stop_tray()
            lock.release()

        return 0 if self._quit_requested else exit_code


def main(argv: list[str] | None = None) -> int:
    args = list(sys.argv[1:] if argv is None else argv)
    app_dir, icon_dir = find_station_paths()
    user_dir = resolve_user_dir(app_dir)

    if any(flag in ('-h', '--help') for flag in args):
        print(
            "Tray launcher options (in addition to station.py options below):\n"
            "  --no-tray       run without a system tray icon\n"
            "  --no-browser    do not open the setup page automatically on first run\n"
            "  --quit          stop the running Card Scanner Station\n"
        )
        env = dict(os.environ)
        if is_packaged(app_dir):
            env.setdefault('MTG_SCANNER_HOME', str(user_dir))
        os.execve(sys.executable, [sys.executable, '-B', str(app_dir / 'station.py'), *args], env)

    use_tray = True
    no_browser = False
    quit_only = False
    passthrough: list[str] = []
    for arg in args:
        if arg == '--no-tray':
            use_tray = False
        elif arg == '--no-browser':
            no_browser = True
        elif arg == '--quit':
            quit_only = True
        else:
            passthrough.append(arg)

    if quit_only:
        return stop_running_instance(user_dir)

    return StationSupervisor(
        app_dir,
        icon_dir,
        passthrough,
        use_tray=use_tray,
        no_browser=no_browser,
    ).run()


if __name__ == '__main__':
    sys.exit(main())
