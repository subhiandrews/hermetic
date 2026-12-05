"""Server-side masking: curl option forms, fields beyond the obvious ones, the last check, and
the cost of masking a large record (see test_masking.py for the routes a secret takes)."""

from __future__ import annotations

import json
import time
from typing import Any

import pytest
from fastapi.testclient import TestClient

from hermetic.contract.record import LogExcerpt, Outage, RunRecord
from hermetic.history import Exchange, FileRunStore
from hermetic.redact import REDACTED
from hermetic.web import masking
from hermetic.web.app import create_app
from hermetic.web.auth.tokens import new_api_token
from hermetic.web.masking import MAX_SECRETS, Unmaskable, mask_record
from tests.factories import make_record, make_result

SECRET = "zqs9X7wLkP3mNv4"


def curl_of(command: str) -> str:
    record = make_record("r", results=[make_result("failed", curl=command)])
    return mask_record(record).results[0].curl or ""


@pytest.mark.parametrize(
    "command",
    [
        f"curl -u bob:{SECRET} http://s/",
        f"curl -ubob:{SECRET} http://s/",
        f"curl --user bob:{SECRET} http://s/",
        f"curl --user=bob:{SECRET} http://s/",
        f"curl --proxy-user=bob:{SECRET} http://s/",
        f"curl -b sid={SECRET} http://s/",
        f"curl -bsid={SECRET} http://s/",
        f"curl --cookie=sid={SECRET} http://s/",
        f"curl --oauth2-bearer={SECRET} http://s/",
        f"curl -sSu bob:{SECRET} http://s/",
        f"curl -sSubob:{SECRET} http://s/",
        f"curl -H 'Authorization: Bearer {SECRET}' http://s/",
        f"curl -H'Authorization: Bearer {SECRET}' http://s/",
        f"curl -HAuthorization:{SECRET} http://s/",
        f"curl -H'X-Api-Key: {SECRET}' http://s/",
        f"curl --header='Authorization: Bearer {SECRET}' http://s/",
        f"curl --header 'X-Api-Key: {SECRET}' http://s/",
        f"curl --data-raw='{json.dumps({'password': SECRET})}' http://s/",
        f"curl --data-raw '{json.dumps({'password': SECRET})}' http://s/",
        f"curl -d'{json.dumps({'password': SECRET})}' http://s/",
        f"curl -d '{json.dumps({'password': SECRET})}' http://s/",
        f"curl --data='client_secret={SECRET}' http://s/",
        f"curl --data-binary='client_secret={SECRET}' http://s/",
        f"curl --data-urlencode='client_secret={SECRET}' http://s/",
        f"curl --json='{json.dumps({'api_key': SECRET})}' http://s/",
        f"curl -F 'password={SECRET}' http://s/",
        f"curl -Fpassword={SECRET} http://s/",
        f"curl --form 'password={SECRET}' http://s/",
        f"curl --form=password={SECRET} http://s/",
        f"curl --form-string 'password={SECRET}' http://s/",
        f"curl --form-string=password={SECRET} http://s/",
    ],
)
def test_every_form_of_a_curl_option_that_carries_a_credential_is_masked(command: str) -> None:
    masked = curl_of(command)
    assert SECRET not in masked
    assert "REDACTED" in masked  # a form body writes it percent-encoded
    assert "http://s/" in masked  # the rest of the command is as it was
    again = make_record("r", results=[make_result("failed", curl=masked)])
    assert mask_record(again).results[0].curl == masked  # and masking it again changes nothing


def test_a_curl_keeps_what_is_not_a_credential_in_the_attached_forms() -> None:
    masked = curl_of(
        f"curl -sS -X POST -H'Accept: application/json' --header=X-Trace:abc -d'user=a' "
        f"-H'Authorization: Bearer {SECRET}' http://s/"
    )
    assert "Accept: application/json" in masked
    assert "X-Trace: abc" in masked or "X-Trace:abc" in masked
    assert "user=a" in masked and SECRET not in masked


