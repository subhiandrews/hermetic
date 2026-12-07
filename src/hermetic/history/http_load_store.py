"""A LoadStore over a Hermetic server's HTTP API, so load runs can be kept centrally.

It is the client of `POST /api/services/<service>/loads` (save), `GET
/api/services/<service>/loads/<load_id>`, `GET /api/services/<service>/loads` and `GET
/api/loads`. The address, token and transport rules are those of `HttpRunStore` (`HttpApi`).
"""

from __future__ import annotations

from pydantic import TypeAdapter, ValidationError

from hermetic.contract.load import MAX_LOAD_LIMIT, LoadRun, LoadSummary
from hermetic.history.http_store import HttpApi, segment
from hermetic.history.load_store import LoadNotFoundError, LoadStoreError
from hermetic.history.store import is_valid_run_id
from hermetic.service import is_valid_service

Summaries = list[LoadSummary]  # alias: `list` is shadowed by the method inside the class
_SUMMARIES = TypeAdapter(Summaries)


class HttpLoadStore(HttpApi):
    _error = LoadStoreError

    def save_load(self, run: LoadRun) -> None:
        response = self._send(
            "POST", f"/api/services/{segment(run.service)}/loads", body=run.model_dump_json()
        )
        self._check(response)

    def get_load(self, service: str, load_id: str) -> LoadRun:
        if not (is_valid_service(service) and is_valid_run_id(load_id)):  # nothing can have it
            raise LoadNotFoundError(f"no load run {load_id!r} for service {service!r}")
        path = f"/api/services/{segment(service)}/loads/{segment(load_id)}"
        response = self._send("GET", path)
        if response.status_code == 404:
            raise LoadNotFoundError(f"no load run {load_id!r} for service {service!r}")
        self._check(response)
        try:
            run = LoadRun.model_validate_json(response.content)
        except ValidationError as exc:
            raise LoadStoreError(f"{self._where} sent a load run that is not valid") from exc
        if (run.service, run.load_id) != (service, load_id):  # not the run that was asked for
            raise LoadStoreError(f"{self._where} sent a different load run than the one asked for")
        return run

    def list_loads(self, service: str | None = None, *, limit: int) -> Summaries:
        if limit < 1 or (service is not None and not is_valid_service(service)):
            return []  # nothing is asked for, or nothing can be filed there: no request
        path = "/api/loads" if service is None else f"/api/services/{segment(service)}/loads"
        response = self._send("GET", path, limit=min(limit, MAX_LOAD_LIMIT))
        self._check(response)
        summaries = self._parse(_SUMMARIES, response)
        return summaries[:limit]  # a server that sent more than asked is not trusted to cut
