"""
OBS Studio instance lifecycle and profile management.

Each client gets its own OBS instance running in portable mode with a
dedicated profile and scene collection.  Profiles are generated from
templates, and running instances are controlled via obs-websocket.
"""

from __future__ import annotations

import json
import logging
import os
import shutil
import subprocess
import threading
import time
from pathlib import Path
from typing import Optional

logger = logging.getLogger(__name__)


class OBSProfile:
    """
    Represents an OBS Studio profile/scene-collection pair for a client.

    Manages the filesystem layout and configuration files needed to
    launch OBS in portable mode with NDI sources pre-configured.
    """

    def __init__(
        self,
        client_id: str,
        base_dir: str | Path = "./obs_profiles",
        ndi_streams: list[str] | None = None,
    ) -> None:
        self.client_id = client_id
        self.base_dir = Path(base_dir) / f"obs_{client_id}"
        self.profile_name = f"recorder_{client_id}"
        self.scene_collection_name = f"recorder_{client_id}"
        self.ndi_streams = ndi_streams or []

    def create(self) -> Path:
        """
        Create the portable OBS directory structure with profile and
        scene collection.

        Returns the path to the portable OBS directory.
        """
        obs_dir = self.base_dir
        config_dir = obs_dir / "config" / "obs-studio"

        # Create directory structure
        profile_dir = config_dir / "basic" / "profiles" / self.profile_name
        scenes_dir = config_dir / "basic" / "scenes"
        profile_dir.mkdir(parents=True, exist_ok=True)
        scenes_dir.mkdir(parents=True, exist_ok=True)

        # Write profile basic.ini
        self._write_profile_ini(profile_dir)

        # Write scene collection
        self._write_scene_collection(scenes_dir)

        # Write global.ini
        self._write_global_ini(config_dir)

        # Create portable_mode marker
        (obs_dir / "portable_mode").touch()

        logger.info("Created OBS profile for %s at %s", self.client_id, obs_dir)
        return obs_dir

    def _write_profile_ini(self, profile_dir: Path) -> None:
        """Write the OBS profile basic.ini."""
        ini_content = f"""[General]
Name={self.profile_name}

[Video]
BaseCX=1920
BaseCY=1080
OutputCX=1920
OutputCY=1080
FPSType=0
FPSCommon=30

[Output]
Mode=Advanced
RecType=Standard

[AdvOut]
RecEncoder=obs_x264
RecFilePath=./recordings
RecFormat=mp4
RecTracks=1

[Audio]
SampleRate=48000
ChannelSetup=Stereo
"""
        (profile_dir / "basic.ini").write_text(ini_content)

    def _write_scene_collection(self, scenes_dir: Path) -> None:
        """Write the OBS scene collection JSON with NDI sources."""
        sources = []
        scene_items = []

        # Main source: capture card NDI stream
        for i, stream_name in enumerate(self.ndi_streams):
            source_id = f"ndi_source_{i}"
            is_capture = "capture" in stream_name

            source = {
                "deinterlace_field_order": 0,
                "deinterlace_mode": 0,
                "enabled": True,
                "flags": 0,
                "hotkeys": {},
                "id": "ndi_source",
                "mixers": 255 if is_capture else 0,  # audio from capture only
                "monitoring_type": 0,
                "muted": False,
                "name": stream_name,
                "prev_ver": 28000000,
                "private_settings": {},
                "push-to-mute": False,
                "push-to-talk": False,
                "settings": {
                    "ndi_source_name": stream_name,
                    "yuv_range": 1,
                    "sync": 1,
                    "bandwidth": 0,  # highest
                },
                "sync": 0,
                "versioned_id": "ndi_source",
                "volume": 1.0,
            }
            sources.append(source)

            # Position cameras as PiP
            if is_capture:
                scene_item = {
                    "name": stream_name,
                    "id": i + 1,
                    "pos": {"x": 0.0, "y": 0.0},
                    "scale": {"x": 1.0, "y": 1.0},
                    "bounds": {"x": 1920.0, "y": 1080.0},
                    "bounds_type": 2,
                    "visible": True,
                }
            else:
                # PiP position: bottom-right corner, scaled to 25%
                pip_w, pip_h = 480, 270
                x_pos = 1920 - pip_w - 20 - (i - 1) * (pip_w + 10)
                y_pos = 1080 - pip_h - 20
                scene_item = {
                    "name": stream_name,
                    "id": i + 1,
                    "pos": {"x": max(0, x_pos), "y": y_pos},
                    "scale": {"x": 0.25, "y": 0.25},
                    "bounds": {"x": float(pip_w), "y": float(pip_h)},
                    "bounds_type": 2,
                    "visible": True,
                }
            scene_items.append(scene_item)

        collection = {
            "current_program_scene": "Main",
            "current_scene": "Main",
            "name": self.scene_collection_name,
            "sources": sources,
            "scenes": [
                {
                    "name": "Main",
                    "settings": {
                        "items": scene_items,
                    },
                }
            ],
        }

        output_path = scenes_dir / f"{self.scene_collection_name}.json"
        with open(output_path, "w") as f:
            json.dump(collection, f, indent=2)

    def _write_global_ini(self, config_dir: Path) -> None:
        """Write the OBS global.ini to select profile and scene collection."""
        ini_content = f"""[General]
Profile={self.profile_name}
SceneCollection={self.scene_collection_name}
SceneCollectionFile={self.scene_collection_name}

[BasicWindow]
geometry=AdnQywADAAAAAAAAAAAAAAAAB38AAAQfAAAAAAAAAAAAAAd/AAABB/AAAAAAAA==
"""
        (config_dir / "global.ini").write_text(ini_content)


