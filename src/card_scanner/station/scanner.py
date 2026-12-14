#!/usr/bin/env python3
"""
The camera side of the scanner: CardScanner reads the camera, finds the card in every frame
(object_detector.py), decides when it lies still and whether it is a new card, takes the
capture, and keeps the lens in focus.

It runs next to the camera, inside station_client.py on a camera station (until 2026-10-12 the
server could also run it, for a camera of its own). It knows nothing about card data, OCR or
the AI - a capture is handed to auto_capture_callback (or taken with capture_card_image_only)
and read elsewhere. Its settings object only needs get(key, default) and set(key, value):
ServerSettings on a station (kept by the server).
"""

import cv2
import numpy as np
import os
import sys
import time
import threading
import subprocess
import shutil
from collections import deque
import logging
import re
import json
from pathlib import Path
from card_scanner.config import Config, camera_index_or_none
from card_scanner.paths import tool
from card_scanner.station import corner_net
from card_scanner.station.object_detector import (
    NEURAL_MIN_SCORE,
    ObjectDetector,
    _plausible_neural,
    warp_card,
)
from card_scanner.settings import Settings

# The full-resolution corner pass at capture may move a corner by at most this share of the card's diagonal: it is there for the detector's
# 1-1.5% jitter at the live resolution, and a bigger move is another answer (a different edge, a card below), not a sharper one
CAPTURE_REFINE_MAX_SHIFT = 0.03

# Create scanner logger
logger = logging.getLogger('scanner')

# OpenCV spreads each small operation over all CPU cores and its idle workers spin-wait:
# with 8 threads the capture loop used 121% of a core, with 2 it uses 59% at the same speed
cv2.setNumThreads(2)

# A camera that is not there (not plugged in, taken by another program, unplugged while
# running) is said once and then looked for quietly - the rest of the app needs no camera
CAMERA_RETRY_SECONDS = 3
MEASURED_FPS = 20  # Frame rate of the USB cameras the frame-count thresholds were measured with
CAMERA_LOST_AFTER = 20  # failed reads in a row (~2 s) before the camera counts as gone
CAPTURE_FLASH_SECONDS = 0.6  # a capture shows as a green wash over the whole card, fading out in this time
CAPTURE_FLASH_ALPHA = 0.45   # how green it starts
AUTO_TINT_ALPHA = 0.22       # a card found by itself is tinted (no border): how strongly, in its state's colour


def focus_sweep(set_focus, measure_sharpness, low, high, coarse_step=50, fine_step=10, settle=0.2):
    """
    Find the sharpest manual focus position: a coarse pass over the whole range, then a
    fine pass around the best coarse position.

    Args:
        set_focus: callable(position) that moves the lens
        measure_sharpness: callable() -> sharpness of the current image
        low, high: focus range of the camera
        settle: seconds to wait after moving the lens before measuring

    Returns:
        tuple: (best_position, best_sharpness, {position: sharpness})
    """
    scores = {}

    def score(position):
        set_focus(position)
        time.sleep(settle)
        scores[position] = measure_sharpness()

    for position in list(range(low, high + 1, coarse_step)) + [high]:
        if position not in scores:
            score(position)
    best = max(scores, key=scores.get)
    for position in range(max(low, best - coarse_step + fine_step), min(high, best + coarse_step - fine_step) + 1, fine_step):
        if position not in scores:
            score(position)
    best = max(scores, key=scores.get)

    # The sharpness curve is smooth around its peak: a parabola through the best position
    # and its neighbours predicts the peak between the fine steps - measure it, keep the better
    left, right = scores.get(best - fine_step), scores.get(best + fine_step)
    if left is not None and right is not None:
        curvature = left - 2 * scores[best] + right
        if curvature < 0:
            offset = fine_step * (left - right) / (2 * curvature)
            peak = int(round(best + max(-fine_step, min(fine_step, offset))))
            if peak not in scores and low <= peak <= high:
                score(peak)
                best = max(scores, key=scores.get)
    return best, scores[best], scores


