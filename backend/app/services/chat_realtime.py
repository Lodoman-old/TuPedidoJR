"""Conexiones WebSocket del chat.

El servidor envía eventos en tiempo real a cada usuario conectado. Si el
navegador no soporta WebSocket, la ventana de chat sigue actualizándose por
sondeo cada pocos segundos.
"""
from __future__ import annotations

import asyncio
import logging
from collections import defaultdict
from typing import Any

from fastapi import WebSocket

logger = logging.getLogger(__name__)


class ChatConnectionManager:
    def __init__(self) -> None:
        self._connections: dict[str, set[WebSocket]] = defaultdict(set)
        self._lock = asyncio.Lock()

    async def connect(self, user_id: str, websocket: WebSocket) -> None:
        await websocket.accept()
        async with self._lock:
            self._connections[user_id].add(websocket)

    async def disconnect(self, user_id: str, websocket: WebSocket) -> None:
        async with self._lock:
            sockets = self._connections.get(user_id)
            if not sockets:
                return
            sockets.discard(websocket)
            if not sockets:
                self._connections.pop(user_id, None)

    async def send_to_users(
        self, user_ids: set[str] | list[str], payload: dict[str, Any]
    ) -> None:
        targets: list[WebSocket] = []
        async with self._lock:
            for user_id in user_ids:
                targets.extend(self._connections.get(str(user_id), ()))
        for websocket in targets:
            try:
                await websocket.send_json(payload)
            except Exception:
                logger.debug("No se pudo enviar el evento de chat", exc_info=True)


manager = ChatConnectionManager()


async def publish(user_ids: set, payload: dict[str, Any]) -> None:
    cleaned = {str(user_id) for user_id in user_ids if user_id}
    if cleaned:
        await manager.send_to_users(cleaned, payload)
