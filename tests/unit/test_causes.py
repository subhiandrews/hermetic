"""Why a test did not pass, read from its requests against the spec, and how reports group it."""

from __future__ import annotations

import html
import json
import re
from pathlib import Path
from typing import Any

import pytest

from hermetic.execute.causes import (
    MAX_GROUP_TESTS,
    MAX_GROUPS,
    group_causes,
    label_causes,
    requires_carried_credential,
)
from hermetic.history import Exchange, FileRunStore, TestResult
from hermetic.history.models import FIRST_CAUSE, LogExcerpt, NoResponse
from hermetic.ingest import ServiceModel, ingest
from hermetic.report.html_sink import render_html
from hermetic.report.markdown import CAUSE_SHORT, CAUSE_TITLES, render_markdown
from hermetic.runner import run_suite
from hermetic.web.app import STATIC_DIR
from tests.factories import make_record


def _responses(*codes: str) -> dict[str, Any]:
    return {code: {"description": "d"} for code in codes}


def _id(name: str) -> dict[str, Any]:
    return {"name": name, "in": "path", "required": True, "schema": {"type": "integer"}}


def spec(tmp_path: Path) -> ServiceModel:
    document = {
        "openapi": "3.0.3",
        "info": {"title": "svc", "version": "1"},
        "paths": {
            "/owners": {"post": {"operationId": "addOwner", "responses": _responses("201", "400")}},
            "/owners/{ownerId}": {
                "get": {
                    "operationId": "getOwner",
                    "parameters": [_id("ownerId")],
                    "responses": _responses("200", "404"),
                }
            },
            "/owners/{ownerId}/visits": {
                "post": {
                    "operationId": "addVisit",
                    "parameters": [_id("ownerId")],
                    "responses": _responses("201", "4XX"),
                }
            },
            "/pets": {"get": {"operationId": "listPets", "responses": _responses("200")}},
            "/boom": {"get": {"operationId": "boom", "responses": _responses("200")}},
        },
    }
    path = tmp_path / "spec.json"
    path.write_text(json.dumps(document))
    return ingest(path)


def ex(
    method: str,
    path: str,
    status: int | None,
    *,
    no_response: NoResponse | None = None,
    anonymous: bool = False,
    base: str = "http://svc",
) -> Exchange:
    return Exchange(
        method=method,
        url=base + path,
        request_headers={},
        request_body=None,
        status_code=status,
        response_headers={},
        response_body=None,
        duration_ms=1.0,
        no_response=no_response,
        anonymous=anonymous,
    )


def result(
    status: str, operation: str | None, *exchanges: Exchange, test_id: str = "t.py::t"
) -> TestResult:
    return TestResult.model_validate(
        {
            "test_id": test_id,
            "operation_id": operation,
            "status": status,
            "duration_ms": 1.0,
            "message": None,
            "exchanges": [e.model_dump() for e in exchanges],
            "curl": None,
        }
    )


def label(tmp_path: Path, one: TestResult, target: str = "http://svc") -> TestResult:
    (labelled,) = label_causes([one], spec(tmp_path), target)
    return labelled


def cause_of(labelled: TestResult) -> tuple[object, ...]:
    return (
        labelled.cause,
        labelled.cause_detail,
        labelled.cause_operation,
        labelled.cause_status,
    )


def test_a_setup_request_refused_before_the_test_called_its_own_operation_is_the_tests(
    tmp_path: Path,
) -> None:
    skipped = result("skipped", "addVisit", ex("POST", "/owners", 400))
    assert cause_of(label(tmp_path, skipped)) == (
        "test",
        "setup request to addOwner was refused with 400",
        "addOwner",
        400,
    )


def test_a_refusal_after_the_test_called_its_own_operation_is_not_setup(tmp_path: Path) -> None:
    # Deleting, then checking it is gone: the 404 is part of the test, not its setup.
    failed = result("failed", "addOwner", ex("POST", "/owners", 201), ex("GET", "/owners/7", 404))
    assert label(tmp_path, failed).cause == "expectation"


