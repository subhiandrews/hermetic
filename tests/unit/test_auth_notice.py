"""The one line that tells a run of refusals from a run of bugs."""

from __future__ import annotations

from pathlib import Path
from typing import Any

import pytest

from hermetic.history import RunRecord
from hermetic.report import BUILTIN_SINKS, SinkContext
from hermetic.report.auth_notice import auth_notice
from hermetic.report.html_sink import render_html
from hermetic.report.markdown import render_markdown
from tests.factories import make_record


def result(
    n: int, status_code: int | None, status: str = "failed", *, anonymous: bool = False
) -> dict[str, Any]:
    """A test result whose last request got `status_code`; 0 means it made no request."""
    exchanges: list[dict[str, Any]] = (
        []
        if status_code == 0
        else [
            {
                "method": "GET",
                "url": f"http://svc/{n}",
                "request_headers": {},
                "request_body": None,
                "status_code": status_code,
                "response_headers": {},
                "response_body": None,
                "duration_ms": 1.0,
                "anonymous": anonymous,
            }
        ]
    )
    return {
        "test_id": f"test_api.py::test_{n}",
        "operation_id": None,
        "status": status,
        "duration_ms": 1.0,
        "message": None,
        "exchanges": exchanges,
        "curl": None,
    }


def record(statuses: list[int | None], **overrides: object) -> RunRecord:
    return make_record("r1", results=[result(n, s) for n, s in enumerate(statuses)], **overrides)


@pytest.mark.parametrize(
    "statuses",
    [
        [],  # a clean run
        [500, 500, 404],  # failures that are not refusals
        [401, 500, 500],  # one refusal is a finding about that test
        [401, 403, 500, 500, 500],  # a minority
        [401, 401, 500, 500],  # exactly half is not most
        [0, 0, 0],  # no exchange at all
        [None, None, None],  # no response arrived
    ],
)
def test_no_notice_unless_most_failures_were_refused(statuses: list[int | None]) -> None:
    assert auth_notice(record(statuses)) is None


def test_a_user_the_run_made_is_said_to_be_new() -> None:
    use = {"scheme": "login", "variables": ["U", "P"], "provisioned": True}
    notice = auth_notice(record([401, 403, 403], auth=[use]))
    assert notice is not None and "its user made by --setup in this run" in notice


def test_a_refusal_that_the_test_expected_is_not_a_failure() -> None:
    passing = [result(n, 401, "passed") for n in range(5)]
    mixed = make_record(results=[*passing, result(9, 500)])
    assert auth_notice(mixed) is None


def test_most_failures_refused_with_no_credential_says_how_to_give_one() -> None:
    text = auth_notice(record([401, 401, 403, 500]))
    assert text == (
        "3 of 4 failures were refused with 401 or 403, and no credential was sent. "
        "Pass --auth, or --no-auth if the service needs none."
    )


def test_a_run_that_chose_no_auth_says_so() -> None:
    text = auth_notice(record([401, 401], unauthenticated=True))
    assert text == (
        "2 of 2 failures were refused with 401 or 403, and this run used --no-auth, "
        "so no credential was sent."
    )


def test_a_refused_credential_is_named_by_variable_and_never_by_value() -> None:
    auth = [
        {"scheme": "bearer", "variables": ["HERMETIC_TOKEN"]},
        {"scheme": "header", "variables": ["KEY"], "name": "X-Key"},
    ]
    text = auth_notice(record([403, 401, 401], auth=auth))
    assert text == (
        "3 of 3 failures were refused with 401 or 403, although a credential was sent "
        "(bearer from HERMETIC_TOKEN; header X-Key from KEY). "
        "Check that it is valid and allowed to call these operations."
    )


def test_a_login_on_another_origin_says_where_it_went() -> None:
    auth = [
        {
            "scheme": "oauth2-password",
            "variables": ["A_USER", "A_PASS"],
            "name": "pw",
            "token_origin": "https://idp.example",
        }
    ]
    text = auth_notice(record([401, 401], auth=auth))
    assert text is not None
    assert "(oauth2-password pw from A_USER, A_PASS via https://idp.example)" in text


def test_a_refusal_of_a_request_that_carried_no_credential_says_nothing_about_the_run() -> None:
    auth = [{"scheme": "bearer", "variables": ["API_TOKEN"]}]
    only_anonymous = make_record(
        results=[result(n, 403, anonymous=True) for n in range(3)], auth=auth
    )
    assert auth_notice(only_anonymous) is None
    two = [result(n, 401) for n in range(2)]
    three = [result(n, 403, anonymous=True) for n in range(2, 5)]
    assert auth_notice(make_record(results=[*two, *three], auth=auth)) is None  # 2 of 5
    most = make_record(results=[*two, result(7, 401), *three[:1]], auth=auth)
    assert (auth_notice(most) or "").startswith("3 of 4 failures were refused")


def test_an_errored_test_counts_like_a_failed_one() -> None:
    errored = make_record(results=[result(0, 401, "error"), result(1, 403, "failed")])
    assert auth_notice(errored) is not None


def test_the_notice_leads_the_markdown_report_before_the_failures() -> None:
    text = render_markdown(record([401, 401, 401]))
    assert "**Auth:** 3 of 3 failures were refused with 401 or 403" in text
    assert text.index("**Auth:**") < text.index("## Failures")


def test_the_notice_leads_the_html_report_before_the_failures() -> None:
    html = render_html(record([401, 401, 401]))
    assert "<p><strong>Auth:</strong> 3 of 3 failures were refused with 401 or 403" in html
    assert html.index("Auth:") < html.index("<h2>Failures</h2>")


def test_names_from_a_record_cannot_become_markup() -> None:
    hostile = [{"scheme": "bearer", "variables": ["<b>X</b>"]}]
    rec = record([401, 401], auth=hostile)
    assert "<b>" not in render_markdown(rec) and "\\<b\\>" in render_markdown(rec)
    assert "<b>X" not in render_html(rec) and "&lt;b&gt;X" in render_html(rec)


def test_a_clean_run_has_no_auth_line_in_any_report() -> None:
    clean = make_record(results=[result(0, 200, "passed")])
    assert "Auth:" not in render_markdown(clean) and "Auth:" not in render_html(clean)


def test_the_stdout_sink_prints_it(capsys: pytest.CaptureFixture[str], tmp_path: Path) -> None:
    BUILTIN_SINKS["stdout"](SinkContext(output_dir=tmp_path)).publish(record([401, 401]))
    assert "**Auth:** 2 of 2 failures were refused" in capsys.readouterr().out
