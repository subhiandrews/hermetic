"""A volume run: what the spec lets be paged, the walk through each list, and the command."""

from __future__ import annotations

import asyncio
import json
from collections.abc import Callable
from dataclasses import replace
from pathlib import Path
from typing import Any

import httpx
import pytest
from typer.testing import Result

from hermetic.contract.load import LoadRun, LoadSLO
from hermetic.execute.canary import safe_reads
from hermetic.ingest import ingest
from hermetic.load import pages
from hermetic.load.engine import Reply
from hermetic.load.pages import Paging, Walk, findings, notes, paging_of
from hermetic.load.sender import Fetched
from tests.unit.test_load_command import _invoke, _saved
from tests.unit.test_load_engine import FakeClock, _exchange

Handler = Callable[[httpx.Request], httpx.Response]
Paths = dict[str, list[tuple[str, dict[str, Any]]]]
OFFSET: list[tuple[str, dict[str, Any]]] = [("offset", {}), ("limit", {"default": 10})]


def _spec(paths: Paths) -> dict[str, Any]:
    return {
        "openapi": "3.1.0",
        "info": {"title": "Pets", "version": "1"},
        "paths": {
            path: {
                "get": {
                    "parameters": [
                        {"name": name, "in": "query", "schema": {"type": "integer", **schema}}
                        for name, schema in parameters
                    ],
                    "responses": {"200": {"description": "ok"}},
                }
            }
            for path, parameters in paths.items()
        },
    }


def _rows(request: httpx.Request, total: int, size: int = 10) -> list[dict[str, int]]:
    """The records an offset and a limit ask for, of `total`."""
    query = request.url.params
    offset = int(query.get("offset", 0))
    return [{"id": n} for n in range(offset, min(total, offset + int(query.get("limit", size))))]


def _volume(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
    paths: Paths,
    handler: Handler,
    *options: str,
    clock: FakeClock | None = None,
) -> tuple[Result, LoadRun]:
    result = _invoke(
        monkeypatch,
        tmp_path,
        "--profile",
        "volume",
        *options,
        handler=handler,
        spec=_spec(paths),
        clock=clock,
    )
    return result, _saved(tmp_path)