@pytest.mark.parametrize(
    "command",
    ["curl -H", "curl -", "curl --user", "curl -s- http://s/", "curl -X=", "curl --bogus=1"],
)
def test_an_odd_curl_never_raises(command: str) -> None:
    record = make_record("r", results=[make_result("failed", curl=command)])
    assert mask_record(record).results[0].curl is not None


def test_a_scheme_like_text_of_any_length_is_masked_in_linear_time() -> None:
    text = "a." * 500_000  # 1 MB that a scheme part of any length would backtrack over
    record = make_record("r", results=[make_result("failed", message=text)])
    started = time.perf_counter()
    masked = mask_record(record)
    assert time.perf_counter() - started < 1.0
    assert masked.results[0].message == text


def test_a_user_info_after_a_long_scheme_is_still_masked() -> None:
    record = make_record(
        "r", results=[make_result("failed", message=f"see https://bob:{SECRET}x@svc/p")]
    )
    assert SECRET not in (mask_record(record).results[0].message or "")


def credential_exchanges(count: int, prefix: str = "cred") -> list[Exchange]:
    return [
        Exchange(
            method="GET",
            url="http://svc/x",
            request_headers={"Authorization": f"Bearer {prefix}-{i:05d}-value"},
            request_body=None,
            status_code=200,
            response_headers={},
            response_body=None,
            duration_ms=1.0,
        )
        for i in range(count)
    ]


