"""
Client registry — tracks connected clients and their configurations.

Provides in-memory state with YAML persistence for per-client server-side
settings.  Emits events that the WebSocket layer broadcasts to dashboards.
"""

from __future__ import annotations

import logging
import os
import time
from pathlib import Path
from typing import Callable, Optional

import yaml

from shared.constants import ClientState, OBSState, RecordingState
from shared.models import ClientStatus, ServerClientConfig, StreamInfo

logger = logging.getLogger(__name__)

# Event callback signature: (event_type: str, client_id: str, data: dict)
EventCallback = Callable[[str, str, dict], None]


class ClientRegistry:
    """
    Manages the set of known clients, their live status, and persisted configs.

    Thread-safe via the GIL for simple attribute reads/writes; critical
    sections are kept short.
    """

    def __init__(
        self,
        config_dir: str | Path = "config/clients",
        default_clip_duration: int = 300,
        default_save_path: str = "./clips",
        default_codec: str = "libx265",
    ) -> None:
        self.config_dir = Path(config_dir)
        self.config_dir.mkdir(parents=True, exist_ok=True)

        self._defaults = {
            "clip_duration_seconds": default_clip_duration,
            "save_path": default_save_path,
            "recording_codec": default_codec,
            "recording_preset": "fast",
        }

        # client_id → live status
        self._statuses: dict[str, ClientStatus] = {}
        # client_id → persisted server-side config
        self._configs: dict[str, ServerClientConfig] = {}

        # Event listeners
        self._listeners: list[EventCallback] = []

        # Load persisted configs
        self._load_all_configs()

    # ── event system ───────────────────────────

    def add_listener(self, callback: EventCallback) -> None:
        self._listeners.append(callback)

    def _emit(self, event: str, client_id: str, data: dict | None = None) -> None:
        for cb in self._listeners:
            try:
                cb(event, client_id, data or {})
            except Exception:
                logger.exception("Error in registry event listener")

    # ── client lifecycle ───────────────────────

    def client_connected(self, client_id: str) -> ClientStatus:
        """Register or update a client as connected."""
        now = time.time()

        if client_id not in self._statuses:
            self._statuses[client_id] = ClientStatus(
                client_id=client_id,
                state=ClientState.CONNECTED,
                connected_at=now,
                last_heartbeat=now,
            )
        else:
            status = self._statuses[client_id]
            status.state = ClientState.CONNECTED
            status.connected_at = now
            status.last_heartbeat = now

        # Ensure server-side config exists
        if client_id not in self._configs:
            self._configs[client_id] = self._create_default_config(client_id)
            self._save_config(client_id)

        # Apply display name from config
        cfg = self._configs[client_id]
        if cfg.display_name:
            self._statuses[client_id].display_name = cfg.display_name

        self._emit("client_connected", client_id)
        logger.info("Client connected: %s", client_id)
        return self._statuses[client_id]

    def client_disconnected(self, client_id: str) -> None:
        """Mark a client as disconnected."""
        if client_id in self._statuses:
            self._statuses[client_id].state = ClientState.DISCONNECTED
            self._statuses[client_id].streams = []
        self._emit("client_disconnected", client_id)
        logger.info("Client disconnected: %s", client_id)

    def update_heartbeat(self, client_id: str, streams: list[dict] | None = None) -> None:
        """Update heartbeat timestamp and optionally stream info."""
        status = self._statuses.get(client_id)
        if status is None:
            return

        status.last_heartbeat = time.time()
        status.update_uptime()

        if streams is not None:
            status.streams = [StreamInfo(**s) for s in streams]
            # If we have active streams, mark as streaming
            if any(s.active for s in status.streams):
                status.state = ClientState.STREAMING

    # ── status queries ─────────────────────────

    def get_status(self, client_id: str) -> Optional[ClientStatus]:
        """Get live status for a client."""
        status = self._statuses.get(client_id)
        if status:
            status.update_uptime()
        return status

    def get_all_statuses(self) -> list[ClientStatus]:
        """Get live status for all known clients."""
        for s in self._statuses.values():
            s.update_uptime()
        return list(self._statuses.values())

    def get_connected_client_ids(self) -> list[str]:
        """Return IDs of currently connected clients."""
        return [
            cid for cid, s in self._statuses.items()
            if s.state in (ClientState.CONNECTED, ClientState.STREAMING)
        ]

    # ── config management ──────────────────────

    def get_config(self, client_id: str) -> Optional[ServerClientConfig]:
        """Get server-side config for a client."""
        return self._configs.get(client_id)

    def update_config(self, client_id: str, updates: dict) -> ServerClientConfig:
        """
        Update server-side config for a client.

        Creates a default config if one doesn't exist.  Persists to YAML.
        """
        if client_id not in self._configs:
            self._configs[client_id] = self._create_default_config(client_id)

        cfg = self._configs[client_id]
        for key, value in updates.items():
            if hasattr(cfg, key):
                setattr(cfg, key, value)

        self._save_config(client_id)
        self._emit("config_updated", client_id, updates)
        return cfg

    def get_all_configs(self) -> dict[str, ServerClientConfig]:
        return dict(self._configs)

    # ── recording / OBS status helpers ─────────

    def set_recording_state(self, client_id: str, state: str, **kwargs) -> None:
        """Update recording state for a client."""
        status = self._statuses.get(client_id)
        if status:
            status.recording_state = state
            if "buffer_duration" in kwargs:
                status.buffer_duration_seconds = kwargs["buffer_duration"]
            if "disk_usage" in kwargs:
                status.disk_usage_mb = kwargs["disk_usage"]

    def set_obs_state(self, client_id: str, state: str, port: int = 0) -> None:
        """Update OBS instance state for a client."""
        status = self._statuses.get(client_id)
        if status:
            status.obs_state = state
            if port:
                status.obs_websocket_port = port
        self._emit("obs_status", client_id, {"state": state, "port": port})

    # ── persistence ────────────────────────────

    def _config_path(self, client_id: str) -> Path:
        # Sanitise client_id for filesystem
        safe = client_id.replace("/", "_").replace("..", "_")
        return self.config_dir / f"{safe}.yaml"

    def _save_config(self, client_id: str) -> None:
        cfg = self._configs.get(client_id)
        if cfg is None:
            return
        path = self._config_path(client_id)
        try:
            with open(path, "w") as f:
                yaml.dump(cfg.model_dump(), f, default_flow_style=False, sort_keys=False)
        except Exception:
            logger.exception("Failed to save config for %s", client_id)

    def _load_all_configs(self) -> None:
        """Load all persisted client configs from disk."""
        for path in self.config_dir.glob("*.yaml"):
            try:
                with open(path) as f:
                    data = yaml.safe_load(f)
                if isinstance(data, dict) and "client_id" in data:
                    cfg = ServerClientConfig(**data)
                    self._configs[cfg.client_id] = cfg
                    # Also create a disconnected status entry
                    self._statuses[cfg.client_id] = ClientStatus(
                        client_id=cfg.client_id,
                        display_name=cfg.display_name,
                        state=ClientState.DISCONNECTED,
                    )
                    logger.info("Loaded config for client: %s", cfg.client_id)
            except Exception:
                logger.exception("Failed to load config: %s", path)

    def _create_default_config(self, client_id: str) -> ServerClientConfig:
        return ServerClientConfig(
            client_id=client_id,
            display_name=client_id,
            **self._defaults,
        )
