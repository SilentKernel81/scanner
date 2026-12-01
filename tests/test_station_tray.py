#!/usr/bin/env python3
"""
Tests for the camera station system tray launcher (packaging/tray/dbus_sni.py and
packaging/tray/station_launch.py).

Run:  venv/bin/python -m unittest tests/test_station_tray.py
"""
import json
import os
import signal
import subprocess
import sys
import tempfile
import threading
import time
import unittest
from pathlib import Path
from unittest import mock

TOP = Path(__file__).resolve().parent.parent
TRAY_DIR = TOP / 'packaging' / 'tray'
if str(TRAY_DIR) not in sys.path:
    sys.path.insert(0, str(TRAY_DIR))

import dbus_sni  # noqa: E402
import station_launch  # noqa: E402


class TestStationTrayIcon(unittest.TestCase):
    """Station icon rendering and dynamic DBusMenu updates in dbus_sni.py."""

    def test_station_icon_renderers_produce_valid_argb_buffers(self):
        for fn in (dbus_sni.render_station_icon_argb, dbus_sni._render_station_icon_stdlib):
            w, h, data = fn(32)
            self.assertEqual((w, h), (32, 32))
            self.assertEqual(len(data), 32 * 32 * 4)
            # Corner pixel (0, 0) is transparent outside the rounded square; center area has opaque pixels
            self.assertEqual(data[0], 0)
            self.assertTrue(any(data[i] == 255 for i in range(0, len(data), 4)))

    def test_set_menu_items_and_about_to_show_bump_revision_only_on_change(self):
        items_v1 = [
            dbus_sni.MenuItem(id=1, label='Open Setup Page'),
            dbus_sni.MenuItem(id=3, separator=True),
            dbus_sni.MenuItem(id=4, label='Restart'),
            dbus_sni.MenuItem(id=5, label='Quit'),
        ]
        items_v2 = [
            dbus_sni.MenuItem(id=1, label='Open Setup Page'),
            dbus_sni.MenuItem(id=2, label='Open Server'),
            dbus_sni.MenuItem(id=3, separator=True),
            dbus_sni.MenuItem(id=4, label='Restart'),
            dbus_sni.MenuItem(id=5, label='Quit'),
        ]
        state = {'items': items_v1}
        tray = None

        def refresh():
            tray.set_menu_items(state['items'])

        tray = dbus_sni.TrayIcon(
            app_id='mtg-scanner-station',
            title='Card Scanner Station',
            icon_pixmaps=[dbus_sni.render_station_icon_argb(32)],
            on_about_to_show=refresh,
            menu_items=items_v1,
        )
        self.assertEqual(tray._revision, 1)
        # Unchanged refresh does not bump revision
        self.assertFalse(tray._refresh_before_show(0))
        self.assertEqual(tray._revision, 1)
        # Adding 'Open Server' bumps revision and reports needUpdate=True
        state['items'] = items_v2
        self.assertTrue(tray._refresh_before_show(0))
        self.assertEqual(tray._revision, 2)
        layout = tray.build_menu_layout(0, -1, [])
        labels = [child[1][1].get('label', ('', ''))[1] for child in layout[2]]
        self.assertIn('Open Server', labels)
        # Subsequent unchanged refresh reports False
        self.assertFalse(tray._refresh_before_show(0))
        self.assertEqual(tray._revision, 2)


