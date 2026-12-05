"""Server-side masking of an ingested run record (docs/prd-dashboard-accounts.md, Security).

Every route a secret can take into a record gets a marker credential; none may be stored. The
masking is idempotent, never changes ids or statuses, and refuses what it cannot mask.
"""

from __future__ import annotations

import json
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

from hermetic.contract.coverage import CodeCoverage
from hermetic.contract.record import (
    AuthUse,
    CanaryBreak,
    CanaryProbeReport,
    CanaryReport,
    CauseGroup,
    LogExcerpt,
    Outage,
    RunRecord,
    SuiteChange,
)
from hermetic.history import Exchange, FileRunStore
from hermetic.redact import REDACTED
from hermetic.report.curl import build_curl
from hermetic.web import create_app, masking
from hermetic.web.auth.tokens import new_api_token
from hermetic.web.masking import MAX_SECRETS, Unmaskable, mask_record
from tests.accounts_support import Env, make_env
from tests.factories import make_record, make_result

TOKEN = "t" * 40
ISSUED = new_api_token()  # a token this server could have issued
# One marker per route a secret can take, so a failure names the route that leaked.
MARKS = {
    name: f"zq{name}9X7wLkP3mN"
    for name in (
        "authheader",
        "cookie",
        "setcookie",
        "userinfo",
        "query",
        "jsonreq",
        "jsonres",
        "nested",
        "formreq",
        "message",
        "pair",
        "infoprose",
        "curlhdr",
        "curlkey",
        "curlbody",
        "curlurl",
        "curluser",
        "log",
        "logpair",
        "authvar",
        "origin",
        "originq",
        "change",
        "canary",
        "group",
        "coverage",
        "warning",
    )
}


def mark(name: str) -> str:
    return MARKS[name]


def leaky_exchange() -> Exchange:
    return Exchange(
        method="POST",
        url=f"http://u:{mark('userinfo')}@svc/login?token={mark('query')}&page=2",
        request_headers={
            "Authorization": f"Bearer {mark('authheader')}",
            "Cookie": f"sid={mark('cookie')}",
            "Content-Type": "application/json",
        },
        request_body=json.dumps(
            {"user": "a", "password": mark("jsonreq"), "nested": {"api_key": mark("nested")}}
        ),
        status_code=200,
        response_headers={"Set-Cookie": f"sid2={mark('setcookie')}; Path=/"},
        response_body=json.dumps({"access_token": mark("jsonres"), "ok": True}),
        duration_ms=1.0,
        identity=f"id-{ISSUED}",
    )


def form_exchange() -> Exchange:
    return Exchange(
        method="POST",
        url="http://svc/form",
        request_headers={},
        request_body=f"username=a&client_secret={mark('formreq')}",
        status_code=200,
        response_headers={},
        response_body=None,
        duration_ms=1.0,
    )


def leaky_curl() -> str:
    return (
        f"curl -sS -i -X POST -H 'Authorization: Bearer {mark('curlhdr')}' "
        f"-H 'X-Api-Key: {mark('curlkey')}' -u 'bob:{mark('curluser')}' "
        f"--data-raw '{json.dumps({'password': mark('curlbody')})}' "
        f"'http://svc/p?client_secret={mark('curlurl')}'"
    )


def leaky_log(text: str) -> LogExcerpt:
    return LogExcerpt(source="docker:api", text=text)


