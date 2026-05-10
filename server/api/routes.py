"""
REST API routes for the NDI Recorder server.
"""

from __future__ import annotations

import logging
from typing import TYPE_CHECKING

from fastapi import APIRouter, HTTPException
from fastapi.responses import FileResponse

if TYPE_CHECKING:
    from server.main import RecorderServer

logger = logging.getLogger(__name__)

router = APIRouter(prefix="/api")


# The server instance is injected at startup via set_server()
_server: RecorderServer | None = None


def set_server(server: RecorderServer) -> None:
    global _server
    _server = server


def _get_server() -> RecorderServer:
    if _server is None:
        raise HTTPException(500, "Server not initialized")
    return _server


# ──────────────────────────────────────────────
# Client endpoints
# ──────────────────────────────────────────────

@router.get("/clients")
async def list_clients():
    """List all clients and their current status."""
    server = _get_server()
    statuses = server.registry.get_all_statuses()
    configs = server.registry.get_all_configs()
    recorder_status = server.recorder_mgr.get_all_status()

    return {
        "clients": [
            {
                **s.model_dump(),
                "config": configs.get(s.client_id, {}).model_dump()
                    if s.client_id in configs else {},
                "recorders": {
                    k: v for k, v in recorder_status.items()
                    if s.client_id in k
                },
            }
            for s in statuses
        ]
    }


@router.get("/clients/{client_id}")
async def get_client(client_id: str):
    """Get details for a specific client."""
    server = _get_server()
    status = server.registry.get_status(client_id)
    if status is None:
        raise HTTPException(404, f"Client not found: {client_id}")

    config = server.registry.get_config(client_id)
    return {
        "status": status.model_dump(),
        "config": config.model_dump() if config else {},
    }


@router.put("/clients/{client_id}/config")
async def update_client_config(client_id: str, config: dict):
    """Update server-side configuration for a client."""
    server = _get_server()
    updated = server.registry.update_config(client_id, config)
    return {"config": updated.model_dump()}


@router.post("/clients/{client_id}/clip")
async def trigger_clip(client_id: str):
    """Manually trigger a clip save for a client."""
    server = _get_server()
    status = server.registry.get_status(client_id)
    if status is None:
        raise HTTPException(404, f"Client not found: {client_id}")

    import asyncio
    asyncio.create_task(server.handle_clip_request(client_id))
    return {"message": "Clip extraction started", "client_id": client_id}


@router.get("/clients/{client_id}/clips")
async def list_clips(client_id: str):
    """List saved clips for a client."""
    server = _get_server()
    clips = server.clip_extractor.list_clips(client_id)
    return {"clips": clips, "client_id": client_id}


@router.delete("/clients/{client_id}/clips/{filename}")
async def delete_clip(client_id: str, filename: str):
    """Delete a saved clip."""
    server = _get_server()
    clip_dir = server.clip_extractor.save_base_path / client_id
    file_path = clip_dir / filename

    if not file_path.is_file():
        raise HTTPException(404, "Clip not found")

    server.clip_extractor.delete_clip(str(file_path))
    return {"message": "Clip deleted"}


@router.get("/clients/{client_id}/clips/{filename}/download")
async def download_clip(client_id: str, filename: str):
    """Download a saved clip file."""
    server = _get_server()
    clip_dir = server.clip_extractor.save_base_path / client_id
    file_path = clip_dir / filename

    if not file_path.is_file():
        raise HTTPException(404, "Clip not found")

    return FileResponse(
        path=str(file_path),
        filename=filename,
        media_type="video/mp4",
    )


# ──────────────────────────────────────────────
# OBS endpoints
# ──────────────────────────────────────────────

@router.get("/obs/instances")
async def list_obs_instances():
    """List all OBS instances."""
    server = _get_server()
    return {"instances": server.obs_mgr.get_all_status()}


@router.post("/obs/{client_id}/start")
async def start_obs(client_id: str):
    """Start an OBS instance for a client."""
    server = _get_server()
    try:
        import asyncio
        asyncio.create_task(server.start_obs_for_client(client_id))
        return {"message": f"Starting OBS for {client_id}"}
    except Exception as e:
        raise HTTPException(500, str(e))


@router.post("/obs/{client_id}/stop")
async def stop_obs(client_id: str):
    """Stop an OBS instance."""
    server = _get_server()
    server.obs_mgr.stop_instance(client_id)
    server.registry.set_obs_state(client_id, "stopped")
    return {"message": f"OBS stopped for {client_id}"}


@router.get("/obs/{client_id}/status")
async def obs_status(client_id: str):
    """Get OBS instance status."""
    server = _get_server()
    instance = server.obs_mgr.get_instance(client_id)
    if instance is None:
        return {"running": False, "client_id": client_id}
    return instance.get_status()


# ──────────────────────────────────────────────
# System endpoints
# ──────────────────────────────────────────────

@router.get("/system/status")
async def system_status():
    """Get server system health metrics."""
    server = _get_server()
    return server.get_system_status().model_dump()