@pytest.mark.parametrize(
    "setup",
    [
        ex("POST", "/owners", 401, anonymous=True),  # refused on purpose: no credential
        ex("GET", "/not-in-spec", 400),  # cannot be named
        ex("POST", "/owners", 201),  # not refused
    ],
)
def test_a_request_that_is_not_a_failed_setup_is_passed_over(
    tmp_path: Path, setup: Exchange
) -> None:
    failed = result("failed", "addVisit", setup, ex("POST", "/owners/1/visits", 503))
    assert label(tmp_path, failed).cause == "service"


def test_a_test_that_never_reached_its_own_operation_is_read_by_its_last_answer(
    tmp_path: Path,
) -> None:
    failed = result("failed", "getOwner", ex("POST", "/owners", 201))  # set up, then stopped
    assert label(tmp_path, failed).cause == "expectation"


def test_without_its_own_operation_no_request_is_setup(tmp_path: Path) -> None:
    failed = result("failed", None, ex("POST", "/owners", 400))
    assert label(tmp_path, failed).cause == "expectation"  # 400 is declared for addOwner


@pytest.mark.parametrize(
    ("exchange", "expected"),
    [
        (
            ex("POST", "/owners/1/visits", 500),
            ("service", "addVisit answered 500", "addVisit", 500),
        ),
        (
            ex("GET", "/pets", None, no_response="dropped"),
            ("service", "listPets got no answer (dropped)", "listPets", None),
        ),
        (
            ex("GET", "/elsewhere", None, no_response="unreachable"),
            (
                "service",
                "an operation the spec does not list got no answer (unreachable)",
                None,
                None,
            ),
        ),
        (
            ex("GET", "/elsewhere", 502),
            ("service", "an operation the spec does not list answered 502", None, 502),
        ),
        (
            ex("GET", "/pets", 404),
            (
                "undocumented",
                "listPets answered 404, a status the spec does not declare for it",
                "listPets",
                404,
            ),
        ),
        (
            ex("GET", "/owners/1", 200),
            (
                "expectation",
                "getOwner answered 200, which the spec declares: check what the test expected",
                "getOwner",
                200,
            ),
        ),
        (  # declared by its range, 4XX
            ex("POST", "/owners/1/visits", 418),
            (
                "expectation",
                "addVisit answered 418, which the spec declares: check what the test expected",
                "addVisit",
                418,
            ),
        ),
        (ex("GET", "/pets", None, no_response="timeout"), (None, None, None, None)),
        (ex("GET", "/elsewhere", 404), (None, None, None, None)),
    ],
)
def test_the_last_answer_decides_the_rest(
    tmp_path: Path, exchange: Exchange, expected: tuple[object, ...]
) -> None:
    # No operation mark, so no request of these is setup: only the last answer is read.
    assert cause_of(label(tmp_path, result("failed", None, exchange))) == expected


@pytest.mark.parametrize(
    ("last", "detail"),
    [
        (ex("POST", "/owners/1/visits", 500), "addVisit answered 500"),
        (
            ex("POST", "/owners/1/visits", None, no_response="dropped"),
            "addVisit got no answer (dropped)",
        ),
    ],
)
def test_a_service_fault_is_not_hidden_behind_a_refused_setup(
    tmp_path: Path, last: Exchange, detail: str
) -> None:
    # The test went on past a refused setup (409: the owner was there already), and then its
    # own operation failed on the service's side.
    failed = result("failed", "addVisit", ex("POST", "/owners", 409), last)
    labelled = label(tmp_path, failed)
    assert (labelled.cause, labelled.cause_detail) == ("service", detail)


@pytest.mark.parametrize("status", ["error", "skipped"])
def test_a_declared_answer_says_nothing_about_a_test_that_did_not_fail(
    tmp_path: Path, status: str
) -> None:
    assert label(tmp_path, result(status, "getOwner", ex("GET", "/owners/1", 200))).cause is None


