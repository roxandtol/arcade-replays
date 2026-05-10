"""
NDI Recorder — Server entry point.

Orchestrates all server components: NDI receivers, recorders,
clip extraction, OBS management, API, WebSocket, and web dashboard.
"""

from __future__ import annotations

import argparse
import asyncio
import logging
import time
from pathlib import Path
from typing import Optional

import psutil
import uvicorn
import yaml
from fastapi import FastAPI, WebSocket
from fastapi.staticfiles import StaticFiles

from server.api.routes import router as api_router, set_server
from server.api.websocket import ClientWSHandler, DashboardWSHandler
from server.client_registry import ClientRegistry
from server.clip_extractor import ClipExtractor
from server.ndi_receiver import NDIReceiverManager
from server.obs_manager import OBSManager
from server.recorder import RecorderManager
from shared.constants import DEFAULT_SERVER_CONFIG, MessageType, RecordingState, ndi_stream_name
from shared.models import SystemStatus

logger = logging.getLogger(__name__)


class RecorderServer:
    """
    Central server coordinating all recording, streaming, and management.
    """

    def __init__(self, config: dict) -> None:
        self.config = config

        # Core components
        self.registry = ClientRegistry(
            config_dir=config.get("config_dir", "config/clients"),
            default_clip_duration=config.get("clip_duration_seconds", 300),
            default_save_path=config.get("save_path", "./clips"),
            default_codec=config.get("recording_codec", "libx265"),
        )

        self.ndi_recv_mgr = NDIReceiverManager()
        self.recorder_mgr = RecorderManager(
            buffer_base_dir=config.get("buffer_dir", "/tmp/recorder"),
        )
        self.clip_extractor = ClipExtractor(
            save_base_path=config.get("save_path", "./clips"),
        )
        self.obs_mgr = OBSManager(
            obs_executable=config.get("obs_executable", "/usr/bin/obs"),
            profiles_dir=config.get("obs_profiles_dir", "./obs_profiles"),
            base_websocket_port=config.get("obs_base_websocket_port", 4455),
        )

        # WebSocket handlers
        self.client_ws = ClientWSHandler(self)
        self.dashboard_ws = DashboardWSHandler(self)

        # FastAPI app
        self.app = self._create_app()

        # Background tasks
        self._status_task: Optional[asyncio.Task] = None

    # ── FastAPI app setup ──────────────────────

    def _create_app(self) -> FastAPI:
        app = FastAPI(
            title="NDI Recorder Server",
            version="1.0.0",
            description="Multi-client video recording and management",
        )

        # REST API
        set_server(self)
        app.include_router(api_router)

        # WebSocket endpoints
        @app.websocket("/ws/client/{client_id}")
        async def ws_client(websocket: WebSocket, client_id: str):
            await self.client_ws.handle(websocket, client_id)

        @app.websocket("/ws/dashboard")
        async def ws_dashboard(websocket: WebSocket):
            await self.dashboard_ws.handle(websocket)

        # Serve web UI
        web_dir = Path(__file__).parent / "web"
        if web_dir.is_dir():
            app.mount("/", StaticFiles(directory=str(web_dir), html=True), name="web")

        # Startup/shutdown hooks
        @app.on_event("startup")
        async def on_startup():
            await self._startup()

        @app.on_event("shutdown")
        async def on_shutdown():
            await self._shutdown()

        return app

    # ── lifecycle ───────────────────────────────

    async def _startup(self) -> None:
        """Initialise background services on server start."""
        logger.info("Server starting up")

        # Start periodic status broadcast
        self._status_task = asyncio.create_task(self._status_broadcast_loop())

        logger.info("Server ready on port %d", self.config.get("port", 8080))

    async def _shutdown(self) -> None:
        """Clean up on server stop."""
        logger.info("Server shutting down")

        if self._status_task:
            self._status_task.cancel()

        self.ndi_recv_mgr.stop_all()
        self.recorder_mgr.stop_all()
        self.obs_mgr.stop_all()

        logger.info("Server shutdown complete")

    # ── stream/recorder management ─────────────

    async def ensure_recorders_for_client(
        self, client_id: str, streams: list[dict]
    ) -> None:
        """
        Ensure NDI receivers and recorders exist for all streams of a client.

        Called when a client reports its streams via heartbeat.
        """
        config = self.registry.get_config(client_id)
        if config is None:
            return

        for stream_data in streams:
            stream_name = stream_data.get("name", "")
            if not stream_name:
                continue

            # Skip if already recording
            if stream_name in self.recorder_mgr.recorders:
                continue

            # Check if stream should be recorded
            if config.enabled_streams and stream_name not in config.enabled_streams:
                continue

            width = stream_data.get("width", 1920)
            height = stream_data.get("height", 1080)
            fps = int(stream_data.get("fps", 30)) or 30

            # Create NDI receiver
            if stream_name not in self.ndi_recv_mgr.receivers:
                recv = self.ndi_recv_mgr.add(
                    stream_name,
                    self.config.get("ndi_group", "recorder"),
                )
                recv.start()
                logger.info("Started NDI receiver for %s", stream_name)

            # Create recorder feeding from the NDI receiver's queue
            recv = self.ndi_recv_mgr.receivers.get(stream_name)
            if recv:
                self.recorder_mgr.create_recorder(
                    stream_name=stream_name,
                    frame_queue=recv.frame_queue,
                    clip_duration=config.clip_duration_seconds,
                    codec=config.recording_codec,
                    preset=config.recording_preset,
                    width=width or 1920,
                    height=height or 1080,
                    fps=fps,
                )
                self.registry.set_recording_state(client_id, RecordingState.RECORDING)
                logger.info("Started recorder for %s", stream_name)

    async def handle_clip_request(self, client_id: str) -> None:
        """Handle a clip save request (from button or API)."""
        config = self.registry.get_config(client_id)
        if config is None:
            logger.error("No config for client %s", client_id)
            return

        self.registry.set_recording_state(client_id, RecordingState.SAVING_CLIP)

        try:
            # Collect segments for all streams of this client
            stream_segments: dict[str, list[Path]] = {}
            for stream_name, recorder in self.recorder_mgr.recorders.items():
                if client_id in stream_name:
                    segments = recorder.get_segments()
                    if segments:
                        stream_segments[stream_name] = segments

            if not stream_segments:
                logger.warning("No segments available for %s", client_id)
                self.registry.set_recording_state(client_id, RecordingState.RECORDING)
                return

            # Run extraction in thread pool (it's CPU/IO intensive)
            loop = asyncio.get_running_loop()
            result = await loop.run_in_executor(
                None,
                self.clip_extractor.extract_all_streams,
                client_id,
                stream_segments,
                config.clip_duration_seconds,
                config.save_path,
            )

            # Broadcast result to dashboards
            await self.dashboard_ws.broadcast_event(
                MessageType.CLIP_SAVED,
                client_id,
                {
                    "clip_id": result.clip_id,
                    "success": result.success,
                    "files": [f.model_dump() for f in result.streams],
                    "duration": result.duration_seconds,
                    "error": result.error,
                },
            )

            logger.info(
                "Clip saved for %s: %s (%.1fs, %d streams)",
                client_id, result.clip_id,
                result.duration_seconds, len(result.streams),
            )

        except Exception:
            logger.exception("Failed to extract clip for %s", client_id)

        finally:
            self.registry.set_recording_state(client_id, RecordingState.RECORDING)

    async def start_obs_for_client(self, client_id: str) -> None:
        """Start an OBS instance for a client."""
        # Collect NDI stream names for this client
        status = self.registry.get_status(client_id)
        if status is None:
            return

        ndi_streams = [s.name for s in status.streams]
        if not ndi_streams:
            # Generate expected names
            config = self.registry.get_config(client_id)
            ndi_streams = [ndi_stream_name(client_id, "capture")]

        self.registry.set_obs_state(client_id, "starting")
        try:
            loop = asyncio.get_running_loop()
            instance = await loop.run_in_executor(
                None,
                self.obs_mgr.start_instance,
                client_id,
                ndi_streams,
            )
            self.registry.set_obs_state(
                client_id, "running", instance.websocket_port
            )
        except Exception:
            logger.exception("Failed to start OBS for %s", client_id)
            self.registry.set_obs_state(client_id, "error")

        await self.dashboard_ws.broadcast_status_update()

    # ── system status ──────────────────────────

    def get_system_status(self) -> SystemStatus:
        """Collect system-level health metrics."""
        mem = psutil.virtual_memory()
        disk = psutil.disk_usage("/")
        net = psutil.net_io_counters()

        return SystemStatus(
            cpu_percent=psutil.cpu_percent(interval=0),
            memory_percent=mem.percent,
            memory_used_gb=round(mem.used / (1024**3), 2),
            memory_total_gb=round(mem.total / (1024**3), 2),
            disk_free_gb=round(disk.free / (1024**3), 2),
            disk_total_gb=round(disk.total / (1024**3), 2),
            active_clients=len(self.registry.get_connected_client_ids()),
            active_recordings=len(self.recorder_mgr.recorders),
            active_obs_instances=len(self.obs_mgr.instances),
        )

    async def _status_broadcast_loop(self) -> None:
        """Periodically broadcast status updates to dashboards."""
        while True:
            try:
                await asyncio.sleep(3.0)
                # Update recorder metrics
                for stream_name, rec in self.recorder_mgr.recorders.items():
                    # Find client_id from stream name
                    from shared.constants import parse_ndi_stream_name
                    parsed = parse_ndi_stream_name(stream_name)
                    if parsed:
                        self.registry.set_recording_state(
                            parsed["client_id"],
                            RecordingState.RECORDING,
                            buffer_duration=rec.get_buffer_duration(),
                            disk_usage=rec.get_disk_usage_mb(),
                        )

                await self.dashboard_ws.broadcast_status_update()
            except asyncio.CancelledError:
                break
            except Exception:
                logger.exception("Status broadcast error")


