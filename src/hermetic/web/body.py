"""Reading a request body safely: the one place a route's body is read and parsed.

A body is untrusted. It is read with a size limit (413 as soon as it is known to be larger, from
`Content-Length` or from what has arrived), then parsed and validated in a worker thread, so a
hostile document cannot hold the event loop, and every way a parse can fail (not UTF-8, not JSON,
100 000 nested brackets, an integer of thousands of digits, the wrong types) is a 422 whose text
names where and what, never the input.
"""

from __future__ import annotations

import json
from typing import Any

from fastapi import HTTPException, Request
from pydantic import BaseModel, ValidationError
from starlette.concurrency import run_in_threadpool

MAX_JSON_BYTES = 64 * 1024  # a sign-in or a registration is a few hundred bytes
MAX_PROBLEMS = 20  # a body of thousands of unknown keys must not get thousands of lines back


async def read_limited(request: Request, limit: int, what: str = "the request body") -> bytes:
    """The request body, refused with 413 as soon as it is known to exceed `limit` bytes."""
    declared = request.headers.get("content-length", "")
    if declared.isdigit() and int(declared) > limit:
        raise HTTPException(413, f"{what} is too large")
    chunks: list[bytes] = []
    total = 0
    async for chunk in request.stream():
        total += len(chunk)
        if total > limit:
            raise HTTPException(413, f"{what} is too large")
        chunks.append(chunk)
    return b"".join(chunks)


def _where(model: type[BaseModel], part: str | int) -> str | int:
    """A location element as the client may see it: a declared field or a position, else "*"
    (pydantic puts a client-chosen key in the location)."""
    return part if isinstance(part, int) or part in model.model_fields else "*"


def _parse[M: BaseModel](raw: bytes, model: type[M]) -> M:
    try:
        data: Any = json.loads(raw)
    except (ValueError, RecursionError):  # not UTF-8, not JSON, too deep, too many digits
        raise HTTPException(422, "the body is not valid JSON") from None
    try:
        return model.model_validate(data)
    except ValidationError as exc:
        problems = [
            {"loc": [_where(model, part) for part in e["loc"]], "msg": e["msg"]}
            for e in exc.errors(include_input=False, include_url=False, include_context=False)[
                :MAX_PROBLEMS
            ]
        ]
        raise HTTPException(422, problems) from None


async def parse_json[M: BaseModel](
    request: Request, model: type[M], limit: int = MAX_JSON_BYTES
) -> M:
    """The request's JSON body as `model`, or 413 (too large) or 422 (not valid)."""
    raw = await read_limited(request, limit)
    return await run_in_threadpool(_parse, raw, model)