class CardScanner:
    """Handles camera operations and card scanning (see the module description for where it runs)"""
    
    def __init__(self, log_callback=None, settings=None):
        self.log_callback = log_callback
        self.camera = None
        self.camera_type = None
        self.camera_error = None  # Why there is no camera image (shown on the scanner page), or None
        self.failed_reads = 0  # Frames in a row that could not be read
        self.current_frame = None  # Live frame (RGB) - half resolution with a raw-JPEG camera
        self.current_raw = None  # The camera's JPEG of current_frame (full-resolution source), or None
        self.whole_frame = None  # The camera's picture before the crop and the rotation (the setup page draws the crop on it)
        self.raw_mjpeg = False  # Camera delivers raw JPEG: decode at half size live, full size on capture
        self.half_size_decode = False
        self.next_retrieve = 0.0  # When the next raw frame is due for decoding (CAMERA_FPS pacing)
        self.current_small = None  # The camera's own small copy of the frame (Pi camera), for detection
        self.small_size = None  # Its size (width, height) as configured
        self.frame_rate = float(MEASURED_FPS)  # Frames processed per second (smoothed)
        self.last_frame_time = None
        self.frame_id = 0  # Increments with every processed frame (stream skips repeats)
        self._stream_cache = (-1, None)
        self.annotated_frame = None  # Frame with card detection overlay
        self.detected_card = None  # (frame, bbox, corners) of the detected card - see get_detected_card()
        self.detected_card_name = "" # Name of the detected card
        self.card_detected = False
        self.frame_lock = threading.Lock()
        self.capture_thread = None
        self.running = False
        # When False (no browser watching the live view) and auto-capture / focus work are off,
        # _capture_frames() drains the camera without decoding JPEGs or running detection.
        # Defaults to True so standalone CardScanner callers and tests keep full frame processing.
        self.preview_wanted = True
        self._wake_until = 0.0
        self.object_detector = ObjectDetector(allow_landscape=Config.DETECTION_ALLOW_LANDSCAPE,
                                              neural=corner_net.load(Config.DETECTION_NEURAL))

        # Frame stability tracking (for auto-capture)
        self.stable_frames = 0
        self.required_stable_frames = 5  # Require 5 stable frames before capture
        self.settled_corners = ()        # Immutable tuple of corners from the current still streak
        self.settle_anchor = None        # Corners at the start of the current still streak (2-frame mean)
        self._settle_anchor_samples = 0
        self._sharpness_box = None       # Locked inset interior ROI (x1, y1, x2, y2) for sharpness & pixel stillness
        self._sharpness_box_corners = None
        self._interior_prev = None       # Previous frame's interior 48x64 patch on _sharpness_box
        self._interior_anchor = None     # Streak-start interior patch on _sharpness_box
        self._interior_anchor_samples = 0
        self._pixel_still_streak = 0     # Consecutive frames with still fixed-box interior pixels
        self._settle_hiccups = 0         # Consecutive minor-hiccup frames tolerated without wiping stable_frames
        self.last_settle_outcome = 'reset'
        self.frames_since_card_lost = 0  # Track frames without card detection
        self.previous_card_points = None  # Card corners in the previous frame (stillness check)
        self.tracked_outline = None  # Corners of the last outline detection, followed by the detector
        self.previous_sharpness = None  # Card sharpness in the previous frame (autofocus check)
        self.card_in_focus = False  # Card sharpness above auto_capture.min_sharpness
        self.previous_thumbnail = None  # Tiny normalized card image of the previous frame
        self.captured_thumbnail = None  # Tiny normalized card image at the last capture
        self.card_disturbed = False  # Latest frame showed a jump (a card being dropped, a hand)
        self.missing_frames = 0  # Consecutive frames without a real detection
        # Cards are dropped onto a stack, so the view never empties: after a capture,
        # auto-capture waits for the next drop (see _new_card_arrived) so the same card
        # is never captured twice
        self.awaiting_new_card = False
        # When True (Wi-Fi card dropper with ramp sensor), only notify_card_dropped() may clear
        # awaiting_new_card: prevents premature/duplicate captures from shadows or flicker AND
        # allows identical back-to-back cards to capture cleanly once the sensor confirms the drop.
        self.require_drop_signal = False

        # User settings
        self.settings = settings or Settings()

        # Detection settings
        self.enable_detection = True  # Toggle auto-detection
        self.debug_trace_enabled = bool(self.settings.get('debug_trace', False))  # Toggle debug trace logging
        # Debug trace also records problem moments: the last 3 s of frames (640 px, what the
        # outline detector works on) are saved to data/debug_frames/ when a card waits > 2 s
        # or a "new card" shows up < 2 s after a capture
        self.debug_frames = deque(maxlen=60)
        # What the last capture was cut from, kept with debug trace on (see _frame_snapshot):
        # {'jpeg': bytes, 'meta': dict} for the station to send beside the card's picture
        self.last_capture_frame = None
        self.last_new_card = None  # why the card now on the pile counts as new: {'kind', 'at', ...}
        self.capture_flash_at = 0.0  # when the last capture was taken (the live view's green wash)
        self._previous_capture_at = None
        self.debug_dump = None  # (folder, frames still to save after the trigger)

        # Card size detection - keep box visible longer for card-sized objects
        self.last_card_detection = None  # Store last valid card detection (bbox, time)
        self.card_display_duration = 6.0  # Keep detection box visible for 6 seconds (increased from 3.0 for stability)
        # Frames without a card that always count as a change of card (the detector can
        # miss 1-2 frames of a card lying still; shorter gaps are judged by where the
        # card reappears, see _new_card_arrived)
        self.missing_frames_for_new_card = 6
        self.log(f"Debug trace: {'on' if self.debug_trace_enabled else 'off'} (Settings; frames of slow or doubtful captures go to data/debug_frames)", level="info")
        self.log(f"Corner network: {'on' if self.object_detector.neural else 'off'} "
                 f"({'asked before the outline detector' if self.object_detector.neural else 'the outline detector alone'}; detection.neural)", level="info")

        # Bounding box smoothing to eliminate flicker
        self.smoothed_bbox = None  # Smoothed bounding box coordinates
        self.bbox_smoothing_alpha = 0.3  # Smoothing factor (0.3 = 30% new, 70% old)
        self.bbox_movement_threshold = 5  # Minimum pixel movement to update (reduces jitter)

        # Focus: continuous autofocus, or a manual focus found by a sweep and locked
        # (the camera-to-card distance is fixed, and continuous autofocus can hunt and
        # settle on a blurry position when cards are dropped quickly)
        self.focus_range = None  # (min, max) of the camera's focus_absolute control
        self.focus_writes_blocked = False  # a camera that resets when its lens is set (_focus_reset_the_camera)
        self.focus_locked_value = self.settings.get('focus_value')  # None = continuous autofocus
        self.focus_sweep_running = False
        self.last_focus_sweep = 0.0
        self.out_of_focus_since = None
        self.captures_since_focus = 0  # Captures since the last focus sweep / probe (refocus_every)
        # The sharpness of the last captured cards (their frame's measure, see _is_card_settled):
        # a drop far below the recent median means the lens has drifted (_check_sharpness_drop)
        self.capture_sharpness = deque(maxlen=24)
        # Probe the focus every this many captures (0 = never): Settings, else config.yaml
        self.refocus_every = int(self.settings.get('refocus_every', Config.AUTO_CAPTURE_REFOCUS_EVERY) or 0)
        # Refocus when the last 3 captured cards are this fraction as sharp as the recent ones (0 = never)
        self.refocus_on_drop = float(self.settings.get('refocus_on_drop', Config.AUTO_CAPTURE_REFOCUS_ON_DROP) or 0)
        self.focus_probe_running = False  # Short focus probe between two drops
        self.focus_probe_direction = 1  # Probe up (+1) or down (-1) next
        self.focus_check_due = False  # Scanning just started: check the focus on its first card, before capturing it
        self.disturbed_during_focus = False  # A card was dropped while the focus was moving
        self.last_focus_move = 0.0  # When the last sweep / probe ended

        # Auto-capture settings (enabled state controlled via UI button)
        self._auto_capture_enabled = False  # Disabled by default, enabled via UI button (auto_capture_enabled)
        self.auto_capture_delay = Config.AUTO_CAPTURE_DELAY
        self.last_auto_capture_time = 0
        self.auto_capture_callback = None
        self.card_under_review = False  # Prevent auto-capture while card is being reviewed
        self.capture_pending = False  # Auto-capture triggered, image / focus probe not done yet
        # Image rotation (degrees clockwise), applied as each frame is decoded - live and full size
        self.rotation = int(self.settings.get('camera_rotation', Config.CAMERA_ROTATE) or 0)
        self.camera_rotation = 0  # Degrees the camera turns the image itself (Pi camera: 180)
        self.reopen_camera = False  # Asked by another thread; done by the capture thread
        self.release_request = None  # with_camera_released(): something to do while the camera is closed

        # Fixed capture area (sleeved cards): stillness and new cards are judged by how the image
        # inside a drawn area changes, not by the card's outline (on a sleeved pile the outline
        # flips between the top card and the pile). Area = (x1, y1, x2, y2) as fractions of the frame
        self.fixed_area_enabled = bool(self.settings.get('fixed_area_enabled', False))
        self.fixed_area = self.settings.get('fixed_area')
        self.area_thumb = None  # This frame's area thumbnail (brightness removed)
        self.area_previous = None
        self._area_last_raw = None  # Unheld previous thumbnail for drop detection (area_big_changes)
        self.area_anchor = None  # Thumbnail when the current still streak began
        self._area_anchor_samples = 0
        self._area_hiccups = 0
        self.area_captured = None  # Thumbnail of the last captured card
        self.area_metrics = (0.0, 0.0, 0.0)  # (change since previous frame, drift, sharpness)
        self.area_big_changes = 0  # Frames in a row with a change > AREA_DROP

        self.initialize_camera()
    
    def _frames(self, count, least=3):
        """
        A number of frames as the time it stood for when it was measured (20 frames a second):
        6 frames are 0.3 s, at 12 frames a second that is 4. A camera that gives fewer frames
        otherwise takes a card's fall (hidden 0.4 s) for a detector hiccup - a third copy of a
        card was never captured that way at 7.7 a second. Used for "card gone" only: the still
        frames before a capture stay as they are (shortened too, a replay of that camera's
        frames captured a card twice - its autofocus is still settling after a drop).
        Never fewer than `least`: the detector can miss a frame or two of a card lying still.
        Only for the Pi camera, whose rate is what its sensor and the Pi manage: USB cameras
        are paced to camera.fps, and their numbers were measured as they run.
        """
        if self.camera_type != 'picamera' or self.frame_rate >= 0.92 * MEASURED_FPS:
            return count
        return min(count, max(least, round(count * self.frame_rate / MEASURED_FPS)))

    def _frame_processed(self):
        """Keep the smoothed frame rate (pauses - no camera, a focus sweep - don't count)"""
        now = time.time()
        if self.last_frame_time is not None and 0 < now - self.last_frame_time < 0.5:
            self.frame_rate += 0.1 * (1.0 / (now - self.last_frame_time) - self.frame_rate)
        self.last_frame_time = now

    def _detect_outline(self, frame, previous):
        """
        The outline detector's answer for this frame, in the frame's coordinates. A camera that
        sends its own small copy of the frame (current_small) is searched there: the detector
        works at 640 px anyway, and scaling a Pi camera's frame down took half its time.
        """
        small = self.current_small
        if small is None:
            return self.object_detector.detect(frame, previous=previous)
        scale = np.array([frame.shape[1] / small.shape[1], frame.shape[0] / small.shape[0]], dtype=np.float32)
        if previous is not None:
            previous = np.asarray(previous, dtype=np.float32) / scale
        bounding_box, name, score, corners = self.object_detector.detect(small, previous=previous)
        if bounding_box is None:
            return None, name, score, None
        corners = corners * scale
        x1, y1 = np.floor(corners.min(axis=0)).astype(int)
        x2, y2 = np.ceil(corners.max(axis=0)).astype(int)
        return (max(0, x1), max(0, y1), min(frame.shape[1], x2), min(frame.shape[0], y2)), name, score, corners

    def log(self, message, level="info"):
        """Send log message to both file logger and UI callback"""
        # Log to file
        log_method = getattr(logger, level, logger.info)
        log_method(message)

        # Send to UI callback if provided
        if self.log_callback:
            self.log_callback(message, level)

    def smooth_bounding_box(self, new_bbox):
        """
        Apply exponential moving average smoothing to bounding box coordinates
        This eliminates flickering when card is physically still

        Args:
            new_bbox: Tuple of (x1, y1, x2, y2) of the detected card

        Returns:
            Smoothed bounding box tuple (x1, y1, x2, y2)
        """
        if new_bbox is None:
            # No detection - clear smoothed box after a delay
            return self.smoothed_bbox

        x1_new, y1_new, x2_new, y2_new = new_bbox

        # Initialize smoothed box on first detection
        if self.smoothed_bbox is None:
            self.smoothed_bbox = new_bbox
            return new_bbox

        x1_old, y1_old, x2_old, y2_old = self.smoothed_bbox

        # Calculate movement distance (center point)
        center_x_new = (x1_new + x2_new) / 2
        center_y_new = (y1_new + y2_new) / 2
        center_x_old = (x1_old + x2_old) / 2
        center_y_old = (y1_old + y2_old) / 2

        movement = ((center_x_new - center_x_old)**2 + (center_y_new - center_y_old)**2)**0.5

        # If movement is very small (below threshold), keep old box (reduces jitter)
        if movement < self.bbox_movement_threshold:
            return self.smoothed_bbox

        # Apply exponential moving average
        # alpha = smoothing factor (0.3 = 30% new, 70% old)
        alpha = self.bbox_smoothing_alpha

        x1_smooth = int(alpha * x1_new + (1 - alpha) * x1_old)
        y1_smooth = int(alpha * y1_new + (1 - alpha) * y1_old)
        x2_smooth = int(alpha * x2_new + (1 - alpha) * x2_old)
        y2_smooth = int(alpha * y2_new + (1 - alpha) * y2_old)

        self.smoothed_bbox = (x1_smooth, y1_smooth, x2_smooth, y2_smooth)
        return self.smoothed_bbox

    # Stabilization helpers & measured thresholds (2026-11-24 on 704 recorded debug frames + simulated slow slides):
    # - SHARPNESS_INSET: crop 6% inward so 1-px corner jitter never pulls the white-box / black-border step edge
    #   into the Laplacian window (which swung variance 20-30% on a still card).
    # - SHARPNESS_BOX_LOCK_SHIFT: keep the exact same pixel ROI while corners stay within 3% of diagonal so
    #   INTER_AREA downscaling phase doesn't change frame-to-frame (dropped false swings from 20-30% to 0-2%).
    # - INTERIOR_PIXEL_STILL / DRIFT: gain-adjusted mean diff of a 48x64 patch on the locked ROI. Measured on
    #   239 real 6-frame still windows: 1-frame max 4.22, 6-frame drift max 3.63; 1.3 px/frame slide over 6 frames: 10.1.
    SHARPNESS_INSET = 0.06
    SHARPNESS_BOX_LOCK_SHIFT = 0.03
    INTERIOR_PIXEL_STILL = 4.5
    INTERIOR_PIXEL_DRIFT = 5.5
    MAX_SETTLE_HICCUPS = 1

    @classmethod
    def _inset_box(cls, frame_shape, points, inset=None):
        """Integer interior ROI (x1, y1, x2, y2) inset inside `points`, clipped to `frame_shape`."""
        margin = cls.SHARPNESS_INSET if inset is None else inset
        height, width = frame_shape[:2]
        x1, y1 = points.min(axis=0)
        x2, y2 = points.max(axis=0)
        dx, dy = (x2 - x1) * margin, (y2 - y1) * margin
        ix1, iy1 = max(0, int(round(x1 + dx))), max(0, int(round(y1 + dy)))
        ix2, iy2 = min(width, int(round(x2 - dx))), min(height, int(round(y2 - dy)))
        if ix2 - ix1 < 16 or iy2 - iy1 < 16:
            ix1, iy1 = max(0, int(x1)), max(0, int(y1))
            ix2, iy2 = min(width, int(x2)), min(height, int(y2))
        return ix1, iy1, ix2, iy2

    @staticmethod
    def _box_sharpness(frame, box):
        """Laplacian variance of `frame` inside `box` resized to width 160, or None if empty."""
        x1, y1, x2, y2 = box
        region = frame[y1:y2, x1:x2]
        if region.size == 0:
            return None
        small = cv2.resize(region, (160, max(1, int(160 * region.shape[0] / region.shape[1]))), interpolation=cv2.INTER_AREA)
        return float(cv2.Laplacian(cv2.cvtColor(small, cv2.COLOR_RGB2GRAY), cv2.CV_64F).var())

    @classmethod
    def _box_patch(cls, frame, box):
        """48x64 brightness-removed interior patch on fixed frame coordinates, or None if empty."""
        x1, y1, x2, y2 = box
        region = frame[y1:y2, x1:x2]
        if region.size == 0:
            return None
        return cls._area_thumbnail(region)

    @staticmethod
    def _gain_adjusted_difference(a, b):
        """
        Mean absolute difference between two mean-subtracted patches after removing up to ±15%
        multiplicative exposure / LED flicker (10% flicker drops 2.23 -> 0.47; a 1.3 px/frame
        6-frame slide stays ~10.1 because spatial shifts are orthogonal to scalar gain).
        """
        if a is None or b is None or a.shape != b.shape:
            return 0.0
        a_flat, b_flat = a.ravel(), b.ravel()
        denom = float(np.dot(a_flat, a_flat))
        if denom > 1e-6:
            alpha = float(np.clip(float(np.dot(a_flat, b_flat)) / denom, 0.85, 1.15))
            return float(np.abs(alpha * a - b).mean())
        return float(np.abs(a - b).mean())

    def _reset_settle_state(self, clear_roi=False):
        """Clear the active still streak and its anchors (also the locked interior ROI when `clear_roi`)."""
        self.stable_frames = 0
        self._clear_settled_corners()
        self.settle_anchor = None
        self._settle_anchor_samples = 0
        self._interior_anchor = None
        self._interior_anchor_samples = 0
        self._settle_hiccups = 0
        self._area_hiccups = 0
        self._area_anchor_samples = 0
        if clear_roi:
            self._sharpness_box = None
            self._sharpness_box_corners = None
            self._interior_prev = None
            self._pixel_still_streak = 0

    def _tolerate_missing_frame(self, frame):
        """
        True when a single missed detection frame during an active still streak looks like a
        detector hiccup (pixels inside the locked card ROI did not jump): holds stable_frames
        instead of wiping it to 0. Two misses in a row or a real disturbance always returns False.
        """
        if (self.missing_frames != 0 or self.stable_frames <= 0
                or getattr(self, '_settle_hiccups', 0) >= self.MAX_SETTLE_HICCUPS):
            return False
        box = getattr(self, '_sharpness_box', None)
        prev_patch = getattr(self, '_interior_prev', None)
        if box is None or prev_patch is None or box[2] > frame.shape[1] or box[3] > frame.shape[0]:
            return False
        patch = self._box_patch(frame, box)
        if patch is None or self._gain_adjusted_difference(patch, prev_patch) >= self.INTERIOR_PIXEL_STILL:
            return False
        self._settle_hiccups = getattr(self, '_settle_hiccups', 0) + 1
        return True

    def _is_card_settled(self, frame, points):
        """
        True if the card is still and in focus:
        - sharpness is measured on a locked inset interior ROI (so 1-px corner jitter cannot
          pull the white tray edge into the Laplacian or shift INTER_AREA's sampling grid),
          must be >= auto_capture.min_sharpness, and change < 20% frame to frame;
        - corners moved less than auto_capture.max_movement on average across the 4 corners
          (catching coherent slides and rotations) and < 2x that on any single corner (tolerating
          isolated 1-corner jitter), both frame to frame and against the 2-frame-averaged streak
          anchor; or, if the outline oscillates on a physically motionless card, fixed-coordinate
          interior pixels have stayed still for >= 2 consecutive frames with low drift.
        Sets `last_settle_outcome` to 'settled', 'hiccup' (1-frame minor glitch held without
        poisoning the reference), or 'reset'.
        """
        points = np.asarray(points, dtype=np.float32)
        card_size = float(np.linalg.norm(points[2] - points[0]))
        if card_size <= 0:
            self.last_settle_outcome = 'reset'
            return False

        box = getattr(self, '_sharpness_box', None)
        box_corners = getattr(self, '_sharpness_box_corners', None)
        box_reused = False
        if (box is not None and box_corners is not None
                and box[2] <= frame.shape[1] and box[3] <= frame.shape[0]
                and float(np.linalg.norm(points - box_corners, axis=1).max()) / card_size <= self.SHARPNESS_BOX_LOCK_SHIFT):
            box_reused = True
        else:
            box = self._inset_box(frame.shape, points)

        sharpness = self._box_sharpness(frame, box)
        if sharpness is None:
            self.last_settle_outcome = 'reset'
            return False

        self.card_in_focus = bool(sharpness >= Config.AUTO_CAPTURE_MIN_SHARPNESS)  # plain bool: sent as JSON
        thumbnail = self._card_thumbnail(frame, points)
        patch = self._box_patch(frame, box)
        prev_patch = getattr(self, '_interior_prev', None) if box_reused else None
        pixel_change = self._gain_adjusted_difference(patch, prev_patch) if (prev_patch is not None and patch is not None) else None

        previous_points, previous_sharpness = self.previous_card_points, self.previous_sharpness
        previous_thumbnail = self.previous_thumbnail
        # Always keep the latest thumbnail so _new_card_arrived sees genuine card swaps even after a hiccup
        self.previous_thumbnail = thumbnail
        if previous_points is None or previous_sharpness is None:
            self._sharpness_box = box
            self._sharpness_box_corners = points.copy()
            self.previous_card_points, self.previous_sharpness = points, sharpness
            self._interior_prev = patch
            self._pixel_still_streak = 0
            self.card_disturbed = True
            self.last_settle_outcome = 'reset'
            return False

        corner_steps = np.linalg.norm(points - previous_points, axis=1) / card_size
        movement = float(corner_steps.max())
        mean_movement = float(corner_steps.mean())
        # Drift since the still streak began: a sleeved card sliding slowly moves < 1% per frame,
        # passes the frame-to-frame test and used to be captured mid-slide (blurred, then captured
        # again once it stopped)
        if self.stable_frames == 0 or getattr(self, 'settle_anchor', None) is None:
            self.settle_anchor = points.copy()
            self._settle_anchor_samples = 1
            self._interior_anchor = patch
            self._interior_anchor_samples = 1 if patch is not None else 0
        anchor_steps = np.linalg.norm(points - self.settle_anchor, axis=1) / card_size
        drift = float(anchor_steps.max())
        mean_drift = float(anchor_steps.mean())

        interior_anchor = getattr(self, '_interior_anchor', None) if box_reused else None
        pixel_drift = (self._gain_adjusted_difference(patch, interior_anchor)
                       if (interior_anchor is not None and patch is not None) else None)

        sharpness_change = abs(sharpness - previous_sharpness) / max(previous_sharpness, 1e-6)
        image_change = self._thumbnail_difference(thumbnail, previous_thumbnail, smooth=True)

        # A drop (or a hand) makes the card jump or change far beyond camera noise
        # (measured on a card lying still: movement <= 0.4%, image change <= 0.07)
        self.card_disturbed = movement > 0.03 or image_change > self.IMAGE_CHANGE_LIMIT
        self.last_frame_change = (movement, image_change)
        self.settle_metrics = (movement, drift, sharpness_change, sharpness)

        pixels_still = (pixel_change is not None and pixel_change < self.INTERIOR_PIXEL_STILL
                        and (pixel_drift is None or pixel_drift < self.INTERIOR_PIXEL_DRIFT))
        self._pixel_still_streak = getattr(self, '_pixel_still_streak', 0) + 1 if pixels_still else 0

        limit = Config.AUTO_CAPTURE_MAX_MOVEMENT
        corners_still = (mean_movement < limit and movement < 2.0 * limit
                         and mean_drift < limit and drift < 2.0 * limit)
        # If the outline detector oscillates between two nearby edges on a physically motionless
        # card, sustained interior-pixel stillness (both frame-to-frame and zero drift from streak
        # start) lets the card finish settling without ever passing a sliding card or a real drop
        # (a real drop or card swap spikes pixel_change and resets _pixel_still_streak to 0)
        oscillation_override = (movement <= 0.03
                                and self._pixel_still_streak >= 2
                                and pixel_drift is not None and pixel_drift < self.INTERIOR_PIXEL_DRIFT)
        # Guard against slow slides that drag corners under `limit` on a large card: if interior
        # pixels drifted far past still-card noise, the card is physically sliding
        pixels_drifting = pixel_drift is not None and pixel_drift >= self.INTERIOR_PIXEL_DRIFT * 1.25
        settled = (sharpness_change < 0.2 and self.card_in_focus
                   and not pixels_drifting and (corners_still or oscillation_override))

        if settled:
            self._settle_hiccups = 0
            if not box_reused:
                self._sharpness_box = box
                self._sharpness_box_corners = points.copy()
                # Re-anchor interior pixels to the newly locked ROI so later frames never compare mismatched boxes
                self._interior_anchor = patch
                self._interior_anchor_samples = 1 if patch is not None else 0
            # Average the first two still frames into the anchor (cuts frame-0 jitter noise by sqrt(2)
            # without letting a slow slide drag the anchor along)
            if getattr(self, '_settle_anchor_samples', 1) == 1 and self.stable_frames >= 1:
                self.settle_anchor = 0.5 * (self.settle_anchor + points)
                self._settle_anchor_samples = 2
                if box_reused and interior_anchor is not None and patch is not None:
                    self._interior_anchor = 0.5 * (interior_anchor + patch)
                    self._interior_anchor_samples = 2
            self.previous_card_points, self.previous_sharpness = points, sharpness
            self._interior_prev = patch
            self.last_settle_outcome = 'settled'
            return True

        # Tolerate a single isolated minor glitch frame during an active still streak without
        # wiping stable_frames or poisoning previous_card_points / settle_anchor / _sharpness_box / _interior_prev
        minor_hiccup = (self.stable_frames > 0
                        and self.card_in_focus
                        and not self.card_disturbed
                        and not pixels_drifting
                        and getattr(self, '_settle_hiccups', 0) < self.MAX_SETTLE_HICCUPS
                        and (pixel_drift is None or pixel_drift < self.INTERIOR_PIXEL_DRIFT))
        if minor_hiccup:
            self._settle_hiccups = getattr(self, '_settle_hiccups', 0) + 1
            self.last_settle_outcome = 'hiccup'
            return False

        self._settle_hiccups = 0
        if not box_reused:
            self._sharpness_box = box
            self._sharpness_box_corners = points.copy()
        self.settle_anchor = points.copy()
        self._settle_anchor_samples = 1
        self._interior_anchor = patch
        self._interior_anchor_samples = 1 if patch is not None else 0
        self.previous_card_points, self.previous_sharpness = points, sharpness
        self._interior_prev = patch
        self.last_settle_outcome = 'reset'
        return False

    @staticmethod
    def _card_thumbnail(frame, points):
        """Tiny, brightness-normalized, perspective-corrected card image for comparisons"""
        card = warp_card(frame, points, out_h=180)
        gray = cv2.cvtColor(cv2.resize(card, (32, 45), interpolation=cv2.INTER_AREA), cv2.COLOR_RGB2GRAY).astype(np.float32)
        return (gray - gray.mean()) / (gray.std() + 1e-6)

    # What counts as "the picture of the card changed" (smoothed thumbnails, see _thumbnail_difference).
    # Measured 2026-10-15 on frames of the same card captured twice in a row against frames of
    # different cards (Pi 5, corner network): the same card differed up to 0.22 (it was 0.45
    # unsmoothed, from the outline's wobble alone), different cards 0.51 and more
    IMAGE_CHANGE_LIMIT = 0.35

    @staticmethod
    def _thumbnail_difference(a, b, smooth=False):
        """
        Mean difference between two card thumbnails (0 = identical). `smooth`: blurred first and
        normalised again - the outline of a still card wobbles by 1-1.5% of its size from frame to
        frame (the corner network), which shifts a detailed card's thumbnail by a fraction of a pixel
        and made one card "change" by 0.3-0.5 every frame, so it was captured again and again.
        Blurred, the same card differs by <= 0.22, a different one by >= 0.5.
        """
        if a is None or b is None or a.shape != b.shape:
            return 0.0
        if smooth:
            a, b = (cv2.GaussianBlur(x, (0, 0), 1.5) for x in (a, b))
            a, b = ((x - x.mean()) / (x.std() + 1e-6) for x in (a, b))
        return float(np.abs(a - b).mean())

    def _new_card_arrived(self, gap):
        """
        After a capture: has the next card been dropped onto the pile?
        - the card jumped or its image changed sharply (the drop itself, a hand), or
        - it reappears after a short gap in a different spot: a falling card usually
          can't be detected for a few frames, and a dropped card never lands exactly
          where the previous one lay (a detector hiccup leaves it within ~0.3%), or
        - the card on the pile looks different from the captured one.
        Identical copies are caught by the drop, not by their looks.
        gap: frames without a detection just before this one
        """
        self.new_card_gap_only = False
        if self.card_disturbed:
            return True
        if self._thumbnail_difference(self.previous_thumbnail, self.captured_thumbnail,
                                      smooth=True) > self.IMAGE_CHANGE_LIMIT:
            return True
        movement, _ = getattr(self, 'last_frame_change', (0.0, 0.0))
        if gap >= 1 and movement > 0.008:
            # Only this weak sign: the outline flickered and came back a little shifted. The
            # capture gate checks it doesn't settle as the very same image (see _outline_flicker)
            self.new_card_gap_only = True
            return True
        return False

    def _trace_waiting(self, detected):
        """
        Log file only: while auto scanning waits for a card to become ready for more than 2 s,
        say why once a second - not detected, or which stillness / sharpness test fails
        (limits: movement and drift Config.AUTO_CAPTURE_MAX_MOVEMENT, sharpness change 20%,
        sharpness min_sharpness)
        """
        waiting = (self.auto_capture_enabled and not self.awaiting_new_card and not self.card_under_review
                   and not self.capture_pending and not self._focus_moving()
                   and self.stable_frames < self.required_stable_frames)
        now = time.time()
        if not waiting:
            self.waiting_since = None
            return
        if getattr(self, 'waiting_since', None) is None:
            self.waiting_since, self.last_wait_log, self.wait_dumped = now, now, False
            return
        if now - self.waiting_since >= 2.0 and not self.wait_dumped:
            self.wait_dumped = True
            self._start_debug_dump('waiting')
        if now - self.waiting_since < 2.0 or now - self.last_wait_log < (1.0 if detected else 5.0):
            return
        self.last_wait_log = now
        if self._fixed_area_active():
            change, drift, sharpness = self.area_metrics
            logger.info(f"Waiting {now - self.waiting_since:.0f} s: fixed area not ready ({self.stable_frames}/{self.required_stable_frames}) - "
                        f"change {change:.1f} (still < {self.AREA_STILL}), drift {drift:.1f} (< {self.AREA_DRIFT}), "
                        f"sharpness {sharpness:.0f} (card >= {Config.AUTO_CAPTURE_MIN_SHARPNESS})")
            return
        if not detected:
            logger.info(f"Waiting {now - self.waiting_since:.0f} s: no card outline found")
            return
        movement, drift, change, sharpness = getattr(self, 'settle_metrics', (0, 0, 0, 0))
        logger.info(f"Waiting {now - self.waiting_since:.0f} s: card not ready ({self.stable_frames}/{self.required_stable_frames}) - "
                    f"movement {movement:.1%}, drift {drift:.1%}, sharpness change {change:.0%}, "
                    f"sharpness {sharpness:.0f} (min {Config.AUTO_CAPTURE_MIN_SHARPNESS})")

    def _record_debug_frame(self, frame):
        """Keep the frame (640 px wide, as the outline detector sees it); continue a dump"""
        small = self.current_small
        if small is None:
            small = cv2.resize(frame, (640, int(640 * frame.shape[0] / frame.shape[1])), interpolation=cv2.INTER_AREA)
        self.debug_frames.append((time.time(), small, self.stable_frames))
        if self.debug_dump:
            folder, remaining = self.debug_dump
            self._save_debug_frame(folder, self.debug_frames[-1])
            self.debug_dump = (folder, remaining - 1) if remaining > 1 else None

    def _start_debug_dump(self, reason, after=20, keep=30):
        """
        Save the buffered frames and the next `after` ones; keep the newest `keep` dumps of this
        reason. (Counted per reason: a run of captures writes one "new_card_soon_after_capture"
        each and used to push the rarer "waiting" ones out before anyone looked at them.)
        """
        if not self.debug_trace_enabled or self.debug_dump:
            return
        root = Config.DATA_DIR / 'debug_frames'
        folder = root / f"{time.strftime('%Y%m%d_%H%M%S')}_{reason}"
        try:
            folder.mkdir(parents=True, exist_ok=True)
            for item in list(self.debug_frames):
                self._save_debug_frame(folder, item)
            self.debug_dump = (folder, after)
            same_reason = sorted(p for p in root.iterdir() if p.is_dir() and p.name.endswith(f"_{reason}"))
            for old in same_reason[:-keep]:
                shutil.rmtree(old, ignore_errors=True)
            logger.info(f"Debug frames saved to {folder}")
        except OSError as e:
            logger.warning(f"Could not save debug frames: {e}")

    @staticmethod
    def _save_debug_frame(folder, item):
        stamp, small, stable = item
        cv2.imwrite(str(folder / f"{stamp:.3f}_s{stable}.jpg"), cv2.cvtColor(small, cv2.COLOR_RGB2BGR),
                    [cv2.IMWRITE_JPEG_QUALITY, 95])

    def _outline_flicker(self):
        """
        A "new card" seen only because the outline vanished for a frame and came back shifted
        (a hand approaching), which settled as the very image just captured: not a new card.
        In a 67-card lot a card was captured twice this way (thumbnail difference 0.02, while
        real copies of a card differed 0.07-0.50 and came with bigger signs).
        """
        same = getattr(self, 'new_card_gap_only', False) and \
            self._thumbnail_difference(self.previous_thumbnail, self.captured_thumbnail) < 0.05
        self.new_card_gap_only = False
        return same

    def _rebaseline_after_focus(self, focus_moving):
        """
        When the lens has finished moving (probe or sweep) and no drop was seen meanwhile, the
        card in view is still the captured one: take it as the new reference. After a probe a
        foil's glare and the outline can change enough to look like another card (a foil Part
        in Friendship was captured twice this way).
        """
        if getattr(self, 'was_focus_moving', False) and not focus_moving and self.awaiting_new_card \
                and not self.disturbed_during_focus:
            self.captured_thumbnail = self.previous_thumbnail
            # (in fixed-area mode only if the area still looks like the capture - a card that
            # landed unseen during the probe differs ~21 and must stay new)
            if self._area_difference(self.area_thumb, self.area_captured) <= self.AREA_DIFFERENT:
                self.area_captured = self.area_thumb
        self.was_focus_moving = focus_moving

    def _focus_moving(self):
        """A focus sweep or probe is running, or ended less than 0.6 s ago"""
        return self.focus_sweep_running or self.focus_probe_running or time.time() - self.last_focus_move < 0.6

    def _check_focus_drift(self):
        """
        With a locked focus, refocus automatically when a still card stays blurry for
        3 s (the pile grows towards the camera as cards are added).
        """
        if self.focus_locked_value is None or self.focus_sweep_running or self.focus_probe_running:
            return
        if self.camera_type != 'usb' or not self.focus_range:
            # A camera whose lens cannot be set here (a Pi camera, a webcam without the focus
            # control) can still have a locked position - inherited from the server's settings
            # of another camera. refocus() then refuses with a warning and notes no sweep, so
            # this ran again at once: one warning per frame, sent to the server too, for as long
            # as the card stayed blurry (53,730 lines in the server's log in one dark night)
            return
        movement, _ = getattr(self, 'last_frame_change', (1.0, 0.0))
        if self.card_in_focus or movement >= 0.01:
            self.out_of_focus_since = None
            return
        now = time.time()
        if self.out_of_focus_since is None:
            self.out_of_focus_since = now
        elif now - self.out_of_focus_since > 3.0 and now - self.last_focus_sweep > 15.0:
            self.refocus("card out of focus")

    def _clear_settled_corners(self):
        self.settled_corners = ()

    def _record_settled_corners(self, corners):
        limit = max(1, int(getattr(self, 'required_stable_frames', 5) or 5))
        prev = getattr(self, 'settled_corners', ())
        self.settled_corners = (prev + (np.asarray(corners, dtype=np.float32),))[-limit:]

    def _averaged_settled_corners(self, fallback):
        """Mean of corners collected during the current still streak (cuts CornerNet jitter ~2x)."""
        samples = getattr(self, 'settled_corners', ())
        if len(samples) >= 2:
            return np.mean(samples, axis=0).astype(np.float32)
        return fallback

    def notify_card_dropped(self):
        """Called when the card dropper confirms a card physically dropped onto the tray: unlocks
        auto-capture so the camera waits only for stillness/sharpness (also handles identical cards)."""
        self.disturbed_during_focus = False
        self.awaiting_new_card = False
        self.tracked_outline = None
        self._reset_settle_state(clear_roi=True)
        self.last_new_card = {'kind': 'dropper_sensor', 'at': time.time()}
        if self.auto_capture_enabled:
            self.log("Dropper confirmed card landed - waiting for card to settle")

    def _trigger_auto_capture(self):
        """Start an auto-capture (the callback takes the image and identifies the card)"""
        # Double-check auto_capture_enabled before triggering (avoid race condition)
        if self.auto_capture_enabled and self.auto_capture_callback:
            # The first card of a run: the lens is checked first. Nothing is marked as captured, so once the
            # check ends the same card settles again and is captured sharp
            if self._start_focus_check():
                return
            self.log(f"Auto-capturing card (stable={self.stable_frames}/{self.required_stable_frames})", level="info")
            self.last_auto_capture_time = time.time()
            self.card_under_review = True  # Set flag to prevent further auto-captures
            self._mark_captured()  # Next auto-capture needs a new card
            self.capture_pending = True  # Until the image is taken (app.announce_capture)
            threading.Thread(target=self.auto_capture_callback).start()

    # ------------------------------------------------------------------------
    # Fixed capture area
    # ------------------------------------------------------------------------

    # Mean difference of the area's 48x64 thumbnail (brightness removed), measured on recorded
    # sleeved piles: still card <= 2.4 frame to frame (<= 5.4 over 1 s with the light changing),
    # a hand's shadow <= 0.6, a card falling in 10-38 over several frames in a row, a different
    # card settled ~21. A sleeved card settling after its capture jumped 13 in a single frame -
    # so a drop needs AREA_DROP in 2 frames in a row.
    AREA_STILL = 3.0
    AREA_DRIFT = 4.0
    AREA_MINOR_SPIKE = 5.5
    AREA_DROP = 8.0
    AREA_DIFFERENT = 10.0

    ROTATIONS = {90: cv2.ROTATE_90_CLOCKWISE, 180: cv2.ROTATE_180, 270: cv2.ROTATE_90_COUNTERCLOCKWISE}

    def _software_crop(self):
        """
        The part of the picture to use (x1, y1, x2, y2 as fractions), for a camera that cannot read
        out part of its sensor: a USB camera sends the whole picture and the station cuts the
        crop from it. A Pi camera crops on its sensor (_open_pi_camera), so None for it.
        """
        crop = Config.CAMERA_CROP
        if getattr(self, 'camera_type', None) != 'usb' or not crop or len(crop) != 4:
            return None
        return tuple(float(v) for v in crop)

    def _crop_view(self, image):
        """The crop of a USB camera's picture (a copy), or the picture itself when there is none"""
        crop = self._software_crop()
        if crop is None or image is None:
            return image
        height, width = image.shape[:2]
        left, top = int(round(crop[0] * width)), int(round(crop[1] * height))
        right, bottom = int(round(crop[2] * width)), int(round(crop[3] * height))
        if right - left < 32 or bottom - top < 32:   # nothing usable left: the whole picture
            return image
        return image[top:bottom, left:right].copy()

    def _view(self, image):
        """What the scanner works on: the picture cropped (a USB camera), then turned"""
        return self._rotate(self._crop_view(image))

    def _rotate(self, image):
        code = self.ROTATIONS.get((self.rotation - self.camera_rotation) % 360)
        return image if code is None or image is None else cv2.rotate(image, code)

    def set_rotation(self, degrees):
        """
        Rotate the camera image (0/90/180/270 clockwise). Detection starts afresh; a fixed area
        drawn for the old orientation is switched off (it has to be drawn again).
        """
        degrees = int(degrees) % 360
        if degrees not in (0, 90, 180, 270):
            raise ValueError("Rotation must be 0, 90, 180 or 270")
        self.rotation = degrees
        self.settings.set('camera_rotation', degrees)
        if self.camera_type == 'picamera':
            self.reopen_camera = True  # it turns the image itself where it can
        with self.frame_lock:
            self.detected_card = None
            self.card_detected = False
        self.tracked_outline = self.previous_card_points = self.previous_sharpness = None
        self.smoothed_bbox = self.last_card_detection = None
        self._reset_settle_state(clear_roi=True)
        fixed_area_off = self.fixed_area_enabled
        if fixed_area_off:
            self.set_fixed_area(enabled=False)
        self.log(f"Camera image rotated {degrees}°")
        return fixed_area_off

    def _fixed_area_active(self):
        return self.fixed_area_enabled and self.fixed_area is not None and self.enable_detection

    def set_fixed_area(self, enabled=None, area=None):
        """Turn the fixed area on/off and/or set it (fractions of the frame); saved in settings"""
        if area is not None:
            self.fixed_area = [float(v) for v in area]
            self.settings.set('fixed_area', self.fixed_area)
        if enabled is not None:
            self.fixed_area_enabled = bool(enabled)
            self.settings.set('fixed_area_enabled', self.fixed_area_enabled)
        # Start the area's judgement afresh; a card already captured stays captured
        self.area_previous = self._area_last_raw = self.area_anchor = None
        self.area_captured = self.area_thumb if self.awaiting_new_card else None
        self._reset_settle_state(clear_roi=True)
        return {'enabled': self.fixed_area_enabled, 'area': self.fixed_area}

    def detected_area(self, margin=0.05):
        """The detected card's bounding box plus a margin, as fractions of the frame, or None"""
        with self.frame_lock:
            detected, frame = self.detected_card, self.current_frame
        if detected is None or frame is None:
            return None
        height, width = frame.shape[:2]
        x1, y1, x2, y2 = detected[1]
        dx, dy = (x2 - x1) * margin, (y2 - y1) * margin
        return [max(0.0, (x1 - dx) / width), max(0.0, (y1 - dy) / height),
                min(1.0, (x2 + dx) / width), min(1.0, (y2 + dy) / height)]

    @staticmethod
    def _area_thumbnail(region):
        gray = cv2.cvtColor(cv2.resize(region, (48, 64), interpolation=cv2.INTER_AREA), cv2.COLOR_RGB2GRAY).astype(np.float32)
        return gray - gray.mean()  # a uniform brightness change (e.g. a shadow) is not a change

    @staticmethod
    def _area_difference(a, b):
        return float(np.abs(a - b).mean()) if a is not None and b is not None else 0.0

    def _fixed_area_step(self, frame, raw, annotated):
        """
        One frame in fixed-area mode: a card is present when the area is sharp (an empty box
        measured ~30 against >= 250 for a card), still when its image hardly changes (frame to
        frame and since the still streak began - a sliding card drifts), and new after a
        capture when the area changed like a card falling in, or settled looking different.
        The photo is the area as drawn. The outline detector still runs: an outline inside the
        area gives the flat card for the ★/• foil check (get_detected_card).
        """
        height, width = frame.shape[:2]
        fx1, fy1, fx2, fy2 = self.fixed_area
        x1, y1 = int(fx1 * width), int(fy1 * height)
        x2, y2 = max(x1 + 8, int(fx2 * width)), max(y1 + 8, int(fy2 * height))
        region = frame[y1:y2, x1:x2]
        small = cv2.resize(region, (160, max(1, int(160 * region.shape[0] / region.shape[1]))), interpolation=cv2.INTER_AREA)
        sharpness = cv2.Laplacian(cv2.cvtColor(small, cv2.COLOR_RGB2GRAY), cv2.CV_64F).var()
        present = bool(sharpness >= Config.AUTO_CAPTURE_MIN_SHARPNESS)

        self.area_thumb = thumb = self._area_thumbnail(region)
        # Drop detection always compares against the actual previous frame (never held during a hiccup)
        last_raw = getattr(self, '_area_last_raw', self.area_previous)
        raw_change = self._area_difference(thumb, last_raw) if last_raw is not None else 0.0
        self._area_last_raw = thumb
        # Stillness & drift remove up to ±15% multiplicative exposure / LED flicker while keeping the 0-255 scale
        change = self._gain_adjusted_difference(thumb, self.area_previous) if self.area_previous is not None else 0.0
        if self.stable_frames == 0 or self.area_anchor is None:
            self.area_anchor = thumb
            self._area_anchor_samples = 1
        drift = self._gain_adjusted_difference(thumb, self.area_anchor)
        self.area_metrics = (change, drift, sharpness)

        focus_moving = self._focus_moving()
        settled = present and not focus_moving and change < self.AREA_STILL and drift < self.AREA_DRIFT
        if settled:
            self.stable_frames = min(self.stable_frames + 1, self.required_stable_frames)
            self._area_hiccups = 0
            if getattr(self, '_area_anchor_samples', 1) == 1 and self.stable_frames >= 2:
                self.area_anchor = 0.5 * (self.area_anchor + thumb)
                self._area_anchor_samples = 2
            self.area_previous = thumb
        elif (present and not focus_moving and self.stable_frames > 0
              and getattr(self, '_area_hiccups', 0) < self.MAX_SETTLE_HICCUPS
              and change < self.AREA_MINOR_SPIKE and drift < self.AREA_MINOR_SPIKE):
            # Single minor sensor-noise / flicker spike: hold streak without poisoning area_previous or area_anchor
            self._area_hiccups = getattr(self, '_area_hiccups', 0) + 1
        else:
            self.stable_frames = 0
            self._area_hiccups = 0
            self.area_anchor = thumb
            self._area_anchor_samples = 1
            self.area_previous = thumb

        self.area_big_changes = self.area_big_changes + 1 if raw_change > self.AREA_DROP else 0
        # A card falling in while a focus probe moves the lens (only slightly blurred): it counts
        # as new once the focus is done (and the probe's measurement is discarded)
        if focus_moving and not self.focus_sweep_running and self.area_big_changes >= 2:
            self.disturbed_during_focus = True
        self._rebaseline_after_focus(focus_moving)
        if self.awaiting_new_card and not self.require_drop_signal and not focus_moving and self.disturbed_during_focus:
            self.disturbed_during_focus = False
            self.awaiting_new_card = False
            self._reset_settle_state()
            self.last_new_card = {'kind': 'dropped_while_focusing', 'at': time.time()}
            if self.auto_capture_enabled:
                self.log("New card detected (dropped while focusing)")
        elif self.awaiting_new_card and not self.require_drop_signal and not focus_moving:
            different = self.area_captured is not None and \
                self._area_difference(thumb, self.area_captured) > self.AREA_DIFFERENT
            if self.area_big_changes >= 2 or (settled and different):
                self.awaiting_new_card = False
                self._reset_settle_state()
                # The fixed area's own measure - not the outline mode's jump / image change,
                # whose last values would otherwise be recorded here
                self.last_new_card = {'kind': 'area_change', 'area_change': round(float(raw_change), 2),
                                      'big_changes': int(self.area_big_changes),
                                      'differs_from_captured': bool(different), 'at': time.time()}
                if self.auto_capture_enabled:
                    self.log(f"New card detected (area change {raw_change:.1f})")

        # Outline inside the area -> flat, tight crop for the photo
        _, _, _, corners = self._detect_outline(
            frame, previous=self.tracked_outline if self.missing_frames <= 2 else None)
        if corners is not None:
            self.tracked_outline, self.missing_frames = corners, 0
            cx1, cy1 = corners.min(axis=0)
            cx2, cy2 = corners.max(axis=0)
            if cx1 < x1 - 0.03 * width or cy1 < y1 - 0.03 * height or cx2 > x2 + 0.03 * width or cy2 > y2 + 0.03 * height:
                corners = None  # an outline outside the area (e.g. the whole pile)
        else:
            self.missing_frames += 1
        if self.stable_frames > 0 and corners is not None:
            buf = getattr(self, 'settled_corners', ())
            if buf:
                diag = float(np.linalg.norm(corners[2] - corners[0]))
                if diag <= 0 or float(np.linalg.norm(corners - buf[-1], axis=1).max()) / diag > 0.03:
                    self._clear_settled_corners()
            self._record_settled_corners(corners)
        else:
            self._clear_settled_corners()
        capture_corners = self._averaged_settled_corners(corners) if corners is not None else None
        if self.stable_frames > 0 and capture_corners is not None:
            self.tracked_outline = capture_corners
        with self.frame_lock:
            self.card_detected = present
            self.card_in_focus = present
            self.detected_card = (frame, (x1, y1, x2, y2), capture_corners, raw) if present else None
            self.detected_card_name = "Card" if present else ""

        # Overlay: the area (the photo); the outline, used only for the foil check, isn't drawn
        if not present:
            color, label = (160, 160, 160), "Fixed area - no card"
        elif self.awaiting_new_card and self.auto_capture_enabled:
            color = (100, 200, 255)
            label = "Fixed area [Waiting for dropper]" if self.require_drop_signal else "Fixed area [Captured - drop next card]"
        elif self.stable_frames < self.required_stable_frames:
            color, label = (255, 165, 0), f"Fixed area [Stabilizing {self.stable_frames}/{self.required_stable_frames}]"
        else:
            color, label = (0, 255, 0), "Fixed area [Ready]"
        # A capture: the card (its outline when one was found inside the area, else the whole area)
        # washed green, fading out - as in outline mode
        if present:
            self._flash_capture(annotated, corners, (x1, y1, x2, y2))
        cv2.rectangle(annotated, (x1, y1), (x2, y2), color, 2)
        text_scale = max(0.7, width / 1280 * 0.7)
        cv2.putText(annotated, label, (x1, max(int(30 * text_scale), y1 - 10)),
                    cv2.FONT_HERSHEY_SIMPLEX, text_scale, color, max(2, int(2 * text_scale)))

        self._trace_waiting(detected=present)
        if (self.auto_capture_enabled and present and not self.card_under_review and not self.awaiting_new_card
                and not self.focus_sweep_running and not self.focus_probe_running
                and self.stable_frames >= self.required_stable_frames
                and settled  # this very frame is still: a held hiccup frame keeps the count but is never the photo
                and time.time() - self.last_auto_capture_time >= self.auto_capture_delay):
            self._trigger_auto_capture()

    def _mark_auto_card(self, annotated, corners, box, color):
        """
        A card the station found by its outline: no border - the card is tinted, see-through, in
        the colour of its state (orange settling, green ready, blue held), and at a capture washed
        a stronger green that fades down to the tint.
        """
        age = time.time() - self.capture_flash_at
        if 0 <= age < CAPTURE_FLASH_SECONDS:
            flash = CAPTURE_FLASH_ALPHA * (1 - age / CAPTURE_FLASH_SECONDS)
            if flash > AUTO_TINT_ALPHA:
                self._wash_card(annotated, corners, box, flash)
                return
        self._wash_card(annotated, corners, box, AUTO_TINT_ALPHA, color)

    def _flash_capture(self, annotated, corners, box):
        """The wash over a card just captured: strongest at the capture, gone after CAPTURE_FLASH_SECONDS"""
        age = time.time() - self.capture_flash_at
        if 0 <= age < CAPTURE_FLASH_SECONDS:
            self._wash_card(annotated, corners, box, CAPTURE_FLASH_ALPHA * (1 - age / CAPTURE_FLASH_SECONDS))

    @staticmethod
    def _wash_card(annotated, corners, box, alpha, color=(0, 255, 0)):
        """
        Blend a colour (green) over the card, see-through (alpha 0..1), in place on the live view's picture.
        Only the card's own rectangle of the frame is copied and blended: a whole frame would be
        a few megabytes per picture on a Pi.
        """
        height, width = annotated.shape[:2]
        x1, y1, x2, y2 = box
        x1, y1, x2, y2 = max(0, int(x1)), max(0, int(y1)), min(width, int(x2)), min(height, int(y2))
        if x2 <= x1 or y2 <= y1 or alpha <= 0:
            return
        region = annotated[y1:y2, x1:x2]
        wash = region.copy()
        if corners is not None:
            cv2.fillPoly(wash, [(np.asarray(corners) - [x1, y1]).astype(np.int32)], color)
        else:
            wash[:] = color  # the fixed area is a box
        cv2.addWeighted(wash, alpha, region, 1 - alpha, 0, region)

    def _mark_captured(self):
        """Remember the captured card; auto-capture waits for the next one"""
        self.area_captured = self.area_thumb
        self.awaiting_new_card = True
        self.capture_flash_at = time.time()
        self.captured_thumbnail = self.previous_thumbnail
        # A drop seen during an earlier focus move was this card's: when it was taken as new by
        # another sign ("Card gone"), the flag used to survive and made this very card "new"
        # right after its capture (Arwen captured twice, 2026-09-25; also 2026-09-24 19:09)
        self.disturbed_during_focus = False

    def detect_camera_type(self):
        """Auto-detect available camera"""
        camera_type = Config.CAMERA_TYPE.lower()
        
        if camera_type == 'usb':
            return 'usb'
        elif camera_type == 'picamera':
            return 'picamera'
        elif camera_type == 'auto':
            if self._test_usb_camera():
                return 'usb'
            elif self._test_picamera():
                return 'picamera'
            else:
                raise Exception(f"No camera found (USB camera {Config.USB_CAMERA_SOURCE} or a Pi camera)")
        else:
            raise Exception(f"Unknown camera type: {camera_type}")
    
    def _usb_camera_present(self):
        """False when the USB camera's device is missing (opening it would only make OpenCV complain)"""
        index = Config.USB_CAMERA_INDEX
        if index is None:
            return False  # named by its device path, and that path is not there: unplugged
        if not sys.platform.startswith('linux') or not isinstance(index, int):
            return True
        return os.path.exists(f'/dev/video{index}')

    def _test_usb_camera(self):
        """Test if USB camera is available"""
        if not self._usb_camera_present():
            return False
        try:
            cap = cv2.VideoCapture(Config.USB_CAMERA_INDEX)
            if cap.isOpened():
                ret, _ = cap.read()
                cap.release()
                return ret
            return False
        except:
            return False
    
    def _test_picamera(self):
        """Test if Picamera is available"""
        try:
            from picamera2 import Picamera2
            picam = Picamera2()
            picam.close()
            return True
        except:
            return False
    
    def initialize_camera(self):
        """
        Open the camera and start the capture thread. Without a camera the app still starts
        (the collection pages need none): the thread keeps looking for it.
        """
        self._open_camera()
        self.running = True
        self.capture_thread = threading.Thread(target=self._capture_frames, daemon=True)
        self.capture_thread.start()

    def _open_camera(self):
        """Open the configured camera. False, with camera_error set, when it is not available"""
        try:
            # Which /dev/videoN the configured camera is right now - looked up at every attempt:
            # a camera named by its device path has none while unplugged, and may come back
            # under another number
            Config.USB_CAMERA_INDEX = camera_index_or_none(Config.USB_CAMERA_SOURCE)
            self.camera_type = self.detect_camera_type()
            # The saved lens position, asked again for the camera that is being opened now
            # (the one before it may have had no use for it - see below)
            self.focus_locked_value = self.settings.get('focus_value')

            if self.camera_type == 'usb':
                self._initialize_usb_camera()
            elif self.camera_type == 'picamera':
                self._initialize_picamera()

            if self.camera_type != 'usb' or not self.focus_range:
                # A camera whose lens cannot be set from here (a Pi camera, a webcam without
                # the focus control) focuses by itself whatever was saved. A station that has
                # no focus position of its own is given the one in the server's shared
                # settings - some other camera's: taken over here, it made the page show
                # this camera as locked at a position it was never moved to.
                self.focus_locked_value = None

            self.failed_reads = 0
            self.camera_error = None
            self.log(f"Camera initialized successfully ({self.camera_type})", level="success")
            return True
        except Exception as e:
            self._close_camera()
            if self.camera_error is None:  # said once, not at every retry
                self.log(f"No camera: {e} - the scanner waits for it; the collection works without it",
                         level="warning")
            self.camera_error = str(e)
            return False

    def _close_camera(self):
        camera, self.camera = self.camera, None
        if camera is None:
            return
        try:
            if self.camera_type == 'usb':
                camera.release()
            elif self.camera_type == 'picamera':
                camera.stop()
                camera.close()
        except Exception as e:
            logger.debug(f"Closing the camera: {e}")

    def with_camera_released(self, action, timeout=30):
        """
        Run action() while this scanner has let go of the camera, and return what it returns.
        Only one program part can hold a camera at a time; the station's setup page uses this
        to take a picture of the whole sensor (no crop) from a Pi camera that is scanning.

        The camera belongs to the capture thread, so the work is handed to it: this method
        leaves a request, the capture thread closes the camera, runs the action, opens the
        camera again and signals that it is done. Whoever called waits for that signal.
        """
        request = {'action': action, 'done': threading.Event(), 'result': None, 'error': None}
        self.release_request = request
        if not request['done'].wait(timeout):
            self.release_request = None  # never picked up: the capture thread is not running
            raise TimeoutError("The camera was not released in time")
        if request['error'] is not None:
            raise request['error']
        return request['result']

    def _serve_release_request(self):
        """The capture thread's half of with_camera_released()"""
        request, self.release_request = self.release_request, None
        try:
            self._close_camera()
            request['result'] = request['action']()
        except Exception as e:  # handed back to the caller, which raises it there
            request['error'] = e
        finally:
            try:
                self._open_camera()  # scanning goes on, whatever the action did
            except Exception as e:
                logger.error(f"The camera could not be opened again: {e}")
            request['done'].set()

    def _read_failed(self, reason="The camera stopped sending images (unplugged?)"):
        """
        A frame could not be read. One can be a hiccup; CAMERA_LOST_AFTER in a row and the
        camera is closed and looked for again (instead of an error per frame in the log).
        """
        self.failed_reads += 1
        if self.failed_reads < CAMERA_LOST_AFTER:
            time.sleep(0.1)
            return
        self.log(f"{reason} - waiting for the camera to come back", level="warning")
        self._close_camera()
        with self.frame_lock:
            self.camera_error = reason
            self.current_frame = self.current_raw = self.annotated_frame = self.whole_frame = None
            self.card_detected = False
            self._reset_settle_state(clear_roi=True)

    def _wait_for_camera(self):
        """No camera: try to open it again every CAMERA_RETRY_SECONDS"""
        deadline = time.time() + CAMERA_RETRY_SECONDS
        while self.running and time.time() < deadline:
            time.sleep(0.1)
        if self.running:
            self._open_camera()

    def _initialize_usb_camera(self):
        """Initialize USB camera using OpenCV, setting high resolution and focus settings"""
        # CRITICAL: Use V4L2 backend directly instead of GStreamer
        # GStreamer has issues with format changes on Raspberry Pi
        if not self._usb_camera_present():
            missing = (Config.USB_CAMERA_SOURCE if Config.USB_CAMERA_INDEX is None
                       else f"/dev/video{Config.USB_CAMERA_INDEX}")
            raise Exception(f"USB camera is not connected ({missing} not found)")
        self.camera = cv2.VideoCapture(Config.USB_CAMERA_INDEX, cv2.CAP_V4L2)

        if not self.camera.isOpened():
            raise Exception(f"Failed to open USB camera at index {Config.USB_CAMERA_INDEX} "
                            f"(in use by another program?)")

        width = Config.CAMERA_RESOLUTION[0]
        height = Config.CAMERA_RESOLUTION[1]
        fps = Config.CAMERA_FPS

        # CRITICAL: Set MJPEG codec BEFORE setting resolution
        # USB cameras require MJPEG for high resolutions (2560x1440)
        # YUYV only supports up to 640x480
        self.camera.set(cv2.CAP_PROP_FOURCC, cv2.VideoWriter_fourcc('M', 'J', 'P', 'G'))

        self.camera.set(cv2.CAP_PROP_FRAME_WIDTH, width)
        self.camera.set(cv2.CAP_PROP_FRAME_HEIGHT, height)
        self.camera.set(cv2.CAP_PROP_FPS, fps)

        # CRITICAL: Reset camera to optimal settings on every startup
        # These settings persist in camera hardware across runs
        self._run_v4l2_command('-c', 'sharpness=50')  # Default sharpness
        self._run_v4l2_command('-c', 'zoom_absolute=100')  # Minimum zoom (widest field of view)

        self.focus_range = self._query_focus_range()
        if self.focus_locked_value is not None and self.focus_range \
                and not self.focus_range[0] <= int(self.focus_locked_value) <= self.focus_range[1]:
            # The server keeps one lens position per station, not per camera: after another
            # camera was plugged in, the saved one is that camera's. Setting it here (440 on a
            # lens that goes 0-15) is at best meaningless
            self.log(f"The saved focus lock ({self.focus_locked_value}) is outside this camera's focus range "
                     f"({self.focus_range[0]}-{self.focus_range[1]}): it is not applied", level="warning")
            self.focus_locked_value = None
        if self.focus_locked_value is not None and self.focus_range:
            self._set_manual_focus(self.focus_locked_value)
            focus = f"focus locked at {self.focus_locked_value}"
        else:
            self._run_v4l2_command('-c', 'focus_automatic_continuous=1')
            focus = "continuous autofocus"

        # Give camera time to initialize
        time.sleep(2)

        # Ask OpenCV for the camera's raw JPEG instead of decoded frames: live frames are
        # then decoded at half size (detection, preview) and full size only for captures
        self.raw_mjpeg = self.half_size_decode = False
        self.camera.set(cv2.CAP_PROP_CONVERT_RGB, 0)
        ret, raw = self.camera.read()
        if not ret:
            # Not the scanner's camera (another video device at this index), or it is busy
            raise Exception(f"USB camera at index {Config.USB_CAMERA_INDEX} opened but sends no images")
        self.log(f"Camera settings: sharpness=50, zoom=100, {focus}")
        self.log(f"Resolution: {width}x{height} @ {fps} FPS")
        if ret and raw is not None and raw.ndim == 2 and raw.size > 2 and bytes(raw.ravel()[:2]) == b'\xff\xd8':
            full = cv2.imdecode(raw.ravel(), cv2.IMREAD_COLOR)
            self.raw_mjpeg = full is not None
            self.half_size_decode = self.raw_mjpeg and full.shape[1] >= 1920
        if not self.raw_mjpeg:
            self.camera.set(cv2.CAP_PROP_CONVERT_RGB, 1)
        self.log("Frames: " + ("raw JPEG, live view decoded at half size" if self.half_size_decode
                               else "raw JPEG" if self.raw_mjpeg else "decoded by OpenCV"))

        self.log(f"USB camera initialized (index: {Config.USB_CAMERA_INDEX})")
    
    def _initialize_picamera(self):
        """
        Raspberry Pi camera module (Picamera2). The sensor runs at its full resolution and only
        camera.crop of it is read out, pixel for pixel (a wide lens sees far more than the box):
        the frames are then small enough for detection and are also what is captured. Without
        a crop the whole image is scaled to camera.resolution. Focus stays the camera's own
        continuous autofocus, measured inside the crop. The camera turns the image by 180°
        itself and delivers it in RGB order: turning and reordering each frame here cost 24 ms
        on a Pi 4, enough to miss every other frame.
        """
        from picamera2 import Picamera2
        from libcamera import Transform

        self.camera = Picamera2()
        sensor_width, sensor_height = self.camera.sensor_resolution
        if Config.CAMERA_CROP:
            x1, y1, x2, y2 = Config.CAMERA_CROP
            left, top = int(x1 * sensor_width) // 2 * 2, int(y1 * sensor_height) // 2 * 2
            width = max(64, int((x2 - x1) * sensor_width) // 2 * 2)
            height = max(64, int((y2 - y1) * sensor_height) // 2 * 2)
            size = (width, height)
        else:
            left, top, width, height = 0, 0, sensor_width, sensor_height
            size = Config.CAMERA_RESOLUTION
        self.camera_rotation = 180 if self.rotation == 180 else 0
        if self.camera_rotation:
            # The sensor reads out turned, and the crop is counted in what it reads out
            left, top = sensor_width - left - width, sensor_height - top - height
        settings = {"FrameRate": Config.CAMERA_FPS, "ScalerCrop": (left, top, width, height)}
        focus = "fixed focus"
        if "AfMode" in self.camera.camera_controls:
            from libcamera import controls
            settings.update({"AfMode": controls.AfModeEnum.Continuous, "AfRange": controls.AfRangeEnum.Full,
                             "AfSpeed": controls.AfSpeedEnum.Fast, "AfMetering": controls.AfMeteringEnum.Windows,
                             "AfWindows": [(left, top, width, height)]})
            focus = "continuous autofocus"

        # A second, small stream for the outline detector, at the size the detector works at:
        # 640 px on its longer side (object_detector: work_size), the other side as the
        # frame's shape asks - an even number, as the camera wants
        shrink = 640 / max(size)
        self.small_size = (int(round(size[0] * shrink / 2)) * 2, int(round(size[1] * shrink / 2)) * 2)
        config = self.camera.create_video_configuration(
            main={"size": size, "format": "BGR888"},  # libcamera's name for R, G, B in memory
            lores={"size": self.small_size, "format": "YUV420"},
            raw={"size": (sensor_width, sensor_height)},
            transform=Transform(hflip=True, vflip=True) if self.camera_rotation else Transform(),
            controls=settings, buffer_count=3,
        )
        self.camera.configure(config)
        self.camera.start()

        time.sleep(2)

        self.log(f"Resolution: {size[0]}x{size[1]} of the sensor's {sensor_width}x{sensor_height}"
                 + (f" (crop at {left},{top})" if Config.CAMERA_CROP else "") + f", {focus}")
        self.log("Picamera initialized")

    def wake(self, seconds=2.0):
        """Temporarily wake an idle capture loop (e.g. for a manual capture or setup snapshot)."""
        self._wake_until = max(getattr(self, '_wake_until', 0.0), time.time() + seconds)

    def wake_for_frame(self, timeout=0.5, seconds=2.0):
        """Wake the capture loop and wait briefly for one fresh decoded frame if currently idle."""
        was_idle = self._is_idle()
        self.wake(seconds)
        if not was_idle or not getattr(self, 'running', False) or getattr(self, 'camera_error', None):
            return
        start_id = getattr(self, 'frame_id', 0)
        deadline = time.monotonic() + timeout
        while getattr(self, 'running', False) and not getattr(self, 'camera_error', None) and getattr(self, 'frame_id', 0) == start_id and time.monotonic() < deadline:
            time.sleep(0.01)

    def _is_idle(self):
        """True when nobody is watching the preview and no scanning, capture or focus work needs frames."""
        return (
            not getattr(self, 'preview_wanted', True)
            and not getattr(self, 'auto_capture_enabled', False)
            and not getattr(self, 'focus_sweep_running', False)
            and not getattr(self, 'focus_probe_running', False)
            and not getattr(self, 'capture_pending', False)
            and getattr(self, 'current_frame', None) is not None
            and time.time() >= getattr(self, '_wake_until', 0.0)
        )

    def _capture_frames(self):
        """Continuously capture frames and perform object detection"""
        while self.running:
            if self.release_request:
                try:
                    self._serve_release_request()
                except Exception as e:  # nothing here may end the capture thread
                    logger.error(f"Serving a request for the camera failed: {e}")
            if self.reopen_camera:
                self.reopen_camera = False
                self._close_camera()
                self._open_camera()
            if self.camera_error:
                self._wait_for_camera()
                continue
            if self._is_idle():
                # Keep the USB camera drained/alive without decoding JPEGs or running CornerNet/OpenCV
                self.last_frame_time = None
                try:
                    if self.camera_type == 'usb':
                        t0 = time.monotonic()
                        if not self.camera.grab():
                            self._read_failed()
                            continue
                        self.failed_reads = 0
                        if time.monotonic() - t0 < 0.02:
                            time.sleep(0.05)  # avoid busy-spinning if grab() does not block
                    else:
                        time.sleep(0.1)
                except Exception as e:
                    self.log(f"Error draining idle camera frame: {e}", level="error")
                    time.sleep(0.1)
                continue
            try:
                raw = None
                if self.camera_type == 'usb' and self.raw_mjpeg:
                    # grab() takes every frame off the camera (so the next one is fresh, no
                    # stale buffered frames) without decoding; only CAMERA_FPS are decoded
                    if not self.camera.grab():
                        self._read_failed()
                        continue
                    self.failed_reads = 0
                    now = time.time()
                    if now < self.next_retrieve:
                        continue
                    # Keep a steady CAMERA_FPS schedule (e.g. 2 of every 3 frames of a 30 fps camera)
                    self.next_retrieve = max(self.next_retrieve + 1.0 / Config.CAMERA_FPS, now - 1.0 / Config.CAMERA_FPS)
                    ret, raw = self.camera.retrieve()
                    if not ret or raw is None:
                        continue
                    raw = raw.ravel()
                    frame = cv2.imdecode(raw, cv2.IMREAD_REDUCED_COLOR_2 if self.half_size_decode else cv2.IMREAD_COLOR)
                    if frame is None:
                        continue  # corrupt JPEG from the camera
                    frame = cv2.cvtColor(frame, cv2.COLOR_BGR2RGB)

                elif self.camera_type == 'usb':
                    ret, frame = self.camera.read()
                    if not ret:
                        self._read_failed()
                        continue
                    self.failed_reads = 0
                    frame = cv2.cvtColor(frame, cv2.COLOR_BGR2RGB)

                elif self.camera_type == 'picamera':
                    try:
                        request = self.camera.capture_request()
                        try:
                            frame, small = request.make_array('main'), request.make_array('lores')
                        finally:
                            request.release()
                    except Exception as e:
                        self._read_failed(f"The camera stopped sending images ({e})")
                        continue
                    self.failed_reads = 0
                    if len(frame.shape) == 3 and frame.shape[2] == 4:
                        frame = cv2.cvtColor(frame, cv2.COLOR_RGBA2RGB)
                    # Planes of padded rows; OpenCV's "BGR" is R, G, B for this camera's order
                    width, height = self.small_size
                    small = cv2.cvtColor(small, cv2.COLOR_YUV420p2BGR)[:height, :width]

                whole = frame  # as the camera sent it
                frame = self._view(frame)
                self.current_small = self._rotate(small) if self.camera_type == 'picamera' else None
                self._frame_processed()
                annotated = frame.copy()

                # Track which detection to display (current or cached)
                display_bbox = None
                display_corners = None
                is_cached_detection = False

                if self._fixed_area_active():
                    self._fixed_area_step(frame, raw, annotated)

                elif not self.enable_detection:
                    # Detection is disabled - clear all detection state
                    self.last_card_detection = None
                    self._reset_settle_state(clear_roi=True)
                    with self.frame_lock:
                        self.detected_card = None
                        self.detected_card_name = ""
                        self.card_detected = False

                elif self.enable_detection:
                    # Run detection on raw frame for better performance
                    # Follow the card of the previous frame (or of the last one, across a detector
                    # hiccup of up to 2 frames)
                    bounding_box, card_name, confidence, corners = self._detect_outline(
                        frame,
                        previous=self.tracked_outline if self.missing_frames <= 2 else None
                    )
                    self.tracked_outline = corners if bounding_box else self.tracked_outline

                    if bounding_box:
                        gap = self.missing_frames  # frames without a card just before this one
                        self.missing_frames = 0
                        # Measure movement on the raw detection, before smoothing
                        raw_points = corners

                        # Apply smoothing to eliminate flicker
                        smoothed_box = self.smooth_bounding_box(bounding_box)

                        # Use smoothed bounding box for all subsequent operations
                        if smoothed_box:
                            bounding_box = smoothed_box
                            x1, y1, x2, y2 = bounding_box
                            width = x2 - x1
                            height = y2 - y1

                            # Store this as a valid card detection
                            self.last_card_detection = {
                                'bbox': bounding_box,
                                'corners': corners,
                                'name': card_name,
                                'confidence': confidence,
                                'time': time.time(),
                                'frame': frame,
                                'raw': raw
                            }
                            display_bbox = bounding_box
                            display_corners = corners

                            # Card is detected - reset lost frames counter
                            self.frames_since_card_lost = 0

                            # Count frames where the card is still and in focus (holding the streak across
                            # a single minor glitch frame instead of wiping it to 0)
                            if self._is_card_settled(frame, raw_points):
                                self.stable_frames = min(self.stable_frames + 1, self.required_stable_frames)
                                self._record_settled_corners(raw_points)
                            elif getattr(self, 'last_settle_outcome', 'reset') != 'hiccup':
                                self._reset_settle_state()
                            self._trace_waiting(detected=True)

                            self._check_focus_drift()

                            # While the lens moves, the blur can hide the card for a few frames and
                            # shift its outline (a probe once looked like a 1.9% jump and caused a
                            # second capture of the same card): no new-card rules until 0.6 s after.
                            # A real drop then is still seen by its big jump - the card counts as new
                            # once the focus is done (and spoils a probe's measurement)
                            focus_moving = self._focus_moving()
                            self._rebaseline_after_focus(focus_moving)
                            movement, _ = getattr(self, 'last_frame_change', (0.0, 0.0))
                            if focus_moving and not self.focus_sweep_running and movement > 0.03:
                                self.disturbed_during_focus = True
                            if self.awaiting_new_card and not self.require_drop_signal and not focus_moving and self.disturbed_during_focus:
                                self.disturbed_during_focus = False
                                self.awaiting_new_card = False
                                self.tracked_outline = None
                                self._reset_settle_state(clear_roi=True)
                                self.last_new_card = {'kind': 'dropped_while_focusing', 'at': time.time()}
                                if self.auto_capture_enabled:
                                    self.log("New card detected (dropped while focusing)")
                            elif self.awaiting_new_card and not self.require_drop_signal and not focus_moving and self._new_card_arrived(gap):
                                self.awaiting_new_card = False
                                self._reset_settle_state(clear_roi=True)  # the new card must settle first
                                jump, change = getattr(self, 'last_frame_change', (0.0, 0.0))
                                self.last_new_card = {'kind': 'jump_or_image_change', 'jump': round(float(jump), 4),
                                                      'image_change': round(float(change), 3), 'at': time.time()}
                                # Find the new card afresh: following the old outline could latch
                                # onto edges of the new card that happen to lie where the old one's
                                # were (a foil's inner frame - the photo then cut off its set line)
                                self.tracked_outline = None
                                if self.auto_capture_enabled:
                                    movement, image_change = getattr(self, 'last_frame_change', (0, 0))
                                    self.log(f"New card detected (jump {movement:.1%}, image change {image_change:.2f})")
                                    if time.time() - self.last_auto_capture_time < 2.0:
                                        self._start_debug_dump('new_card_soon_after_capture')
                            # Keep the card for capture (averaged over the still streak when settled),
                            # and feed the steady averaged outline back to CornerNet while still so
                            # its Stage-2 crop window doesn't amplify single-frame jitter
                            capture_corners = self._averaged_settled_corners(corners)
                            if self.stable_frames > 0 and self.tracked_outline is not None:
                                self.tracked_outline = capture_corners
                            display_corners = capture_corners
                            self.last_card_detection['corners'] = capture_corners
                            if display_bbox:
                                with self.frame_lock:
                                    self.detected_card = (frame, display_bbox, capture_corners, raw)
                                    self.detected_card_name = card_name
                                    self.card_detected = True
                            else:
                                with self.frame_lock:
                                    self.detected_card = None
                                    self.detected_card_name = ""
                                    self.card_detected = False
                    else:
                        # No current detection - signal to smoothing algorithm
                        self.smooth_bounding_box(None)

                        # A single missed outline frame on an undisturbed still card is held (not
                        # counted, and never captured via cached detection); any real disturbance
                        # or 2+ misses in a row wipes the streak from scratch
                        if not self._tolerate_missing_frame(frame):
                            self._reset_settle_state(clear_roi=(self.missing_frames >= 1))

                        self._trace_waiting(detected=False)

                        # Card gone for more than a detector hiccup: treat as a change of card
                        # (not while the lens moves - the blur can hide the card)
                        self.missing_frames = 0 if self._focus_moving() else self.missing_frames + 1
                        if self.awaiting_new_card and not self.require_drop_signal and self.missing_frames >= self._frames(self.missing_frames_for_new_card):
                            self.awaiting_new_card = False
                            self.last_new_card = {'kind': 'card_gone', 'at': time.time()}
                            if self.auto_capture_enabled:
                                self.log("Card gone - ready for the next card")
                                # A foil Gwen Stacy vanished right after its capture and came back
                                # as "new" (2026-09-25): keep the frames of such cases (debug trace)
                                if time.time() - self.last_auto_capture_time < 2.0:
                                    self._start_debug_dump('card_gone_soon_after_capture')

                        # Check if we have a recent cached card detection
                        if self.last_card_detection:
                            time_since_detection = time.time() - self.last_card_detection['time']
                            if time_since_detection < self.card_display_duration:
                                # Show cached card detection
                                display_bbox = self.last_card_detection['bbox']
                                display_corners = self.last_card_detection['corners']
                                bounding_box = display_bbox
                                card_name = self.last_card_detection['name']
                                confidence = self.last_card_detection['confidence']
                                is_cached_detection = True

                                # Make the cached card available for capture
                                with self.frame_lock:
                                    self.detected_card = (self.last_card_detection['frame'], display_bbox, display_corners,
                                                          self.last_card_detection['raw'])
                                    self.detected_card_name = card_name
                                    self.card_detected = True

                                # Don't increment lost frames counter yet - we're showing cached detection
                            else:
                                # Cache expired, clear it
                                self.last_card_detection = None
                                self.frames_since_card_lost += 1
                        else:
                            # No cached detection available
                            self.frames_since_card_lost += 1

                        # Reset smoothed bounding box after losing card for several frames
                        if not display_bbox and self.frames_since_card_lost > 10:
                            self.smoothed_bbox = None

                        # Update detection state
                        if not display_bbox:
                            with self.frame_lock:
                                self.detected_card = None
                                self.detected_card_name = ""
                                self.card_detected = False

                    # Draw the detection box (current or cached)
                    if display_bbox:
                        x1, y1, x2, y2 = display_bbox

                        # Change box color based on stability
                        if is_cached_detection:
                            box_color = (100, 200, 255)  # Light blue for cached detection
                        elif self.stable_frames >= self.required_stable_frames:
                            box_color = (0, 255, 0)  # Green when stable
                        else:
                            box_color = (255, 165, 0)  # Orange when stabilizing

                        # A card found by itself has no border: it is tinted in its state's colour,
                        # and washed green, stronger, for a moment at a capture. (The fixed area keeps
                        # its rectangle: that is the area that was drawn)
                        self._mark_auto_card(annotated, display_corners, (x1, y1, x2, y2), box_color)

                        # Create label
                        label = f"{card_name} ({confidence:.2f})"
                        if is_cached_detection:
                            time_remaining = self.card_display_duration - (time.time() - self.last_card_detection['time'])
                            label += f" [HOLD {time_remaining:.1f}s]"
                        elif self.awaiting_new_card and self.auto_capture_enabled:
                            label += " [Waiting for dropper]" if self.require_drop_signal else " [Captured - drop next card]"
                        elif not self.card_in_focus:
                            label += " [Focusing]"
                        elif self.stable_frames < self.required_stable_frames:
                            label += f" [Stabilizing {self.stable_frames}/{self.required_stable_frames}]"
                        else:
                            label += " [Ready]"

                        # Scale the label with the frame so it stays readable in the (downscaled) stream
                        text_scale = max(0.7, frame.shape[1] / 1280 * 0.7)
                        cv2.putText(annotated, label, (x1, max(int(30 * text_scale), y1 - 10)),
                                    cv2.FONT_HERSHEY_SIMPLEX, text_scale, box_color, max(2, int(2 * text_scale)))

                        # Auto-capture logic: Trigger when card-sized object is stable and ready
                        # Re-check auto_capture_enabled right before triggering to avoid race conditions
                        if (self.enable_detection and  # Detection must be enabled
                            self.auto_capture_enabled and
                            not is_cached_detection and  # Only auto-capture current detections, not cached ones
                            not self.card_under_review and  # Don't auto-capture if card is being reviewed
                            not self.awaiting_new_card and  # Still the card from the last capture
                            not focus_moving and  # Frames are blurry while the lens moves or settles
                            self.stable_frames >= self.required_stable_frames and
                            # this very frame passed the settle test: a held 'hiccup' frame keeps the count, never takes the photo
                            getattr(self, 'last_settle_outcome', 'settled') == 'settled'):

                            # Check if enough time has passed since last auto-capture
                            time_since_last_capture = time.time() - self.last_auto_capture_time

                            # Debug logging for timing
                            if time_since_last_capture < self.auto_capture_delay:
                                # Only log occasionally to avoid spam (every 20 frames = ~1 second at 20 FPS)
                                if self.stable_frames % 20 == 0:
                                    remaining = self.auto_capture_delay - time_since_last_capture
                                    self.log(f"Auto-capture ready, waiting for cooldown: {remaining:.1f}s remaining", level="info")

                            if time_since_last_capture >= self.auto_capture_delay and not self.require_drop_signal and self._outline_flicker():
                                self.awaiting_new_card = True
                                self.log("Same card as the last capture (its outline flickered) - not captured again")
                            elif time_since_last_capture >= self.auto_capture_delay:
                                self._trigger_auto_capture()

                if self.debug_trace_enabled:
                    self._record_debug_frame(frame)

                with self.frame_lock:
                    self.current_frame = frame
                    self.current_raw = raw
                    self.whole_frame = whole
                    self.annotated_frame = annotated
                    self.frame_id += 1

                if raw is None and self.camera_type != 'picamera':  # grab() / capture_array() already pace
                    time.sleep(1.0 / Config.CAMERA_FPS)
            except Exception as e:
                self.log(f"Error capturing frame: {e}", level="error")
                time.sleep(0.1)
    
    def get_full_frame(self):
        """Current frame at full camera resolution (RGB) - for captures"""
        with self.frame_lock:
            frame, raw = self.current_frame, self.current_raw
        if raw is not None and self.half_size_decode:
            return self._view(cv2.cvtColor(cv2.imdecode(raw, cv2.IMREAD_COLOR), cv2.COLOR_BGR2RGB))
        return None if frame is None else frame.copy()

    def get_whole_picture(self):
        """
        The camera's whole picture, as it sends it: not cropped, not rotated (RGB, the half-size
        live frame when frames are decoded at half size) - for the setup page to draw a crop on.
        """
        self.wake_for_frame(timeout=0.4)
        with self.frame_lock:
            whole = self.whole_frame
        return None if whole is None else whole.copy()

    def get_stream_jpeg(self, max_height=720):
        """
        (frame_id, JPEG bytes) of the annotated live view. Each frame is encoded once, no
        matter how many browser tabs are watching; callers skip ids they already sent.
        """
        with self.frame_lock:
            frame_id, annotated, card_detected = self.frame_id, self.annotated_frame, self.card_detected
            cached_id, cached_jpeg = self._stream_cache
        if annotated is None:
            return -1, None
        if cached_id == frame_id:
            return frame_id, cached_jpeg
        if annotated.shape[0] > max_height:
            width = int(annotated.shape[1] * max_height / annotated.shape[0])
            annotated = cv2.resize(annotated, (width, max_height), interpolation=cv2.INTER_AREA)
        # Higher quality while a card is in view
        ok, buffer = cv2.imencode('.jpg', cv2.cvtColor(annotated, cv2.COLOR_RGB2BGR),
                                  [int(cv2.IMWRITE_JPEG_QUALITY), 75 if card_detected else 65])
        jpeg = buffer.tobytes() if ok else None
        with self.frame_lock:
            self._stream_cache = (frame_id, jpeg)
        return frame_id, jpeg
    
    def _refine_capture_corners(self, frame, corners):
        """Run one Stage-2 CornerNet pass on the full-resolution frame when live detection ran downscaled."""
        detector = getattr(self, 'object_detector', None)
        neural = getattr(detector, 'neural', None)
        if neural is None or not hasattr(neural, 'refine_corners'):
            return corners
        try:
            refined, score = neural.refine_corners(frame, corners)
        except Exception as e:
            logger.debug(f"Full-resolution corner refinement skipped ({e})")
            return corners
        if score < NEURAL_MIN_SCORE or not _plausible_neural(refined, frame.shape, detector.allow_landscape):
            return corners
        diag = float(np.linalg.norm(corners[2] - corners[0]))
        if diag <= 0 or float(np.linalg.norm(refined - corners, axis=1).max()) / diag > CAPTURE_REFINE_MAX_SHIFT:
            return corners
        return refined

    def get_detected_card(self, snapshot=None):
        """
        Get the currently detected card image

        snapshot: a dict the frame this card was cut from is put into (see _frame_snapshot),
        taken from the same detection as the card, not from a later one

        Returns:
            tuple: (image, card_name, foil_image) - foil_image is the perspective-corrected card
            from outline detection, where the ★/• corner is at a known position (None without an
            outline); (None, "", None) if no card. In fixed area mode the image is always the
            area as drawn (an outline can cut the card - a holo streak once passed for its top
            edge); the outline only serves the foil check.
        """
        with self.frame_lock:
            detected, card_name = self.detected_card, self.detected_card_name
        if detected is None:
            return None, "", None

        # Frames are never modified after capture, so cropping outside the lock is safe
        frame, bbox, corners, raw = detected
        upscaled = False
        if raw is not None and self.half_size_decode:
            # Detection ran on the half-size frame: cut the card from the full-size image
            full = self._view(cv2.cvtColor(cv2.imdecode(raw, cv2.IMREAD_COLOR), cv2.COLOR_BGR2RGB))
            scale_x, scale_y = full.shape[1] / frame.shape[1], full.shape[0] / frame.shape[0]
            frame = full
            if corners is not None:
                corners = corners * np.array([scale_x, scale_y], dtype=np.float32)
            bbox = (int(bbox[0] * scale_x), int(bbox[1] * scale_y), int(bbox[2] * scale_x), int(bbox[3] * scale_y))
            upscaled = True
        elif getattr(self, 'current_small', None) is not None and corners is not None:
            upscaled = True
        if upscaled and corners is not None:
            corners = self._refine_capture_corners(frame, corners)
        if snapshot is not None:
            snapshot.update(self._frame_snapshot(frame, raw, corners))
        warped = warp_card(frame, corners) if corners is not None else None
        if warped is not None and not self._fixed_area_active():
            return warped, card_name, warped
        x1, y1, x2, y2 = bbox
        return frame[y1:y2, x1:x2].copy(), card_name, warped
    
    def _frame_snapshot(self, frame, raw, corners):
        """
        The whole camera frame a capture was cut from and the outline found in it, for training
        data later (the capture itself is the warped card: no frame, no outline). The frame is
        the camera's own JPEG when it is not rotated (no second encoding), else encoded here.
        corners are in the pixels of this frame - at full size, not the half-size detection's.
        """
        height, width = frame.shape[:2]
        jpeg = None
        if raw is not None and self.ROTATIONS.get((self.rotation - self.camera_rotation) % 360) is None \
                and self._software_crop() is None:   # a crop: the stored frame is the cropped one
            jpeg = np.asarray(raw, dtype=np.uint8).tobytes()
        else:
            ok, buffer = cv2.imencode('.jpg', cv2.cvtColor(frame, cv2.COLOR_RGB2BGR), [cv2.IMWRITE_JPEG_QUALITY, 92])
            jpeg = buffer.tobytes() if ok else None
        return {'jpeg': jpeg, 'width': int(width), 'height': int(height),
                'corners': None if corners is None else [[round(float(x), 1), round(float(y), 1)] for x, y in corners]}

    def is_card_detected(self):
        """Check if a card is currently detected"""
        with self.frame_lock:
            return self.card_detected

    def get_detection_status(self):
        """Get detailed detection status for enhanced UI feedback"""
        with self.frame_lock:
            return {
                'detected': self.card_detected,
                'stable_frames': self.stable_frames,
                'required_frames': self.required_stable_frames,
                'is_stable': self.stable_frames >= self.required_stable_frames,
                'awaiting_new_card': self.awaiting_new_card and self.auto_capture_enabled,
                'in_focus': self.card_in_focus,
                'focusing': self.focus_sweep_running,
                'capturing': self.capture_pending,
                'camera_error': self.camera_error
            }

    def capture_card_image_only(self, card_number, settle=0.3):
        """
        Capture and save a card image WITHOUT AI processing.
        settle: wait before taking the image - auto-captures pass 0 (the card has already been
            still for stability_frames)
        Returns: (image_path, card_image_rgb, foil_image) or (None, None, None) on failure
        """
        self.log(f"Capturing card #{card_number}...")
        if settle:
            time.sleep(settle)  # Let the image steady (manual captures)

        # With debug trace on, the frame and outline behind the capture are kept (training data)
        snapshot = {} if self.debug_trace_enabled else None
        self.last_capture_frame = None
        decision = {'stable_frames': self.stable_frames, 'required_stable_frames': self.required_stable_frames}
        card_image, card_name, foil_image = self.get_detected_card(snapshot)
        self._mark_captured()  # don't auto-capture this card again
        if card_image is not None:
            self._count_capture()

        if card_image is None:
            # No card detected - capture full frame
            self.log("No card detected, capturing full frame", level="info")
            frame = self.get_full_frame()
            if frame is None:
                self.log("Failed to capture frame", level="error")
                return None, None, None
            if snapshot is not None:
                snapshot.update(self._frame_snapshot(frame, None, None))
            card_image = frame
        else:
            self.log(f"Using detected card crop ({card_image.shape[1]}x{card_image.shape[0]}px)", level="info")

        # Save image
        timestamp = int(time.time())
        Config.STATION_CAPTURES_DIR.mkdir(parents=True, exist_ok=True)
        image_path = Config.STATION_CAPTURES_DIR / f"card_{card_number}_{timestamp}.jpg"

        card_bgr = cv2.cvtColor(card_image, cv2.COLOR_RGB2BGR)
        # imwrite answers False (it does not raise) when the disk is full or read-only: the capture
        # is then not made - no "Card captured", no beep, no upload of a file that is not there
        if not cv2.imwrite(str(image_path), card_bgr):
            self.log(f"The capture could not be saved to {image_path} (disk full or read-only?)", level="error")
            self.last_capture_frame = None
            return None, None, None

        self.log(f"Card captured: {image_path.name}")
        now = time.time()
        if snapshot and snapshot.get('jpeg'):
            trigger = dict(self.last_new_card) if self.last_new_card else None
            if trigger:
                trigger['seconds_before'] = round(now - trigger.pop('at'), 2)
            self.last_capture_frame = {'jpeg': snapshot['jpeg'], 'meta': {
                'taken': time.strftime('%Y-%m-%d %H:%M:%S'),
                'frame_width': snapshot['width'], 'frame_height': snapshot['height'],
                'corners': snapshot['corners'],  # None: no outline (the capture is the whole frame)
                'card_size': [int(card_image.shape[1]), int(card_image.shape[0])],
                'rotation': self.rotation, 'camera_rotation': self.camera_rotation,
                'fixed_area': bool(self._fixed_area_active()), **decision,
                'new_card': trigger,  # what made this card count as new (jump / image change ...)
                'seconds_since_previous_capture':
                    None if self._previous_capture_at is None else round(now - self._previous_capture_at, 2)}}
        self._previous_capture_at = now
        return image_path, card_image, foil_image

    _v4l2_missing_logged = False

    def _v4l2_ctl(self):
        """
        Path of v4l2-ctl, or None: the camera then works with the settings it has - no focus
        lock, sweeps or refocus (focus_range stays None). Said once, not per command.
        """
        program = tool('v4l2-ctl')
        if not program and not self._v4l2_missing_logged:
            self._v4l2_missing_logged = True
            self.log("v4l2-ctl not found (package v4l-utils): the camera's focus and other "
                     "controls cannot be set", level="warning")
        return program

    def _run_v4l2_command(self, *args):
        """Run a v4l2-ctl command"""
        program = self._v4l2_ctl()
        if not program:
            return False
        writes_focus = 'focus_absolute' in ' '.join(args)
        if writes_focus and getattr(self, 'focus_writes_blocked', False):
            return False  # this camera resets when its focus is set: see _focus_reset_the_camera
        # Its name is read before the write: a camera that resets is gone from /sys a moment later
        identity = self._camera_identity() if writes_focus else None
        try:
            video_device = f'/dev/video{Config.USB_CAMERA_INDEX}'
            cmd = [program, '-d', video_device] + list(args)
            result = subprocess.run(cmd, capture_output=True, text=True, timeout=2)
            if result.returncode != 0:
                self.log(f"v4l2-ctl error: {result.stderr}", level="warning")
                if writes_focus and 'Protocol error' in (result.stderr or ''):
                    self._focus_reset_the_camera(identity)
                return False
            return True
        except subprocess.TimeoutExpired:
            self.log("v4l2-ctl command timed out", level="warning")
            return False
        except Exception as e:
            self.log(f"v4l2-ctl command failed: {e}", level="warning")
            return False

    # ------------------------------------------------------------------------
    # A camera whose focus control crashes it
    # ------------------------------------------------------------------------
    # Some cheap webcams list a focus control (the LX-260325-A "USB 2.0 Camera": 0-15) and
    # reset themselves - a USB disconnect, a new device number a second later - whenever the
    # lens position is written ("Protocol error" from v4l2-ctl, uvcvideo: "Failed to query
    # (SET_CUR) UVC control 6"). Every start, focus lock or refocus then took the camera down
    # again. The first such answer is remembered for that camera (its USB ids and name, in
    # data/camera_quirks.json, kept across restarts); from then on it is treated as a camera
    # without a focus control: continuous autofocus, no lock, no sweeps.

    def _camera_identity(self):
        """A stable name for the USB camera in use (vendor:product and name, read from /sys), or None"""
        try:
            node = Path(f'/sys/class/video4linux/video{Config.USB_CAMERA_INDEX}')
            usb = (node / 'device').resolve().parent
            return f"{(usb / 'idVendor').read_text().strip()}:{(usb / 'idProduct').read_text().strip()} " \
                   f"{(node / 'name').read_text().strip()}"
        except (OSError, ValueError):
            return None

    @staticmethod
    def _quirks():
        try:
            return json.loads((Config.DATA_DIR / 'camera_quirks.json').read_text())
        except (OSError, ValueError):
            return {}

    def _focus_is_unsafe(self):
        identity = self._camera_identity()
        return bool(identity and identity in self._quirks().get('focus_resets_camera', {}))

    def _focus_reset_the_camera(self, identity=None):
        """The camera answered a lens position with a USB error: remember it, and stop moving its lens.
        identity: its name, read before the write (it may have left /sys by now)"""
        self.focus_writes_blocked = True
        self.focus_range = None
        self.focus_locked_value = None
        identity = identity or self._camera_identity()
        self.log(f"This camera ({identity or 'unknown'}) resets itself when its focus is set: its focus control "
                 "is not used from now on (continuous autofocus, no lock or sweeps)", level="warning")
        if not identity:
            return
        try:
            quirks = self._quirks()
            quirks.setdefault('focus_resets_camera', {})[identity] = time.strftime('%Y-%m-%d %H:%M:%S')
            Config.DATA_DIR.mkdir(parents=True, exist_ok=True)
            file = Config.DATA_DIR / 'camera_quirks.json'
            temporary = file.with_suffix('.tmp')
            temporary.write_text(json.dumps(quirks, indent=1))
            temporary.replace(file)
        except OSError as e:
            self.log(f"Could not save that note about the camera: {e}", level="warning")

    def _query_focus_range(self):
        """(min, max) of the camera's manual focus control, or None if it has none"""
        program = self._v4l2_ctl()
        if not program:
            return None
        self.focus_writes_blocked = self._focus_is_unsafe()
        if self.focus_writes_blocked:
            self.log("This camera reset itself when its focus was set before: its focus control is not used "
                     "(continuous autofocus)")
            return None
        try:
            video_device = f'/dev/video{Config.USB_CAMERA_INDEX}'
            output = subprocess.run([program, '-d', video_device, '--list-ctrls'],
                                    capture_output=True, text=True, timeout=2).stdout
        except Exception:
            return None
        for line in output.splitlines():
            if line.strip().startswith('focus_absolute'):
                low, high = re.search(r'min=(-?\d+)', line), re.search(r'max=(-?\d+)', line)
                if low and high:
                    return int(low.group(1)), int(high.group(1))
        return None

    def _set_manual_focus(self, position):
        """Switch off autofocus and move the lens to `position`"""
        self._run_v4l2_command('-c', 'focus_automatic_continuous=0')
        self._move_focus(position)

    def _move_focus(self, position, from_below=True, approach=30):
        """
        Move the lens to `position`. The lens has play: the same position reached from above
        measured up to 5x blurrier than from below, so sweeps measure while moving up and
        the final position is approached from `approach` below too.
        """
        position = int(position)
        if from_below and self.focus_range:
            self._run_v4l2_command('-c', f'focus_absolute={max(self.focus_range[0], position - approach)}')
            time.sleep(0.15)
        self._run_v4l2_command('-c', f'focus_absolute={position}')

    def _current_focus_roi(self):
        """
        Fixed inset pixel ROI (x1, y1, x2, y2) captured once before a focus sweep / probe / check
        so every lens position is scored on the exact same card pixels (immune to smoothed_bbox
        jitter or a brief missed detection falling back to the frame center).
        """
        lock = getattr(self, 'frame_lock', None)
        if lock is None:
            return None
        with lock:
            frame = getattr(self, 'current_frame', None)
            detected = getattr(self, 'detected_card', None)
        if frame is None:
            return None
        h, w = frame.shape[:2]
        if detected is not None:
            x1, y1, x2, y2 = detected[1]
            dx, dy = (x2 - x1) * self.SHARPNESS_INSET, (y2 - y1) * self.SHARPNESS_INSET
            ix1, iy1 = max(0, int(round(x1 + dx))), max(0, int(round(y1 + dy)))
            ix2, iy2 = min(w, int(round(x2 - dx))), min(h, int(round(y2 - dy)))
            if ix2 - ix1 >= 16 and iy2 - iy1 >= 16:
                return (ix1, iy1, ix2, iy2)
            return (max(0, int(x1)), max(0, int(y1)), min(w, int(x2)), min(h, int(y2)))
        return (w // 4, h // 4, 3 * w // 4, 3 * h // 4)

    def _measure_focus_sharpness(self, samples=3):
        """Median sharpness of the card (or the image centre when there is no card) over a few frames"""
        values = []
        last_id = None
        locked_roi = getattr(self, '_focus_measure_roi', None)
        for _ in range(samples):
            # Each sample from a new frame
            deadline = time.time() + 0.3
            while self.frame_id == last_id and time.time() < deadline:
                time.sleep(0.01)
            with self.frame_lock:
                frame = self.current_frame
                detected = self.detected_card
                last_id = self.frame_id
            if frame is None:
                time.sleep(0.05)
                continue
            if locked_roi is not None and locked_roi[2] <= frame.shape[1] and locked_roi[3] <= frame.shape[0]:
                x1, y1, x2, y2 = locked_roi
                region = frame[y1:y2, x1:x2]
            elif detected is not None:
                x1, y1, x2, y2 = detected[1]
                region = frame[y1:y2, x1:x2]
            else:
                h, w = frame.shape[:2]
                region = frame[h // 4:3 * h // 4, w // 4:3 * w // 4]
            if region.size:
                small = cv2.resize(region, (320, max(1, int(320 * region.shape[0] / region.shape[1]))), interpolation=cv2.INTER_AREA)
                values.append(cv2.Laplacian(cv2.cvtColor(small, cv2.COLOR_RGB2GRAY), cv2.CV_64F).var())
        return float(np.median(values)) if values else 0.0

    def refocus(self, reason="manual"):
        """
        Find the sharpest focus with a sweep and lock it (runs in the background, ~7 s).

        Returns:
            bool: False if the camera has no manual focus or a sweep is already running
        """
        if self.camera_error:
            self.log("No camera to focus", level="warning")
            return False
        if self.camera_type != 'usb' or not self.focus_range:
            self.log("This camera has no manual focus control", level="warning")
            return False
        if self.focus_sweep_running or self.focus_probe_running:
            return False
        self.focus_sweep_running = True
        threading.Thread(target=self._run_focus_sweep, args=(reason,), daemon=True, name="Focus-Sweep").start()
        return True

    def _run_focus_sweep(self, reason):
        try:
            self._focus_measure_roi = self._current_focus_roi()
            self.log(f"Focusing ({reason}) - finding the sharpest image...")
            self._run_v4l2_command('-c', 'focus_automatic_continuous=0')
            set_focus = lambda position: self._run_v4l2_command('-c', f'focus_absolute={position}')
            low, high = self.focus_range
            best = sharpness = None
            # Lens + camera buffer need ~0.4 s before a move shows up in the image; if the
            # result doesn't hold up, the sweep is repeated with a longer wait
            for settle in (0.45, 0.8):
                best, sharpness, _ = focus_sweep(set_focus, self._measure_focus_sharpness, low, high, settle=settle)
                self._move_focus(best)
                time.sleep(settle + 0.2)
                if self._measure_focus_sharpness() >= 0.7 * sharpness:
                    break
            self.focus_locked_value = best
            self.settings.set('focus_value', best)
            self.captures_since_focus = 0
            self.log(f"Focus locked at {best}", level="success")
        except Exception as e:
            self.log(f"Focus sweep failed: {e}", level="error")
        finally:
            self._focus_measure_roi = None
            self.last_focus_move = self.last_focus_sweep = time.time()
            self.focus_sweep_running = False
            self.out_of_focus_since = None

    @property
    def auto_capture_enabled(self):
        return self._auto_capture_enabled

    @auto_capture_enabled.setter
    def auto_capture_enabled(self, enabled):
        """
        Starting auto scanning starts the count of captures for the focus check from zero, so a
        session of N cards gets its check at refocus_every, 2 x refocus_every ... (stopping and
        starting again used to carry the count over: a second session of 12 cards, with a check
        every 20, had it at its 8th). The focus itself is not touched here: starting only asks for
        a check on the first card (_start_focus_check), and stopping withdraws it.
        """
        enabled = bool(enabled)
        if enabled and not self._auto_capture_enabled:
            self.captures_since_focus = 0
            self.focus_check_due = True
        elif not enabled:
            self.focus_check_due = False
        self._auto_capture_enabled = enabled

    def set_refocus_every(self, captures):
        """Probe the focus every this many captures while scanning (0 = never); remembered"""
        captures = int(captures)
        if not 0 <= captures <= 100:
            raise ValueError("The focus check interval must be 0 to 100 captures")
        self.refocus_every = captures
        self.captures_since_focus = 0
        self.settings.set('refocus_every', captures)
        self.log(f"Focus check while scanning: every {captures} captures" if captures else "Focus check while scanning: off")

    def _check_sharpness_drop(self):
        """
        After a capture, with a locked focus: the sharpness of the card just captured is noted;
        when the last 3 cards were all far less sharp than the ones before them, the lens has
        drifted - find the sharpest focus again. Cards differ in detail (a plain token is much
        softer than an illustrated card), so the baseline is a median over many cards, three in
        a row are needed and it is not tried more than once a minute; a sweep that finds nothing
        better just locks where it was.
        """
        sharpness = self.previous_sharpness
        if sharpness is not None:
            self.capture_sharpness.append(float(sharpness))
        ratio = self.refocus_on_drop
        if not ratio or self.focus_locked_value is None or self.focus_sweep_running or self.focus_probe_running:
            return
        if self.camera_type != 'usb' or not self.focus_range or time.time() - self.last_focus_sweep < 60.0:
            return
        history = list(self.capture_sharpness)
        if len(history) < 8:
            return
        recent, before = history[-3:], sorted(history[:-3])
        median = before[len(before) // 2]
        if median < 600 or not all(value < ratio * median for value in recent):
            return
        self.log(f"The last 3 cards were much blurrier than before (sharpness {', '.join(f'{v:.0f}' for v in recent)} "
                 f"against {median:.0f}): refocusing", level="warning")
        self.capture_sharpness.clear()  # the next ones are judged against the new focus
        self.refocus("sharpness dropped")

    def set_refocus_on_drop(self, ratio):
        """Refocus when the last 3 captured cards are less than this fraction as sharp as the ones before (0 = never); remembered"""
        ratio = float(ratio)
        if not 0 <= ratio <= 0.9:
            raise ValueError("The sharpness drop must be 0 (off) to 0.9")
        self.refocus_on_drop = ratio
        self.capture_sharpness.clear()
        self.settings.set('refocus_on_drop', ratio)
        self.log(f"Refocus when cards get blurry: below {ratio:.0%} of the recent sharpness" if ratio else "Refocus when cards get blurry: off")

    def _count_capture(self):
        """After a capture (image already taken): probe the focus every refocus_every captures"""
        self.captures_since_focus += 1
        self._check_sharpness_drop()
        every = self.refocus_every
        if (every and self.captures_since_focus >= every and self.focus_locked_value is not None
                and self.camera_type == 'usb' and self.focus_range
                and not self.focus_sweep_running and not self.focus_probe_running):
            self.captures_since_focus = 0
            self.focus_probe_running = True
            threading.Thread(target=self._run_focus_probe, daemon=True, name="Focus-Probe").start()

    def _run_focus_probe(self, step=10, settle=0.6, margin=1.12):
        """
        Follow the best focus while cards are being dropped (it drifts as the pile grows and
        the lens warms up): in the gap after a capture (~1 s), compare the card's sharpness
        here and one step away, and keep the sharper position. An improvement keeps the
        direction for the next probe; otherwise the next probe tries the other way. A card
        dropped meanwhile spoils the comparison - the probe is then dropped.
        """
        try:
            # (all of it inside the try: an error before it left focus_probe_running True for ever,
            # and no probe, no sweep and no beep after it would ever run again)
            self._focus_measure_roi = self._current_focus_roi()
            low, high = self.focus_range
            start = self.focus_locked_value
            direction = self.focus_probe_direction
            if not low <= start + direction * step <= high:
                direction = -direction
            probe = start + direction * step
            self.disturbed_during_focus = False
            here = self._measure_focus_sharpness()
            # Full backlash approach (30) matches _set_manual_focus / _run_focus_sweep; locked ROI avoids needing detection during the brief move
            self._move_focus(probe)
            time.sleep(settle)
            there = self._measure_focus_sharpness()
            if not self.disturbed_during_focus and there > here * margin:
                self.focus_locked_value = probe
                self.settings.set('focus_value', probe)
                self.focus_probe_direction = direction
                self.log(f"Focus adjusted {start} -> {probe} ({there / max(here, 1e-6):.2f}x sharper)")
            else:
                self._move_focus(start)
                if not self.disturbed_during_focus:
                    self.focus_probe_direction = -direction
                # Log file only - every few cards would clutter the activity log
                logger.info(f"Focus probe: {start} kept ({probe}: {there / max(here, 1e-6):.2f}x"
                            + (", card dropped meanwhile)" if self.disturbed_during_focus else ")"))
        except Exception as e:
            self.log(f"Focus probe failed: {e}", level="warning")
        finally:
            self._focus_measure_roi = None
            self.last_focus_move = time.time()
            self.focus_probe_running = False

    def _start_focus_check(self):
        """
        Called when the first card of a scanning run is ready to be captured: start the focus check
        and return True (the capture waits for it), or False when none is needed. Asked once per
        run. Not for a camera whose lens cannot be set or that is on continuous autofocus, not with
        the focus check switched off (refocus_every 0), and not right after a full sweep.
        On 2026-11-23 a lock that was one step off blurred the first 10 cards of a run, until the
        probe every 10 captures found it: 6 of them lost their foil marker.
        """
        if not getattr(self, 'focus_check_due', False):
            return False
        self.focus_check_due = False
        if (not self.refocus_every or self.focus_locked_value is None or self.camera_type != 'usb' or not self.focus_range
                or self.focus_sweep_running or self.focus_probe_running or time.time() - self.last_focus_sweep < 30):
            return False
        self._reset_settle_state()
        self.captures_since_focus = 0                # this check counts as the run's first probe
        self.focus_probe_running = True              # set here, so the next frame cannot capture before the thread runs
        threading.Thread(target=self._run_focus_check, daemon=True, name="Focus-Check").start()
        return True

    def _run_focus_check(self, step=10, settle=0.6, margin=1.12, max_steps=3):
        """
        The check before a run's first capture. Unlike the probe between two drops, which tries one
        direction per capture, nothing is waiting to be released here, so it tries BOTH directions
        and follows an improvement up to max_steps positions. The lens ends on the sharpest position
        found; a card moved meanwhile spoils the comparison, and the lens goes back where it was.
        """
        start = self.focus_locked_value
        try:
            self._focus_measure_roi = self._current_focus_roi()
            low, high = self.focus_range
            self.disturbed_during_focus = False
            best, best_score = start, self._measure_focus_sharpness()
            first = self.focus_probe_direction
            direction_found = None
            for direction in (first, -first):
                for _ in range(max_steps):
                    probe = best + direction * step
                    if not low <= probe <= high:
                        break
                    self._move_focus(probe)                  # full backlash approach (30), matching _run_focus_sweep
                    time.sleep(settle)
                    score = self._measure_focus_sharpness()
                    if self.disturbed_during_focus or score <= best_score * margin:
                        break
                    best, best_score, direction_found = probe, score, direction
                if direction_found is not None or self.disturbed_during_focus:
                    break                                    # sharper this way: the other way need not be tried
            target = start if self.disturbed_during_focus else best
            self._move_focus(target)
            time.sleep(settle)                               # still "running": no capture of a lens on its way
            if target != start:
                self.focus_locked_value = target
                self.settings.set('focus_value', target)
                self.focus_probe_direction = direction_found
                self.log(f"Focus checked before the first card: {start} -> {target}")
            else:
                logger.info(f"Focus check before the first card: {start} kept"
                            + (" (the card moved meanwhile)" if self.disturbed_during_focus else ""))
        except Exception as e:
            self.log(f"Focus check failed: {e}", level="warning")
            try:
                self._move_focus(start)                      # never left at a position that was only being tried
            except Exception:
                pass
        finally:
            self._focus_measure_roi = None
            self._reset_settle_state()               # frames counted while the lens moved say nothing
            self.last_focus_move = time.time()
            self.focus_probe_running = False

    def set_continuous_autofocus(self, enabled):
        """Continuous autofocus on, or find and lock the best focus"""
        if enabled:
            self.focus_locked_value = None
            self.settings.set('focus_value', None)
            self._run_v4l2_command('-c', 'focus_automatic_continuous=1')
            self.log("Continuous autofocus on")
            return True
        return self.refocus("locking focus")

    def reset_focus(self):
        """Reset focus button: find the sharpest focus and lock it"""
        if self.camera_type != 'usb':
            self.log("Focus reset only available for USB cameras", level="warning")
            return False
        return self.refocus("manual")

    def set_detection_enabled(self, enabled):
        """Enable or disable card detection"""
        self.enable_detection = enabled
        self.log(f"Card detection {'enabled' if enabled else 'disabled'}")

    def cleanup(self):
        """Clean up camera resources"""
        self.running = False
        if self.capture_thread:
            self.capture_thread.join(timeout=2)

        self._close_camera()
        self.log("Camera stopped")