def test_a_record_with_the_most_secrets_and_megabytes_of_text_is_masked_quickly() -> None:
    exchanges = credential_exchanges(MAX_SECRETS // 2)  # each header holds two values
    filler = "the quick brown fox jumps over the lazy dog 0123456789\n" * 40_000  # 2 MB
    text = f"{filler}token cred-00007-value {filler}cred-00499-value and Bearer cred-00250-value"
    result = make_result(
        "failed",
        exchanges=exchanges,
        message=text,
        warnings=[text],
        curl=None,
    )
    started = time.perf_counter()
    masked = mask_record(make_record("r", results=[result]))
    assert time.perf_counter() - started < 5.0
    out = masked.results[0].message or ""
    assert "cred-" not in out
    assert out.count(REDACTED) == 3
    assert len(out) > 4_000_000


def test_secrets_sharing_a_long_prefix_and_text_made_of_it_are_masked_quickly() -> None:
    exchanges = credential_exchanges(MAX_SECRETS // 2, "c" * 30)  # `ccc...c-00000-value`
    text = "c" * 2_000_000 + " " + "c" * 30 + "-00007-value"
    result = make_result("failed", exchanges=exchanges, message=text, warnings=[text], curl=None)
    started = time.perf_counter()
    masked = mask_record(make_record("r", results=[result]))
    assert time.perf_counter() - started < 5.0
    assert (masked.results[0].message or "").endswith(REDACTED)


def test_many_short_learned_values_and_prose_are_masked_quickly() -> None:
    fields = {f"password{i}": f"pw{i:04d}" for i in range(MAX_SECRETS // 2)}  # 6 characters each
    exchange = credential_exchanges(1)[0].model_copy(update={"request_body": json.dumps(fields)})
    text = "the quick brown fox jumps over the lazy dog pw0007 \n" * 40_000
    result = make_result("failed", exchanges=[exchange], message=text, curl=None)
    started = time.perf_counter()
    masked = mask_record(make_record("r", results=[result]))
    assert time.perf_counter() - started < 5.0
    assert "pw0007" not in (masked.results[0].message or "")


def test_learning_many_values_from_many_short_strings_is_quick() -> None:
    fields = {f"password{i}": f"learned-{i:05d}" for i in range(MAX_SECRETS // 2)}
    strings = [f"s{i}" for i in range(100_000)]
    bodies = [json.dumps(fields), json.dumps(strings)]
    exchange = credential_exchanges(1)[0].model_copy(
        update={"request_body": bodies[0], "response_body": bodies[1]}
    )
    result = make_result("failed", exchanges=[exchange], curl=None)
    started = time.perf_counter()
    mask_record(make_record("r", results=[result]))
    assert time.perf_counter() - started < 5.0


def test_a_body_that_learns_far_too_many_values_refuses_the_record_while_learning() -> None:
    fields = {f"password{i}": f"learned-{i:05d}" for i in range(2 * MAX_SECRETS + 1)}
    exchange = credential_exchanges(1)[0].model_copy(update={"request_body": json.dumps(fields)})
    result = make_result("failed", exchanges=[exchange], curl=None)
    with pytest.raises(Unmaskable):
        mask_record(make_record("r", results=[result]))


def chain_record(length: int) -> RunRecord:
    """Credentials that are each a prefix of the next: the deepest a pattern can nest."""
    values = ["abcdefgh" + "x" * n for n in range(length)]
    exchanges = [
        credential_exchanges(1)[0].model_copy(
            update={"request_headers": {"Authorization": f"Bearer {v}"}}
        )
        for v in values
    ]
    result = make_result("failed", exchanges=exchanges, message=f"a {values[-1]} b", curl=None)
    return make_record("r", results=[result])


def test_a_chain_of_values_each_a_prefix_of_the_next_is_masked_longest_first() -> None:
    masked = mask_record(chain_record(60))
    assert (masked.results[0].message or "") == f"a {REDACTED} b"


def test_a_chain_too_deep_for_a_pattern_refuses_the_record() -> None:
    with pytest.raises(Unmaskable):
        mask_record(chain_record(MAX_SECRETS // 2))


def test_masking_replaces_the_longest_secret_first() -> None:
    exchanges = credential_exchanges(1, "abcdefgh")  # `abcdefgh-00000-value` and `Bearer abcd...`
    record = make_record(
        "r",
        results=[make_result("failed", exchanges=exchanges, message="x abcdefgh-00000-value y")],
    )
    assert mask_record(record).results[0].message == f"x {REDACTED} y"


# --- the fields that are not text, but can still carry a credential ---

TEST_ID = f"tests/t.py::test_login[{SECRET}]"


def leaky_fields() -> dict[str, Any]:
    exchange = {
        "method": f"GET{SECRET}",
        "url": "http://svc/x",
        "request_headers": {"Authorization": f"Bearer {SECRET}"},
        "request_body": None,
        "status_code": 200,
        "response_headers": {},
        "response_body": None,
        "duration_ms": 1.0,
    }
    axis = {"covered": 0, "total": 2, "uncovered": [f"GET /{SECRET}", "GET /ok"]}
    ok = {"covered": 0, "total": 0}
    return {
        "spec_hash": f"h{SECRET}",
        "doc_hashes": {f"docs/{SECRET}.md": f"{SECRET}0"},
        "generation": {"models": [f"model-{SECRET}"]},
        "results": [
            {
                "test_id": TEST_ID,
                "operation_id": f"op-{SECRET}",
                "status": "failed",
                "duration_ms": 1.0,
                "message": None,
                "exchanges": [exchange],
                "curl": None,
                "trace_id": f"{SECRET}",
                "cause_operation": f"GET /{SECRET}",
                "logs": [
                    {
                        "source": "docker:api",
                        "text": "a\nb",
                        "marks": [{"line": 1, "test_id": TEST_ID}],
                    }
                ],
            }
        ],
        "outages": [
            {
                "test_id": TEST_ID,
                "operation_id": f"op-{SECRET}",
                "request": exchange,
                "curl": "curl http://svc/x",
                "unanswered": 1,
                "failed": 1,
                "failed_tests": [TEST_ID],
                "started_at": None,
                "answered_again_at": None,
                "trace_id": SECRET,
            }
        ],
        "changes": [{"kind": "modified", "test_id": TEST_ID, "reason": "r"}],
        "cause_groups": [
            {
                "cause": "service",
                "status": 500,
                "operation": f"GET /{SECRET}",
                "operations": 1,
                "tests": 1,
                "test_ids": [TEST_ID],
            }
        ],
        "spec_coverage": {
            "operations": axis,
            "responses": axis,
            "parameters": axis,
            "parameters_by_location": {f"q{SECRET}": axis},
            "body_fields": axis,
            "security": ok,
            "undocumented": [f"GET /{SECRET} -> 418"],
        },
        "code_coverage": {
            "source": "file:cov.json",
            "tool": f"tool-{SECRET}",
            "files": [{"path": f"src/{SECRET}.py", "lines_covered": 1, "lines_total": 2}],
        },
        "canary": {
            "canaries": [
                {
                    "kind": "strict",
                    "state": "watched",
                    "operation": f"GET /{SECRET}",
                    "breaks": [
                        {
                            "test_id": TEST_ID,
                            "before": 200,
                            "after": 500,
                            "detail": "d",
                            "recovered_after": TEST_ID,
                        }
                    ],
                }
            ]
        },
    }


def leaky_record(**overrides: Any) -> RunRecord:
    return make_record("r", **{**leaky_fields(), **overrides})


def test_no_credential_survives_in_an_id_a_key_or_a_label_of_the_record() -> None:
    masked = mask_record(leaky_record())
    assert SECRET not in masked.model_dump_json()
    assert mask_record(masked) == masked


def test_one_test_id_masks_the_same_wherever_the_record_names_it() -> None:
    masked = mask_record(leaky_record())
    ids = {
        masked.results[0].test_id,
        masked.results[0].logs[0].marks[0].test_id,
        masked.outages[0].test_id,
        masked.outages[0].failed_tests[0],
        masked.changes[0].test_id,
        masked.cause_groups[0].test_ids[0],
        (masked.canary.canaries[0].breaks[0].test_id if masked.canary else ""),
        (masked.canary.canaries[0].breaks[0].recovered_after if masked.canary else ""),
    }
    assert ids == {f"tests/t.py::test_login[{REDACTED}]"}


def test_the_name_of_a_test_is_the_suites_own_text_and_is_left_as_it_is() -> None:
    name = f"tests/t.py::test_{SECRET}_is_refused"
    record = leaky_record(
        results=[{**leaky_fields()["results"][0], "test_id": name, "logs": []}],
        outages=[],
        changes=[],
        cause_groups=[],
        canary=None,
    )
    assert mask_record(record).results[0].test_id == name  # as the CLI leaves it, not refused


def test_a_record_with_an_issued_token_in_an_id_it_does_not_mask_is_refused() -> None:
    for field in ("run_id", "started_at", "finished_at"):
        record = make_record("r").model_copy(update={field: f"x{new_api_token()}"})
        with pytest.raises(Unmaskable, match="still holds a credential"):
            mask_record(record)


def test_a_credential_in_a_field_nothing_masks_is_refused() -> None:
    record = leaky_record()
    record = record.model_copy(update={"started_at": f"at {SECRET}"})
    with pytest.raises(Unmaskable, match="still holds a credential"):
        mask_record(record)


def test_a_learned_value_is_not_looked_for_where_it_is_ordinary_text() -> None:
    """`wrong` is a made-up password; the word is in the record's statuses and names."""
    exchange = credential_exchanges(1)[0].model_copy(
        update={"request_body": json.dumps({"password": "wrong"})}
    )
    result = make_result("failed", exchanges=[exchange], message="got wrong, not wrongly")
    masked = mask_record(make_record("r", results=[result])).results[0]
    assert masked.status == "failed"
    assert masked.message == f"got {REDACTED}, not wrongly"  # a whole word in prose only


# --- the short options that take a value, and the options that name an address ---


@pytest.mark.parametrize(
    "command",
    [
        "curl -XPUT http://s/",
        "curl -sSXPUT http://s/",
        "curl -oupload.json http://s/",
        "curl -AAgent/1.0 http://s/",
        "curl -eREF http://s/",
        "curl -mFIVE http://s/",
        "curl -TUPLOAD http://s/",
        "curl -wDONE http://s/",
    ],
)
def test_an_attached_value_of_an_option_masking_ignores_is_not_read_as_flags(command: str) -> None:
    assert curl_of(command) == command  # `-XPUT` is a method, not `-U` with the value `T`


@pytest.mark.parametrize(
    "command", [f"curl -sSu a:{SECRET} http://s/", f"curl -uUSER:{SECRET} http://s/"]
)
def test_a_credential_option_in_a_cluster_or_attached_is_still_masked(command: str) -> None:
    masked = curl_of(command)
    assert SECRET not in masked and "REDACTED" in masked


@pytest.mark.parametrize(
    "command",
    [
        f"curl --url=https://bob:{SECRET}@h/x",
        f"curl --url https://bob:{SECRET}@h/x",
        f"curl --proxy=http://bob:{SECRET}@h:3128 http://s/",
        f"curl --preproxy=http://bob:{SECRET}@h:3128 http://s/",
        f"curl -xhttp://bob:{SECRET}@h:3128 http://s/",
        f"curl -sSxhttp://bob:{SECRET}@h:3128 http://s/",
        f"curl -x http://bob:{SECRET}@h:3128 http://s/",
        f"curl --proxy-header 'Authorization: Bearer {SECRET}' http://s/",
        f"curl --proxy-header='Proxy-Authorization: Basic {SECRET}' http://s/",
    ],
)
def test_user_info_of_an_address_option_and_a_proxy_header_are_masked(command: str) -> None:
    masked = curl_of(command)
    assert SECRET not in masked
    assert "h:3128" in masked or "h/x" in masked or "Authorization" in masked
    assert curl_of(masked) == masked


# --- a credential only a curl body shows ---

BODY_FORMS = [
    ("-d", json.dumps({"password": SECRET})),
    ("--data=", json.dumps({"password": SECRET})),
    ("--data-raw=", f"client_secret={SECRET}"),
    ("--data-raw ", json.dumps({"api_key": SECRET})),
    ("-F ", f"password={SECRET}"),
    ("--form=", f"password={SECRET}"),
]


def curl_only_record(option: str, value: str) -> RunRecord:
    """The secret is in the curl bodies and nowhere else but the text that quotes it."""
    quoted = f"the service answered with {SECRET} and nothing else"
    curl = f"curl {option}'{value}' http://s/"
    log = LogExcerpt(source="docker:api", text=quoted, error=quoted)
    early = make_result(
        "failed",
        test_id="t::early",
        message=quoted,
        warnings=[quoted],
        logs=[log],
        cause_detail=quoted,
        cause_signature=quoted,
        curl=curl,
    )
    later = make_result("failed", test_id="t::later", message=quoted, warnings=[quoted])
    request = Exchange(
        method="POST",
        url="http://s/",
        request_headers={},
        request_body=None,
        status_code=500,
        response_headers={},
        response_body=None,
        duration_ms=1.0,
    )
    outage = Outage(
        test_id="t::early",
        operation_id=None,
        request=request,
        curl=curl,
        unanswered=1,
        failed=1,
        failed_tests=["t::early"],
        started_at=None,
        answered_again_at=None,
        logs=[log],
    )
    # The later result comes before and after the early one, so order cannot matter.
    return make_record(
        "r", results=[later, early, later.model_copy(update={"test_id": "t::l2"})], outages=[outage]
    )


@pytest.mark.parametrize(("option", "value"), BODY_FORMS)
def test_a_credential_only_a_curl_body_shows_is_masked_everywhere_in_the_record(
    option: str, value: str
) -> None:
    masked = mask_record(curl_only_record(option, value))
    assert SECRET not in masked.model_dump_json()
    assert mask_record(masked) == masked


@pytest.mark.parametrize(("option", "value"), BODY_FORMS[:1])
def test_a_record_whose_curl_secret_is_not_learned_up_front_is_refused_not_stored(
    option: str, value: str, monkeypatch: pytest.MonkeyPatch, tmp_path: Any
) -> None:
    monkeypatch.setattr(masking, "_curl_values", lambda _curl: iter(()))
    record = curl_only_record(option, value)
    with pytest.raises(Unmaskable):
        mask_record(record)
    store = FileRunStore(tmp_path)
    client = TestClient(create_app(store, ingest_token="t" * 20), base_url="http://localhost")
    reply = client.post(
        "/api/services/default/runs",
        content=record.model_dump_json(),
        headers={"authorization": "Bearer " + "t" * 20},
    )
    assert reply.status_code == 422 and SECRET not in reply.text
    assert store.list() == []


def test_a_curl_that_cannot_be_read_refuses_the_record() -> None:
    record = make_record("r", results=[make_result("failed", curl="curl -d 'unclosed")])
    with pytest.raises(Unmaskable):
        mask_record(record)
