"""WebSocket de notificaciones de chat en tiempo real."""
from __future__ import annotations

import logging

from fastapi import APIRouter, Query, WebSocket, WebSocketDisconnect

from app.core.security import decode_access_token
from app.services.chat_realtime import manager

logger = logging.getLogger(__name__)

router = APIRouter()


@router.websocket("/ws/chat")
async def chat_socket(websocket: WebSocket, token: str = Query(default="")):
    payload = decode_access_token(token) if token else None
    user_id = str(payload.get("sub")) if payload else ""
    if not user_id:
        await websocket.close(code=4401)
        return

    await manager.connect(user_id, websocket)
    try:
        while True:
            await websocket.receive_text()
    except WebSocketDisconnect:
        pass
    except Exception:
        logger.debug("Conexión WebSocket de chat cerrada", exc_info=True)
    finally:
        await manager.disconnect(user_id, websocket)
