"""
NDI Recorder — Client entry point.

Orchestrates video capture, NDI streaming, button handling, and WebSocket
communication with the server.
"""

from __future__ import annotations

import argparse
import asyncio
import json
import logging
import signal
import sys
import time
from typing import Optional

import websockets

from client.button import create_button_handler, BaseButtonHandler
from client.capture import CaptureConfig, CaptureManager
from client.client_config import load_config
from client.ndi_sender import NDISenderManager, cleanup_ndi
from shared.constants import MessageType, ndi_stream_name
from shared.models import ClientConfig, WSMessage, StreamInfo

logger = logging.getLogger(__name__)


class RecorderClient:
    """
    Main client orchestrator.

    Manages the lifecycle of capture, NDI sending, button handling,
    and server communication.
    """

    def __init__(self, config: ClientConfig) -> None:
        self.config = config
        self._shutdown_event = asyncio.Event()

        # Components (initialised in start())
        self.capture_mgr: Optional[CaptureManager] = None
        self.ndi_mgr: Optional[NDISenderManager] = None
        self.button_handler: Optional[BaseButtonHandler] = None
        self._ws: Optional[websockets.WebSocketClientProtocol] = None

    # ── lifecycle ───────────────────────────────

    async def start(self) -> None:
        """Initialise all components and begin operation."""
        logger.info("Starting recorder client: %s", self.config.client_id)

        # 1. Build capture sources
        capture_cfg = CaptureConfig(
            device=self.config.capture_device,
            width=self.config.capture_width,
            height=self.config.capture_height,
            fps=self.config.capture_fps,
            source_type="capture",
            index=0,
            with_audio=True,
        )

        camera_cfgs: list[CaptureConfig] = []
        for i in range(self.config.num_cameras):
            if i < len(self.config.camera_devices):
                device = self.config.camera_devices[i]
            else:
                device = f"/dev/video{2 + i * 2}"
            camera_cfgs.append(CaptureConfig(
                device=device,
                width=self.config.camera_width,
                height=self.config.camera_height,
                fps=self.config.camera_fps,
                source_type="cam",
                index=i,
                with_audio=False,
            ))

        self.capture_mgr = CaptureManager(capture_cfg, camera_cfgs)

        # 2. Start capture
        results = self.capture_mgr.start_all()
        for device, ok in results.items():
            if not ok:
                logger.error("CAPTURE FAILED: %s", device)

        # 3. Create NDI senders
        self.ndi_mgr = NDISenderManager()
        for source in self.capture_mgr.all_sources:
            name = ndi_stream_name(
                self.config.client_id,
                source.config.source_type,
                source.config.index,
            )
            self.ndi_mgr.add(name, source, self.config.ndi_group)
        self.ndi_mgr.start_all()

        # 4. Button handler
        self.button_handler = create_button_handler(
            on_press=self._on_button_press,
            gpio_pin=self.config.button_gpio_pin,
            led_pin=self.config.led_gpio_pin,
            backend=self.config.gpio_backend,
        )
        self.button_handler.start()

        # 5. Connect to server (runs until shutdown)
        await self._server_loop()

    async def stop(self) -> None:
        """Gracefully shut down all components."""
        logger.info("Shutting down client %s", self.config.client_id)
        self._shutdown_event.set()

        if self.button_handler:
            self.button_handler.stop()
        if self.ndi_mgr:
            self.ndi_mgr.stop_all()
        if self.capture_mgr:
            self.capture_mgr.stop_all()
        cleanup_ndi()
        logger.info("Client shutdown complete")

    # ── button callback ────────────────────────

    def _on_button_press(self) -> None:
        """Called when the physical button is pressed — sends clip request to server."""
        logger.info("Button pressed — requesting clip save")
        msg = WSMessage(
            type=MessageType.CLIP_REQUEST,
            client_id=self.config.client_id,
            timestamp=time.time(),
            payload={},
        )
        # Schedule the async send from the sync callback
        try:
            loop = asyncio.get_running_loop()
            asyncio.run_coroutine_threadsafe(self._send_ws(msg), loop)
        except RuntimeError:
            logger.warning("No event loop available for button press")

    # ── WebSocket communication ────────────────

    async def _server_loop(self) -> None:
        """
        Maintain a persistent WebSocket connection to the server.

        Reconnects with exponential backoff on failure.
        """
        backoff = 1.0
        max_backoff = 30.0
        url = f"{self.config.server_url}/{self.config.client_id}"

        while not self._shutdown_event.is_set():
            try:
                logger.info("Connecting to server: %s", url)
                async with websockets.connect(url, ping_interval=10, ping_timeout=30) as ws:
                    self._ws = ws
                    backoff = 1.0
                    logger.info("Connected to server")

                    # Send initial status
                    await self._send_status()

                    # Run receive + heartbeat concurrently
                    recv_task = asyncio.create_task(self._receive_loop(ws))
                    heartbeat_task = asyncio.create_task(self._heartbeat_loop())

                    done, pending = await asyncio.wait(
                        {recv_task, heartbeat_task},
                        return_when=asyncio.FIRST_COMPLETED,
                    )
                    for task in pending:
                        task.cancel()

            except (websockets.ConnectionClosed, ConnectionRefusedError, OSError) as e:
                logger.warning("Server connection lost: %s (reconnecting in %.0fs)", e, backoff)
                self._ws = None
                await asyncio.sleep(backoff)
                backoff = min(backoff * 2, max_backoff)

            except asyncio.CancelledError:
                break

    async def _receive_loop(self, ws: websockets.WebSocketClientProtocol) -> None:
        """Process incoming messages from the server."""
        async for raw in ws:
            try:
                msg = WSMessage.model_validate_json(raw)
                await self._handle_server_message(msg)
            except Exception:
                logger.exception("Error processing server message: %s", raw[:200])

    async def _handle_server_message(self, msg: WSMessage) -> None:
        """Handle a message received from the server."""
        if msg.type == MessageType.ACK_CLIP:
            logger.info("Server acknowledged clip request")
            if hasattr(self.button_handler, 'flash_led'):
                self.button_handler.flash_led()

        elif msg.type == MessageType.CONFIG_UPDATE:
            logger.info("Received config update from server: %s", msg.payload)
            # Could hot-reload certain settings here

        elif msg.type == MessageType.SERVER_HEARTBEAT:
            pass  # connection is alive

        else:
            logger.debug("Unknown message type: %s", msg.type)

    async def _heartbeat_loop(self) -> None:
        """Send periodic heartbeats and status to the server."""
        while not self._shutdown_event.is_set():
            await asyncio.sleep(5.0)
            await self._send_status()

    async def _send_status(self) -> None:
        """Send current status to the server."""
        streams: list[dict] = []
        if self.capture_mgr and self.ndi_mgr:
            for source, sender in zip(
                self.capture_mgr.all_sources,
                self.ndi_mgr.senders,
            ):
                streams.append(StreamInfo(
                    name=sender.stream_name,
                    source_type=source.config.source_type,
                    index=source.config.index,
                    width=source.config.width,
                    height=source.config.height,
                    fps=source.actual_fps,
                    active=source.is_running,
                ).model_dump())

        msg = WSMessage(
            type=MessageType.CLIENT_STATUS,
            client_id=self.config.client_id,
            payload={"streams": streams},
        )
        await self._send_ws(msg)

    async def _send_ws(self, msg: WSMessage) -> None:
        """Send a WebSocket message to the server."""
        if self._ws is None:
            logger.debug("No WebSocket connection — dropping message")
            return
        try:
            await self._ws.send(msg.model_dump_json())
        except Exception:
            logger.warning("Failed to send WebSocket message")


