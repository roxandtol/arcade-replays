"""
WebSocket handlers for client connections and dashboard updates.
"""

from __future__ import annotations

import asyncio
import json
import logging
import time
from typing import TYPE_CHECKING

from fastapi import WebSocket, WebSocketDisconnect

from shared.constants import MessageType
from shared.models import WSMessage

if TYPE_CHECKING:
    from server.main import RecorderServer

logger = logging.getLogger(__name__)


class ClientWSHandler:
    """
    Handles WebSocket connections from SBC clients.

    Each client maintains a persistent connection for:
    - Heartbeats and status updates
    - Button press (clip request) events
    - Config push from server to client
    """

    def __init__(self, server: RecorderServer) -> None:
        self.server = server
        self.connections: dict[str, WebSocket] = {}

    async def handle(self, websocket: WebSocket, client_id: str) -> None:
        """Handle a client WebSocket connection."""
        await websocket.accept()
        self.connections[client_id] = websocket

        # Register client
        self.server.registry.client_connected(client_id)
        await self.server.dashboard_ws.broadcast_event(
            MessageType.CLIENT_CONNECTED, client_id, {}
        )

        logger.info("Client WebSocket connected: %s", client_id)

        try:
            while True:
                raw = await websocket.receive_text()
                try:
                    msg = WSMessage.model_validate_json(raw)
                    await self._handle_message(msg, websocket)
                except Exception:
                    logger.exception("Error processing client message")

        except WebSocketDisconnect:
            logger.info("Client WebSocket disconnected: %s", client_id)
        except Exception:
            logger.exception("Client WebSocket error: %s", client_id)
        finally:
            self.connections.pop(client_id, None)
            self.server.registry.client_disconnected(client_id)
            await self.server.dashboard_ws.broadcast_event(
                MessageType.CLIENT_DISCONNECTED, client_id, {}
            )

    async def _handle_message(self, msg: WSMessage, websocket: WebSocket) -> None:
        """Process a message from a client."""
        if msg.type == MessageType.CLIENT_STATUS:
            # Update registry with stream info
            streams = msg.payload.get("streams", [])
            self.server.registry.update_heartbeat(msg.client_id, streams)

            # Ensure recorders exist for new streams
            await self.server.ensure_recorders_for_client(msg.client_id, streams)

            # Broadcast to dashboard
            await self.server.dashboard_ws.broadcast_status_update()

        elif msg.type == MessageType.CLIP_REQUEST:
            logger.info("Clip request from %s", msg.client_id)

            # Acknowledge immediately
            ack = WSMessage(
                type=MessageType.ACK_CLIP,
                client_id=msg.client_id,
            )
            await websocket.send_text(ack.model_dump_json())

            # Extract clip in background
            asyncio.create_task(
                self.server.handle_clip_request(msg.client_id)
            )

        elif msg.type == MessageType.CLIENT_HEARTBEAT:
            self.server.registry.update_heartbeat(msg.client_id)

    async def send_to_client(self, client_id: str, msg: WSMessage) -> None:
        """Send a message to a specific client."""
        ws = self.connections.get(client_id)
        if ws:
            try:
                await ws.send_text(msg.model_dump_json())
            except Exception:
                logger.warning("Failed to send to client %s", client_id)


class DashboardWSHandler:
    """
    Handles WebSocket connections from the web dashboard.

    Broadcasts real-time updates about client status, clip events,
    and system health to all connected dashboard clients.
    """

    def __init__(self, server: RecorderServer) -> None:
        self.server = server
        self.connections: list[WebSocket] = []

    async def handle(self, websocket: WebSocket) -> None:
        """Handle a dashboard WebSocket connection."""
        await websocket.accept()
        self.connections.append(websocket)
        logger.info("Dashboard connected (%d total)", len(self.connections))

        # Send initial state
        await self._send_full_state(websocket)

        try:
            while True:
                # Dashboard sends commands (config changes, manual triggers)
                raw = await websocket.receive_text()
                try:
                    data = json.loads(raw)
                    await self._handle_dashboard_command(data)
                except Exception:
                    logger.exception("Error processing dashboard message")

        except WebSocketDisconnect:
            pass
        except Exception:
            logger.exception("Dashboard WebSocket error")
        finally:
            if websocket in self.connections:
                self.connections.remove(websocket)
            logger.info("Dashboard disconnected (%d remaining)", len(self.connections))

    async def _send_full_state(self, websocket: WebSocket) -> None:
        """Send the complete current state to a newly connected dashboard."""
        statuses = self.server.registry.get_all_statuses()
        recorder_status = self.server.recorder_mgr.get_all_status()
        obs_status = self.server.obs_mgr.get_all_status()
        system_status = self.server.get_system_status()

        state = {
            "type": "full_state",
            "clients": [s.model_dump() for s in statuses],
            "recorders": recorder_status,
            "obs": obs_status,
            "system": system_status.model_dump(),
            "timestamp": time.time(),
        }
        await websocket.send_text(json.dumps(state))

    async def _handle_dashboard_command(self, data: dict) -> None:
        """Process a command from the dashboard."""
        cmd = data.get("command")
        client_id = data.get("client_id", "")

        if cmd == "save_clip":
            asyncio.create_task(self.server.handle_clip_request(client_id))

        elif cmd == "update_config":
            config = data.get("config", {})
            self.server.registry.update_config(client_id, config)
            await self.broadcast_status_update()

        elif cmd == "start_obs":
            asyncio.create_task(self.server.start_obs_for_client(client_id))

        elif cmd == "stop_obs":
            self.server.obs_mgr.stop_instance(client_id)
            self.server.registry.set_obs_state(client_id, "stopped")
            await self.broadcast_status_update()

        elif cmd == "refresh":
            for ws in self.connections:
                await self._send_full_state(ws)

    async def broadcast_event(self, event_type: str, client_id: str, data: dict) -> None:
        """Broadcast an event to all connected dashboards."""
        msg = {
            "type": event_type,
            "client_id": client_id,
            "data": data,
            "timestamp": time.time(),
        }
        text = json.dumps(msg)
        dead: list[WebSocket] = []
        for ws in self.connections:
            try:
                await ws.send_text(text)
            except Exception:
                dead.append(ws)
        for ws in dead:
            self.connections.remove(ws)

    async def broadcast_status_update(self) -> None:
        """Broadcast current status to all dashboards."""
        if not self.connections:
            return

        statuses = self.server.registry.get_all_statuses()
        recorder_status = self.server.recorder_mgr.get_all_status()
        obs_status = self.server.obs_mgr.get_all_status()

        msg = {
            "type": "status_update",
            "clients": [s.model_dump() for s in statuses],
            "recorders": recorder_status,
            "obs": obs_status,
            "timestamp": time.time(),
        }
        text = json.dumps(msg)
        dead: list[WebSocket] = []
        for ws in self.connections:
            try:
                await ws.send_text(text)
            except Exception:
                dead.append(ws)
        for ws in dead:
            self.connections.remove(ws)
