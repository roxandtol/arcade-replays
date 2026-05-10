"""
Clip extractor — assembles segments into saved clips on demand.

When a button press is received, this module collects the relevant
segment files from the circular buffer, concatenates them using
FFmpeg, and writes the result to the configured save directory.
"""

from __future__ import annotations

import logging
import os
import shutil
import subprocess
import tempfile
import time
import uuid
from pathlib import Path
from typing import Optional

from shared.models import ClipFileInfo, ClipResult

logger = logging.getLogger(__name__)


class ClipExtractor:
    """
    Extracts clips from recorded segment files.

    When triggered, it:
    1. Identifies the relevant segments covering the requested duration.
    2. Creates an FFmpeg concat list.
    3. Remuxes (or re-encodes) the segments into a single output file.
    4. Copies the result to the user-configured save path.

    Args:
        save_base_path: Base directory for saved clips (per-client subdirs).
    """

    def __init__(self, save_base_path: str | Path = "./clips") -> None:
        self.save_base_path = Path(save_base_path)
        self.save_base_path.mkdir(parents=True, exist_ok=True)

    def extract_clip(
        self,
        client_id: str,
        stream_name: str,
        segments: list[Path],
        clip_duration: int = 300,
        save_path: Optional[str | Path] = None,
    ) -> ClipFileInfo:
        """
        Extract a clip from segment files for a single stream.

        Args:
            client_id: Client identifier (used for directory structure).
            stream_name: Name of the stream being clipped.
            segments: List of segment files sorted by time (oldest first).
            clip_duration: Desired clip duration in seconds.
            save_path: Override save directory (default: base/client_id/).

        Returns:
            :class:`ClipFileInfo` with details of the saved file.
        """
        if not segments:
            raise ValueError(f"No segments available for {stream_name}")

        # Determine save directory
        dest_dir = Path(save_path) if save_path else self.save_base_path / client_id
        dest_dir.mkdir(parents=True, exist_ok=True)

        # Generate output filename with timestamp
        ts = time.strftime("%Y%m%d_%H%M%S")
        safe_name = stream_name.replace("/", "_").replace(" ", "_")
        output_file = dest_dir / f"{safe_name}_{ts}.mp4"

        # Select segments covering the requested duration
        # Segments are sorted oldest-first; we want the most recent N
        segment_duration_est = 30  # estimated per-segment duration
        needed = max(1, clip_duration // segment_duration_est + 1)
        selected = segments[-needed:] if len(segments) > needed else segments

        logger.info(
            "Extracting clip for %s/%s: %d segments -> %s",
            client_id, stream_name, len(selected), output_file,
        )

        # Build FFmpeg concat list
        concat_file = self._write_concat_list(selected)

        try:
            cmd = [
                "ffmpeg",
                "-y",
                "-loglevel", "warning",
                "-f", "concat",
                "-safe", "0",
                "-i", str(concat_file),
                "-c", "copy",  # remux without re-encoding
                "-movflags", "+faststart",
                str(output_file),
            ]

            result = subprocess.run(
                cmd,
                capture_output=True,
                text=True,
                timeout=120,
            )

            if result.returncode != 0:
                logger.error("FFmpeg clip extraction failed: %s", result.stderr[-500:])
                raise RuntimeError(f"FFmpeg failed: {result.stderr[-200:]}")

        finally:
            # Clean up concat list
            try:
                concat_file.unlink()
            except Exception:
                pass

        # Get file info
        file_size_mb = output_file.stat().st_size / (1024 * 1024)
        duration = self._probe_duration(output_file)
        resolution = self._probe_resolution(output_file)

        info = ClipFileInfo(
            stream_name=stream_name,
            file_path=str(output_file),
            file_size_mb=round(file_size_mb, 2),
            duration_seconds=duration,
            codec="hevc",  # H.265
            resolution=resolution,
        )

        logger.info(
            "Clip saved: %s (%.1f MB, %.1fs)",
            output_file, file_size_mb, duration,
        )
        return info

    def extract_all_streams(
        self,
        client_id: str,
        stream_segments: dict[str, list[Path]],
        clip_duration: int = 300,
        save_path: Optional[str] = None,
    ) -> ClipResult:
        """
        Extract clips for all streams of a client.

        Args:
            client_id: Client identifier.
            stream_segments: Mapping of stream_name → sorted segment list.
            clip_duration: Desired duration per clip.
            save_path: Override save directory.

        Returns:
            :class:`ClipResult` aggregating all extracted clips.
        """
        clip_id = str(uuid.uuid4())[:8]
        requested_at = time.time()
        clip_files: list[ClipFileInfo] = []
        errors: list[str] = []

        for stream_name, segments in stream_segments.items():
            try:
                info = self.extract_clip(
                    client_id, stream_name, segments,
                    clip_duration, save_path,
                )
                clip_files.append(info)
            except Exception as e:
                logger.exception("Failed to extract clip for %s", stream_name)
                errors.append(f"{stream_name}: {e}")

        total_duration = max(
            (f.duration_seconds for f in clip_files), default=0.0
        )

        return ClipResult(
            client_id=client_id,
            clip_id=clip_id,
            streams=clip_files,
            duration_seconds=total_duration,
            requested_at=requested_at,
            completed_at=time.time(),
            success=len(errors) == 0,
            error="; ".join(errors) if errors else None,
        )

    # ── helpers ────────────────────────────────

    @staticmethod
    def _write_concat_list(segments: list[Path]) -> Path:
        """Write an FFmpeg concat list file and return its path."""
        concat_path = Path(tempfile.mktemp(suffix=".txt", prefix="concat_"))
        with open(concat_path, "w") as f:
            for seg in segments:
                # FFmpeg concat format requires escaped paths
                escaped = str(seg.resolve()).replace("'", "'\\''")
                f.write(f"file '{escaped}'\n")
        return concat_path

    @staticmethod
    def _probe_duration(file_path: Path) -> float:
        """Get video duration using ffprobe."""
        try:
            result = subprocess.run(
                [
                    "ffprobe", "-v", "quiet",
                    "-show_entries", "format=duration",
                    "-of", "default=noprint_wrappers=1:nokey=1",
                    str(file_path),
                ],
                capture_output=True, text=True, timeout=10,
            )
            return float(result.stdout.strip())
        except Exception:
            return 0.0

    @staticmethod
    def _probe_resolution(file_path: Path) -> str:
        """Get video resolution using ffprobe."""
        try:
            result = subprocess.run(
                [
                    "ffprobe", "-v", "quiet",
                    "-select_streams", "v:0",
                    "-show_entries", "stream=width,height",
                    "-of", "csv=p=0",
                    str(file_path),
                ],
                capture_output=True, text=True, timeout=10,
            )
            parts = result.stdout.strip().split(",")
            if len(parts) == 2:
                return f"{parts[0]}x{parts[1]}"
        except Exception:
            pass
        return ""

    def list_clips(self, client_id: str) -> list[dict]:
        """List all saved clips for a client."""
        clip_dir = self.save_base_path / client_id
        if not clip_dir.is_dir():
            return []

        clips = []
        for f in sorted(clip_dir.glob("*.mp4"), key=lambda p: p.stat().st_mtime, reverse=True):
            stat = f.stat()
            clips.append({
                "filename": f.name,
                "path": str(f),
                "size_mb": round(stat.st_size / (1024 * 1024), 2),
                "created": stat.st_mtime,
            })
        return clips

    def delete_clip(self, file_path: str) -> bool:
        """Delete a specific clip file."""
        path = Path(file_path)
        if path.is_file():
            path.unlink()
            logger.info("Deleted clip: %s", file_path)
            return True
        return False