def test_a_skipped_test_can_still_meet_a_service_fault(tmp_path: Path) -> None:
    assert label(tmp_path, result("skipped", "getOwner", ex("GET", "/owners/1", 500))).cause == (
        "service"
    )


@pytest.mark.parametrize(
    "untouched",
    [
        result("passed", "boom", ex("GET", "/boom", 500)),
        result("failed", "boom"),  # no request: nothing to read
        result(
            "failed",
            "boom",
            ex("GET", "/boom", 500),
            test_id="security_response_fields::boom",  # a response check, not a test
        ),
    ],
)
def test_what_is_not_a_test_that_went_wrong_with_a_request_is_left_alone(
    tmp_path: Path, untouched: TestResult
) -> None:
    assert label(tmp_path, untouched) == untouched


def test_requests_are_matched_below_the_targets_path(tmp_path: Path) -> None:
    failed = result("failed", "addVisit", ex("POST", "/owners", 400, base="http://svc/api"))
    assert label(tmp_path, failed, "http://svc/api").cause == "test"


def _labelled(cause: str, operation: str | None, status: int | None, test_id: str) -> TestResult:
    return result("failed", None, test_id=test_id).model_copy(
        update={"cause": cause, "cause_operation": operation, "cause_status": status}
    )


def test_groups_are_by_cause_and_answer_largest_first() -> None:
    results = [
        *(_labelled("test", "addOwner", 400, f"s{n}") for n in range(5)),
        _labelled("service", "getVisit", 500, "a"),
        _labelled("service", "listPets", 500, "b"),
        _labelled("service", "getVisit", 500, "c"),
        _labelled("service", "listPets", None, "d"),
        result("failed", None, test_id="unlabelled"),
    ]
    groups, omitted = group_causes(results)
    assert omitted == 0
    assert [(g.cause, g.operation, g.status, g.operations, g.tests) for g in groups] == [
        ("test", "addOwner", 400, 1, 5),
        ("service", None, 500, 2, 3),
        ("service", None, None, 1, 1),
    ]
    assert groups[0].test_ids == [f"s{n}" for n in range(MAX_GROUP_TESTS)]


def test_groups_past_the_cap_are_counted_and_reported() -> None:
    many = [_labelled("undocumented", "op", status, f"t{status}") for status in range(400, 450)]
    groups, omitted = group_causes(many)
    assert (len(groups), omitted) == (MAX_GROUPS, 50 - MAX_GROUPS)
    record = make_record(results=many, cause_groups=groups, cause_groups_omitted=omitted)
    assert "- and 30 more groups" in render_markdown(record)
    assert "<li>and 30 more groups</li>" in render_html(record)
    one_more = make_record(results=many, cause_groups=groups, cause_groups_omitted=1)
    assert "- and 1 more group\n" in render_markdown(one_more)


def test_a_service_fault_carries_the_error_its_logs_name(tmp_path: Path) -> None:
    logs = [LogExcerpt(source="docker:api", text="x.y.BadInputException: no 'a'")]
    failed = result("failed", "boom", ex("GET", "/boom", 500)).model_copy(update={"logs": logs})
    assert label(tmp_path, failed).cause_signature == "BadInputException"
    silent = result("failed", "boom", ex("GET", "/boom", 500))
    assert label(tmp_path, silent).cause_signature is None
    refused = result("failed", "listPets", ex("GET", "/pets", 404)).model_copy(
        update={"logs": logs}
    )
    assert label(tmp_path, refused).cause == "undocumented"
    assert label(tmp_path, refused).cause_signature is None


def _logged(test_id: str, signature: str | None) -> TestResult:
    return _labelled("service", "boom", 500, test_id).model_copy(
        update={"cause_signature": signature}
    )


def test_service_faults_are_split_by_the_error_logged() -> None:
    results = [_logged(f"a{n}", "AError") for n in range(3)]
    results += [_logged("b", "BError"), _logged("c", None)]
    groups, _ = group_causes(results)
    assert [(g.signature, g.tests) for g in groups] == [("AError", 3), ("BError", 1), (None, 1)]
    record = make_record(results=results, cause_groups=groups)
    line = "Service: 500 from 1 operation, logged as AError \\(3 tests\\)"
    assert line in render_markdown(record)
    assert "Service: 500 from 1 operation, logged as AError (3 tests)" in render_html(record)
    assert "- Service: 500 from 1 operation \\(1 test\\): c" in render_markdown(record)


