"""Server-side masking of an ingested load run: it is the masking of a run record, laid out."""

from __future__ import annotations

import pytest

from hermetic.contract.load import (
    LoadBucket,
    LoadExemplar,
    LoadFinding,
    LoadProfile,
    LoadRun,
)
from hermetic.contract.record import Exchange, LogExcerpt
from hermetic.redact import REDACTED
from hermetic.web import masking_load
from hermetic.web.masking import Unmaskable
from hermetic.web.masking_load import mask_load

SECRET = "zqLoadSecret9X7wLkP3mN"


def _exchange() -> Exchange:
    return Exchange(
        method="GET",
        url="http://localhost:8080/pets",
        request_headers={"Authorization": f"Bearer {SECRET}"},
        request_body=None,
        status_code=503,
        response_headers={},
        response_body='{"error": "busy"}',
        duration_ms=950.0,
    )


def _run(**overrides: object) -> LoadRun:
    fields: dict[str, object] = {
        "load_id": "r1",
        "service": "pets",
        "kind": "stress",
        "target": "http://localhost:8080",
        "started_at": "2026-12-06T10:00:00+00:00",
        "budget_s": 300,
        "profile": LoadProfile(shape="ramp", operations=["GET /pets"]),
        "series": [LoadBucket(second=0, completed=40, errors={"503": 2})],
        "findings": [LoadFinding(kind="breakpoint", title="breaks at 120 rps")],
        **overrides,
    }
    return LoadRun.model_validate(fields)


def test_a_clean_run_is_returned_equal_and_masking_is_idempotent() -> None:
    run = _run(
        exemplars=[LoadExemplar(reason="first 503", exchange=_exchange(), curl="curl 'http://x'")]
    )
    masked = mask_load(run)
    assert masked.series == run.series and masked.findings == run.findings
    assert masked.exemplars[0].reason == "first 503"
    assert mask_load(masked) == masked


def test_a_credential_seen_in_an_exchange_is_masked_in_every_other_place() -> None:
    run = _run(
        findings=[
            LoadFinding(
                kind="breakpoint",
                title="breaks at 120 rps",
                detail=f"the server echoed {SECRET} in its error",
                evidence=["p99 rose first", f"header was Bearer {SECRET}"],
                repro=f"curl -H 'Authorization: Bearer {SECRET}' http://localhost:8080/pets",
            )
        ],
        exemplars=[
            LoadExemplar(
                reason=f"first 503 for {SECRET}",
                exchange=_exchange(),
                curl=f"curl -H 'Authorization: Bearer {SECRET}' http://localhost:8080/pets",
            )
        ],
        log_excerpts=[LogExcerpt(source="docker:api", text=f"user token={SECRET} failed")],
        profile=LoadProfile(shape="ramp", command=f"hermetic load --token {SECRET}"),
    )
    masked = mask_load(run)
    assert SECRET not in masked.model_dump_json()
    assert REDACTED in masked.findings[0].detail
    assert REDACTED in masked.findings[0].evidence[1]
    assert masked.exemplars[0].exchange.request_headers["Authorization"] == REDACTED
    assert masked.log_excerpts[0].source == "docker:api"


def test_a_credential_in_the_target_is_masked() -> None:
    masked = mask_load(_run(target=f"http://admin:{SECRET}@localhost:8080"))
    assert SECRET not in masked.target


def test_ids_numbers_and_the_run_shape_are_as_they_were() -> None:
    run = _run(partial=True, stopped_because="budget", elapsed_s=42.5, parent_run_id="functional-1")
    masked = mask_load(run)
    assert (masked.load_id, masked.service, masked.kind) == ("r1", "pets", "stress")
    assert (masked.partial, masked.stopped_because, masked.elapsed_s) == (True, "budget", 42.5)
    assert masked.parent_run_id == "functional-1"
    assert masked.profile.operations == ["GET /pets"]


def test_what_the_run_record_masking_refuses_is_refused(monkeypatch: pytest.MonkeyPatch) -> None:
    def refuse(record: object) -> object:
        raise Unmaskable("the record still holds a credential after masking")

    monkeypatch.setattr(masking_load, "mask_record", refuse)
    with pytest.raises(Unmaskable):
        mask_load(_run())


def test_a_credential_in_an_error_class_is_masked_and_classes_that_merge_are_added() -> None:
    run = _run(
        series=[
            LoadBucket(
                second=0,
                errors={f"token {SECRET} rejected": 2, "502": 1, "token zq rejected": 1},
            )
        ],
        exemplars=[LoadExemplar(reason="x", exchange=_exchange())],
    )
    masked = mask_load(run)
    assert SECRET not in masked.model_dump_json()
    keys = list(masked.series[0].errors)
    assert "502" in keys and any(REDACTED in k for k in keys)
    assert sum(masked.series[0].errors.values()) == 4


@pytest.mark.parametrize("field", ["parent_run_id", "load_id"])
def test_a_credential_in_an_id_is_refused_not_stored(field: str) -> None:
    run = _run(
        exemplars=[LoadExemplar(reason="x", exchange=_exchange())],
        **{field: f"id-{SECRET}"},
    )
    with pytest.raises(Unmaskable):
        mask_load(run)


