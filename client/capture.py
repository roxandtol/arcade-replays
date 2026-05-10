"""
Video capture engine for the NDI Recorder client.

Manages capture from a USB capture card and 0-3 cameras using OpenCV
with the V4L2 backend.  Each source runs in its own thread; frames are
placed on bounded queues for downstream consumers (NDI senders).
"""

from __future__ import annotations

import logging
import threading
import time
from dataclasses import dataclass, field
from queue import Full, Queue
from typing import Optional

import cv2
import numpy as np

logger = logging.getLogger(__name__)


# ──────────────────────────────────────────────
# Single capture source
# ──────────────────────────────────────────────

@dataclass
class CaptureConfig:
    """Configuration for a single video capture source."""

    device: str                     # e.g. "/dev/video0"
    width: int = 1920
    height: int = 1080
    fps: int = 30
    source_type: str = "capture"    # "capture" or "cam"
    index: int = 0                  # camera index (0 for capture card)
    with_audio: bool = True         # whether to capture audio (handled at NDI layer)


class CaptureSource:
    """
    Wraps ``cv2.VideoCapture`` for a single V4L2 device.

    Frames are read in a dedicated thread and placed on a bounded
    :class:`queue.Queue`.  The most-recent frame is always available
    via :attr:`latest_frame`.
    """

    QUEUE_MAXSIZE = 4  # small buffer — we want low latency, not buffering

    def __init__(self, config: CaptureConfig) -> None:
        self.config = config
        self.frame_queue: Queue[np.ndarray] = Queue(maxsize=self.QUEUE_MAXSIZE)
        self.latest_frame: Optional[np.ndarray] = None
        self._lock = threading.Lock()

        self._cap: Optional[cv2.VideoCapture] = None
        self._thread: Optional[threading.Thread] = None
        self._running = False

        # Metrics
        self.actual_fps: float = 0.0
        self.frame_count: int = 0
        self.dropped_frames: int = 0
        self._fps_timer: float = 0.0
        self._fps_frame_count: int = 0

    # ── lifecycle ───────────────────────────────

    def start(self) -> bool:
        """Open the device and start the capture thread.  Returns True on success."""
        logger.info(
            "Opening %s device %s (%dx%d @ %d fps)",
            self.config.source_type, self.config.device,
            self.config.width, self.config.height, self.config.fps,
        )

        self._cap = cv2.VideoCapture(self.config.device, cv2.CAP_V4L2)
        if not self._cap.isOpened():
            logger.error("Failed to open %s", self.config.device)
            return False

        # Request resolution / fps
        self._cap.set(cv2.CAP_PROP_FRAME_WIDTH, self.config.width)
        self._cap.set(cv2.CAP_PROP_FRAME_HEIGHT, self.config.height)
        self._cap.set(cv2.CAP_PROP_FPS, self.config.fps)

        # Try MJPG first for better throughput on USB
        self._cap.set(
            cv2.CAP_PROP_FOURCC,
            cv2.VideoWriter_fourcc(*"MJPG"),
        )

        actual_w = int(self._cap.get(cv2.CAP_PROP_FRAME_WIDTH))
        actual_h = int(self._cap.get(cv2.CAP_PROP_FRAME_HEIGHT))
        actual_fps = self._cap.get(cv2.CAP_PROP_FPS)
        logger.info(
            "Opened %s: actual %dx%d @ %.1f fps",
            self.config.device, actual_w, actual_h, actual_fps,
        )

        self._running = True
        self._fps_timer = time.monotonic()
        self._thread = threading.Thread(
            target=self._capture_loop,
            name=f"capture-{self.config.source_type}-{self.config.index}",
            daemon=True,
        )
        self._thread.start()
        return True

    def stop(self) -> None:
        """Stop capture thread and release the device."""
        self._running = False
        if self._thread and self._thread.is_alive():
            self._thread.join(timeout=3.0)
        if self._cap:
            self._cap.release()
            self._cap = None
        logger.info("Stopped capture on %s", self.config.device)

    @property
    def is_running(self) -> bool:
        return self._running and self._thread is not None and self._thread.is_alive()

    # ── internal loop ──────────────────────────

    def _capture_loop(self) -> None:
        """Continuously read frames from the device."""
        while self._running:
            if self._cap is None or not self._cap.isOpened():
                logger.warning("Device %s lost, stopping", self.config.device)
                self._running = False
                break

            ret, frame = self._cap.read()
            if not ret:
                logger.warning("Empty frame from %s", self.config.device)
                time.sleep(0.01)
                continue

            self.frame_count += 1
            self._fps_frame_count += 1

            # Update FPS measurement every second
            now = time.monotonic()
            elapsed = now - self._fps_timer
            if elapsed >= 1.0:
                self.actual_fps = self._fps_frame_count / elapsed
                self._fps_frame_count = 0
                self._fps_timer = now

            # Store latest frame (always overwrite)
            with self._lock:
                self.latest_frame = frame

            # Push to queue (non-blocking, drop if full)
            try:
                self.frame_queue.put_nowait(frame)
            except Full:
                self.dropped_frames += 1
                # Drop oldest, put new
                try:
                    self.frame_queue.get_nowait()
                except Exception:
                    pass
                try:
                    self.frame_queue.put_nowait(frame)
                except Full:
                    pass

    def get_frame(self) -> Optional[np.ndarray]:
        """
        Get the most recent frame (non-blocking).

        Returns ``None`` if no frame is available yet.
        """
        with self._lock:
            return self.latest_frame