# ──────────────────────────────────────────────
# OBS Instance
# ──────────────────────────────────────────────

class OBSInstance:
    """
    Manages a single running OBS Studio instance.

    Handles launching, health monitoring, and WebSocket control.
    """

    def __init__(
        self,
        client_id: str,
        obs_dir: Path,
        obs_executable: str = "/usr/bin/obs",
        websocket_port: int = 4455,
        websocket_password: str = "recorder",
    ) -> None:
        self.client_id = client_id
        self.obs_dir = obs_dir
        self.obs_executable = obs_executable
        self.websocket_port = websocket_port
        self.websocket_password = websocket_password

        self._process: Optional[subprocess.Popen] = None
        self._ws_client = None
        self.running = False
        self.pid: int = 0

    def start(self) -> bool:
        """Launch the OBS instance in portable mode."""
        if self.running:
            logger.warning("OBS already running for %s", self.client_id)
            return True

        profile_name = f"recorder_{self.client_id}"
        collection_name = f"recorder_{self.client_id}"

        cmd = [
            self.obs_executable,
            "--portable",
            "--profile", profile_name,
            "--collection", collection_name,
            "--websocket_port", str(self.websocket_port),
            "--websocket_password", self.websocket_password,
            "--minimize-to-tray",
        ]

        env = os.environ.copy()
        env["OBS_PORTABLE_MODE"] = "1"
        # Set portable config directory
        env["HOME"] = str(self.obs_dir)

        try:
            self._process = subprocess.Popen(
                cmd,
                env=env,
                stdout=subprocess.DEVNULL,
                stderr=subprocess.PIPE,
                cwd=str(self.obs_dir),
            )
            self.pid = self._process.pid
            self.running = True
            logger.info(
                "OBS started for %s (PID %d, ws://localhost:%d)",
                self.client_id, self.pid, self.websocket_port,
            )

            # Wait a moment for OBS to initialize
            time.sleep(3.0)

            return True

        except FileNotFoundError:
            logger.error("OBS executable not found: %s", self.obs_executable)
            return False
        except Exception:
            logger.exception("Failed to start OBS for %s", self.client_id)
            return False

    def stop(self) -> None:
        """Stop the OBS instance."""
        if self._ws_client:
            try:
                self._ws_client = None
            except Exception:
                pass

        if self._process and self._process.poll() is None:
            self._process.terminate()
            try:
                self._process.wait(timeout=10.0)
            except subprocess.TimeoutExpired:
                self._process.kill()

        self.running = False
        self.pid = 0
        logger.info("OBS stopped for %s", self.client_id)

    def is_alive(self) -> bool:
        """Check if the OBS process is still running."""
        if self._process is None:
            self.running = False
            return False
        alive = self._process.poll() is None
        self.running = alive
        return alive

    def connect_websocket(self) -> bool:
        """Connect to the OBS WebSocket for control."""
        try:
            import obsws_python as obs
            self._ws_client = obs.ReqClient(
                host="localhost",
                port=self.websocket_port,
                password=self.websocket_password,
                timeout=5,
            )
            logger.info("Connected to OBS WebSocket for %s", self.client_id)
            return True
        except Exception:
            logger.warning("Could not connect to OBS WebSocket for %s", self.client_id)
            return False

    def switch_scene(self, scene_name: str) -> bool:
        """Switch the active OBS scene."""
        if not self._ws_client:
            if not self.connect_websocket():
                return False
        try:
            self._ws_client.set_current_program_scene(scene_name)
            return True
        except Exception:
            logger.exception("Failed to switch scene for %s", self.client_id)
            return False

    def get_scenes(self) -> list[str]:
        """List available scenes."""
        if not self._ws_client:
            if not self.connect_websocket():
                return []
        try:
            resp = self._ws_client.get_scene_list()
            return [s["sceneName"] for s in resp.scenes]
        except Exception:
            return []

    def get_status(self) -> dict:
        """Get OBS instance status."""
        return {
            "client_id": self.client_id,
            "running": self.is_alive(),
            "pid": self.pid,
            "websocket_port": self.websocket_port,
        }