def _record_with_causes() -> Any:
    one = _labelled("service", "getVisit", 500, "test_a.py::<b>one</b>").model_copy(
        update={"cause_detail": "getVisit answered 500"}
    )
    setups = [_labelled("test", "addOwner", 400, f"test_b.py::t{n}") for n in range(4)]
    return make_record(results=[one, *setups], cause_groups=group_causes([one, *setups])[0])


def test_the_markdown_report_opens_with_why_tests_did_not_pass() -> None:
    text = render_markdown(_record_with_causes())
    summary = text.index("## Why tests did not pass")
    assert summary < text.index("## Failures")
    assert (
        "- Test could not set up: addOwner refused with 400 \\(4 tests\\): test\\_b.py::t0, "
        "test\\_b.py::t1, test\\_b.py::t2 and 1 more"
    ) in text
    assert "- Service: 500 from 1 operation \\(1 test\\): test\\_a.py::\\<b\\>one\\</b\\>" in text
    assert "(failed, service)" in text
    assert "Likely cause: getVisit answered 500" in text


def test_the_html_report_opens_with_why_tests_did_not_pass_escaped() -> None:
    page = render_html(_record_with_causes())
    assert page.index("<h2>Why tests did not pass</h2>") < page.index("<h2>Failures</h2>")
    assert "Service: 500 from 1 operation (1 test): test_a.py::&lt;b&gt;one&lt;/b&gt;" in page
    assert "<b>one" not in page
    assert "failed, service</span>" in page
    assert "<p>Likely cause: getVisit answered 500</p>" in page


def test_a_record_without_causes_reads_and_reports_as_before() -> None:
    old = make_record(results=[result("failed", None)]).model_dump(
        mode="json", exclude={"cause_groups", "cause_groups_omitted"}
    )
    for item in old["results"]:
        for name in ("cause", "cause_detail", "cause_operation", "cause_status", "cause_signature"):
            del item[name]
    record = type(make_record()).model_validate(old)
    assert record.cause_groups == [] and record.cause_groups_omitted == 0
    assert record.results[0].cause is None
    assert "Why tests did not pass" not in render_markdown(record)
    assert "Why tests did not pass" not in render_html(record)
    assert "(failed)" in render_markdown(record)


def test_the_page_uses_the_reports_words_and_inserts_them_as_text() -> None:
    script = (STATIC_DIR / "app.js").read_text()
    for title in [*CAUSE_TITLES.values(), *CAUSE_SHORT.values()]:
        assert f'"{title}"' in script
    assert "const causes = run.cause_groups ?? [];" in script
    assert script.index("causesView(causes, run.cause_groups_omitted ?? 0)") < script.index(
        "outages.map(outageView)"
    )
    assert 'and ${counted(omitted, "more group")}' in script
    assert 'group.signature ? `, logged as ${group.signature}` : ""' in script
    assert "Likely cause: ${result.cause_detail}" in script


def _suite(tmp_path: Path) -> Path:
    suite = tmp_path / "suite"
    suite.mkdir()
    (suite / "test_api.py").write_text(
        "import pytest\n\n"
        '@pytest.mark.operation("boom")\n'
        "def test_boom(hermetic_client):\n"
        '    assert hermetic_client.get("/boom").status_code == 200\n'
    )
    return suite


def test_a_run_with_the_spec_labels_and_groups(server: str, tmp_path: Path) -> None:
    model = spec(tmp_path)
    record = run_suite(
        _suite(tmp_path),
        server,
        FileRunStore(tmp_path / "h"),
        [],
        service="svc",
        model=model,
        check_responses=False,
    )
    (boom,) = record.results
    assert (boom.cause, boom.cause_detail) == ("service", "boom answered 500")
    assert [(g.cause, g.status, g.tests) for g in record.cause_groups] == [("service", 500, 1)]
    assert record.service_version == model.version  # the release the spec declares