def leaky_record() -> RunRecord:
    request = leaky_exchange()
    failed = make_result(
        "failed",
        test_id="tests/test_x.py::test_login[case-1]",
        operation_id="login",
        message=(
            f"assert 401 == 200\nAuthorization: Bearer {mark('message')}\n"
            f"password={mark('pair')} https://bob:{mark('infoprose')}@svc/x "
            f"the cookie value {mark('cookie')} leaked"
        ),
        exchanges=[request, form_exchange()],
        curl=leaky_curl(),
        warnings=[f"sent {ISSUED} by mistake", f"api_key: {mark('warning')}"],
        logs=[
            leaky_log(
                f"INFO start\nAuthorization: Bearer {mark('log')}\nclient_secret={mark('logpair')}"
            )
        ],
        cause="service",
        cause_status=500,
        cause_detail=f"500 from login, token={mark('warning')}",
        cause_signature="ValueError",
    )
    return make_record(
        "r-1",
        target=f"http://svc:{mark('userinfo')}@host",
        results=[failed, make_result("passed", test_id="tests/test_x.py::test_ok")],
        outages=[
            Outage(
                test_id="tests/test_x.py::test_login[case-1]",
                operation_id="login",
                request=leaky_exchange(),
                curl=leaky_curl(),
                unanswered=1,
                failed=1,
                failed_tests=["tests/test_x.py::test_login[case-1]"],
                started_at=None,
                answered_again_at=None,
                logs=[leaky_log(f"password={mark('logpair')}")],
            )
        ],
        changes=[
            SuiteChange(
                kind="modified",
                test_id="t",
                reason=f"token={mark('change')}",
                before=f"password: {mark('change')}",
                after="x",
            )
        ],
        auth=[
            AuthUse(
                scheme="oauth2-password",
                variables=["API_TOKEN", f"{mark('authvar')}!x"],
                name=ISSUED,
                token_origin=f"https://c:{mark('origin')}@idp/token?client_secret={mark('originq')}",
                identity=ISSUED,
            )
        ],
        canary=CanaryReport(
            canaries=[
                CanaryProbeReport(
                    kind="strict",
                    operation="GET /ping",
                    state="watched",
                    reason=f"secret={mark('canary')}",
                    note=f"token: {mark('canary')}",
                    breaks=[
                        CanaryBreak(
                            test_id="t", before=200, after=500, detail=f"key={mark('canary')}x"
                        )
                    ],
                )
            ]
        ),
        cause_groups=[
            CauseGroup(
                cause="service",
                status=500,
                operations=1,
                tests=1,
                test_ids=["t"],
                signature=f"password={mark('group')}",
            )
        ],
        code_coverage=CodeCoverage(
            source=f"http://c:{mark('coverage')}@cov/report", error=f"secret={mark('coverage')}"
        ),
        service_version=f"1.0-{ISSUED}",
    )


def stored_text(record: RunRecord) -> str:
    return record.model_dump_json()


def test_no_marker_credential_survives_on_any_route_a_secret_can_take() -> None:
    masked = stored_text(mask_record(leaky_record()))
    leaked = [name for name, value in MARKS.items() if value in masked]
    assert leaked == []
    assert ISSUED not in masked and ISSUED[3:] not in masked
    assert masked.count(REDACTED) > 10  # it masked, it did not drop


def test_every_route_in_the_record_really_carries_a_marker_before_masking() -> None:
    """The proof the test above can fail: unmasked, every marker is in the record."""
    raw = stored_text(leaky_record())
    assert [name for name, value in MARKS.items() if value not in raw] == []


def test_masking_is_idempotent() -> None:
    once = mask_record(leaky_record())
    assert mask_record(once) == once
    assert stored_text(mask_record(once)) == stored_text(once)


def test_ids_statuses_and_counts_are_not_changed() -> None:
    before, after = leaky_record(), mask_record(leaky_record())
    assert [r.status for r in after.results] == [r.status for r in before.results]
    assert [r.test_id for r in after.results] == [r.test_id for r in before.results]
    assert [r.operation_id for r in after.results] == [r.operation_id for r in before.results]
    assert (after.service, after.run_id, after.started_at) == (
        before.service,
        before.run_id,
        before.started_at,
    )
    assert after.outages[0].failed_tests == before.outages[0].failed_tests
    assert after.cause_groups[0].test_ids == before.cause_groups[0].test_ids
    assert after.results[0].exchanges[0].status_code == 200
    assert after.results[0].cause_status == 500


def test_what_is_not_a_secret_is_left_as_it_was() -> None:
    result = mask_record(leaky_record()).results[0]
    exchange = result.exchanges[0]
    assert exchange.request_headers["Content-Type"] == "application/json"
    assert "page=2" in exchange.url and "svc/login" in exchange.url
    assert json.loads(exchange.request_body or "")["user"] == "a"
    assert json.loads(exchange.response_body or "")["ok"] is True
    assert "assert 401 == 200" in (result.message or "")
    assert "INFO start" in result.logs[0].text
    assert result.exchanges[0].method == "POST"


