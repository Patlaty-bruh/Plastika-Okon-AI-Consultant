"""HTTP-эндпоинты backend'а: только healthcheck (сообщения приходят через Long Polling)."""

from __future__ import annotations

from fastapi import APIRouter


def build_router() -> APIRouter:
    router = APIRouter()

    @router.get("/health")
    async def health() -> dict[str, str]:
        return {"status": "ok"}

    return router