class TestStationConfigResolution(unittest.TestCase):
    """Setup port, server URL precedence, and packaged user directory resolution."""

    def test_setup_port_precedence(self):
        self.assertEqual(station_launch.resolve_setup_port([], {}), 8080)
        self.assertEqual(station_launch.resolve_setup_port([], {'SCANNER_SETUP_PORT': '9090'}), 9090)
        self.assertEqual(station_launch.resolve_setup_port(['--setup-port', '8181'], {'SCANNER_SETUP_PORT': '9090'}), 8181)
        self.assertEqual(station_launch.resolve_setup_port(['--setup-port=0'], {'SCANNER_SETUP_PORT': '9090'}), 0)

    def test_server_url_precedence_and_normalization(self):
        with tempfile.TemporaryDirectory() as tmp:
            user_dir = Path(tmp)
            self.assertEqual(station_launch.resolve_server_url(user_dir, [], {}), '')
            (user_dir / 'data').mkdir()
            (user_dir / 'data' / 'station.json').write_text(json.dumps({'server': '192.168.1.20:5000'}))
            self.assertEqual(station_launch.resolve_server_url(user_dir, [], {}), 'http://192.168.1.20:5000')
            self.assertEqual(
                station_launch.resolve_server_url(user_dir, [], {'SCANNER_SERVER': 'https://cards.local/'}),
                'https://cards.local',
            )
            self.assertEqual(
                station_launch.resolve_server_url(user_dir, ['--server', 'http://10.0.0.5:5000'], {'SCANNER_SERVER': 'https://cards.local'}),
                'http://10.0.0.5:5000',
            )

    def test_user_dir_uses_station_dotfolder_when_packaged(self):
        with tempfile.TemporaryDirectory() as tmp:
            appdir = Path(tmp) / 'AppDir'
            app_dir = appdir / 'usr' / 'app'
            app_dir.mkdir(parents=True)
            with mock.patch.dict(os.environ, {'APPDIR': str(appdir)}, clear=False):
                os.environ.pop('MTG_SCANNER_HOME', None)
                self.assertEqual(station_launch.resolve_user_dir(app_dir), Path.home() / '.mtg-scanner-station')
            with mock.patch.dict(os.environ, {'APPDIR': str(appdir), 'MTG_SCANNER_HOME': str(Path(tmp) / 'custom')}, clear=False):
                self.assertEqual(station_launch.resolve_user_dir(app_dir), Path(tmp) / 'custom')