def test_a_record_the_cli_already_masked_is_returned_equal() -> None:
    """The CLI's own output (placeholders in its curl, a cut body with its note) is a fixed
    point: nothing changes, so a client that masks well gets back what it sent."""
    exchange = Exchange(
        method="POST",
        url="http://svc/login?token=%5BREDACTED%5D&page=2",
        request_headers={"Authorization": REDACTED, "X-Api-Key": REDACTED, "Accept": "*/*"},
        request_body=json.dumps({"password": REDACTED, "user": "a"}),
        status_code=401,
        response_headers={"Set-Cookie": REDACTED},
        response_body="x" * 70_000 + "... [truncated, 90000 characters]",
        request_body_complete=True,
        duration_ms=1.0,
    )
    record = make_record(
        "r-cli",
        results=[
            make_result(
                "failed",
                message=f"assert 401 == 200 ('Authorization': '{REDACTED}')",
                exchanges=[exchange],
                curl=build_curl(exchange),
                logs=[LogExcerpt(source="docker:api", text=f"password={REDACTED}\nok")],
            )
        ],
    )
    assert "$AUTHORIZATION" in (record.results[0].curl or "")  # the CLI's placeholders
    assert mask_record(record) == record


def test_a_curl_that_was_changed_keeps_its_placeholders_for_the_headers_it_left() -> None:
    curl = (
        "curl -sS -X GET -H 'Accept: '\"$ACCEPT\" -H 'Authorization: '\"$AUTHORIZATION\" "
        f"-H 'X-Api-Key: {mark('curlkey')}' 'http://svc/a'"
    )
    record = make_record("r", results=[make_result("failed", curl=curl)])
    masked = mask_record(record).results[0].curl or ""
    assert mark("curlkey") not in masked
    assert 'Authorization: \'"$AUTHORIZATION"' in masked
    assert mask_record(mask_record(record)) == mask_record(record)


def test_a_curl_that_cannot_be_read_refuses_the_record() -> None:
    record = make_record("r", results=[make_result("failed", curl="curl -H 'Authorization: x")])
    with pytest.raises(Unmaskable):
        mask_record(record)


def test_a_curl_header_without_a_colon_is_masked_as_a_word() -> None:
    record = make_record("r", results=[make_result("failed", curl=f"curl -H {ISSUED} 'http://s/'")])
    assert ISSUED not in (mask_record(record).results[0].curl or "")


def test_a_credential_seen_in_a_header_is_masked_in_every_other_place_it_appears() -> None:
    secret = "headerleaked-91827364"
    exchange = Exchange(
        method="GET",
        url=f"http://svc/x?echo={secret}",
        request_headers={"X-Custom": f"prefix-{secret}-suffix", "Authorization": secret},
        request_body=f'{{"echo": "{secret}"}}',
        status_code=200,
        response_headers={"X-Echo": secret},
        response_body=f"you sent {secret}",
        duration_ms=1.0,
    )
    record = make_record(
        "r",
        target="http://t",
        results=[
            make_result(
                "failed",
                exchanges=[exchange],
                message=f"it was {secret}",
                curl=f"curl 'http://svc/x?echo={secret}'",
                warnings=[secret],
            )
        ],
    )
    assert secret not in stored_text(mask_record(record))


def test_a_short_value_in_a_credential_field_is_not_taken_for_data_elsewhere() -> None:
    """The CLI's rule holds: a short value a body field carried is masked in that field only."""
    exchange = Exchange(
        method="POST",
        url="http://svc/x",
        request_headers={},
        request_body='{"password": "wrong"}',
        status_code=401,
        response_headers={},
        response_body='{"detail": "wrongly signed"}',
        duration_ms=1.0,
    )
    masked = mask_record(make_record("r", results=[make_result("failed", exchanges=[exchange])]))
    kept = masked.results[0].exchanges[0]
    assert json.loads(kept.request_body or "") == {"password": REDACTED}
    assert "wrongly signed" in (kept.response_body or "")


def test_prose_that_only_looks_like_a_credential_is_left_alone() -> None:
    text = "status: failed_badly basic authentication in use; tokens: 3; bearer token missing"
    record = make_record("r", results=[make_result("failed", message=text)])
    assert mask_record(record).results[0].message == text


def test_a_variable_name_is_kept_and_anything_else_in_the_auth_section_is_masked() -> None:
    record = make_record(
        "r", auth=[AuthUse(scheme="bearer", variables=["API_TOKEN", "has space", "x.y"])]
    )
    assert mask_record(record).auth[0].variables == ["API_TOKEN", REDACTED, REDACTED]


