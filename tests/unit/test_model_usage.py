"""Choosing the model that writes the tests, and saying what answered and what it cost."""

from __future__ import annotations

import asyncio
import threading
from collections.abc import AsyncIterator
from pathlib import Path
from typing import Any

import pytest
from claude_agent_sdk import AssistantMessage, ClaudeAgentOptions, ResultMessage, TextBlock
from pydantic import ValidationError
from typer.testing import CliRunner

from hermetic.agent import DEFAULT_MODEL, ClaudeAuthor, ClaudeInferrer
from hermetic.agent.claude import AuthorResponseError
from hermetic.cli import _echo_usage, _usage_of, app
from hermetic.discover.infer import InferRequest, InferResult
from hermetic.generate import AuthorRequest, Rejection
from hermetic.history import FileRunStore, GenerationUsage, RunRecord
from hermetic.ingest import ingest
from hermetic.web.app import _known
from tests.fakes import FakeAuthor, good_source

runner = CliRunner()
PETSTORE = Path(__file__).parent.parent / "fixtures" / "petstore" / "openapi.json"


class _NothingFound:
    prompt_version = "1"

    def infer(self, request: InferRequest) -> InferResult:
        return InferResult([], [])


def reply(
    cost: float | None = 0.5,
    usage: dict[str, Any] | None = None,
    models: tuple[str, ...] = ("claude-x",),
    seconds: int = 2500,
) -> ResultMessage:
    return ResultMessage(
        subtype="success",
        duration_ms=10,
        duration_api_ms=seconds,
        is_error=False,
        num_turns=1,
        session_id="s",
        total_cost_usd=cost,
        usage=usage
        if usage is not None
        else {
            "input_tokens": 100,
            "output_tokens": 20,
            "cache_read_input_tokens": 5,
            "cache_creation_input_tokens": 7,
        },
        model_usage={name: {} for name in models},  # type: ignore[typeddict-item]
    )


def say(text: str, model: str = "claude-x") -> AssistantMessage:
    return AssistantMessage(content=[TextBlock(text=text)], model=model)


# --- which model is asked for ---------------------------------------------------------------


def test_the_default_is_sonnet_with_no_version() -> None:
    assert DEFAULT_MODEL == "sonnet"


@pytest.mark.parametrize("stage", [ClaudeAuthor, ClaudeInferrer])
@pytest.mark.parametrize(
    ("chosen", "sent"),
    [(None, "sonnet"), ("opus", "opus"), ("claude-x-1-2", "claude-x-1-2")],
)
def test_the_sdk_is_asked_for_the_chosen_model_or_the_default(
    monkeypatch: pytest.MonkeyPatch,
    stage: type[ClaudeAuthor] | type[ClaudeInferrer],
    chosen: str | None,
    sent: str,
) -> None:
    asked: list[str | None] = []

    async def query(*, prompt: str, options: ClaudeAgentOptions) -> AsyncIterator[Any]:
        asked.append(options.model)
        yield say("reply")

    monkeypatch.setattr("claude_agent_sdk.query", query)
    assert asyncio.run(stage(chosen)._ask("prompt")) == "reply"
    assert asked == [sent]


@pytest.mark.parametrize("stage", [ClaudeAuthor, ClaudeInferrer])
@pytest.mark.parametrize("blank", ["", "  ", "\n"])
def test_a_blank_model_is_refused_rather_than_replaced_by_the_default(
    stage: type[ClaudeAuthor] | type[ClaudeInferrer], blank: str
) -> None:
    with pytest.raises(ValueError, match="must not be blank"):
        stage(blank)


@pytest.mark.parametrize("blank", ["", "  "])
@pytest.mark.parametrize("command", ["discover", "generate", "run"])
def test_every_command_refuses_a_blank_model_before_doing_anything(
    monkeypatch: pytest.MonkeyPatch, command: str, blank: str
) -> None:
    def never(model: str | None = None) -> None:
        raise AssertionError("no stage may be made")

    monkeypatch.setattr("hermetic.cli.make_author", never)
    monkeypatch.setattr("hermetic.cli.make_inferrer", never)
    arguments = {
        "discover": ["discover", str(PETSTORE), "--docs", "."],
        "generate": ["generate", str(PETSTORE)],
        # With a spec and --no-auth, nothing else stops `run` before it makes an author.
        "run": [
            "run", "--target", "http://localhost:1", "--generate", "--spec", str(PETSTORE),
            "--no-auth",
        ],
    }  # fmt: skip
    result = runner.invoke(app, [*arguments[command], "--model", blank])
    assert result.exit_code == 2, result.output
    assert "blank" in result.output


