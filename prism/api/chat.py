"""Data plane: ``POST /v1/chat/completions`` (OpenAI-compatible).

Deliberately thin: read the raw request, hand it to ``ChatService``, turn the
result into a JSON or SSE response. All decisions live in the service.
"""

from __future__ import annotations

from starlette.requests import Request
from starlette.responses import JSONResponse, Response, StreamingResponse

from prism.core.chat_service import ChatService


async def chat_completions(request: Request) -> Response:
    service: ChatService = request.app.state.container.chat_service
    result = await service.handle(
        raw_body=await request.body(),
        authorization=request.headers.get("authorization"),
        cache_control=request.headers.get("cache-control"),
    )
    if result.stream is not None:
        return StreamingResponse(result.stream, status_code=result.status_code,
                                 headers=result.headers, media_type="text/event-stream")
    return JSONResponse(result.body, status_code=result.status_code, headers=result.headers)


async def list_models(request: Request) -> Response:
    """``GET /v1/models``: aliases and models a caller can request (no provider details)."""
    catalog = request.app.state.container.catalog
    names = ["auto", *catalog.aliases, *catalog.model_to_provider]
    return JSONResponse({"object": "list", "data": [{"id": n, "object": "model", "owned_by": "prism"} for n in names]})
