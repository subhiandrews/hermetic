"""A small HTTP service with the races `hermetic load --profile concurrency` looks for, each one
real and switchable, for the end-to-end test of that profile.

`make_app(racy=True)` has three bugs that only show when requests come at once:

- `POST /users` looks for a taken email, waits, then writes: a burst of one sign-up makes several
  accounts, though a lone repeat is refused with 409.
- `POST /orders` stores an idempotency key only once its order is made: a burst with one key makes
  an order per request, each answered with its own id.
- `PUT /notes/{slug}` writes the title, waits (longer the fewer updates were running when it came),
  then writes the text: competing updates leave a note with one's title and another's text.

`make_app(racy=False)` is the same service with each of them held under a lock, as a fix would be.
The waits are long next to the spread of a burst on a loaded machine, so the races happen every
time and the fixed service never has one.
"""

from __future__ import annotations

import asyncio
import uuid
from collections import defaultdict
from contextlib import AbstractAsyncContextManager, nullcontext
from typing import Annotated, Any

from fastapi import FastAPI, Header, HTTPException
from pydantic import BaseModel

WAIT_S = 0.3


class Account(BaseModel):
    email: str
    password: str


class SignUp(BaseModel):
    user: Account


class Order(BaseModel):
    n: int


class NoteFields(BaseModel):
    title: str
    text: str


class NoteUpdate(BaseModel):
    note: NoteFields


def make_app(*, racy: bool) -> FastAPI:
    app = FastAPI(title="Racy", version="1")
    emails: set[str] = set()
    orders: dict[str, dict[str, int]] = {}
    notes: dict[str, dict[str, str]] = {}
    running = 0
    made = 0
    signing_up = asyncio.Lock()
    keys: defaultdict[str, asyncio.Lock] = defaultdict(asyncio.Lock)
    updating: defaultdict[str, asyncio.Lock] = defaultdict(asyncio.Lock)

    def held(lock: asyncio.Lock) -> AbstractAsyncContextManager[Any]:
        return nullcontext() if racy else lock

    @app.post("/users", operation_id="signUp", status_code=201)
    async def sign_up(body: SignUp) -> dict[str, Any]:
        async with held(signing_up):
            taken = body.user.email in emails
            await asyncio.sleep(WAIT_S)
            if taken:
                raise HTTPException(409, "email taken")
            emails.add(body.user.email)
        return {"user": {"email": body.user.email}}

    @app.post("/orders", operation_id="placeOrder")
    async def place_order(
        body: Order, idempotency_key: Annotated[str, Header(alias="Idempotency-Key")]
    ) -> dict[str, int]:
        nonlocal made
        async with held(keys[idempotency_key]):
            if idempotency_key in orders:
                return orders[idempotency_key]
            await asyncio.sleep(WAIT_S)
            made += 1
            orders[idempotency_key] = {"id": made, "n": body.n}
            return orders[idempotency_key]

    @app.post("/notes", operation_id="createNote", status_code=201)
    async def create_note(body: NoteFields) -> dict[str, Any]:
        slug = uuid.uuid4().hex
        notes[slug] = body.model_dump()
        return {"note": {"slug": slug, **notes[slug]}}

    @app.get("/notes/{slug}", operation_id="getNote")
    async def get_note(slug: str) -> dict[str, Any]:
        if slug not in notes:
            raise HTTPException(404, "no such note")
        return {"note": {"slug": slug, **notes[slug]}}

    @app.put("/notes/{slug}", operation_id="updateNote")
    async def update_note(slug: str, body: NoteUpdate) -> dict[str, Any]:
        nonlocal running
        if slug not in notes:
            raise HTTPException(404, "no such note")
        async with held(updating[slug]):
            note = notes[slug]
            running += 1
            try:
                note["title"] = body.note.title
                await asyncio.sleep(WAIT_S / running)
                note["text"] = body.note.text
            finally:
                running -= 1
        return {"note": {"slug": slug, **note}}

    return app