# ──────────────────────────────────────────────
# Server configuration loading
# ──────────────────────────────────────────────

def load_server_config(config_path: Optional[str] = None) -> dict:
    """Load server configuration from YAML file with defaults."""
    config = dict(DEFAULT_SERVER_CONFIG)

    if config_path:
        path = Path(config_path)
    else:
        path = Path("config/server_config.yaml")

    if path.is_file():
        with open(path) as f:
            data = yaml.safe_load(f)
        if isinstance(data, dict):
            # Flatten nested 'server' and 'defaults' keys
            if "server" in data:
                config.update(data["server"])
            if "defaults" in data:
                config.update(data["defaults"])
            if "obs" in data:
                for k, v in data["obs"].items():
                    config[f"obs_{k}"] = v
            # Top-level overrides
            for k, v in data.items():
                if k not in ("server", "defaults", "obs"):
                    config[k] = v
            logger.info("Loaded server config from %s", path)

    return config


# ──────────────────────────────────────────────
# Entry point
# ──────────────────────────────────────────────

def main() -> None:
    """CLI entry point for the recorder server."""
    parser = argparse.ArgumentParser(description="NDI Recorder Server")
    parser.add_argument("--config", "-c", help="Path to server config YAML")
    parser.add_argument("--host", default=None, help="Bind host")
    parser.add_argument("--port", "-p", type=int, default=None, help="Bind port")
    parser.add_argument(
        "--log-level", default="INFO",
        choices=["DEBUG", "INFO", "WARNING", "ERROR"],
    )
    args = parser.parse_args()

    logging.basicConfig(
        level=getattr(logging, args.log_level),
        format="%(asctime)s [%(name)s] %(levelname)s: %(message)s",
        datefmt="%H:%M:%S",
    )

    config = load_server_config(args.config)
    if args.host:
        config["host"] = args.host
    if args.port:
        config["port"] = args.port

    server = RecorderServer(config)

    uvicorn.run(
        server.app,
        host=config.get("host", "0.0.0.0"),
        port=config.get("port", 8080),
        log_level=args.log_level.lower(),
    )


if __name__ == "__main__":
    main()
