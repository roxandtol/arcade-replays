"""
Circular buffer recorder using FFmpeg segment muxer.

Continuously records NDI-received frames into rotating segment files,
maintaining a configurable time window of video on disk.  Segments are
later concatenated by :mod:`clip_extractor` when a clip is requested.
"""

from __future__ import annotations

import logging
import os
import shutil
import subprocess
import threading
import time
from pathlib import Path
from typing import Optional

import numpy as np

logger = logging.getLogger(__name__)


class StreamRecorder:
    """
    Records frames from an NDI receiver into rotating FFmpeg segments.

    Uses a pipe-based approach: raw frames are written to FFmpeg's stdin,
    and FFmpeg handles encoding + segmentation.  This avoids temporary
    intermediate files and gives us precise control over the buffer.

    Args:
        stream_name: Identifier for this recording stream.
        buffer_dir: Directory to store segment files.
        clip_duration: Total seconds of video to keep in the buffer.
        segment_duration: Duration of each segment file in seconds.
        codec: FFmpeg codec (default: libx265 for H.265/HEVC).
        preset: FFmpeg encoding preset.
        width: Frame width.
        height: Frame height.
        fps: Frame rate.
        with_audio: Whether to include audio (piped separately).
    """

    def __init__(
        self,
        stream_name: str,
        buffer_dir: str | Path = "/tmp/recorder",
        clip_duration: int = 300,
        segment_duration: int = 30,
        codec: str = "libx265",
        preset: str = "fast",
        width: int = 1920,
        height: int = 1080,
        fps: int = 30,
        with_audio: bool = True,
    ) -> None:
        self.stream_name = stream_name
        self.buffer_dir = Path(buffer_dir) / stream_name
        self.clip_duration = clip_duration
        self.segment_duration = segment_duration
        self.codec = codec
        self.preset = preset
        self.width = width
        self.height = height
        self.fps = fps
        self.with_audio = with_audio

        # Calculate number of segments to keep (+ 2 buffer)
        self.num_segments = (clip_duration // segment_duration) + 2

        self._process: Optional[subprocess.Popen] = None
        self._thread: Optional[threading.Thread] = None
        self._running = False
        self._frame_queue = None  # set externally

        # Metrics
        self.frames_written: int = 0
        self.recording: bool = False
        self.segment_count: int = 0

    # ── lifecycle ───────────────────────────────

    def start(self, frame_queue) -> None:
        """
        Start the recording pipeline.

        Args:
            frame_queue: A :class:`queue.Queue` of numpy frames to record.
        """
        self._frame_queue = frame_queue
        self.buffer_dir.mkdir(parents=True, exist_ok=True)

        # Clean old segments
        for f in self.buffer_dir.glob("segment_*.mp4"):
            f.unlink()

        self._running = True
        self._thread = threading.Thread(
            target=self._record_loop,
            name=f"recorder-{self.stream_name}",
            daemon=True,
        )
        self._thread.start()
        logger.info(
            "Recorder started: %s (%s, %dx%d @ %d fps, buffer=%ds)",
            self.stream_name, self.codec,
            self.width, self.height, self.fps,
            self.clip_duration,
        )

    def stop(self) -> None:
        """Stop recording and clean up."""
        self._running = False
        if self._process and self._process.poll() is None:
            try:
                self._process.stdin.close()
                self._process.wait(timeout=5.0)
            except Exception:
                self._process.kill()
        if self._thread and self._thread.is_alive():
            self._thread.join(timeout=5.0)
        self.recording = False
        logger.info("Recorder stopped: %s", self.stream_name)

    # ── recording loop ─────────────────────────

    def _record_loop(self) -> None:
        """Read frames from queue and pipe them to FFmpeg."""
        while self._running:
            try:
                self._start_ffmpeg()
                self.recording = True
                self._pipe_frames()
            except Exception:
                logger.exception("Recorder error for %s", self.stream_name)
                self.recording = False
                time.sleep(2.0)

    def _start_ffmpeg(self) -> None:
        """Spawn the FFmpeg process with segment muxer output."""
        segment_pattern = str(self.buffer_dir / "segment_%04d.mp4")

        cmd = [
            "ffmpeg",
            "-y",
            "-loglevel", "warning",

            # Video input: raw BGR frames piped via stdin
            "-f", "rawvideo",
            "-pixel_format", "bgr24",
            "-video_size", f"{self.width}x{self.height}",
            "-framerate", str(self.fps),
            "-i", "pipe:0",

            # Video encoding
            "-c:v", self.codec,
            "-preset", self.preset,
            "-crf", "23",
            "-pix_fmt", "yuv420p",

            # Segment muxer
            "-f", "segment",
            "-segment_time", str(self.segment_duration),
            "-segment_wrap", str(self.num_segments),
            "-segment_format", "mp4",
            "-reset_timestamps", "1",

            segment_pattern,
        ]

        logger.debug("FFmpeg command: %s", " ".join(cmd))
        self._process = subprocess.Popen(
            cmd,
            stdin=subprocess.PIPE,
            stdout=subprocess.DEVNULL,
            stderr=subprocess.PIPE,
        )

    def _pipe_frames(self) -> None:
        """Continuously pipe frames from the queue to FFmpeg stdin."""
        while self._running and self._process and self._process.poll() is None:
            try:
                frame = self._frame_queue.get(timeout=0.5)
            except Exception:
                continue

            if frame is None:
                continue

            # Ensure correct dimensions
            if frame.shape[1] != self.width or frame.shape[0] != self.height:
                import cv2
                frame = cv2.resize(frame, (self.width, self.height))

            try:
                raw = frame.tobytes()
                self._process.stdin.write(raw)
                self._process.stdin.flush()
                self.frames_written += 1
            except (BrokenPipeError, OSError):
                logger.warning("FFmpeg pipe broken for %s, restarting", self.stream_name)
                break

        self.recording = False
        # Log FFmpeg stderr if it exited
        if self._process and self._process.poll() is not None:
            stderr = self._process.stderr.read().decode(errors="replace")
            if stderr.strip():
                logger.warning("FFmpeg stderr (%s): %s", self.stream_name, stderr[-500:])

    # ── segment queries ────────────────────────

    def get_segments(self) -> list[Path]:
        """
        Return segment files sorted by modification time (oldest first).

        This ordering is essential for correct clip assembly.
        """
        segments = list(self.buffer_dir.glob("segment_*.mp4"))
        segments.sort(key=lambda p: p.stat().st_mtime)
        return segments

    def get_buffer_duration(self) -> float:
        """Estimate total duration of buffered segments."""
        segments = self.get_segments()
        if not segments:
            return 0.0
        # Each complete segment is segment_duration seconds
        # The newest segment may be partial
        return max(0.0, (len(segments) - 1) * self.segment_duration)

    def get_disk_usage_mb(self) -> float:
        """Calculate total disk usage of buffer segments in MB."""
        total = sum(
            f.stat().st_size for f in self.buffer_dir.glob("segment_*.mp4")
            if f.is_file()
        )
        return total / (1024 * 1024)


# ──────────────────────────────────────────────
# Multi-stream recorder manager
# ──────────────────────────────────────────────

class RecorderManager:
    """Manages recorders for all active streams."""

    def __init__(self, buffer_base_dir: str = "/tmp/recorder") -> None:
        self.buffer_base_dir = buffer_base_dir
        self.recorders: dict[str, StreamRecorder] = {}

    def create_recorder(
        self,
        stream_name: str,
        frame_queue,
        clip_duration: int = 300,
        codec: str = "libx265",
        preset: str = "fast",
        width: int = 1920,
        height: int = 1080,
        fps: int = 30,
    ) -> StreamRecorder:
        """Create and start a recorder for a stream."""
        recorder = StreamRecorder(
            stream_name=stream_name,
            buffer_dir=self.buffer_base_dir,
            clip_duration=clip_duration,
            codec=codec,
            preset=preset,
            width=width,
            height=height,
            fps=fps,
        )
        recorder.start(frame_queue)
        self.recorders[stream_name] = recorder
        return recorder

    def stop_recorder(self, stream_name: str) -> None:
        rec = self.recorders.pop(stream_name, None)
        if rec:
            rec.stop()

    def stop_all(self) -> None:
        for rec in self.recorders.values():
            rec.stop()
        self.recorders.clear()

    def get_recorder(self, stream_name: str) -> Optional[StreamRecorder]:
        return self.recorders.get(stream_name)

    def get_all_status(self) -> dict[str, dict]:
        return {
            name: {
                "recording": rec.recording,
                "frames": rec.frames_written,
                "buffer_duration": rec.get_buffer_duration(),
                "disk_mb": round(rec.get_disk_usage_mb(), 1),
                "segments": len(rec.get_segments()),
            }
            for name, rec in self.recorders.items()
        }
