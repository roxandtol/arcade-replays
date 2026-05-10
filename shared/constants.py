"""
Shared constants for the NDI Recorder system.

Defines naming conventions, default values, and configuration keys
used by both client and server components.
"""

# ──────────────────────────────────────────────
# NDI Naming
# ──────────────────────────────────────────────

NDI_GROUP = "recorder"
NDI_STREAM_PREFIX = "recorder"

def ndi_stream_name(client_id: str, source_type: str, index: int = 0) -> str:
    """
    Generate a standardised NDI stream name.

    Args:
        client_id: Unique client identifier.
        source_type: Either ``"capture"`` or ``"cam"``.
        index: Camera index (ignored for capture cards).

    Returns:
        A name like ``recorder_studio-a_capture`` or
        ``recorder_studio-a_cam0``.
    """
    if source_type == "capture":
        return f"{NDI_STREAM_PREFIX}_{client_id}_capture"
    return f"{NDI_STREAM_PREFIX}_{client_id}_cam{index}"


def parse_ndi_stream_name(name: str) -> dict | None:
    """
    Parse a recorder-convention NDI stream name back to its components.

    Returns:
        Dict with ``client_id``, ``source_type``, and ``index`` keys,
        or ``None`` if the name doesn't match the convention.
    """
    parts = name.split("_")
    if len(parts) < 3 or parts[0] != NDI_STREAM_PREFIX:
        return None

    client_id = "_".join(parts[1:-1])
    source_part = parts[-1]

    if source_part == "capture":
        return {"client_id": client_id, "source_type": "capture", "index": 0}
    elif source_part.startswith("cam"):
        try:
            index = int(source_part[3:])
            return {"client_id": client_id, "source_type": "cam", "index": index}
        except ValueError:
            return None
    return None


# ──────────────────────────────────────────────
# Default Settings
# ──────────────────────────────────────────────

DEFAULT_CLIENT_CONFIG = {
    "capture_device": "/dev/video0",
    "num_cameras": 1,
    "camera_devices": ["/dev/video2"],
    "resolution_width": 1920,
    "resolution_height": 1080,
    "fps": 30,
    "button_gpio_pin": 17,
    "led_gpio_pin": 27,
}

DEFAULT_SERVER_CONFIG = {
    "host": "0.0.0.0",
    "port": 8080,
    "ndi_group": NDI_GROUP,
    "clip_duration_seconds": 300,       # 5 minutes
    "segment_duration_seconds": 30,
    "recording_codec": "libx265",
    "recording_preset": "fast",
    "save_path": "./clips",
    "obs_executable": "/usr/bin/obs",
    "obs_base_websocket_port": 4455,
}

# ──────────────────────────────────────────────
# WebSocket Message Types
# ──────────────────────────────────────────────

class MessageType:
    """WebSocket message type constants."""

    # Client → Server
    CLIP_REQUEST = "clip_request"
    CLIENT_HEARTBEAT = "client_heartbeat"
    CLIENT_STATUS = "client_status"

    # Server → Client
    CONFIG_UPDATE = "config_update"
    ACK_CLIP = "ack_clip"
    SERVER_HEARTBEAT = "server_heartbeat"

    # Server → Dashboard
    DASHBOARD_UPDATE = "dashboard_update"
    CLIP_SAVED = "clip_saved"
    CLIENT_CONNECTED = "client_connected"
    CLIENT_DISCONNECTED = "client_disconnected"
    OBS_STATUS = "obs_status"


# ──────────────────────────────────────────────
# Status Enums (plain strings for JSON compat)
# ──────────────────────────────────────────────

class ClientState:
    DISCONNECTED = "disconnected"
    CONNECTED = "connected"
    STREAMING = "streaming"
    ERROR = "error"


class RecordingState:
    IDLE = "idle"
    RECORDING = "recording"
    SAVING_CLIP = "saving_clip"
    ERROR = "error"


class OBSState:
    STOPPED = "stopped"
    STARTING = "starting"
    RUNNING = "running"
    ERROR = "error"