def test_a_list_is_read_to_its_end_and_every_other_read_once(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    asked: list[str] = []

    def answer(request: httpx.Request) -> httpx.Response:
        asked.append(request.url.query.decode())
        if request.url.path == "/health":
            return httpx.Response(200, text="ok")
        return httpx.Response(200, json=_rows(request, 25))

    result, saved = _volume(monkeypatch, tmp_path, {"/pets": OFFSET, "/health": []}, answer)
    assert result.exit_code == 0, result.output
    assert (saved.kind, saved.stopped_because, saved.partial) == ("volume", "completed", False)
    assert asked[2:] == ["", "offset=0&limit=10", "offset=10&limit=10", "offset=20&limit=10"]
    assert saved.notes == [
        "GET /pets: 3 page(s), 25 item(s), read to the end",
        "1 operation(s) with no paging parameter were read once",
    ]
    assert saved.findings == [] and sum(b.sent for b in saved.series) == 4
    assert saved.profile.shape == "volume" and saved.profile.max_concurrency == 1
    command = str(saved.profile.command)
    assert "--profile volume --budget 20s" in command and "rps" not in command
    assert "nothing was found in the lists that were read" in result.output
    assert "reading 2 operation(s), up to 20s" in result.output
    assert [e.reason for e in saved.exemplars] == ["slowest"]


def test_a_page_number_is_followed_inside_an_envelope_until_the_list_is_null(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    asked: list[str] = []

    def answer(request: httpx.Request) -> httpx.Response:
        asked.append(request.url.query.decode())
        page = int(request.url.params.get("page", 1))
        if page > 2:
            return httpx.Response(200, json=None)
        rows = [{"id": page * 10 + n} for n in range(3)]
        return httpx.Response(200, json={"links": [], "data": {"items": rows}})

    paths: Paths = {"/pets": [("page", {}), ("per_page", {})]}
    result, saved = _volume(monkeypatch, tmp_path, paths, answer)
    assert result.exit_code == 0, result.output
    assert asked[1:] == ["page=1", "page=2", "page=3"]
    assert saved.notes == ["GET /pets: 2 page(s), 6 item(s), read to the end"]


def test_a_refusal_past_the_last_page_ends_the_list_and_one_at_the_first_is_noted(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    def answer(request: httpx.Request) -> httpx.Response:
        page = request.url.params.get("page")
        if request.url.path == "/owners":
            return httpx.Response(400 if page else 200, json=[])
        if page == "0":
            return httpx.Response(200, json=[1, 2])
        return httpx.Response(404 if page else 200)

    paths: Paths = {"/pets": [("page", {"minimum": 0})], "/owners": [("page", {"default": -1})]}
    result = _invoke(
        monkeypatch, tmp_path, "--profile", "volume", handler=answer, spec=_spec(paths)
    )
    assert result.exit_code == 0, result.output
    saved = _saved(tmp_path)
    assert saved.notes == [
        "GET /pets: 1 page(s), 2 item(s), read to the end",
        "GET /owners: 0 page(s), 0 item(s), not paged: the first page was answered with 400",
    ]


@pytest.mark.parametrize(
    ("answer", "how"),
    [
        (httpx.Response(400), "offset=20 was answered with 400"),
        (httpx.Response(302), "offset=20 was answered with 302"),
        (httpx.Response(200, text="<html>"), "an answer was too large, compressed or not JSON"),
        (httpx.Response(200, json=["x" * 900]), "an answer was too large, compressed or not JSON"),
    ],
)
def test_a_later_page_that_does_not_show_the_end_makes_the_run_partial(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, answer: httpx.Response, how: str
) -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        deep = int(request.url.params.get("offset", 0)) >= 20
        return answer if deep else httpx.Response(200, json=_rows(request, 90))

    monkeypatch.setattr(pages, "MAX_PAGE_BYTES", 500)
    monkeypatch.setattr("hermetic.load.sender.MAX_BODY_CHARS", 500)
    result, saved = _volume(monkeypatch, tmp_path, {"/pets": OFFSET}, handler)
    assert result.exit_code == 2, result.output
    assert (saved.stopped_because, saved.partial, saved.findings) == ("completed", True, [])
    assert saved.notes == [f"GET /pets: 2 page(s), 20 item(s), not read to its end: {how}"]


@pytest.mark.parametrize("status", [404, 410, 416])
def test_a_status_that_says_there_is_no_such_page_ends_the_list(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, status: int
) -> None:
    def answer(request: httpx.Request) -> httpx.Response:
        rows = _rows(request, 20)
        return httpx.Response(200, json=rows) if rows else httpx.Response(status)

    result, saved = _volume(monkeypatch, tmp_path, {"/pets": OFFSET}, answer)
    assert result.exit_code == 0, result.output
    assert saved.notes == ["GET /pets: 2 page(s), 20 item(s), read to the end"]


def test_a_service_that_caps_its_pages_is_read_on(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    def answer(request: httpx.Request) -> httpx.Response:
        if request.url.path == "/owners":  # three in all, and a 400 past them
            offset = int(request.url.params.get("offset", 0))
            return httpx.Response(400) if offset else httpx.Response(200, json=_rows(request, 3))
        return httpx.Response(200, json=_rows(request, 23)[:5])

    result, saved = _volume(monkeypatch, tmp_path, {"/pets": OFFSET, "/owners": OFFSET}, answer)
    assert result.exit_code == 0, result.output
    assert saved.notes == [
        "GET /pets: 5 page(s), 23 item(s), read to the end",
        "GET /owners: 1 page(s), 3 item(s), read to the end",
    ]


def test_a_redirect_after_a_short_page_is_no_end_and_the_specs_text_is_escaped(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    def answer(request: httpx.Request) -> httpx.Response:
        deep = request.url.params.get("off\x1bset", "0") != "0"
        return httpx.Response(302) if deep else httpx.Response(200, json=_rows(request, 3))

    paths: Paths = {"/pets": [("off\x1bset", {}), ("limit", {"default": 10})]}
    result, saved = _volume(monkeypatch, tmp_path, paths, answer)
    assert result.exit_code == 2, result.output
    assert "\x1b" not in result.output
    (note,) = saved.notes
    assert note.endswith("not read to its end: off\\x1bset=3 was answered with 302")


def test_the_paging_is_read_from_the_get_when_another_method_comes_first(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    spec = _spec({"/pets": OFFSET})
    responses = {"201": {"description": "made"}}
    spec["paths"]["/pets"] = {"post": {"responses": responses}, **spec["paths"]["/pets"]}
    result = _invoke(
        monkeypatch,
        tmp_path,
        "--profile",
        "volume",
        handler=lambda request: httpx.Response(200, json=_rows(request, 25)),
        spec=spec,
    )
    assert result.exit_code == 0, result.output
    assert _saved(tmp_path).notes == ["GET /pets: 3 page(s), 25 item(s), read to the end"]


def test_a_page_that_fails_is_a_finding_with_the_request_and_exits_1(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    health: list[int] = []

    def answer(request: httpx.Request) -> httpx.Response:
        if request.url.path == "/health":
            health.append(1)
            return httpx.Response(200 if len(health) == 1 else 502)  # the check, then the read
        deep = int(request.url.params.get("offset", 0)) >= 20
        return httpx.Response(503) if deep else httpx.Response(200, json=_rows(request, 90))

    monkeypatch.setattr(pages, "MAX_EXEMPLARS", 2)  # room for one failure and the slowest
    result, saved = _volume(monkeypatch, tmp_path, {"/health": [], "/pets": OFFSET}, answer)
    assert result.exit_code == 1, result.output
    first, second = saved.findings
    assert (first.kind, first.title) == ("page_error", "GET /health: answered 502")
    assert second.title == "GET /pets: offset=20 answered 503"
    assert second.detail == "2 page(s) with 20 item(s) were read before it"
    assert "--profile volume" in str(second.repro)
    assert [e.reason for e in saved.exemplars] == ["first 502", "slowest"]
    assert first.exemplar == 0 and saved.stopped_because == "completed"
    assert "GET /pets: 2 page(s), 20 item(s), stopped at a page that failed" in result.output


def test_a_parameter_that_changes_nothing_is_a_finding(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    def answer(request: httpx.Request) -> httpx.Response:
        return httpx.Response(200, json={"tags": ["a", "b"]})

    result, saved = _volume(monkeypatch, tmp_path, {"/tags": [("pageNumber", {})]}, answer)
    assert result.exit_code == 1, result.output
    (found,) = saved.findings
    assert found.kind == "paging_ignored"
    assert found.title == "GET /tags: pageNumber=2 returned the same items as pageNumber=1"
    assert saved.notes == [
        "GET /tags: 1 page(s), 2 item(s), stopped: the paging parameter changed nothing"
    ]


def test_records_that_come_back_and_a_page_that_is_too_large_are_findings(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    def answer(request: httpx.Request) -> httpx.Response:
        offset = int(request.url.params.get("skip", request.url.params.get("offset", 0)))
        if request.url.path == "/tags":  # plain values: the same one on two pages is no repeat
            return httpx.Response(200, json=[["a", "b"], [], ["b", "a"]][offset % 3])
        # Twelve a page whatever is asked, each page starting two records back.
        start = max(0, offset - 2)
        return httpx.Response(200, json=[{"id": n} for n in range(start, min(30, start + 12))])

    monkeypatch.setattr(pages, "MAX_SEEN", 5)  # only the first page is remembered
    paths: Paths = {"/pets": OFFSET, "/tags": [("skip", {}), ("limit", {"default": 0})]}
    result, saved = _volume(monkeypatch, tmp_path, paths, answer)
    assert result.exit_code == 1, result.output
    repeated, oversized = saved.findings
    assert repeated.kind == "repeated_items"
    assert repeated.title == "GET /pets: 2 item(s) came back on more than one page"
    assert repeated.confidence == "the data may have changed during the read"
    assert oversized.title == "GET /pets: asked for 10 items a page and got 12"
    assert saved.notes[1] == "GET /tags: 2 page(s), 4 item(s), read to the end"


def test_a_list_not_read_in_its_share_of_the_time_is_partial_and_exits_2(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    clock = FakeClock()

    def answer(request: httpx.Request) -> httpx.Response:
        if "offset" in request.url.params:
            clock.time += 3
        return httpx.Response(200, json=_rows(request, 10_000))

    paths: Paths = {"/pets": OFFSET, "/owners": OFFSET}
    result, saved = _volume(monkeypatch, tmp_path, paths, answer, "--slo", "errors=1%", clock=clock)
    assert result.exit_code == 2, result.output
    assert (saved.stopped_because, saved.partial) == ("budget", True)
    assert [note.split(", ", 2)[2] for note in saved.notes] == [
        "not read to its end: the time ran out"
    ] * 2
    assert saved.findings == [] and saved.elapsed_s >= 20


def test_a_large_answer_of_a_list_with_no_paging_is_a_finding(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    def answer(request: httpx.Request) -> httpx.Response:
        if request.url.path == "/pets":
            return httpx.Response(200, json=[{"id": n} for n in range(1000)])
        return httpx.Response(200, text="x" * 70_000)

    monkeypatch.setattr(pages, "UNPAGED_BYTES", 60_000)
    monkeypatch.setattr(pages, "MAX_PAGE_BYTES", 66_000)  # the export is measured, not held
    result, saved = _volume(monkeypatch, tmp_path, {"/pets": [], "/export": []}, answer)
    assert result.exit_code == 1, result.output
    listed, export = saved.findings
    assert listed.kind == export.kind == "unpaged_list"
    assert listed.title.startswith("GET /pets: one answer holds 1000 items, 0.0 MB, and the spec")
    assert export.title.startswith("GET /export: one answer holds 0.1 MB, and the spec")
    assert saved.notes == [
        "the spec gives no safe read a paging parameter (such as page, offset or skip), so no "
        "list was paged",
        "2 operation(s) with no paging parameter were read once",
    ]


@pytest.mark.parametrize("option", [("--metrics", "docker=api"), ("--workers", "2")])
def test_a_volume_run_takes_nothing_that_belongs_to_a_load(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, option: tuple[str, str]
) -> None:
    result = _invoke(monkeypatch, tmp_path, "--profile", "volume", *option)
    assert result.exit_code == 2
    assert "--profile volume reads one page at a time" in result.output


def _model(tmp_path: Path, paths: Paths) -> Any:
    spec = tmp_path / "spec.json"
    spec.write_text(json.dumps(_spec(paths)), encoding="utf-8")
    return ingest(spec)


def test_what_the_spec_says_decides_how_a_list_is_paged(tmp_path: Path) -> None:
    paths: Paths = {
        "/a": [("page", {"type": "string"}), ("per-page", {"type": ["integer", "null"]})],
        "/b": [("Skip", {}), ("page", {}), ("top", {"default": 50})],
        "/c": [("page_no", {"default": 0})],
    }
    model = _model(tmp_path, paths)
    a, b, c = safe_reads(model, has_credential=False)
    by_path = {o.path: o for o in model.operations}
    assert paging_of(by_path["/a"], a) is None  # a page that is not a whole number
    assert paging_of(by_path["/b"], b) == Paging("Skip", "offset", 0, "top", 50)
    assert paging_of(by_path["/c"], c) == Paging("page_no", "page", 0)
    required = replace(c, query={"page_no": "4"})  # what the run's own request carries
    assert paging_of(by_path["/c"], required) == Paging("page_no", "page", 4)


def _fetched(content: bytes) -> Fetched:
    return Fetched(Reply(200, None, None, _exchange), content, len(content))


def test_ctrl_c_keeps_what_was_read(tmp_path: Path) -> None:
    model = _model(tmp_path, {"/pets": OFFSET})

    async def fetch(operation: Any, *, keep: int) -> Fetched:
        if operation.query["offset"] == "0":
            return _fetched(json.dumps([{"id": n} for n in range(10)]).encode())
        task = asyncio.current_task()
        assert task is not None
        task.cancel()
        await asyncio.sleep(0)
        raise AssertionError("not reached")

    said: list[str] = []
    outcome = asyncio.run(
        pages.run(
            safe_reads(model, has_credential=False),
            model,
            fetch,
            budget_s=60,
            clock=FakeClock(),
            say=said.append,
        )
    )
    assert (outcome.stopped_because, outcome.partial) == ("interrupted", True)
    assert outcome.walks[0].pages == 1 and said == []


def test_a_fault_on_a_page_is_a_failure_and_the_other_lists_are_still_read(
    tmp_path: Path, caplog: pytest.LogCaptureFixture
) -> None:
    model = _model(tmp_path, {"/pets": OFFSET, "/owners": OFFSET})

    async def fetch(operation: Any, *, keep: int) -> Fetched:
        offset = int(operation.query["offset"])
        if operation.template == "/pets" and offset:
            raise RuntimeError("secret")
        return _fetched(json.dumps([{"id": n} for n in range(offset, 10)]).encode())

    outcome = asyncio.run(
        pages.run(
            safe_reads(model, has_credential=False),
            model,
            fetch,
            budget_s=60,
            clock=FakeClock(),
            say=lambda line: None,
        )
    )
    assert [(w.pages, w.ended) for w in outcome.walks] == [(1, pages.ERROR), (1, pages.END)]
    (found,) = findings(outcome.walks, LoadSLO(), None)
    assert (found.kind, found.title) == ("page_error", "GET /pets: offset=10 answered other")
    assert "RuntimeError" in caplog.text and "secret" not in caplog.text


def test_a_request_that_outlasts_the_time_box_is_cut(tmp_path: Path) -> None:
    model = _model(tmp_path, {"/pets": OFFSET})

    async def fetch(operation: Any, *, keep: int) -> Fetched:
        await asyncio.sleep(5)
        raise AssertionError("not reached")

    outcome = asyncio.run(
        pages.run(
            safe_reads(model, has_credential=False),
            model,
            fetch,
            budget_s=0.01,
            clock=FakeClock(),
            say=lambda line: None,
        )
    )
    assert (outcome.stopped_because, outcome.partial) == ("budget", True)
    assert outcome.kept == []


def test_pages_that_get_slower_and_one_over_the_limit_are_findings() -> None:
    by_offset = Walk("GET /pets", Paging("offset", "offset", 0), pages=9, items=90)
    by_offset.latencies = [50, 60, 55, 150, 200, 250, 400, 1500, 450]
    by_page = Walk("GET /tags", Paging("page", "page", 1), pages=2, latencies=[20, 1200])
    single = Walk("GET /owners", None, pages=1, latencies=[1100])
    steady = Walk("GET /visits", Paging("page", "page", 1), pages=6, latencies=[50] * 6)
    found = findings([by_offset, by_page, single, steady], LoadSLO(p99_ms=1000), "again")
    assert [(f.kind, f.title) for f in found] == [
        ("slow_deep_pages", "GET /pets: pages get slower the deeper they are"),
        ("slow_page", "GET /pets: one answer took 1500 ms, over the 1000 ms limit (page 8)"),
        ("slow_page", "GET /tags: one answer took 1200 ms, over the 1000 ms limit (page=2)"),
        ("slow_page", "GET /owners: one answer took 1100 ms, over the 1000 ms limit"),
    ]
    assert found[0].evidence == [
        "the first pages took 55 ms (median)",
        "the last pages took 450 ms (median)",
        "9 pages were read",
    ]
    assert findings([by_offset], LoadSLO(), None)[0].repro is None  # no limit: only the slope


def test_only_the_first_paged_operations_are_named_in_the_notes() -> None:
    walks = [Walk(f"GET /p{n}", Paging("page", "page", 1), ended=pages.END) for n in range(22)]
    said = notes(walks)
    assert len(said) == 21 and said[-1] == "2 more paged operations were read"


def test_an_operation_that_does_not_answer_with_success_is_not_read(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    def answer(request: httpx.Request) -> httpx.Response:
        return httpx.Response(404 if request.url.path == "/missing" else 200, json=[])

    result, saved = _volume(monkeypatch, tmp_path, {"/pets": [], "/missing": []}, answer)
    assert result.exit_code == 0, result.output
    assert "not read: GET /missing (404)" in result.output
    assert saved.notes[0] == "not loaded: GET /missing (404)"
    assert saved.profile.operations == ["GET /pets"]
