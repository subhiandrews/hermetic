"""A tiny real service for the mutation tests: a FastAPI app on a free local port, with a log of
every request it received, byte for byte."""

from __future__ import annotations

import socket
import threading
import time
from collections.abc import Iterator
from contextlib import contextmanager
from dataclasses import dataclass, field
from typing import Any

import uvicorn
from fastapi import FastAPI, Header, Request, Response
from fastapi.responses import JSONResponse

SPEC = """\
openapi: 3.0.3
info: {title: Items, version: "1.0"}
servers: [{url: /api}]
components:
  securitySchemes:
    key: {type: apiKey, in: header, name: X-Key}
  schemas:
    Item:
      type: object
      required: [id, name]
      properties:
        id: {type: integer}
        name: {type: string}
        tags: {type: array, items: {type: string}}
paths:
  /items:
    get:
      operationId: listItems
      responses:
        "200":
          description: ok
          content:
            application/json:
              schema: {type: array, items: {$ref: "#/components/schemas/Item"}}
    post:
      operationId: createItem
      requestBody:
        content:
          application/json:
            schema: {type: object, properties: {name: {type: string}}}
      responses:
        "201":
          description: created
          content:
            application/json:
              schema: {$ref: "#/components/schemas/Item"}
  /items/{item_id}:
    get:
      operationId: getItem
      parameters:
        - {name: item_id, in: path, required: true, schema: {type: integer}}
      responses:
        "200":
          description: ok
          content:
            application/json:
              schema: {$ref: "#/components/schemas/Item"}
        "404": {description: missing}
  /secure:
    get:
      operationId: getSecure
      security: [{key: []}]
      responses:
        "200":
          description: ok
          content:
            application/json:
              schema:
                type: object
                required: [ok]
                properties: {ok: {type: boolean}}
        "401": {description: denied}
"""


@dataclass
class Seen:
    method: str
    raw_path: bytes
    query: bytes
    headers: dict[str, str]
    body: bytes


@dataclass
class Upstream:
    port: int
    seen: list[Seen] = field(default_factory=list)

    @property
    def url(self) -> str:
        return f"http://127.0.0.1:{self.port}/api"


def build_app(seen: list[Seen]) -> Any:
    app = FastAPI()
    item = {"id": 1, "name": "widget", "tags": ["a", "b"]}

    @app.get("/api/items")
    def list_items() -> list[dict[str, Any]]:
        return [item]

    @app.post("/api/items", status_code=201)
    async def create_item(request: Request) -> dict[str, Any]:
        return {**item, "name": (await request.json()).get("name", "widget")}

    @app.get("/api/items/{item_id}")
    def get_item(item_id: int) -> Response:
        if item_id not in (1, 7):
            return JSONResponse({"detail": "missing"}, status_code=404)
        if item_id == 7:  # deeper than the JSON parser's recursion limit
            return Response("[" * 200000 + "]" * 200000, media_type="application/json")
        return JSONResponse(item)

    @app.get("/api/secure")
    def secure(x_key: str | None = Header(default=None)) -> Response:
        if x_key != "secret":
            return JSONResponse({"detail": "no"}, status_code=401)
        return JSONResponse({"ok": True})

    @app.get("/api/cookie")
    def cookie() -> Response:
        return Response("{}", media_type="application/json", headers={"Set-Cookie": "sid=abc"})

    @app.get("/api/raw")
    def raw() -> Response:
        response = Response("{}", media_type="application/json")
        response.raw_headers.append((b"x-raw", b"caf\xc3\xa9"))
        return response

    @app.get("/api/redirect")
    def redirect() -> Response:
        return Response(status_code=302, headers={"Location": "/api/items"})

    @app.api_route("/api/big", methods=["GET", "HEAD"])
    def big() -> Response:
        return Response(b"x" * 5000, media_type="text/plain")

    async def recording(scope: Any, receive: Any, send: Any) -> None:
        if scope["type"] != "http":
            await app(scope, receive, send)
            return
        chunks: list[bytes] = []

        async def tee() -> Any:
            message = await receive()
            if message["type"] == "http.request":
                chunks.append(message.get("body", b""))
            return message

        seen.append(
            Seen(
                scope["method"],
                scope.get("raw_path", b""),
                scope.get("query_string", b""),
                {k.decode(): v.decode() for k, v in scope["headers"]},
                b"",
            )
        )
        try:
            await app(scope, tee, send)
        finally:
            seen[-1].body = b"".join(chunks)

    return recording


@contextmanager
def serve_upstream() -> Iterator[Upstream]:
    seen: list[Seen] = []
    sock = socket.socket()
    sock.bind(("127.0.0.1", 0))
    sock.listen(64)
    server = uvicorn.Server(
        uvicorn.Config(build_app(seen), log_level="error", lifespan="off", http="h11")
    )
    thread = threading.Thread(target=server.run, kwargs={"sockets": [sock]}, daemon=True)
    thread.start()
    deadline = time.monotonic() + 15
    while not server.started and time.monotonic() < deadline:
        time.sleep(0.01)
    try:
        yield Upstream(sock.getsockname()[1], seen)
    finally:
        server.should_exit = True
        thread.join(timeout=15)
        sock.close()
