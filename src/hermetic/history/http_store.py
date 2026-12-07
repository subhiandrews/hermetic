"""A RunStore over a Hermetic server's HTTP API, so runs can be kept centrally."""

from __future__ import annotations

from collections.abc import Sequence
from typing import Any
from urllib.parse import quote, urlsplit

import httpx
from pydantic import BaseModel, TypeAdapter, ValidationError

from hermetic.contract.coverage import RunCoverage
from hermetic.contract.record import (
    Cause,
    FailedCurls,
    ResultsPage,
    RunCanary,
    RunRecord,
    RunSummary,
    ServiceSummary,
    TestResult,
    TestStatus,
)
from hermetic.history.store import (
    ResultNotFoundError,
    RunNotFoundError,
    RunStoreError,
    is_valid_run_id,
)
from hermetic.net import LOOPBACK_NAMES, is_header_token
from hermetic.redact import redact_url
from hermetic.service import is_valid_service

LIST_LIMIT = 10_000  # the server's largest page; a longer history lists its newest runs
Summaries = list[RunSummary]  # aliases: `list` is shadowed by the method inside the class
Services = list[ServiceSummary]
_SUMMARIES = TypeAdapter(Summaries)
_SERVICES = TypeAdapter(Services)


def segment(value: str) -> str:
    return quote(value, safe="")


class HttpApi:
    """A client of `hermetic serve`: the address and token checks, and how a request is sent.

    How the token is kept safe is described under "Central history" in docs/architecture.md.
    The run store and the load store share it, so neither can send a credential the other
    would refuse. `_error` is the exception a failure raises, so each store keeps its own.
    """

    _error: type[RunStoreError] = RunStoreError

    def __init__(
        self,
        base_url: str,
        *,
        token: str | None = None,
        timeout: float = 30.0,
        client: httpx.Client | None = None,
    ) -> None:
        try:
            parts = urlsplit(base_url)
            hostname = parts.hostname
            parts.port  # noqa: B018  (reading it validates the port; it raises for a bad one)
        except ValueError as exc:
            raise self._error(f"not a server address: {redact_url(base_url)}") from exc
        if parts.scheme not in ("http", "https") or not hostname:
            raise self._error(f"not a server address: {redact_url(base_url)}")
        # Checked here because httpx would fail when sending, with a message that quotes the token.
        if token and not is_header_token(token):
            raise self._error("the API token cannot be sent: use printable ASCII, no spaces")
        # Credentials in the address are sent too (as Basic auth), so they count like the token.
        carries_secret = token or parts.username or parts.password
        if carries_secret and parts.scheme == "http" and hostname not in LOOPBACK_NAMES:
            raise self._error(
                f"refusing to send credentials to {hostname} over plain http; use https"
            )
        self._where = hostname
        self._token = token
        try:
            # trust_env=False: a proxy named in the environment must not see the token, and
            # loopback is not exempt from it.
            self._client = client or httpx.Client(
                base_url=base_url, timeout=timeout, follow_redirects=False, trust_env=False
            )
        except httpx.InvalidURL as exc:
            raise self._error(f"not a server address: {redact_url(base_url)}") from exc

    def _send(
        self,
        method: str,
        path: str,
        *,
        body: str | None = None,
        limit: int | None = None,
        params: dict[str, Any] | None = None,
    ) -> httpx.Response:
        headers = {"Authorization": f"Bearer {self._token}"} if self._token else {}
        if body is not None:
            headers["Content-Type"] = "application/json"
        if limit is not None:
            params = {"limit": limit}
        try:
            return self._client.request(method, path, content=body, params=params, headers=headers)
        except httpx.HTTPError as exc:  # the message can quote the URL, so only the kind is kept
            raise self._error(f"cannot reach {self._where} ({type(exc).__name__})") from exc

    def _check(self, response: httpx.Response) -> None:
        status = response.status_code
        if status in (401, 403):
            raise self._error(f"{self._where} refused the request (HTTP {status}): check the token")
        if not 200 <= status < 300:  # redirects are not followed, so a 3xx stored nothing
            raise self._error(f"{self._where} answered HTTP {status}")

    def _parse[T](self, adapter: TypeAdapter[T], response: httpx.Response) -> T:
        try:
            return adapter.validate_json(response.content)
        except ValidationError as exc:
            raise self._error(f"{self._where} sent a reply that is not valid") from exc