class TestStationSupervisor(unittest.TestCase):
    """Supervisor lifecycle: dynamic menu, first-run browser open, restart, quit, and single-instance lock."""

    FAKE_STATION_CODE = (
        "import os, signal, sys, time\n"
        "from pathlib import Path\n"
        "log = Path(os.environ['FAKE_LOG'])\n"
        "with open(log, 'a') as f:\n"
        "    f.write(f'start:{os.getpid()}\\n')\n"
        "stopping = False\n"
        "def on_sig(signum, frame):\n"
        "    global stopping\n"
        "    stopping = True\n"
        "signal.signal(signal.SIGTERM, on_sig)\n"
        "signal.signal(signal.SIGINT, on_sig)\n"
        "while not stopping:\n"
        "    time.sleep(0.05)\n"
        "with open(log, 'a') as f:\n"
        "    f.write(f'stop:{os.getpid()}\\n')\n"
    )

    def _make_fake_env(self, tmp: str) -> tuple[Path, Path, Path]:
        root = Path(tmp)
        app_dir = root / 'app'
        user_dir = root / 'user'
        app_dir.mkdir()
        user_dir.mkdir()
        (app_dir / 'station.py').write_text(self.FAKE_STATION_CODE)
        log_file = root / 'events.log'
        return app_dir, user_dir, log_file

    def test_menu_shows_open_server_dynamically_after_saving_station_json(self):
        with tempfile.TemporaryDirectory() as tmp:
            app_dir, user_dir, _ = self._make_fake_env(tmp)
            with mock.patch.dict(os.environ, {'MTG_SCANNER_HOME': str(user_dir)}, clear=False):
                os.environ.pop('SCANNER_SERVER', None)
                sup = station_launch.StationSupervisor(app_dir, app_dir, [], use_tray=False)
                labels_before = [m.label for m in sup._build_menu() if not m.separator]
                self.assertEqual(labels_before, ['Open Setup Page', 'Restart', 'Quit'])
                self.assertIn('Not configured', sup._tooltip_text())

                (user_dir / 'data').mkdir()
                (user_dir / 'data' / 'station.json').write_text(json.dumps({'server': 'http://192.168.1.20:5000'}))
                labels_after = [m.label for m in sup._build_menu() if not m.separator]
                self.assertEqual(labels_after, ['Open Setup Page', 'Open Server', 'Restart', 'Quit'])
                self.assertIn('192.168.1.20:5000', sup._tooltip_text())

    def test_first_run_auto_opens_setup_only_when_unconfigured_and_restart_and_quit_work(self):
        with tempfile.TemporaryDirectory() as tmp:
            app_dir, user_dir, log_file = self._make_fake_env(tmp)
            opened_urls: list[str] = []
            env = {'MTG_SCANNER_HOME': str(user_dir), 'FAKE_LOG': str(log_file)}
            with (
                mock.patch.dict(os.environ, env, clear=False),
                mock.patch.object(station_launch, 'port_answers', return_value=True),
                mock.patch.object(station_launch.webbrowser, 'open', side_effect=opened_urls.append),
            ):
                os.environ.pop('SCANNER_SERVER', None)
                sup = station_launch.StationSupervisor(app_dir, app_dir, ['--setup-port', '18080'], use_tray=False)

                def driver():
                    # Wait for first child start
                    deadline = time.monotonic() + 5.0
                    while time.monotonic() < deadline:
                        if log_file.is_file() and 'start:' in log_file.read_text():
                            break
                        time.sleep(0.05)
                    time.sleep(0.2)
                    sup.request_restart()
                    # Wait for second child start
                    deadline = time.monotonic() + 5.0
                    while time.monotonic() < deadline:
                        if log_file.is_file() and log_file.read_text().count('start:') >= 2:
                            break
                        time.sleep(0.05)
                    time.sleep(0.15)
                    sup.request_quit()

                t = threading.Thread(target=driver, daemon=True)
                t.start()
                rc = sup.run()
                t.join(timeout=5.0)

            self.assertEqual(rc, 0)
            lines = log_file.read_text().strip().splitlines()
            starts = [line for line in lines if line.startswith('start:')]
            stops = [line for line in lines if line.startswith('stop:')]
            self.assertEqual(len(starts), 2)
            self.assertEqual(len(stops), 2)
            # Opened setup page once on first run; did NOT open a second tab on restart
            self.assertEqual(opened_urls, ['http://localhost:18080'])
            # Lock released after clean exit
            self.assertFalse(station_launch.InstanceLock(user_dir).is_held())

    def test_configured_station_does_not_auto_open_browser(self):
        with tempfile.TemporaryDirectory() as tmp:
            app_dir, user_dir, log_file = self._make_fake_env(tmp)
            (user_dir / 'data').mkdir()
            (user_dir / 'data' / 'station.json').write_text(json.dumps({'server': 'http://192.168.1.20:5000'}))
            opened_urls: list[str] = []
            env = {'MTG_SCANNER_HOME': str(user_dir), 'FAKE_LOG': str(log_file)}
            with (
                mock.patch.dict(os.environ, env, clear=False),
                mock.patch.object(station_launch, 'port_answers', return_value=True),
                mock.patch.object(station_launch.webbrowser, 'open', side_effect=opened_urls.append),
            ):
                sup = station_launch.StationSupervisor(app_dir, app_dir, [], use_tray=False)
                threading.Timer(0.3, sup.request_quit).start()
                rc = sup.run()

            self.assertEqual(rc, 0)
            self.assertEqual(opened_urls, [])

    def test_second_launch_opens_setup_and_quit_flag_stops_running_instance(self):
        with tempfile.TemporaryDirectory() as tmp:
            _, user_dir, log_file = self._make_fake_env(tmp)
            # Write station.json so the background launcher doesn't call real webbrowser.open
            (user_dir / 'data').mkdir()
            (user_dir / 'data' / 'station.json').write_text(json.dumps({'server': 'http://192.168.1.20:5000'}))

            fake_appdir = Path(tmp) / 'AppDir'
            (fake_appdir / 'usr' / 'app').mkdir(parents=True)
            (fake_appdir / 'usr' / 'app' / 'station.py').write_text(self.FAKE_STATION_CODE)
            bg_env = dict(os.environ, APPDIR=str(fake_appdir), MTG_SCANNER_HOME=str(user_dir), FAKE_LOG=str(log_file))
            bg_env.pop('SCANNER_SERVER', None)
            bg = subprocess.Popen(
                [sys.executable, '-B', str(TRAY_DIR / 'station_launch.py'), '--no-tray', '--no-browser'],
                env=bg_env,
            )
            try:
                lock = station_launch.InstanceLock(user_dir)
                deadline = time.monotonic() + 5.0
                while not lock.is_held() and time.monotonic() < deadline:
                    time.sleep(0.05)
                self.assertTrue(lock.is_held())

                # Second launch opens setup page and exits immediately without spawning a second child
                opened: list[str] = []
                with (
                    mock.patch.dict(os.environ, bg_env, clear=False),
                    mock.patch.object(station_launch.webbrowser, 'open', side_effect=opened.append),
                ):
                    rc2 = station_launch.StationSupervisor(
                        fake_appdir / 'usr' / 'app', fake_appdir, [], use_tray=False
                    ).run()
                self.assertEqual(rc2, 0)
                self.assertEqual(opened, ['http://localhost:8080'])

                # --quit stops the background supervisor cleanly
                self.assertEqual(station_launch.stop_running_instance(user_dir, timeout=10.0), 0)
                self.assertEqual(bg.wait(timeout=5.0), 0)
                self.assertFalse(lock.is_held())
            finally:
                if bg.poll() is None:
                    bg.kill()
                    bg.wait()


if __name__ == '__main__':
    unittest.main()