def test_an_issued_token_is_masked_even_cut_short_and_even_in_a_url() -> None:
    cut = ISSUED[:30]
    record = make_record(
        "r",
        target=f"http://svc/{ISSUED}",
        results=[make_result("failed", message=f"a {cut}")],
    )
    masked = mask_record(record)
    assert cut not in stored_text(masked) and ISSUED not in stored_text(masked)


def test_a_body_that_is_not_text_or_json_is_masked_without_failing() -> None:
    odd = [
        "\ud800 lone surrogate",
        "[" * 100_000,
        '{"a":' * 12_000,
        "9" * 6_000,
        "k=v&token=abcdefghijk",
        "<5 bytes of binary data>",
        "",
    ]
    exchanges = [
        Exchange(
            method="GET",
            url="http://svc/x",
            request_headers={},
            request_body=body,
            status_code=200,
            response_headers={},
            response_body=body,
            duration_ms=1.0,
        )
        for body in odd
    ]
    masked = mask_record(make_record("r", results=[make_result("failed", exchanges=exchanges)]))
    bodies = [e.request_body for e in masked.results[0].exchanges]
    assert bodies[-1] == ""  # an empty body stays empty
    assert "abcdefghijk" not in str(bodies[4])
    assert mask_record(masked) == masked


def test_a_record_holding_too_many_distinct_credentials_is_refused() -> None:
    exchanges = [
        Exchange(
            method="GET",
            url="http://svc/x",
            request_headers={"Authorization": f"Bearer leaked-credential-{i:05d}"},
            request_body=None,
            status_code=200,
            response_headers={},
            response_body=None,
            duration_ms=1.0,
        )
        for i in range(MAX_SECRETS)  # each header holds two values: the whole and the credential
    ]
    with pytest.raises(Unmaskable, match="too many"):
        mask_record(make_record("r", results=[make_result("failed", exchanges=exchanges)]))


