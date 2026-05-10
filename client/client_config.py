"""
Client configuration loader.

Reads configuration from a YAML file, environment variables, or CLI arguments.
Falls back to defaults defined in ``shared.constants``.
"""

from __future__ import annotations

import logging
import os
from pathlib import Path
from typing import Optional

import yaml

from shared.constants import DEFAULT_CLIENT_CONFIG
from shared.models import ClientConfig

logger = logging.getLogger(__name__)

DEFAULT_CONFIG_PATHS = [
    Path("client_config.yaml"),
    Path("/etc/recorder/client_config.yaml"),
    Path.home() / ".config" / "recorder" / "client_config.yaml",
]


def load_config(
    config_path: Optional[str] = None,
    client_id: Optional[str] = None,
) -> ClientConfig:
    """
    Load client configuration from YAML file and environment overrides.

    Priority (highest to lowest):
        1. Environment variables (``RECORDER_CLIENT_ID``, etc.)
        2. YAML config file
        3. Built-in defaults

    Args:
        config_path: Explicit path to a YAML config file.
        client_id: Override for ``client_id`` (also settable via env).

    Returns:
        A validated :class:`ClientConfig` instance.
    """
    # Start from defaults
    data: dict = dict(DEFAULT_CLIENT_CONFIG)

    # Find and read YAML
    yaml_data = _load_yaml(config_path)
    if yaml_data:
        data.update(yaml_data)

    # Environment overrides (prefixed RECORDER_)
    env_map = {
        "RECORDER_CLIENT_ID": "client_id",
        "RECORDER_SERVER_URL": "server_url",
        "RECORDER_CAPTURE_DEVICE": "capture_device",
        "RECORDER_CAPTURE_WIDTH": "capture_width",
        "RECORDER_CAPTURE_HEIGHT": "capture_height",
        "RECORDER_CAPTURE_FPS": "capture_fps",
        "RECORDER_NUM_CAMERAS": "num_cameras",
        "RECORDER_CAMERA_DEVICES": "camera_devices",
        "RECORDER_CAMERA_WIDTH": "camera_width",
        "RECORDER_CAMERA_HEIGHT": "camera_height",
        "RECORDER_CAMERA_FPS": "camera_fps",
        "RECORDER_BUTTON_GPIO": "button_gpio_pin",
        "RECORDER_LED_GPIO": "led_gpio_pin",
        "RECORDER_NDI_GROUP": "ndi_group",
    }

    for env_key, config_key in env_map.items():
        value = os.environ.get(env_key)
        if value is not None:
            # Parse lists (comma-separated)
            if config_key == "camera_devices":
                data[config_key] = [v.strip() for v in value.split(",")]
            # Parse integers
            elif config_key in (
                "capture_width", "capture_height", "capture_fps",
                "num_cameras", "camera_width", "camera_height", "camera_fps",
                "button_gpio_pin", "led_gpio_pin",
            ):
                data[config_key] = int(value)
            else:
                data[config_key] = value

    # CLI override for client_id
    if client_id:
        data["client_id"] = client_id

    # Ensure client_id is set
    if "client_id" not in data or not data["client_id"]:
        import socket
        data["client_id"] = socket.gethostname()
        logger.info("No client_id specified, using hostname: %s", data["client_id"])

    config = ClientConfig(**data)
    logger.info("Loaded client config: id=%s, capture=%s, cameras=%d",
                config.client_id, config.capture_device, config.num_cameras)
    return config


def _load_yaml(config_path: Optional[str]) -> dict:
    """Try to load a YAML config file.  Returns empty dict on failure."""
    paths_to_try: list[Path] = []
    if config_path:
        paths_to_try.append(Path(config_path))
    paths_to_try.extend(DEFAULT_CONFIG_PATHS)

    for path in paths_to_try:
        if path.is_file():
            try:
                with open(path) as f:
                    data = yaml.safe_load(f)
                if isinstance(data, dict):
                    logger.info("Loaded config from %s", path)
                    return data
            except Exception as e:
                logger.warning("Failed to read %s: %s", path, e)

    logger.info("No config file found, using defaults")
    return {}


def save_config(config: ClientConfig, path: str | Path) -> None:
    """Save configuration to a YAML file."""
    path = Path(path)
    path.parent.mkdir(parents=True, exist_ok=True)
    with open(path, "w") as f:
        yaml.dump(config.model_dump(), f, default_flow_style=False, sort_keys=False)
    logger.info("Saved config to %s", path)
