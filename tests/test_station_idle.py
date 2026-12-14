"""
Station idle throttling (station/scanner.py: _is_idle, wake_for_frame, _capture_frames;
station/station_client.py: status_answered, on_disconnect). Stand-ins only: no camera or server.

    venv/bin/python -m unittest discover tests -p test_station_idle.py
"""
import sys
import threading
import time
import types
import unittest
from pathlib import Path

import cv2
import numpy as np

sys.path.insert(0, str(Path(__file__).resolve().parent.parent / 'src'))  # the code is in src/

from card_scanner.station.scanner import CardScanner  # noqa: E402
from card_scanner.station.station_client import Station  # noqa: E402


class FakeRawUsbCamera:
    """Fake raw-MJPEG USB camera that counts grab() vs retrieve() calls."""

    def __init__(self):
        img = np.full((120, 160, 3), 40, dtype=np.uint8)
        ok, buf = cv2.imencode('.jpg', img)
        assert ok
        self._raw = buf
        self.grabs = 0
        self.retrieves = 0

    def grab(self):
        self.grabs += 1
        return True

    def retrieve(self):
        self.retrieves += 1
        return True, self._raw


class StationIdleTest(unittest.TestCase):
    def _make_scanner(self, cam):
        s = CardScanner.__new__(CardScanner)
        s.log_callback = None
        s.camera = cam
        s.camera_type = 'usb'
        s.camera_error = None
        s.failed_reads = 0
        s.current_frame = None
        s.current_raw = None
        s.whole_frame = None
        s.annotated_frame = None
        s.raw_mjpeg = True
        s.half_size_decode = False
        s.next_retrieve = 0.0
        s.current_small = None
        s.small_size = None
        s.frame_rate = 20.0
        s.last_frame_time = None
        s.frame_id = 0
        s._stream_cache = (-1, None)
        s.detected_card = None
        s.detected_card_name = ''
        s.card_detected = False
        s.frame_lock = threading.Lock()
        s.running = True
        s.release_request = None
        s.reopen_camera = False
        s.preview_wanted = False
        s._wake_until = 0.0
        s._auto_capture_enabled = False
        s.focus_sweep_running = False
        s.focus_probe_running = False
        s.capture_pending = False
        s.enable_detection = False
        s.debug_trace_enabled = False
        s.rotation = 0
        s.camera_rotation = 0
        s.camera_crop = None
        s.fixed_area_enabled = False
        s.fixed_area = None
        s.last_card_detection = None
        s.stable_frames = 0
        s.required_stable_frames = 5
        s.settled_corners = ()
        s.settle_anchor = None
        s._settle_anchor_samples = 0
        s._sharpness_box = None
        s._sharpness_box_corners = None
        s._interior_prev = None
        s._interior_anchor = None
        s._interior_anchor_samples = 0
        s._pixel_still_streak = 0
        s._settle_hiccups = 0
        s.last_settle_outcome = 'reset'
        return s

    def test_is_idle_conditions(self):
        cam = FakeRawUsbCamera()
        s = self._make_scanner(cam)
        # Before first frame decoded, never idle
        self.assertFalse(s._is_idle())

        s.current_frame = np.zeros((10, 10, 3), dtype=np.uint8)
        self.assertTrue(s._is_idle())

        s.preview_wanted = True
        self.assertFalse(s._is_idle())
        s.preview_wanted = False

        s._auto_capture_enabled = True
        self.assertFalse(s._is_idle())
        s._auto_capture_enabled = False

        s.focus_sweep_running = True
        self.assertFalse(s._is_idle())
        s.focus_sweep_running = False

        s.focus_probe_running = True
        self.assertFalse(s._is_idle())
        s.focus_probe_running = False

        s.capture_pending = True
        self.assertFalse(s._is_idle())
        s.capture_pending = False

        s.wake(1.0)
        self.assertFalse(s._is_idle())
        s._wake_until = 0.0
        self.assertTrue(s._is_idle())

    def test_idle_drains_without_decoding_and_wakes_on_demand(self):
        cam = FakeRawUsbCamera()
        s = self._make_scanner(cam)
        t = threading.Thread(target=s._capture_frames, daemon=True)
        t.start()
        try:
            # Wait for the initial frame to be decoded
            deadline = time.monotonic() + 1.0
            while s.frame_id < 1 and time.monotonic() < deadline:
                time.sleep(0.01)
            self.assertEqual(s.frame_id, 1)
            self.assertEqual(cam.retrieves, 1)

            # While idle, grab() keeps draining but retrieve() / decoding stops
            time.sleep(0.18)
            self.assertEqual(cam.retrieves, 1)
            self.assertGreater(cam.grabs, 2)

            # Waking for a fresh frame immediately decodes at least one new frame
            s.wake_for_frame(timeout=0.5, seconds=0.05)
            self.assertGreater(s.frame_id, 1)
            self.assertGreater(cam.retrieves, 1)

            # Enabling preview_wanted resumes full frame decoding
            prev_id = s.frame_id
            s.preview_wanted = True
            time.sleep(0.15)
            self.assertGreater(s.frame_id, prev_id)
        finally:
            s.running = False
            t.join(timeout=1.0)

    def test_station_client_syncs_preview_wanted(self):
        station = Station.__new__(Station)
        station.preview_wanted = False
        station.scanner = types.SimpleNamespace(preview_wanted=True)
        station.release_lock = threading.Lock()
        station.connection = 1
        station.dropper_synced = True

        station.status_answered({'preview': False})
        self.assertFalse(station.preview_wanted)
        self.assertFalse(station.scanner.preview_wanted)

        station.status_answered({'preview': True})
        self.assertTrue(station.preview_wanted)
        self.assertTrue(station.scanner.preview_wanted)

        station.on_disconnect()
        self.assertFalse(station.preview_wanted)
        self.assertFalse(station.scanner.preview_wanted)


if __name__ == '__main__':
    unittest.main()
