"""
Shared Pydantic models for the NDI Recorder system.

These models define the data contract between client, server, and web UI.
"""

from __future__ import annotations

import time
from typing import Optional

from pydantic import BaseModel, Field


# ──────────────────────────────────────────────
# Client-Side Models
# ──────────────────────────────────────────────

class ClientConfig(BaseModel):
    """Configuration for a client running on an SBC."""

    client_id: str = Field(..., description="Unique identifier for this client")
    server_url: str = Field("ws://localhost:8080/ws/client", description="Server WebSocket URL")

    # Capture card
    capture_device: str = Field("/dev/video0", description="V4L2 device path for the capture card")
    capture_width: int = Field(1920, description="Capture card output width")
    capture_height: int = Field(1080, description="Capture card output height")
    capture_fps: int = Field(30, description="Capture card target FPS")

    # Cameras
    num_cameras: int = Field(1, ge=0, le=3, description="Number of cameras (0-3)")
    camera_devices: list[str] = Field(
        default_factory=lambda: ["/dev/video2"],
        description="V4L2 device paths for cameras",
    )
    camera_width: int = Field(1280, description="Camera capture width")
    camera_height: int = Field(720, description="Camera capture height")
    camera_fps: int = Field(30, description="Camera target FPS")

    # GPIO
    button_gpio_pin: int = Field(17, description="BCM GPIO pin for the clip-save button")
    led_gpio_pin: int = Field(27, description="BCM GPIO pin for status LED (0 = disabled)")
    gpio_backend: str = Field("auto", description="GPIO backend: auto, gpiozero, orangepi, or keyboard")

    # NDI
    ndi_group: str = Field("recorder", description="NDI group name")


class StreamInfo(BaseModel):
    """Information about a single video stream from a client."""

    name: str = Field(..., description="NDI stream name")
    source_type: str = Field(..., description="'capture' or 'cam'")
    index: int = Field(0, description="Camera index (0 for capture)")
    width: int = Field(0)
    height: int = Field(0)
    fps: float = Field(0.0)
    active: bool = Field(True)


# ──────────────────────────────────────────────
# Server-Side Models
# ──────────────────────────────────────────────

class ServerClientConfig(BaseModel):
    """Server-side settings for a specific client."""

    client_id: str
    display_name: str = Field("", description="Human-readable name for this client")

    # Recording
    clip_duration_seconds: int = Field(300, ge=10, le=3600, description="Duration to save on button press")
    save_path: str = Field("./clips", description="Directory for saved clips")
    recording_codec: str = Field("libx265", description="FFmpeg codec for recording")
    recording_preset: str = Field("fast", description="FFmpeg encoding preset")

    # OBS
    obs_profile_name: str = Field("", description="OBS profile name (auto-generated if empty)")
    obs_scene_collection: str = Field("", description="OBS scene collection name")
    obs_websocket_port: int = Field(0, description="OBS WebSocket port (auto-assigned if 0)")

    # Per-stream overrides
    enabled_streams: list[str] = Field(
        default_factory=list,
        description="List of stream names to record (empty = all)",
    )


class ClientStatus(BaseModel):
    """Real-time status of a connected client."""

    client_id: str
    display_name: str = ""
    state: str = Field("disconnected", description="Current state")
    connected_at: float = Field(0.0, description="Unix timestamp of connection")
    last_heartbeat: float = Field(0.0, description="Unix timestamp of last heartbeat")
    streams: list[StreamInfo] = Field(default_factory=list)
    uptime_seconds: float = Field(0.0)

    # Recording status
    recording_state: str = Field("idle")
    buffer_duration_seconds: float = Field(0.0)
    disk_usage_mb: float = Field(0.0)

    # OBS status
    obs_state: str = Field("stopped")
    obs_websocket_port: int = Field(0)

    def update_uptime(self) -> None:
        if self.connected_at > 0:
            self.uptime_seconds = time.time() - self.connected_at


# ──────────────────────────────────────────────
# WebSocket Messages
# ──────────────────────────────────────────────

class WSMessage(BaseModel):
    """Base WebSocket message envelope."""

    type: str
    client_id: str = ""
    timestamp: float = Field(default_factory=time.time)
    payload: dict = Field(default_factory=dict)


class ClipRequest(BaseModel):
    """Sent by client when the button is pressed."""

    client_id: str
    timestamp: float = Field(default_factory=time.time)
    streams: list[str] = Field(
        default_factory=list,
        description="Specific streams to clip (empty = all)",
    )


class ClipResult(BaseModel):
    """Result of a clip extraction operation."""

    client_id: str
    clip_id: str
    streams: list[ClipFileInfo] = Field(default_factory=list)
    duration_seconds: float = 0.0
    requested_at: float = 0.0
    completed_at: float = Field(default_factory=time.time)
    success: bool = True
    error: Optional[str] = None


class ClipFileInfo(BaseModel):
    """Information about a single saved clip file."""

    stream_name: str
    file_path: str
    file_size_mb: float = 0.0
    duration_seconds: float = 0.0
    codec: str = ""
    resolution: str = ""


# ──────────────────────────────────────────────
# System Status
# ──────────────────────────────────────────────

class SystemStatus(BaseModel):
    """Server system health metrics."""

    cpu_percent: float = 0.0
    memory_percent: float = 0.0
    memory_used_gb: float = 0.0
    memory_total_gb: float = 0.0
    disk_free_gb: float = 0.0
    disk_total_gb: float = 0.0
    network_sent_mbps: float = 0.0
    network_recv_mbps: float = 0.0
    active_clients: int = 0
    active_recordings: int = 0
    active_obs_instances: int = 0
