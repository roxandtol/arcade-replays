"""
NDI stream sender for the NDI Recorder client.

Wraps ndi-python to send video (and audio, when available) frames from
:class:`CaptureSource` instances over NDI to the network.
"""

from __future__ import annotations

import logging
import threading
import time
from typing import TYPE_CHECKING, Optional

import numpy as np

if TYPE_CHECKING:
    from client.capture import CaptureSource

logger = logging.getLogger(__name__)

# ──────────────────────────────────────────────
# Lazy NDI import (SDK may not be on dev machines)
# ──────────────────────────────────────────────

_ndi = None


def _ensure_ndi():
    """Import and initialise NDI on first use."""
    global _ndi
    if _ndi is not None:
        return _ndi
    try:
        import NDIlib as ndi  # ndi-python
        if not ndi.initialize():
            raise RuntimeError("NDI SDK failed to initialise")
        _ndi = ndi
        logger.info("NDI SDK initialised")
        return _ndi
    except ImportError:
        logger.error(
            "ndi-python is not installed.  Install with:  pip install ndi-python"
        )
        raise


# ──────────────────────────────────────────────
# Single NDI stream sender
# ──────────────────────────────────────────────

class NDIStreamSender:
    """
    Sends frames from a :class:`CaptureSource` over NDI.

    Each sender creates a named NDI source on the network.  The send
    loop runs in a dedicated thread, reading frames from the source's
    queue.

    Args:
        stream_name: NDI source name (visible to receivers).
        source: The :class:`CaptureSource` to read frames from.
        ndi_group: Optional NDI group for discovery filtering.
    """

    def __init__(
        self,
        stream_name: str,
        source: CaptureSource,
        ndi_group: str = "recorder",
    ) -> None:
        self.stream_name = stream_name
        self.source = source
        self.ndi_group = ndi_group

        self._ndi_send = None
        self._thread: Optional[threading.Thread] = None
        self._running = False

        # Metrics
        self.frames_sent: int = 0
        self.send_fps: float = 0.0

    # ── lifecycle ───────────────────────────────

    def start(self) -> None:
        """Create the NDI sender and start the send thread."""
        ndi = _ensure_ndi()

        send_settings = ndi.SendCreate()
        send_settings.ndi_name = self.stream_name
        if self.ndi_group:
            send_settings.groups = self.ndi_group

        self._ndi_send = ndi.send_create(send_settings)
        if self._ndi_send is None:
            raise RuntimeError(f"Failed to create NDI sender: {self.stream_name}")

        logger.info("NDI sender created: %s (group=%s)", self.stream_name, self.ndi_group)

        self._running = True
        self._thread = threading.Thread(
            target=self._send_loop,
            name=f"ndi-send-{self.stream_name}",
            daemon=True,
        )
        self._thread.start()

    def stop(self) -> None:
        """Stop the send thread and destroy the NDI sender."""
        self._running = False
        if self._thread and self._thread.is_alive():
            self._thread.join(timeout=3.0)
        if self._ndi_send is not None:
            ndi = _ensure_ndi()
            ndi.send_destroy(self._ndi_send)
            self._ndi_send = None
        logger.info("NDI sender stopped: %s", self.stream_name)

    @property
    def is_running(self) -> bool:
        return self._running and self._thread is not None and self._thread.is_alive()

    # ── send loop ──────────────────────────────

    def _send_loop(self) -> None:
        """Read frames from the capture source and send them via NDI."""
        ndi = _ensure_ndi()
        fps_timer = time.monotonic()
        fps_count = 0

        while self._running:
            try:
                # Block for up to 100 ms waiting for a frame
                frame = self.source.frame_queue.get(timeout=0.1)
            except Exception:
                continue

            if frame is None:
                continue

            # Convert BGR to BGRA (NDI expects BGRA)
            if frame.shape[2] == 3:
                frame_bgra = np.ascontiguousarray(
                    np.dstack([frame, np.full(frame.shape[:2], 255, dtype=np.uint8)])
                )
            else:
                frame_bgra = np.ascontiguousarray(frame)

            # Build NDI video frame
            video_frame = ndi.VideoFrameV2()
            video_frame.data = frame_bgra
            video_frame.FourCC = ndi.FOURCC_VIDEO_TYPE_BGRA
            video_frame.xres = frame_bgra.shape[1]
            video_frame.yres = frame_bgra.shape[0]
            video_frame.line_stride_in_bytes = frame_bgra.shape[1] * 4
            video_frame.frame_rate_N = self.source.config.fps
            video_frame.frame_rate_D = 1

            ndi.send_send_video_v2(self._ndi_send, video_frame)

            self.frames_sent += 1
            fps_count += 1

            # Update send-FPS every second
            now = time.monotonic()
            elapsed = now - fps_timer
            if elapsed >= 1.0:
                self.send_fps = fps_count / elapsed
                fps_count = 0
                fps_timer = now


# ──────────────────────────────────────────────
# Multi-sender manager
# ──────────────────────────────────────────────

class NDISenderManager:
    """
    Manages NDI senders for all capture sources on this client.

    Pairs each :class:`CaptureSource` with an :class:`NDIStreamSender`.
    """

    def __init__(self) -> None:
        self.senders: list[NDIStreamSender] = []

    def add(self, stream_name: str, source: CaptureSource, ndi_group: str = "recorder") -> NDIStreamSender:
        sender = NDIStreamSender(stream_name, source, ndi_group)
        self.senders.append(sender)
        return sender

    def start_all(self) -> None:
        for s in self.senders:
            s.start()

    def stop_all(self) -> None:
        for s in self.senders:
            s.stop()

    def get_status(self) -> list[dict]:
        return [
            {
                "stream_name": s.stream_name,
                "running": s.is_running,
                "frames_sent": s.frames_sent,
                "send_fps": round(s.send_fps, 1),
            }
            for s in self.senders
        ]


def cleanup_ndi() -> None:
    """Call once at program exit to clean up the NDI SDK."""
    global _ndi
    if _ndi is not None:
        _ndi.destroy()
        _ndi = None
        logger.info("NDI SDK destroyed")