def test_a_run_without_the_spec_labels_nothing(server: str, tmp_path: Path) -> None:
    record = run_suite(_suite(tmp_path), server, FileRunStore(tmp_path / "h"), [], service="svc")
    assert record.results[0].cause is None and record.cause_groups == []
    assert record.service_version is None  # no spec, no declared version


# --- a protected operation that answered a request without the run's credential ---


def _secured(path: str, operation_id: str, security: Any, *codes: str) -> dict[str, Any]:
    entry: dict[str, Any] = {"operationId": operation_id, "responses": _responses(*codes)}
    if security is not None:
        entry["security"] = security
    return {path: {"get": entry}}


def secured_spec(tmp_path: Path) -> ServiceModel:
    paths: dict[str, Any] = {}
    for item in (
        _secured("/key", "byKey", [{"key": []}], "200", "401"),
        _secured("/oauth", "byOauth", [{"oauth": ["read"]}], "201"),
        _secured("/either", "eitherOne", [{"key": []}, {"bearer": []}], "200"),
        _secured("/open", "open", None, "200"),
        _secured("/optional", "optional", [{}], "200"),
        _secured("/maybe", "maybe", [{"key": []}, {}], "200"),
        _secured("/tls", "tlsOnly", [{"mtls": []}], "200"),
        _secured("/tls-or-key", "tlsOrKey", [{"mtls": []}, {"key": []}], "200"),
        _secured("/tls-and-key", "tlsAndKey", [{"mtls": [], "key": []}], "200"),
        _secured("/whoami", "whoami", [{"key": []}], "200", "401"),
    ):
        paths.update(item)
    document = {
        "openapi": "3.1.0",
        "info": {"title": "svc", "version": "1"},
        "components": {
            "securitySchemes": {
                "key": {"type": "apiKey", "name": "X-Key", "in": "header"},
                "bearer": {"type": "http", "scheme": "bearer"},
                "oauth": {
                    "type": "oauth2",
                    "flows": {"clientCredentials": {"tokenUrl": "/token", "scopes": {"read": "r"}}},
                },
                "mtls": {"type": "mutualTLS"},
            }
        },
        "paths": paths,
    }
    path = tmp_path / "secured.json"
    path.write_text(json.dumps(document))
    return ingest(path)


def secured_label(tmp_path: Path, one: TestResult) -> TestResult:
    (labelled,) = label_causes([one], secured_spec(tmp_path), "http://svc")
    return labelled


@pytest.mark.parametrize(
    ("exchange", "operation", "status"),
    [
        (ex("GET", "/key", 200, anonymous=True), "byKey", 200),
        (ex("GET", "/oauth", 201, anonymous=True), "byOauth", 201),
        (ex("GET", "/either", 200, anonymous=True), "eitherOne", 200),
        (ex("GET", "/tls-and-key", 200, anonymous=True), "tlsAndKey", 200),
        # A 2xx the spec does not declare is still served without a credential: this, not
        # `undocumented`, is what matters about it.
        (ex("GET", "/key", 204, anonymous=True), "byKey", 204),
    ],
)
def test_a_protected_operation_that_served_an_anonymous_request_is_a_security_finding(
    tmp_path: Path, exchange: Exchange, operation: str, status: int
) -> None:
    probe = result("failed", operation, exchange, test_id="test_security_auth_x.py::t")
    assert cause_of(secured_label(tmp_path, probe)) == (
        "unprotected",
        f"{operation} answered {status} to a request sent without the run's credential, "
        "though the spec requires one",
        operation,
        status,
    )


def test_a_security_finding_is_not_hidden_behind_a_refused_setup(tmp_path: Path) -> None:
    # The test set up with its credential (refused: 409), then sent the request without one.
    failed = result(
        "failed", "byKey", ex("GET", "/either", 409), ex("GET", "/key", 200, anonymous=True)
    )
    assert secured_label(tmp_path, failed).cause == "unprotected"