def test_anything_unexpected_while_masking_refuses_the_record_without_quoting_it(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    def explode(*_: object, **__: object) -> str:
        raise RuntimeError(f"quoting {mark('message')}")

    monkeypatch.setattr(masking, "redact_url", explode)
    with pytest.raises(Unmaskable) as raised:
        mask_record(make_record("r", target="http://svc"))
    assert mark("message") not in str(raised.value) and raised.value.__cause__ is None


# --- through the ingest route ---


def ingest(client: TestClient, record: RunRecord, token: str = TOKEN) -> int:
    reply = client.post(
        f"/api/services/{record.service}/runs",
        content=record.model_dump_json(),
        headers={"authorization": f"Bearer {token}"},
    )
    return reply.status_code


def test_a_server_without_accounts_masks_what_it_stores_too(tmp_path: Path) -> None:
    store = FileRunStore(tmp_path)
    client = TestClient(create_app(store, ingest_token=TOKEN), base_url="http://localhost")
    assert ingest(client, leaky_record()) == 201
    stored = store.get("default", "r-1")
    assert [n for n, v in MARKS.items() if v in stored_text(stored)] == []


def test_the_ingest_route_stores_the_masked_record_and_refuses_what_it_cannot_mask(
    tmp_path: Path,
) -> None:
    env: Env = make_env(tmp_path, ingest_token=TOKEN)
    env.register_and_verify()
    anonymous = TestClient(env.app, base_url="http://localhost")
    assert ingest(anonymous, leaky_record()) == 201
    assert [n for n, v in MARKS.items() if v in stored_text(env.runs.get("default", "r-1"))] == []
    # The server's own events never hold the secrets either.
    assert [n for n, v in MARKS.items() if v in json.dumps(env.audit(), default=str)] == []

    exchanges = [
        Exchange(
            method="GET",
            url="http://svc/x",
            request_headers={"Authorization": f"Bearer leaked-credential-{i:05d}"},
            request_body=None,
            status_code=200,
            response_headers={},
            response_body=None,
            duration_ms=1.0,
        )
        for i in range(MAX_SECRETS)
    ]
    refused = anonymous.post(
        "/api/services/default/runs",
        content=make_record(
            "too-many", results=[make_result("failed", exchanges=exchanges)]
        ).model_dump_json(),
        headers={"authorization": f"Bearer {TOKEN}"},
    )
    assert refused.status_code == 422 and "too many" in refused.json()["detail"]
    assert "leaked-credential" not in refused.text
    assert [s.run_id for s in env.runs.list()] == ["r-1"]  # the refused run is not stored


@pytest.mark.parametrize(
    "options",
    [
        "--pass {m}",
        "--proxy-pass {m}",
        "--tlspassword={m}",
        "--proxy-tlspassword {m}",
        "-E cert.pem:{m}",
        "--cert cert.pem:{m}",
        "--proxy-cert=cert.pem:{m}",
    ],
)
def test_a_curl_option_that_carries_a_passphrase_is_masked(options: str) -> None:
    secret = mark("curluser")
    curl = f"curl -sS {options.format(m=secret)} 'http://svc/a'"
    masked = mask_record(make_record("r", results=[make_result("failed", curl=curl)]))
    text = masked.results[0].curl or ""
    assert secret not in text
    assert mask_record(masked) == masked  # idempotent


@pytest.mark.parametrize(
    "options",
    [
        "--url-query 'api_key={m}'",
        "--expand-header 'Authorization: Bearer {m}'",
        "--expand-user a:{m}",
        "--expand-data password={m}",
        "--socks5 u:{m}@h:1080",
        "--socks4a u:{m}@h:1080",
        "-x u:{m}@proxy:3128",
        "--proxy u:{m}@proxy:3128",
        "-E 'pkcs11:token=t;pin-value={m}'",
        "-E 'C:\\certs\\c.pem:{m}'",
        "--variable tok={m}",
        "--variable %ENVNAME={m}",
        "--variable=tok={m}",
        "--expand-variable tok={m}",
        "--key 'pkcs11:token=t;pin-value={m}'",
        "--proxy-key=pkcs11:token=t;pin-value={m}",
        "-x 'u:{m}@[bad'",
        "--proxy 'http://u:{m}@[bad/'",
    ],
)
def test_a_curl_option_the_tables_once_missed_is_masked_and_refused_when_repeated(
    options: str,
) -> None:
    secret = "zqcurlmiss9X7wLkP3mN"
    curl = f"curl -sS {options.format(m=secret)} 'http://svc/a'"
    record = make_record("r", results=[make_result("failed", curl=curl)])
    assert secret not in (mask_record(record).results[0].curl or "")
    repeated = make_record("r", results=[make_result("failed", curl=curl, message=f"x {secret}")])
    assert secret not in (mask_record(repeated).results[0].message or "")


@pytest.mark.parametrize("password", ["ab:{m}", "{m}:"])
def test_a_cert_password_runs_to_the_end_after_the_first_colon(password: str) -> None:
    secret = "zqcurlcert9X7wLkP3mN"
    word = password.format(m=secret)
    curl = f"curl -E cert.pem:{word} 'http://svc/a'"
    record = make_record("r", results=[make_result("failed", curl=curl, message=f"x {word}")])
    masked = mask_record(record).results[0]
    assert secret not in (masked.curl or "") and secret not in (masked.message or "")


def test_an_escaped_colon_in_a_cert_file_name_is_not_the_separator() -> None:
    secret = "zqcurlesc9X7wLkP3mN"
    curl = f"curl -E 'my\\:cert.pem:{secret}' 'http://svc/a'"
    record = make_record("r", results=[make_result("failed", curl=curl, message=f"x {secret}")])
    masked = mask_record(record).results[0]
    assert "my\\:cert.pem" in (masked.curl or "") and secret not in (masked.curl or "")
    assert secret not in (masked.message or "")


def test_a_bare_url_with_user_info_in_a_curl_is_masked() -> None:
    secret = "zqcurlbare9X7wLkP3mN"
    record = make_record("r", results=[make_result("failed", curl=f"curl u:{secret}@host/p")])
    assert secret not in (mask_record(record).results[0].curl or "")


def test_a_windows_cert_path_is_kept_and_not_learned() -> None:
    curl = "curl -E 'C:\\certs\\c.pem' 'http://svc/a'"
    record = make_record("r", results=[make_result("failed", curl=curl, message="\\certs\\c.pem")])
    masked = mask_record(record).results[0]
    assert masked.curl == curl and masked.message == "\\certs\\c.pem"


def test_a_cert_without_a_password_or_a_pkcs11_uri_is_kept() -> None:
    curl = "curl -E cert.pem --cert 'pkcs11:token=t;object=o' 'http://svc/a'"
    record = make_record("r", results=[make_result("failed", curl=curl)])
    assert mask_record(record).results[0].curl == curl


def test_a_credential_only_a_curl_shows_is_masked_wherever_else_it_appears() -> None:
    user, header, cookie, url = (mark(n) for n in ("curluser", "curlhdr", "curlkey", "curlurl"))
    curl = (
        f"curl -u 'bob:{user}' -H 'Authorization: Bearer {header}' -b 'sid={cookie}' "
        f"-H 'X-Plain: $PLACEHOLDER' 'http://x:{url}@svc/a'"
    )
    secrets = (user, header, cookie, url)
    message = "failed with " + " and ".join(f"id {s}" for s in secrets)
    record = make_record("r", results=[make_result("failed", curl=curl, message=message)])
    masked = mask_record(record).results[0]
    for secret in secrets:
        assert secret not in (masked.message or "")
        assert secret not in (masked.curl or "")
    assert "$PLACEHOLDER" in (masked.curl or "")


def test_a_curl_variable_that_holds_no_literal_and_a_key_file_are_kept() -> None:
    curl = "curl --variable tok@secret.txt --variable %HOME --key client.key 'http://svc/a'"
    record = make_record("r", results=[make_result("failed", curl=curl)])
    assert mask_record(record).results[0].curl == curl


def test_an_unparseable_curl_address_keeps_its_marker_whole() -> None:
    curl = "curl -x 'u:pw-not-learned@[bad' 'http://svc/a'"
    masked = mask_record(make_record("r", results=[make_result("failed", curl=curl)]))
    assert "<unparseable URL>" in (masked.results[0].curl or "")
    assert mask_record(masked) == masked


def test_a_word_that_holds_hm_is_not_an_issued_token() -> None:
    name = "test_algorithm_selection_for_large_inputs"
    nodeid = f"tests/test_a.py::{name}"
    result = make_result("failed", message=f"in {name}")
    record = make_record("r", results=[result.model_copy(update={"test_id": nodeid})])
    masked = mask_record(record).results[0]
    assert masked.test_id == nodeid and name in (masked.message or "")
    assert ISSUED not in stored_text(mask_record(make_record("r", target=f"http://svc/{ISSUED}")))


def test_a_whole_issued_token_is_masked_inside_a_word_and_in_a_test_id_name() -> None:
    prose = f"in test_algorithm_{ISSUED} and x_{ISSUED}"
    nodeid = f"tests/t.py::test_x_{ISSUED}"
    result = make_result("failed", message=prose).model_copy(update={"test_id": nodeid})
    masked = mask_record(make_record("r", results=[result])).results[0]
    assert ISSUED not in stored_text(mask_record(make_record("r", results=[result])))
    assert ISSUED not in (masked.message or "") and ISSUED not in masked.test_id


def test_an_unparseable_exchange_url_learns_its_password_and_query_secrets() -> None:
    # Marks that only the URL holds (`leaky_exchange` repeats the others in its headers),
    # and a password with an `@` in it, which user info ends at the last of.
    password, token = f"{mark('userinfo')}@{mark('origin')}", mark("query")
    exchange = leaky_exchange().model_copy(
        update={
            "url": f"http://u:{password}@[bad/?access_token={token}#x",
            "request_headers": {},
            "request_body": None,
            "response_headers": {},
            "response_body": None,
        }
    )
    message = f"saw {password} and {token}"
    record = make_record(
        "r", results=[make_result("failed", message=message, exchanges=[exchange])]
    )
    masked = mask_record(record).results[0]
    assert password not in (masked.message or "") and token not in (masked.message or "")
    assert mark("origin") not in (masked.message or "")
    assert masked.exchanges[0].url == "<unparseable URL>"


def test_a_body_is_masked_with_the_pattern_built_once() -> None:
    secret = mark("cookie")
    exchange = leaky_exchange().model_copy(
        update={"request_body": json.dumps({"note": f"has {secret}", "n": [f"{secret}!"]})}
    )
    record = make_record("r", results=[make_result("failed", message=secret, exchanges=[exchange])])
    assert secret not in stored_text(mask_record(record))


def test_a_password_in_a_link_nested_in_a_curl_address_is_learned() -> None:
    password = mark("cookie")
    curl = f"curl 'http://svc/a?next=http://u:{password}@x'"
    record = make_record("r", results=[make_result("failed", curl=curl, message=f"saw {password}")])
    masked = mask_record(record).results[0]
    assert password not in (masked.curl or "") and password not in (masked.message or "")