@pytest.mark.parametrize(
    "field",
    ["calls", "retries", "input_tokens", "output_tokens", "cached_tokens", "cost_usd", "seconds"],
)
def test_a_negative_usage_figure_is_refused(field: str) -> None:
    with pytest.raises(ValidationError, match=field):
        GenerationUsage.model_validate({field: -1})


@pytest.mark.parametrize("field", ["cost_usd", "seconds"])
@pytest.mark.parametrize("value", ["NaN", "Infinity", "-Infinity"])
def test_a_usage_figure_that_is_not_a_finite_number_is_refused(field: str, value: str) -> None:
    with pytest.raises(ValidationError, match=field):
        GenerationUsage.model_validate_json(f'{{"{field}": {value}}}')


def test_discover_passes_the_model_option_to_the_inferrer(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    asked: list[tuple[Any, ...]] = []

    def make(*args: Any) -> _NothingFound:
        asked.append(args)
        return _NothingFound()

    monkeypatch.setattr("hermetic.cli.make_inferrer", make)
    (tmp_path / "docs").mkdir()
    (tmp_path / "docs" / "a.md").write_text("Orders live in Postgres.\n")
    command = ["discover", str(PETSTORE), "--docs", str(tmp_path / "docs")]
    for extra in ([], ["--model", "opus"]):
        result = runner.invoke(app, [*command, "--suite", str(tmp_path / "s"), *extra])
        assert result.exit_code == 0, result.output
    assert asked == [(None,), ("opus",)]


# --- the meter ------------------------------------------------------------------------------


def test_nothing_is_reported_before_the_first_reply() -> None:
    assert ClaudeAuthor().usage is None


def test_replies_add_up_and_the_models_that_answered_are_named_once() -> None:
    author = ClaudeAuthor("claude-x")
    chunks: list[str] = []
    first: list[str] = []
    second: list[str] = []
    author._take(say("NOTE: a"), chunks, first)
    author._take(reply(), chunks, first)
    author._take(say("more", model="claude-y"), chunks, second)
    author._take(reply(cost=0.25, seconds=1500, models=("claude-y", "claude-x")), chunks, second)
    author._take(object(), chunks, second)  # a message of no interest is ignored
    assert chunks == ["NOTE: a", "more"]
    assert author.usage == GenerationUsage(
        models=["claude-x", "claude-y"],
        calls=2,
        retries=0,
        input_tokens=200,
        output_tokens=40,
        cached_tokens=24,
        cost_usd=0.75,
        seconds=4.0,
    )


def test_a_reply_with_no_cost_or_usage_is_counted_and_the_cost_stays_unknown() -> None:
    author = ClaudeAuthor()
    odd = reply(cost=None, usage={})
    odd.model_usage = None
    author._take(odd, [], [])
    usage = author.usage
    assert usage is not None
    assert (usage.calls, usage.cost_usd, usage.input_tokens, usage.models) == (1, None, 0, [])
    author._take(reply(cost=0.5), [], [])  # a priced reply does not make a partial sum a total
    assert author.usage is not None and author.usage.cost_usd is None
    no_time = reply()
    no_time.duration_api_ms = None  # type: ignore[assignment]
    author._take(no_time, [], [])
    assert author.usage is not None and author.usage.calls == 3


def test_a_failed_reply_is_not_counted_and_names_no_model() -> None:
    author = ClaudeAuthor()
    refused = say("rate limited", model="claude-x")
    refused.error = "rate_limit"
    failed = reply()
    failed.is_error = True
    models: list[str] = []
    author._take(refused, [], models)
    author._take(failed, [], models)
    assert (author.usage, models) == (None, [])
    author._take(say("cut off", model="claude-cut"), [], [])  # no result ever follows
    author._take(reply(models=("claude-x",)), [], [])
    assert author.usage is not None
    assert (author.usage.calls, author.usage.models) == (1, ["claude-x"])


@pytest.mark.parametrize("bad", [-1, float("nan"), float("inf"), "7"])
def test_a_figure_the_record_cannot_hold_does_not_break_the_report(bad: Any) -> None:
    author = ClaudeAuthor()
    odd = reply(usage={"input_tokens": bad, "output_tokens": 20})
    odd.total_cost_usd = bad
    odd.duration_api_ms = bad
    author._take(odd, [], [])
    usage = author.usage
    assert usage is not None
    assert (usage.calls, usage.input_tokens, usage.output_tokens) == (1, 0, 20)
    assert (usage.cost_usd, usage.seconds) == (None, 0.0)


def test_the_models_that_wrote_a_reply_count_when_the_result_names_none() -> None:
    author = ClaudeAuthor()
    bare = reply()
    bare.model_usage = None
    models: list[str] = []
    author._take(say("a", model="claude-z"), [], models)
    author._take(bare, [], models)
    assert author.usage is not None and author.usage.models == ["claude-z"]


def test_a_retry_is_counted_when_the_validator_refused_the_first_answer(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    author = ClaudeAuthor()

    async def answer(prompt: str) -> str:
        author._take(reply(), [], [])
        return f"NOTE: ok\n```python\n{good_source('addPet')}```"

    monkeypatch.setattr(author, "_ask_within_deadline", answer)
    op = ingest(PETSTORE).operations[0]
    base = AuthorRequest(
        operation=op, service_title="T", servers=[], docs=[], reason="r", previous_source=None
    )
    author.write_test(base)
    retry = Rejection("import os\n", "importing `os`")
    author.write_test(AuthorRequest(**{**base.__dict__, "rejection": retry}))
    assert author.usage is not None
    assert (author.usage.calls, author.usage.retries) == (2, 1)


def test_a_retry_that_gets_no_answer_is_not_counted(monkeypatch: pytest.MonkeyPatch) -> None:
    author = ClaudeAuthor()
    author._take(reply(), [], [])

    async def stalled(prompt: str) -> str:
        raise AuthorResponseError("the model did not answer")

    monkeypatch.setattr(author, "_ask_within_deadline", stalled)
    op = ingest(PETSTORE).operations[0]
    request = AuthorRequest(
        operation=op,
        service_title="T",
        servers=[],
        docs=[],
        reason="r",
        previous_source=None,
        rejection=Rejection("import os\n", "importing `os`"),
    )
    with pytest.raises(AuthorResponseError):
        author.write_test(request)
    assert author.usage is not None
    assert (author.usage.calls, author.usage.retries) == (1, 0)


def test_run_passes_the_model_option_to_the_author(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, server: str
) -> None:
    asked: list[tuple[Any, ...]] = []

    def make(*args: Any) -> FakeAuthor:
        asked.append(args)
        return FakeAuthor()

    monkeypatch.setattr("hermetic.cli.make_author", make)
    command = [
        "run", str(tmp_path / "suite"), "--target", server, "--service", "svc",
        "--spec", str(PETSTORE), "--no-auth", "--generate",
            "--no-security", "--no-input-checks", "--no-idempotency-checks",
        "--history-dir", str(tmp_path / "h"), "--model", "opus",
    ]  # fmt: skip
    result = runner.invoke(app, command)
    assert result.exit_code == 0, result.output
    assert asked == [("opus",)]


def test_run_refuses_a_model_with_nothing_to_write(tmp_path: Path) -> None:
    command = ["run", str(tmp_path), "--target", "http://localhost:1", "--model", "opus"]
    result = runner.invoke(app, [*command, "--service", "svc"])
    assert result.exit_code == 2
    assert "--model needs --generate" in result.output


def test_threads_do_not_lose_counts() -> None:
    author = ClaudeAuthor()

    def work() -> None:
        for _ in range(50):
            author._take(reply(cost=0.01), [], [])

    threads = [threading.Thread(target=work) for _ in range(8)]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join()
    assert author.usage is not None
    assert (author.usage.calls, author.usage.input_tokens) == (400, 40_000)
    assert author.usage.cost_usd == pytest.approx(4.0)


# --- the commands ---------------------------------------------------------------------------


class _Metered(FakeAuthor):
    """A fake author that reports usage, as the Claude one does."""

    usage = GenerationUsage(
        models=["claude-x"],
        calls=3,
        retries=1,
        input_tokens=1234,
        output_tokens=567,
        cached_tokens=8,
        cost_usd=1.236,
        seconds=12.4,
    )


def test_the_model_option_reaches_the_author_and_none_means_the_default(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    asked: list[tuple[Any, ...]] = []

    def make(*args: Any) -> FakeAuthor:
        asked.append(args)
        return FakeAuthor()

    monkeypatch.setattr("hermetic.cli.make_author", make)
    spec = str(PETSTORE)
    assert runner.invoke(app, ["generate", spec, "--suite", str(tmp_path / "a")]).exit_code == 0
    chosen = ["generate", spec, "--suite", str(tmp_path / "b"), "--model", "claude-opus-5-5"]
    assert runner.invoke(app, chosen).exit_code == 0
    assert asked == [(None,), ("claude-opus-5-5",)]


def test_generate_says_what_answered_and_what_it_cost(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr("hermetic.cli.make_author", lambda model=None: _Metered())
    result = runner.invoke(app, ["generate", str(PETSTORE), "--suite", str(tmp_path / "s")])
    assert result.exit_code == 0, result.output
    assert (
        "authored by claude-x: 3 calls (1 retries), 1,234 tokens in (+8 cached), 567 out, "
        "about $1.24 (the SDK's estimate), 12 s of model time"
    ) in result.output


@pytest.mark.parametrize("command", ["generate", "run"])
def test_usage_is_printed_when_writing_the_suite_then_fails(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, command: str
) -> None:
    def full_disk(*args: Any, **kwargs: Any) -> None:
        raise OSError("disk full")

    monkeypatch.setattr("hermetic.cli.make_author", lambda model=None: _Metered())
    monkeypatch.setattr("hermetic.cli.generate_suite", full_disk)
    arguments = {
        "generate": ["generate", str(PETSTORE), "--suite", str(tmp_path / "s")],
        "run": [
            "run", str(tmp_path / "s"), "--target", "http://localhost:1", "--service", "svc",
            "--spec", str(PETSTORE), "--no-auth", "--generate",
            "--history-dir", str(tmp_path / "h"),
        ],
    }  # fmt: skip
    result = runner.invoke(app, arguments[command])
    assert result.exit_code == 2, result.output
    assert result.output.count("authored by claude-x") == 1
    assert "disk full" in result.output


def test_a_run_records_what_wrote_its_tests(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, server: str
) -> None:
    monkeypatch.setattr("hermetic.cli.make_author", lambda model=None: _Metered())
    history = tmp_path / "h"
    result = runner.invoke(
        app,
        [
            "run", str(tmp_path / "suite"), "--target", server, "--service", "svc",
            "--spec", str(PETSTORE), "--no-auth", "--generate",
            "--no-security", "--no-input-checks", "--no-idempotency-checks",
            "--history-dir", str(history),
        ],
    )  # fmt: skip
    assert result.exit_code == 0, result.output
    assert "authored by claude-x" in result.output
    store = FileRunStore(history)
    record = store.get("svc", store.list("svc")[0].run_id)
    assert record.generation == _Metered.usage


def test_an_author_that_reports_nothing_prints_nothing_and_records_nothing(
    capsys: pytest.CaptureFixture[str],
) -> None:
    assert _usage_of(FakeAuthor()) is None
    assert _usage_of(None) is None

    class Odd(FakeAuthor):
        usage = "not a usage"

    assert _usage_of(Odd()) is None
    _echo_usage(None)
    assert capsys.readouterr().out == ""


def test_the_summary_copes_with_no_cost_and_no_model_name(
    capsys: pytest.CaptureFixture[str],
) -> None:
    _echo_usage(GenerationUsage(calls=2))
    assert "authored by an unnamed model: 2 calls (0 retries)" in capsys.readouterr().out
    _echo_usage(GenerationUsage(models=["a", "b"], calls=1, cost_usd=None))
    out = capsys.readouterr().out
    assert "authored by a, b" in out and "cost not reported" in out


def test_a_record_written_before_the_field_still_loads() -> None:
    old: dict[str, Any] = {
        "run_id": "20260101T000000Z-aaaaaa",
        "started_at": "2026-01-01T00:00:00+00:00",
        "finished_at": "2026-01-01T00:00:01+00:00",
        "target": "http://x",
        "spec_hash": None,
        "doc_hashes": {},
        "prompt_version": None,
        "tool_version": "0",
        "results": [],
    }
    assert RunRecord.model_validate(old).generation is None


def test_a_rejected_upload_names_the_bad_usage_field() -> None:
    assert _known("cost_usd") == "cost_usd"