@pytest.mark.parametrize(
    ("one", "expected"),
    [
        # Sent with the run's client: in a --no-auth run it carried no credential either, but
        # the test checked something else, and a 2xx is what it was meant to get.
        (result("failed", "byKey", ex("GET", "/key", 200)), "expectation"),
        # Not protected: no security, an optional one, or one an alternative of which the
        # anonymous client cannot show it went without (mutual TLS).
        (result("failed", "open", ex("GET", "/open", 200, anonymous=True)), "expectation"),
        (
            result("failed", "optional", ex("GET", "/optional", 200, anonymous=True)),
            "expectation",
        ),
        (result("failed", "maybe", ex("GET", "/maybe", 200, anonymous=True)), "expectation"),
        (result("failed", "tlsOnly", ex("GET", "/tls", 200, anonymous=True)), "expectation"),
        (
            result("failed", "tlsOrKey", ex("GET", "/tls-or-key", 200, anonymous=True)),
            "expectation",
        ),
        # Not a 2xx: the cause it had before.
        (result("failed", "byKey", ex("GET", "/key", 401, anonymous=True)), "expectation"),
        (result("failed", "byKey", ex("GET", "/key", 404, anonymous=True)), "undocumented"),
        (result("failed", "byKey", ex("GET", "/key", 500, anonymous=True)), "service"),
        # The anonymous request was answered 2xx, but it is not the last: the last one decides.
        (
            result(
                "failed",
                "byKey",
                ex("GET", "/key", 200, anonymous=True),
                ex("GET", "/key", 401),
            ),
            "expectation",
        ),
        # Not failed: a skip or an error says nothing about what was expected.
        (result("skipped", "byKey", ex("GET", "/key", 200, anonymous=True)), None),
        (result("error", "byKey", ex("GET", "/key", 200, anonymous=True)), None),
        # An operation the spec does not list.
        (result("failed", None, ex("GET", "/elsewhere", 200, anonymous=True)), None),
    ],
)
def test_what_is_not_a_protected_operation_served_without_a_credential_keeps_its_cause(
    tmp_path: Path, one: TestResult, expected: str | None
) -> None:
    assert secured_label(tmp_path, one).cause == expected


def test_a_scheme_the_spec_does_not_define_does_not_count_as_protection(tmp_path: Path) -> None:
    model = secured_spec(tmp_path)
    (by_key,) = [op for op in model.operations if op.operation_id == "byKey"]
    assert requires_carried_credential(by_key, model.security_schemes)
    assert not requires_carried_credential(by_key, {})  # the scheme it names is not defined


def test_security_findings_are_grouped_first_whatever_their_size() -> None:
    results = [
        *(_labelled("service", "boom", 500, f"s{n}") for n in range(5)),
        *(_labelled("expectation", "getOwner", 200, f"e{n}") for n in range(4)),
        _labelled("unprotected", "byKey", 200, "u1"),
        _labelled("unprotected", "byOauth", 201, "u2"),
        _labelled("unprotected", "eitherOne", 200, "u3"),
    ]
    groups, omitted = group_causes(results)
    assert omitted == 0
    assert [(g.cause, g.status, g.operations, g.tests) for g in groups] == [
        ("unprotected", 200, 2, 2),
        ("unprotected", 201, 1, 1),
        ("service", 500, 1, 5),
        ("expectation", 200, 1, 4),
    ]


def test_the_cap_never_leaves_out_a_security_finding() -> None:
    many = [_labelled("undocumented", "op", status, f"t{status}") for status in range(400, 450)]
    groups, omitted = group_causes([*many, _labelled("unprotected", "byKey", 200, "u")])
    assert groups[0].cause == "unprotected"
    assert (len(groups), omitted) == (MAX_GROUPS, 50 - MAX_GROUPS + 1)


