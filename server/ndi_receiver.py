"""
NDI stream receiver for the server.

Discovers and connects to NDI streams matching the recorder naming
convention, converting received frames to OpenCV/numpy format for
downstream recording.
"""

from __future__ import annotations

import logging
import threading
import time
from queue import Full, Queue
from typing import Optional

import numpy as np

logger = logging.getLogger(__name__)

# ── Lazy NDI import ────────────────────────────

_ndi = None


def _ensure_ndi():
    global _ndi
    if _ndi is not None:
        return _ndi
    try:
        import NDIlib as ndi
        if not ndi.initialize():
            raise RuntimeError("NDI SDK failed to initialise")
        _ndi = ndi
        logger.info("NDI SDK initialised (server)")
        return _ndi
    except ImportError:
        logger.error("ndi-python is not installed")
        raise


# ──────────────────────────────────────────────
# Single stream receiver
# ──────────────────────────────────────────────

class NDIStreamReceiver:
    """
    Receives a single NDI stream and makes frames available via a queue.

    The receiver connects to a specific NDI source by name and continuously
    reads video (and audio) frames in a dedicated thread.

    Args:
        stream_name: The NDI source name to connect to.
        ndi_group: NDI group for discovery filtering.
        queue_size: Maximum frames to buffer.
    """

    CONNECT_TIMEOUT = 10.0  # seconds to wait for source discovery

    def __init__(
        self,
        stream_name: str,
        ndi_group: str = "recorder",
        queue_size: int = 8,
    ) -> None:
        self.stream_name = stream_name
        self.ndi_group = ndi_group

        self.frame_queue: Queue[np.ndarray] = Queue(maxsize=queue_size)
        self.audio_queue: Queue[np.ndarray] = Queue(maxsize=queue_size)
        self.latest_frame: Optional[np.ndarray] = None
        self._lock = threading.Lock()

        self._ndi_recv = None
        self._ndi_find = None
        self._thread: Optional[threading.Thread] = None
        self._running = False

        # Metrics
        self.frames_received: int = 0
        self.recv_fps: float = 0.0
        self.width: int = 0
        self.height: int = 0
        self.connected: bool = False

    # ── lifecycle ───────────────────────────────

    def start(self) -> None:
        """Start the receiver thread."""
        self._running = True
        self._thread = threading.Thread(
            target=self._recv_loop,
            name=f"ndi-recv-{self.stream_name}",
            daemon=True,
        )
        self._thread.start()
        logger.info("NDI receiver started for: %s", self.stream_name)

    def stop(self) -> None:
        """Stop receiver and clean up NDI resources."""
        self._running = False
        if self._thread and self._thread.is_alive():
            self._thread.join(timeout=5.0)
        ndi = _ensure_ndi()
        if self._ndi_recv:
            ndi.recv_destroy(self._ndi_recv)
            self._ndi_recv = None
        if self._ndi_find:
            ndi.find_destroy(self._ndi_find)
            self._ndi_find = None
        self.connected = False
        logger.info("NDI receiver stopped: %s", self.stream_name)

    @property
    def is_running(self) -> bool:
        return self._running and self._thread is not None and self._thread.is_alive()

    # ── discovery & receive ────────────────────

    def _recv_loop(self) -> None:
        """Main receive loop — discovers source then reads frames."""
        ndi = _ensure_ndi()

        while self._running:
            # Phase 1: Find the source
            source = self._discover_source(ndi)
            if source is None:
                if self._running:
                    time.sleep(2.0)
                continue

            # Phase 2: Connect and receive
            recv_settings = ndi.RecvCreateV3()
            recv_settings.color_format = ndi.RECV_COLOR_FORMAT_BGRA_BGRA
            recv_settings.bandwidth = ndi.RECV_BANDWIDTH_HIGHEST
            recv_settings.source_to_connect_to = source

            self._ndi_recv = ndi.recv_create_v3(recv_settings)
            if self._ndi_recv is None:
                logger.error("Failed to create NDI receiver for %s", self.stream_name)
                time.sleep(2.0)
                continue

            self.connected = True
            logger.info("Connected to NDI source: %s", self.stream_name)

            fps_timer = time.monotonic()
            fps_count = 0

            while self._running:
                # Capture with 100ms timeout
                frame_type = ndi.recv_capture_v3(self._ndi_recv, 100)

                if frame_type == ndi.FRAME_TYPE_VIDEO:
                    video_frame = ndi.recv_capture_v3_video(self._ndi_recv)
                    if video_frame is not None and video_frame.data is not None:
                        # Convert BGRA to BGR for OpenCV
                        bgra = np.array(video_frame.data, copy=True)
                        bgr = bgra[:, :, :3]

                        self.width = bgr.shape[1]
                        self.height = bgr.shape[0]
                        self.frames_received += 1
                        fps_count += 1

                        with self._lock:
                            self.latest_frame = bgr

                        try:
                            self.frame_queue.put_nowait(bgr)
                        except Full:
                            try:
                                self.frame_queue.get_nowait()
                            except Exception:
                                pass
                            try:
                                self.frame_queue.put_nowait(bgr)
                            except Full:
                                pass

                        ndi.recv_free_video_v2(self._ndi_recv, video_frame)

                elif frame_type == ndi.FRAME_TYPE_AUDIO:
                    audio_frame = ndi.recv_capture_v3_audio(self._ndi_recv)
                    if audio_frame is not None and audio_frame.data is not None:
                        audio_data = np.array(audio_frame.data, copy=True)
                        try:
                            self.audio_queue.put_nowait(audio_data)
                        except Full:
                            try:
                                self.audio_queue.get_nowait()
                            except Exception:
                                pass
                            try:
                                self.audio_queue.put_nowait(audio_data)
                            except Full:
                                pass
                        ndi.recv_free_audio_v3(self._ndi_recv, audio_frame)

                elif frame_type == ndi.FRAME_TYPE_NONE:
                    pass  # timeout, just loop

                elif frame_type == ndi.FRAME_TYPE_ERROR:
                    logger.warning("NDI receive error for %s", self.stream_name)
                    break

                # Update FPS
                now = time.monotonic()
                elapsed = now - fps_timer
                if elapsed >= 1.0:
                    self.recv_fps = fps_count / elapsed
                    fps_count = 0
                    fps_timer = now

            # Clean up receiver for reconnection
            self.connected = False
            if self._ndi_recv:
                ndi.recv_destroy(self._ndi_recv)
                self._ndi_recv = None

    def _discover_source(self, ndi) -> Optional[object]:
        """Find the NDI source matching our stream name."""
        find_settings = ndi.FindCreate()
        if self.ndi_group:
            find_settings.groups = self.ndi_group
        find_settings.show_local_sources = True

        finder = ndi.find_create_v2(find_settings)
        if finder is None:
            return None

        deadline = time.monotonic() + self.CONNECT_TIMEOUT
        while self._running and time.monotonic() < deadline:
            if not ndi.find_wait_for_sources(finder, 1000):
                continue

            sources = ndi.find_get_current_sources(finder)
            for src in sources:
                if self.stream_name in src.ndi_name:
                    ndi.find_destroy(finder)
                    return src

        ndi.find_destroy(finder)
        return None

    def get_frame(self) -> Optional[np.ndarray]:
        """Get the most recent frame (non-blocking)."""
        with self._lock:
            return self.latest_frame


# ──────────────────────────────────────────────
# Multi-receiver manager
# ──────────────────────────────────────────────

class NDIReceiverManager:
    """Manages NDI receivers for all expected streams."""

    def __init__(self) -> None:
        self.receivers: dict[str, NDIStreamReceiver] = {}

    def add(self, stream_name: str, ndi_group: str = "recorder") -> NDIStreamReceiver:
        recv = NDIStreamReceiver(stream_name, ndi_group)
        self.receivers[stream_name] = recv
        return recv

    def remove(self, stream_name: str) -> None:
        recv = self.receivers.pop(stream_name, None)
        if recv:
            recv.stop()

    def start_all(self) -> None:
        for r in self.receivers.values():
            r.start()

    def stop_all(self) -> None:
        for r in self.receivers.values():
            r.stop()

    def get_status(self) -> dict[str, dict]:
        return {
            name: {
                "connected": r.connected,
                "running": r.is_running,
                "fps": round(r.recv_fps, 1),
                "frames": r.frames_received,
                "width": r.width,
                "height": r.height,
            }
            for name, r in self.receivers.items()
        }