def test_masking_that_overflows_a_limit_is_refused() -> None:
    short = "Zq9Xw7Lk"  # 8 characters: shorter than what replaces it
    exchange = _exchange().model_copy(update={"request_headers": {"Authorization": short}})
    run = _run(
        exemplars=[LoadExemplar(reason="x", exchange=exchange)],
        findings=[LoadFinding(kind="k", title=f"{short} " * 33)],
    )
    with pytest.raises(Unmaskable):
        mask_load(run)


def test_a_credential_in_the_service_is_refused() -> None:
    secret = "abcdefgh1234"  # lowercase: a valid service name that is also a learned credential
    exchange = _exchange().model_copy(update={"request_headers": {"Authorization": secret}})
    run = _run(service=secret, exemplars=[LoadExemplar(reason="x", exchange=exchange)])
    with pytest.raises(Unmaskable):
        mask_load(run)


def test_option_values_of_a_repro_and_a_command_line_are_masked() -> None:
    run = _run(
        findings=[
            LoadFinding(
                kind="k",
                title="t",
                repro=f"curl -u admin:{SECRET} http://localhost:8080/pets",
            )
        ],
        profile=LoadProfile(shape="ramp", command=f"hermetic load --cert crt:{SECRET}"),
    )
    masked = mask_load(run)
    assert SECRET not in masked.model_dump_json()


def test_a_repro_that_is_not_a_command_line_is_refused() -> None:
    run = _run(findings=[LoadFinding(kind="k", title="t", repro=f"it's {SECRET} \"open")])
    with pytest.raises(Unmaskable):
        mask_load(run)


def test_a_command_line_keeps_what_prose_masking_masks_and_the_secret_is_masked_elsewhere() -> None:
    run = _run(
        findings=[
            LoadFinding(
                kind="k",
                title="t",
                detail=f"the password {SECRET} was echoed",
                repro=f"TOKEN=Bearer-{SECRET} curl -u admin:{SECRET} http://localhost:8080/pets",
            )
        ]
    )
    masked = mask_load(run)
    assert SECRET not in masked.model_dump_json()
    repro = masked.findings[0].repro or ""
    assert repro.startswith("TOKEN=")  # the line is still a command line


@pytest.mark.parametrize(
    "line",
    [
        "hermetic load --token {s}",
        "k6 run --password={s} script.js",
        "hermetic load --api-key {s} --rate 5",
        "hey --basic-auth admin:{s} http://localhost",
        "API_TOKEN={s} k6 run script.js",
        "k6 run -e API_TOKEN={s} script.js",
        "k6 run --env=API_TOKEN={s} script.js",
        "ab --credential user:{s} http://localhost",
    ],
)
def test_the_value_of_an_option_named_like_a_credential_is_masked(line: str) -> None:
    secret = "wq7Lm2ZxK9pRt4Vb"  # only the command line shows it
    run = _run(
        findings=[
            LoadFinding(kind="k", title="t", detail=f"saw {secret}", repro=line.format(s=secret))
        ]
    )
    assert secret not in mask_load(run).model_dump_json()


def test_a_placeholder_or_a_masked_value_is_not_taken_for_a_credential() -> None:
    run = _run(
        findings=[
            LoadFinding(kind="k", title="t", repro='hermetic load --token "$TOKEN" --password'),
            LoadFinding(kind="k", title="t", repro="hermetic load --token [REDACTED] --x -y"),
        ]
    )
    masked = mask_load(run)
    assert masked.findings[0].repro == 'hermetic load --token "$TOKEN" --password'
    assert masked.findings[1].repro == "hermetic load --token [REDACTED] --x -y"


def test_options_that_only_sound_like_credentials_leave_the_run_alone() -> None:
    line = (
        "k6 run --max-tokens 20480 --session-timeout 36000 --token-ttl 3600 --sort-key created_at "
        "--no-auth http://localhost:8080 --password-file --retries=5 x"
    )
    detail = "20480 36000 3600 created_at http://localhost:8080"
    run = _run(findings=[LoadFinding(kind="k", title="t", detail=detail, repro=line)])
    masked = mask_load(run)
    assert masked.findings[0].detail == detail and masked.findings[0].repro == line
    assert masked.target == run.target


@pytest.mark.parametrize(
    ("value", "line"),
    [
        ("$ecr3tPw9x!q", "hermetic load --password '$ecr3tPw9x!q'"),
        ("-Zq7Lm2ZxK9pR", "hermetic load --secret=-Zq7Lm2ZxK9pR"),
        ("84302917", "hermetic load --password 84302917"),
    ],
)
def test_a_credential_that_starts_like_a_variable_or_an_option_is_masked(
    value: str, line: str
) -> None:
    run = _run(findings=[LoadFinding(kind="k", title="t", detail=f"saw {value}", repro=line)])
    assert value not in mask_load(run).model_dump_json()