# ──────────────────────────────────────────────
# Entry point
# ──────────────────────────────────────────────

def main() -> None:
    """CLI entry point for the recorder client."""
    parser = argparse.ArgumentParser(
        description="NDI Recorder Client",
        formatter_class=argparse.RawDescriptionHelpFormatter,
        epilog="""
Examples:
  # Minimal — auto-detect hostname as ID, connect to server:
  python -m client.main --server ws://192.168.1.100:8080/ws/client

  # Full control from CLI (no config file needed):
  python -m client.main \\
    --id studio-a \\
    --server ws://192.168.1.100:8080/ws/client \\
    --capture-device /dev/video0 \\
    --capture-res 1920x1080 \\
    --num-cameras 2 \\
    --camera-devices /dev/video2,/dev/video4 \\
    --button-pin 17
        """,
    )

    # ── Identity & connection ──────────────────
    parser.add_argument("--config", "-c", help="Path to client config YAML file")
    parser.add_argument("--id", help="Client ID (default: hostname)")
    parser.add_argument("--server", "-s", help="Server WebSocket URL, e.g. ws://192.168.1.100:8080/ws/client")

    # ── Capture card ───────────────────────────
    parser.add_argument("--capture-device", help="V4L2 device for capture card (e.g. /dev/video0)")
    parser.add_argument("--capture-res", help="Capture resolution as WxH (e.g. 1920x1080)")
    parser.add_argument("--capture-fps", type=int, help="Capture card FPS (e.g. 30)")

    # ── Cameras ────────────────────────────────
    parser.add_argument("--num-cameras", type=int, choices=[0, 1, 2, 3], help="Number of cameras (0-3)")
    parser.add_argument("--camera-devices", help="Comma-separated camera device paths (e.g. /dev/video2,/dev/video4)")
    parser.add_argument("--camera-res", help="Camera resolution as WxH (e.g. 1280x720)")
    parser.add_argument("--camera-fps", type=int, help="Camera FPS (e.g. 30)")

    # ── GPIO ───────────────────────────────────
    parser.add_argument("--button-pin", type=int, help="GPIO pin for save button (BCM numbering)")
    parser.add_argument("--led-pin", type=int, help="GPIO pin for status LED (0=disabled)")
    parser.add_argument("--gpio-backend", choices=["auto", "gpiozero", "orangepi", "keyboard"],
                        default=None, help="GPIO backend (auto-detected if not set)")

    # ── NDI ─────────────────────────────────────
    parser.add_argument("--ndi-group", help="NDI group name (default: recorder)")

    # ── Logging ────────────────────────────────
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

    config = load_config(config_path=args.config, client_id=args.id)

    # Apply CLI overrides
    if args.server:
        config.server_url = args.server
    if args.capture_device:
        config.capture_device = args.capture_device
    if args.capture_res:
        w, h = args.capture_res.split("x")
        config.capture_width, config.capture_height = int(w), int(h)
    if args.capture_fps is not None:
        config.capture_fps = args.capture_fps
    if args.num_cameras is not None:
        config.num_cameras = args.num_cameras
    if args.camera_devices:
        config.camera_devices = [d.strip() for d in args.camera_devices.split(",")]
    if args.camera_res:
        w, h = args.camera_res.split("x")
        config.camera_width, config.camera_height = int(w), int(h)
    if args.camera_fps is not None:
        config.camera_fps = args.camera_fps
    if args.button_pin is not None:
        config.button_gpio_pin = args.button_pin
    if args.led_pin is not None:
        config.led_gpio_pin = args.led_pin
    if args.ndi_group:
        config.ndi_group = args.ndi_group
    if args.gpio_backend:
        config.gpio_backend = args.gpio_backend

    client = RecorderClient(config)

    # Handle signals for clean shutdown
    loop = asyncio.new_event_loop()

    def _signal_handler():
        logger.info("Received shutdown signal")
        loop.create_task(client.stop())

    for sig in (signal.SIGINT, signal.SIGTERM):
        loop.add_signal_handler(sig, _signal_handler)

    try:
        loop.run_until_complete(client.start())
    except KeyboardInterrupt:
        loop.run_until_complete(client.stop())
    finally:
        loop.close()


if __name__ == "__main__":
    main()