def _record_with_a_security_finding(*, recorded_first: bool) -> Any:
    found = _labelled("unprotected", "byKey", 200, "test_security_auth_k.py::t").model_copy(
        update={"cause_detail": "byKey answered 200 to a request sent without the run's credential"}
    )
    service = [_labelled("service", "boom", 500, f"test_b.py::t{n}") for n in range(4)]
    groups = group_causes([found, *service])[0]
    stored = groups if recorded_first else list(reversed(groups))
    return make_record(results=[found, *service], cause_groups=stored)


@pytest.mark.parametrize("recorded_first", [True, False])
def test_the_reports_lead_with_a_security_finding(recorded_first: bool) -> None:
    record = _record_with_a_security_finding(recorded_first=recorded_first)
    title = "Security: protected operation answered without the run's credential"
    text = render_markdown(record)
    first = text.index("## Why tests did not pass")
    assert text.index(f"- {title}: 200 from 1 operation \\(1 test\\)") > first
    assert text.index(f"- {title}") < text.index("- Service: 500")
    assert "(failed, security: served without the run's credential)" in text
    page = render_html(record)
    shown = html.escape(title)  # the apostrophe is escaped like any other text
    assert page.index(f"<li class='security'>{shown}: 200 from 1 operation (1 test)") < (
        page.index("<li>Service: 500")
    )
    assert ".security{" in page
    assert f"failed, {html.escape(CAUSE_SHORT['unprotected'])}</span>" in page


def test_a_record_with_a_security_finding_is_kept_and_read_back(tmp_path: Path) -> None:
    record = _record_with_a_security_finding(recorded_first=True)
    store = FileRunStore(tmp_path / "runs")
    store.save(record)
    again = store.get(record.service, record.run_id)
    assert again == record
    assert again.cause_groups[0].cause == "unprotected"
    assert json.loads(record.model_dump_json())["cause_groups"][0]["cause"] == "unprotected"


def test_the_page_names_and_orders_causes_as_the_reports_do() -> None:
    script = (STATIC_DIR / "app.js").read_text()
    for table, words in (("CAUSE_TITLES", CAUSE_TITLES), ("CAUSE_SHORT", CAUSE_SHORT)):
        block = re.search(rf"const {table} = \{{(.*?)\}};", script, re.S)
        assert block is not None
        assert dict(re.findall(r'(\w+): "([^"]*)"', block.group(1))) == words
    assert f'const FIRST_CAUSE = "{FIRST_CAUSE}";' in script
    assert "(b.cause === FIRST_CAUSE) - (a.cause === FIRST_CAUSE)" in script
    assert '{ class: "security" }' in script
    style = (STATIC_DIR / "style.css").read_text()
    assert ".causes li.security" in style and ".badge.security" in style


def _anonymous_suite(tmp_path: Path) -> Path:
    suite = tmp_path / "anon"
    suite.mkdir()
    (suite / "test_api.py").write_text(
        "import pytest\n\n"
        '@pytest.mark.operation("whoami")\n'
        "def test_refused_without_a_credential(hermetic_anonymous):\n"
        '    assert hermetic_anonymous.get("/whoami").status_code in (401, 403)\n\n'
        '@pytest.mark.operation("whoami")\n'
        "def test_a_missing_one_is_not_found(hermetic_client):\n"
        '    assert hermetic_client.get("/whoami").status_code == 404\n'
    )
    return suite


def test_a_run_without_credentials_labels_the_probe_and_not_the_functional_test(
    server: str, tmp_path: Path
) -> None:
    # As `--no-auth` would: neither client sends a credential, but only the one that sends none
    # on purpose is read as a security check.
    record = run_suite(
        _anonymous_suite(tmp_path),
        server,
        FileRunStore(tmp_path / "h"),
        [],
        service="svc",
        model=secured_spec(tmp_path),
        check_responses=False,
        unauthenticated=True,
    )
    causes = {r.test_id.rsplit("::", 1)[1]: r.cause for r in record.results}
    assert causes == {
        "test_refused_without_a_credential": "unprotected",
        "test_a_missing_one_is_not_found": "expectation",
    }
    assert [g.cause for g in record.cause_groups] == ["unprotected", "expectation"]