class HttpRunStore(HttpApi):
    """Talks to `hermetic serve`: `POST /api/services/<service>/runs` to save, `GET` to read."""

    def save(self, record: RunRecord) -> None:
        response = self._send(
            "POST", f"/api/services/{segment(record.service)}/runs", body=record.model_dump_json()
        )
        self._check(response)

    def get(self, service: str, run_id: str) -> RunRecord:
        if not (is_valid_service(service) and is_valid_run_id(run_id)):  # nothing can have it
            raise RunNotFoundError(f"no run {run_id!r} for service {service!r}")
        response = self._send("GET", f"/api/services/{segment(service)}/runs/{segment(run_id)}")
        if response.status_code == 404:
            raise RunNotFoundError(f"no run {run_id!r} for service {service!r}")
        self._check(response)
        try:
            record = RunRecord.model_validate_json(response.content)
        except ValidationError as exc:
            raise RunStoreError(f"{self._where} sent a run that is not valid") from exc
        if (record.service, record.run_id) != (service, run_id):  # not the run that was asked for
            raise RunStoreError(f"{self._where} sent a different run than the one asked for")
        return record

    def results(
        self,
        service: str,
        run_id: str,
        *,
        statuses: Sequence[TestStatus] | None = None,
        cause: Cause | None = None,
        limit: int,
        offset: int = 0,
    ) -> ResultsPage:
        params: dict[str, Any] = {"limit": limit, "offset": offset}
        if statuses:
            params["status"] = list(statuses)
        if cause is not None:
            params["cause"] = cause
        page = self._read(self._run_path(service, run_id) + "/results", ResultsPage, params)
        if (page.limit, page.offset) != (limit, offset):  # not the page that was asked for
            raise RunStoreError(f"{self._where} sent a different page than the one asked for")
        return page

    def result(self, service: str, run_id: str, test_id: str) -> TestResult:
        path = f"{self._run_path(service, run_id)}/results/{quote(test_id, safe='')}"
        try:
            result = self._read(path, TestResult)
        except RunNotFoundError as exc:  # the server's 404 does not say which of the two
            raise ResultNotFoundError("no such result") from exc
        if result.test_id != test_id:  # not the result that was asked for
            raise RunStoreError(f"{self._where} sent a different result than the one asked for")
        return result

    def curls(self, service: str, run_id: str, cause: Cause | None = None) -> FailedCurls:
        params = {"cause": cause} if cause is not None else None
        return self._read(self._run_path(service, run_id) + "/curls", FailedCurls, params)

    def coverage(self, service: str, run_id: str) -> RunCoverage:
        return self._read(self._run_path(service, run_id) + "/coverage", RunCoverage)

    def canary(self, service: str, run_id: str) -> RunCanary:
        return self._read(self._run_path(service, run_id) + "/canary", RunCanary)

    def list(self, service: str | None = None) -> Summaries:
        if service is not None and not is_valid_service(service):  # nothing can be filed there
            return []
        path = "/api/runs" if service is None else f"/api/services/{segment(service)}/runs"
        response = self._send("GET", path, limit=LIST_LIMIT)
        self._check(response)
        return self._parse(_SUMMARIES, response)

    def services(self) -> Services:
        response = self._send("GET", "/api/services")
        self._check(response)
        return self._parse(_SERVICES, response)

    def _run_path(self, service: str, run_id: str) -> str:
        if not (is_valid_service(service) and is_valid_run_id(run_id)):  # nothing can have it
            raise RunNotFoundError(f"no run {run_id!r} for service {service!r}")
        return f"/api/services/{segment(service)}/runs/{segment(run_id)}"

    def _read[T: BaseModel](
        self, path: str, model: type[T], params: dict[str, Any] | None = None
    ) -> T:
        response = self._send("GET", path, params=params)
        if response.status_code == 404:
            raise RunNotFoundError("not found")
        self._check(response)
        try:
            return model.model_validate_json(response.content)
        except ValidationError as exc:
            raise RunStoreError(f"{self._where} sent a reply that is not valid") from exc