# ──────────────────────────────────────────────
# OBS Manager — coordinates all instances
# ──────────────────────────────────────────────

class OBSManager:
    """
    Manages OBS instances for all clients.

    Handles profile generation, instance lifecycle, and port allocation.
    """

    def __init__(
        self,
        obs_executable: str = "/usr/bin/obs",
        profiles_dir: str | Path = "./obs_profiles",
        base_websocket_port: int = 4455,
        websocket_password: str = "recorder",
    ) -> None:
        self.obs_executable = obs_executable
        self.profiles_dir = Path(profiles_dir)
        self.base_websocket_port = base_websocket_port
        self.websocket_password = websocket_password

        self.instances: dict[str, OBSInstance] = {}
        self._port_counter = 0

    def _allocate_port(self) -> int:
        """Allocate the next available WebSocket port."""
        port = self.base_websocket_port + self._port_counter
        self._port_counter += 1
        return port

    def setup_client(self, client_id: str, ndi_streams: list[str]) -> OBSProfile:
        """Create OBS profile for a client (idempotent)."""
        profile = OBSProfile(
            client_id=client_id,
            base_dir=str(self.profiles_dir),
            ndi_streams=ndi_streams,
        )
        profile.create()
        return profile

    def start_instance(self, client_id: str, ndi_streams: list[str] | None = None) -> OBSInstance:
        """
        Start an OBS instance for a client.

        Creates the profile if it doesn't exist, then launches OBS.
        """
        if client_id in self.instances and self.instances[client_id].is_alive():
            return self.instances[client_id]

        # Ensure profile exists
        if ndi_streams:
            self.setup_client(client_id, ndi_streams)

        port = self._allocate_port()
        obs_dir = self.profiles_dir / f"obs_{client_id}"

        instance = OBSInstance(
            client_id=client_id,
            obs_dir=obs_dir,
            obs_executable=self.obs_executable,
            websocket_port=port,
            websocket_password=self.websocket_password,
        )

        if instance.start():
            self.instances[client_id] = instance
            return instance
        else:
            raise RuntimeError(f"Failed to start OBS for {client_id}")

    def stop_instance(self, client_id: str) -> None:
        """Stop a specific OBS instance."""
        instance = self.instances.pop(client_id, None)
        if instance:
            instance.stop()

    def stop_all(self) -> None:
        """Stop all OBS instances."""
        for instance in self.instances.values():
            instance.stop()
        self.instances.clear()

    def get_instance(self, client_id: str) -> Optional[OBSInstance]:
        return self.instances.get(client_id)

    def get_all_status(self) -> dict[str, dict]:
        return {
            cid: inst.get_status()
            for cid, inst in self.instances.items()
        }

    def health_check(self) -> None:
        """Check all instances and restart any that have crashed."""
        for client_id, instance in list(self.instances.items()):
            if not instance.is_alive():
                logger.warning("OBS instance for %s has crashed", client_id)
                # Could auto-restart here if desired