# ──────────────────────────────────────────────
# Multi-source capture manager
# ──────────────────────────────────────────────

class CaptureManager:
    """
    Manages the capture card and 0-3 camera sources.

    Usage::

        mgr = CaptureManager(capture_card_config, camera_configs)
        mgr.start_all()
        ...
        mgr.stop_all()
    """

    def __init__(
        self,
        capture_config: CaptureConfig,
        camera_configs: list[CaptureConfig] | None = None,
    ) -> None:
        self.capture_source = CaptureSource(capture_config)
        self.camera_sources: list[CaptureSource] = []

        for cfg in (camera_configs or []):
            self.camera_sources.append(CaptureSource(cfg))

    @property
    def all_sources(self) -> list[CaptureSource]:
        """All capture sources (capture card first, then cameras)."""
        return [self.capture_source] + self.camera_sources

    def start_all(self) -> dict[str, bool]:
        """
        Start all capture sources.

        Returns a dict mapping device path → success boolean.
        """
        results: dict[str, bool] = {}
        for source in self.all_sources:
            ok = source.start()
            results[source.config.device] = ok
            if not ok:
                logger.error(
                    "Failed to start %s (%s)",
                    source.config.source_type, source.config.device,
                )
        return results

    def stop_all(self) -> None:
        """Stop all capture sources."""
        for source in self.all_sources:
            source.stop()

    def get_status(self) -> list[dict]:
        """Return status information for all sources."""
        statuses = []
        for src in self.all_sources:
            statuses.append({
                "device": src.config.device,
                "source_type": src.config.source_type,
                "index": src.config.index,
                "running": src.is_running,
                "fps": round(src.actual_fps, 1),
                "frames": src.frame_count,
                "dropped": src.dropped_frames,
            })
        return statuses


def detect_video_devices() -> list[str]:
    """
    Detect available V4L2 video devices.

    Returns a list of ``/dev/videoN`` paths that can be opened.
    """
    import glob

    devices = sorted(glob.glob("/dev/video*"))
    usable: list[str] = []
    for dev in devices:
        cap = cv2.VideoCapture(dev, cv2.CAP_V4L2)
        if cap.isOpened():
            usable.append(dev)
            cap.release()
    return usable
