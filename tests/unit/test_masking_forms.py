"""Server-side masking: curl option forms, fields beyond the obvious ones, the last check, and
the cost of masking a large record (see test_masking.py for the routes a secret takes)."""

from __future__ import annotations

import json
import time
from collections.abc import Callable
from typing import Any

import pytest
from fastapi.testclient import TestClient

from hermetic.contract.record import LogExcerpt, Outage, RunRecord
from hermetic.history import Exchange, FileRunStore
from hermetic.redact import REDACTED, PatternTooDeep, Secrets, secrets_pattern, trie_fanout
from hermetic.web import masking
from hermetic.web.app import create_app
from hermetic.web.auth.tokens import new_api_token
from hermetic.web.masking import (
    MAX_PATTERN_DEPTH,
    MAX_SECRET_CHARS,
    MAX_SECRET_LENGTH,
    MAX_SECRETS,
    Unmaskable,
    mask_record,
)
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


def best_of_five(make: Callable[[int], str], size: int) -> float:
    """CPU time (not the clock, which a busy runner stretches) of the fastest of five runs."""
    record = make_record("r", results=[make_result("failed", message=make(size))])
    best = float("inf")
    for _ in range(5):
        started = time.process_time()
        mask_record(record)
        best = min(best, time.process_time() - started)
    return best


def assert_scales_linearly(make: Callable[[int], str], size: int) -> None:
    """The text of `size` units and of four times as many. A linear path takes about 4 times as
    long and a quadratic one about 16: the limit of 12 leaves a linear path a threefold margin
    for noise and fails a quadratic one, whatever the speed of the machine, which a wall-clock
    ceiling cannot (one loose enough for a slow runner lets a 20-fold slowdown through). The
    sizes are small enough that a quadratic path fails in seconds instead of hanging."""
    small = best_of_five(make, size)
    large = best_of_five(make, 4 * size)
    assert large / max(small, 1e-6) < 12, f"{small:.3f}s for {size}, {large:.3f}s for {4 * size}"


def test_a_scheme_like_text_of_any_length_is_masked_in_linear_time() -> None:
    # A scheme part of any length would backtrack over it (`a.a.a.`).
    assert_scales_linearly(lambda n: "a." * n, 40_000)  # 80 KB, then 320 KB
    record = make_record("r", results=[make_result("failed", message="a." * 1000)])
    assert mask_record(record).results[0].message == "a." * 1000


def test_a_user_info_after_a_long_scheme_is_still_masked() -> None:
    record = make_record(
        "r", results=[make_result("failed", message=f"see https://bob:{SECRET}x@svc/p")]
    )
    assert SECRET not in (mask_record(record).results[0].message or "")


@pytest.mark.parametrize(
    ("text", "secret"),
    [
        ("db at postgres://admin:p@ss@db", "p@ss"),
        ("see https://me@mail.example:pw@host/path", "pw"),
        ("see https://me@mail.example:pw@host/path", "me@mail.example"),
        ("proxy ftp://u:a@b@c@host:21/x", "a@b"),
    ],
)
def test_prose_user_info_with_an_at_sign_in_the_user_or_the_password_is_masked(
    text: str, secret: str
) -> None:
    """No credential is learned from the text (a message, not a header or a field): the
    pattern for prose alone must read the whole user info, up to the last `@` of the address."""
    record = make_record("r", results=[make_result("failed", message=text)])
    masked = mask_record(record)
    message = masked.results[0].message or ""
    assert secret not in message
    assert "@host" not in message and "@db" not in message  # the user info is gone, not cut
    assert mask_record(masked).results[0].message == message  # idempotent
    assert message.startswith(text.split("//")[0])


def test_prose_user_info_keeps_a_host_with_a_port_and_an_at_sign_in_the_path() -> None:
    text = "https://me@host:8080/ and https://host:8080/a@b and http://h/?e=a@b:c"
    record = make_record("r", results=[make_result("failed", message=text)])
    assert mask_record(record).results[0].message == text


@pytest.mark.parametrize("encode", [True, False])
def test_a_password_in_a_link_nested_in_a_stored_url_is_masked_and_what_follows_is_kept(
    encode: bool,
) -> None:
    from urllib.parse import quote

    link = "http://me@corp.example:Pw!$+@% x9&k7mq@h/p"  # a raw `&` splits a query there
    nested = quote(link, safe="") if encode else link
    url = f"http://svc/a?next={nested}&email=me@corp.example"
    exchange = credential_exchanges(1)[0].model_copy(update={"url": url})
    record = make_record("r", results=[make_result("failed", exchanges=[exchange])])
    masked = mask_record(record)
    stored = masked.results[0].exchanges[0].url
    assert not any(marker in stored for marker in ("Pw", "x9", "k7mq"))
    assert "email=me%40corp.example" in stored
    assert mask_record(masked) == masked  # idempotent


def test_a_password_with_a_raw_ampersand_in_a_bare_fragment_is_masked() -> None:
    url = "http://svc/a#http://u:pa55&w0rd@h/p"
    exchange = credential_exchanges(1)[0].model_copy(update={"url": url})
    stored = (
        mask_record(make_record("r", results=[make_result("failed", exchanges=[exchange])]))
        .results[0]
        .exchanges[0]
        .url
    )
    assert "pa55" not in stored and "w0rd" not in stored


def test_a_url_with_thousands_of_nested_links_is_refused_quickly() -> None:
    url = "http://svc/x?" + "&".join(f"a=//:{i:09d}@" for i in range(150_000))  # about 3 MB
    exchange = credential_exchanges(1)[0].model_copy(update={"url": url})
    record = make_record("r", results=[make_result("failed", exchanges=[exchange], curl=None)])
    started = time.perf_counter()
    with pytest.raises(Unmaskable):
        mask_record(record)
    assert time.perf_counter() - started < 1.0
    target = make_record("r", target=url)
    started = time.perf_counter()
    with pytest.raises(Unmaskable):
        mask_record(target)
    assert time.perf_counter() - started < 1.0


def test_a_url_with_thousands_of_secret_parameters_is_refused_while_learning() -> None:
    url = "http://svc/x?" + "&".join(f"sig=v{i:09d}" for i in range(100_000))
    exchange = credential_exchanges(1)[0].model_copy(update={"url": url})
    record = make_record("r", results=[make_result("failed", exchanges=[exchange], curl=None)])
    started = time.perf_counter()
    with pytest.raises(Unmaskable):
        mask_record(record)
    assert time.perf_counter() - started < 1.0


def test_a_location_header_and_a_curl_url_with_too_many_credentials_refuse_the_record() -> None:
    url = "http://svc/x?" + "&".join(f"sig=v{i:09d}" for i in range(3000))
    exchange = credential_exchanges(1)[0].model_copy(update={"response_headers": {"Location": url}})
    with pytest.raises(Unmaskable):
        mask_record(make_record("r", results=[make_result("failed", exchanges=[exchange])]))


def test_credentials_that_grow_past_the_count_across_urls_refuse_the_record_at_once() -> None:
    exchanges = [
        credential_exchanges(1)[0].model_copy(update={"url": f"http://svc/x?sig=v{i:05d}"})
        for i in range(2 * MAX_SECRETS + 1)
    ]
    with pytest.raises(Unmaskable):
        mask_record(make_record("r", results=[make_result("failed", exchanges=exchanges)]))


def test_a_url_of_long_values_refuses_the_record_while_it_is_read() -> None:
    url = "http://svc/x?" + "&".join(f"sig={i}" + "v" * 4000 for i in range(40))
    exchange = credential_exchanges(1)[0].model_copy(update={"url": url})
    with pytest.raises(Unmaskable):
        mask_record(make_record("r", results=[make_result("failed", exchanges=[exchange])]))


def test_a_url_a_cli_masked_is_returned_equal_but_for_the_placeholder_in_its_query() -> None:
    """The one difference between the CLI's masking and the server's: a raw `[REDACTED]` in a
    URL query (what masking a nested link's password leaves) is stored percent-encoded, as the
    server's own masking writes it. Nothing else of the record changes."""
    raw = "http://svc/a?next=http%3A%2F%2Fu%3A[REDACTED]%40h&x=1"
    exchange = credential_exchanges(1)[0].model_copy(
        update={"url": raw, "request_headers": {"Authorization": REDACTED}}
    )
    record = make_record("r", results=[make_result("failed", exchanges=[exchange], curl=None)])
    masked = mask_record(record)
    stored = masked.results[0].exchanges[0].url
    assert stored == "http://svc/a?next=http%3A%2F%2Fu%3A%5BREDACTED%5D%40h&x=1"
    assert masked == record.model_copy(
        update={
            "results": [
                record.results[0].model_copy(
                    update={"exchanges": [exchange.model_copy(update={"url": stored})]}
                )
            ]
        }
    )
    assert mask_record(masked) == masked


@pytest.mark.parametrize(
    "make",
    [
        lambda n: "http://" + ":" * n,
        lambda n: "http://" + "a:" * (n // 2),
        lambda n: "http://a:b" * (n // 8),
    ],
    ids=["colons", "pairs", "repeats"],
)
def test_user_info_like_text_without_an_at_sign_is_masked_in_linear_time(
    make: Callable[[int], str],
) -> None:
    assert_scales_linearly(make, 100_000)
    text = make(1000)
    record = make_record("r", results=[make_result("failed", message=text)])
    assert mask_record(record).results[0].message == text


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


def test_a_chain_of_the_deepest_nesting_allowed_is_masked_and_one_deeper_is_refused() -> None:
    # The limit is stated (`MAX_PATTERN_DEPTH` groups), so this does not depend on the
    # interpreter's recursion limit: the deepest allowed chain is built and compiled here.
    deepest = MAX_PATTERN_DEPTH - 1  # the root's group is one of them
    masked = mask_record(chain_record(deepest))
    assert (masked.results[0].message or "") == f"a {REDACTED} b"
    with pytest.raises(Unmaskable, match="nest too deeply"):
        mask_record(chain_record(deepest + 1))


def test_branches_along_one_path_count_toward_the_nesting_too() -> None:
    values = ["a" * n + "b" for n in range(1, MAX_PATTERN_DEPTH + 2)]
    values += ["a" * (MAX_PATTERN_DEPTH + 2)]
    secrets = Secrets(credentials={"abcdefgh" + v for v in values})
    with pytest.raises(PatternTooDeep):
        secrets_pattern(secrets, MAX_PATTERN_DEPTH)


def key_record(value: str, message: str = "") -> RunRecord:
    """A record whose one credential is `value` (an API key header), and a message."""
    exchange = credential_exchanges(1)[0].model_copy(
        update={"request_headers": {"X-Api-Key": value}}
    )
    return make_record("r", results=[make_result("failed", exchanges=[exchange], message=message)])


def test_a_credential_of_the_longest_length_is_masked_and_one_longer_is_refused() -> None:
    longest = "k" + "abcdefghij" * ((MAX_SECRET_LENGTH - 1) // 10)
    longest += "z" * (MAX_SECRET_LENGTH - len(longest))
    assert len(longest) == MAX_SECRET_LENGTH
    masked = mask_record(key_record(longest, f"sent {longest} again"))
    assert (masked.results[0].message or "") == f"sent {REDACTED} again"
    with pytest.raises(Unmaskable, match="too long"):
        mask_record(key_record(longest + "z", f"sent {longest}z again"))


def test_a_learned_value_longer_than_the_limit_refuses_the_record_too() -> None:
    body = json.dumps({"password": "p" * (MAX_SECRET_LENGTH + 1)})
    exchange = credential_exchanges(1)[0].model_copy(update={"request_body": body})
    with pytest.raises(Unmaskable, match="too long"):
        mask_record(make_record("r", results=[make_result("failed", exchanges=[exchange])]))


def test_credentials_too_long_together_refuse_the_record() -> None:
    each = MAX_SECRET_LENGTH
    count = MAX_SECRET_CHARS // each  # exactly the limit: accepted
    values = [f"{i:04d}" + "q" * (each - 4) for i in range(count)]

    def record(values: list[str]) -> RunRecord:
        exchanges = [
            credential_exchanges(1)[0].model_copy(update={"request_headers": {"X-Api-Key": v}})
            for v in values
        ]
        return make_record("r", results=[make_result("failed", exchanges=exchanges)])

    mask_record(record(values))
    with pytest.raises(Unmaskable, match="too long together"):
        mask_record(record([*values, "one more credential"]))


def test_the_work_budget_boundary(monkeypatch: pytest.MonkeyPatch) -> None:
    """The work is the characters scanned times what a position costs: for one value with no
    repeat in it, one unit, so the budget is the record's text length."""
    record = key_record("k3y-with-no-repeat", "sent k3y-with-no-repeat")
    text = sum(map(len, masking._strings(record.model_dump(mode="python"))))
    monkeypatch.setattr(masking, "MAX_WORK", text)
    mask_record(record)
    monkeypatch.setattr(masking, "MAX_WORK", text - 1)
    with pytest.raises(Unmaskable, match="too much text"):
        mask_record(record)


def body_record(body: str | None = None, curl: str | None = None) -> RunRecord:
    exchange = credential_exchanges(1)[0].model_copy(update={"request_body": body})
    return make_record("r", results=[make_result("failed", exchanges=[exchange], curl=curl)])


def text_of(record: RunRecord) -> int:
    return sum(map(len, masking._strings(record.model_dump(mode="python"))))


def allow_only(monkeypatch: pytest.MonkeyPatch, record: RunRecord, times: float) -> None:
    """Set the work budget to `times` the work of scanning the record's text as it is held."""
    unit = masking._work(masking._learn(record), 1)
    monkeypatch.setattr(masking, "MAX_WORK", int(text_of(record) * unit * times))


COMPACT = "[" + ",".join(["0"] * 3000) + "]"  # one space more after each comma: 1.5 times
LARGE = "[" + ",".join(["1e15"] * 1500) + "]"  # `1000000000000000.0` for each `1e15`: 3.8 times
WIDE = json.dumps({"note": "\u6f22" * 1000}, ensure_ascii=False)  # 1000 characters, 6000 escaped


@pytest.mark.parametrize(
    ("body", "growth"), [(COMPACT, 1.4), (LARGE, 3.5), (WIDE, 5.5)], ids=["0", "1e15", "cjk"]
)
def test_a_json_body_counts_at_the_length_the_masker_scans_for_the_work_budget(
    monkeypatch: pytest.MonkeyPatch, body: str, growth: float
) -> None:
    """The masker scans a body re-serialised (`json.dumps`: a space after each comma, numbers
    rewritten, `\\uXXXX` for non-ASCII), so the budget counts that, not what was received."""
    assert len(json.dumps(json.loads(body))) > growth * len(body)
    record = body_record(body)
    allow_only(monkeypatch, record, 1.2)  # the text as received fits; the rewritten one does not
    with pytest.raises(Unmaskable, match="too much text"):
        mask_record(record)
    same_length = body_record("x" * len(body))  # text that is not rewritten: its own length
    allow_only(monkeypatch, same_length, 1.2)
    mask_record(same_length)


def test_a_curl_body_counts_at_the_length_the_masker_scans_for_the_work_budget(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    curl = f"curl -X POST --data '{LARGE}' http://s/"
    record = body_record(curl=curl)
    allow_only(monkeypatch, record, 1.2)
    with pytest.raises(Unmaskable, match="too much text"):
        mask_record(record)
    plain = body_record(curl=f"curl -X POST --data '{'x' * len(LARGE)}' http://s/")
    allow_only(monkeypatch, plain, 1.2)
    mask_record(plain)  # the same text, not JSON: counted at its own length


def test_a_body_that_is_not_json_is_not_charged_for_escapes(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    record = body_record("\u6f22" * 1000)  # never re-serialised: 1000 characters scanned
    allow_only(monkeypatch, record, 1.2)
    mask_record(record)


def test_the_work_of_a_value_counts_its_branches_and_how_it_repeats() -> None:
    assert masking._work(Secrets(), 100) == 0
    assert masking._work(Secrets(credentials={"abcdefgh"}), 100) == 100
    assert masking._work(Secrets(credentials={"aaaaaaaa"}), 100) == 800
    assert masking._work(Secrets(credentials={"abababab"}), 100) == 400
    # Two values, two branches at the root: 2 tried, and each value is one unit.
    assert masking._work(Secrets(credentials={"abcdefgh", "bcdefghi"}), 100) == 300


def test_the_repeats_of_the_values_add_up_and_are_capped_at_one_values_length() -> None:
    # Two values that repeat (8 and 4 times) are tried one after another: 8 + 4, and the two
    # branches at the root, per position.
    assert masking._work(Secrets(credentials={"aaaaaaaa", "bcbcbcbc"}), 100) == 100 * (2 + 8 + 4)
    # A value that does not repeat adds nothing beside one that does.
    assert masking._work(Secrets(credentials={"aaaaaaaa", "xyzuvwst"}), 100) == 100 * (2 + 8)
    many = {f"{chr(0x100 + i)}" * 200 for i in range(40)}  # 40 values of 200 repeats: 8000
    assert masking._work(Secrets(credentials=many), 1) == 40 + MAX_SECRET_LENGTH
    # Values that share the repeating start share the walk along it: it counts once.
    shared = {"c" * 30 + f"-{i:03d}" for i in range(50)}
    assert masking._work(Secrets(credentials=shared), 1) == trie_fanout(shared) + 30


def rotations(block: str, length: int) -> list[str]:
    """One value per rotation of `block`: `length` - 1 characters of it, then a character that
    never follows in a text of the block."""
    out = []
    for i in range(len(block)):
        turned = block[i:] + block[:i]
        out.append((turned * (length // len(block) + 1))[: length - 1] + "#")
    return out


BLOCK = "abcdefghijklmnopqrstuvwxyzABCDEF"


def test_rotations_of_one_block_over_text_of_it_are_refused_before_they_are_scanned() -> None:
    """32 values of 4096 characters (exactly `MAX_SECRET_CHARS`) that start where each other's
    starts shifted, and megabytes of the block: each position compares thousands of characters,
    which one value's repeats alone (128) would not show."""
    values = rotations(BLOCK, MAX_SECRET_LENGTH)
    assert sum(map(len, values)) == MAX_SECRET_CHARS
    started = time.perf_counter()
    with pytest.raises(Unmaskable, match="too much text"):
        mask_record(many_keys_record(values, BLOCK * 90_000))  # 2.9 million characters
    assert time.perf_counter() - started < 5.0


def test_a_record_just_under_the_work_budget_is_masked_within_a_loose_time() -> None:
    values = rotations("abcd", MAX_SECRET_LENGTH)
    secrets = Secrets(credentials=set(values))
    per_position = masking._work(secrets, 1)
    base = many_keys_record(values, "")
    base_length = sum(map(len, masking._strings(base.model_dump(mode="python"))))
    room = masking.MAX_WORK // per_position - base_length - MAX_SECRET_LENGTH - 100  # for text
    text = "abcd" * (room // 4) + values[1]  # ends with one whole credential, which must go
    record = many_keys_record(values, text)
    length = sum(map(len, masking._strings(record.model_dump(mode="python"))))
    assert masking.MAX_WORK * 0.9 < masking._work(secrets, length) <= masking.MAX_WORK
    started = time.perf_counter()
    masked = mask_record(record)
    assert time.perf_counter() - started < 20.0
    message = masked.results[0].message or ""
    assert values[1] not in message and "[REDACTED]" in message  # it was masked, not skipped


def test_values_with_distinct_first_characters_over_text_of_one_of_them_are_refused() -> None:
    """1000 values (non-ASCII ones too) and megabytes of the last one's first character: each
    position tries every branch, which is the work the budget stops."""
    values = [chr(0x100 + i) + "abcdefg" for i in range(MAX_SECRETS)]
    text = values[-1][0] * 3_000_000
    started = time.perf_counter()
    with pytest.raises(Unmaskable, match="too much text"):
        mask_record(many_keys_record(values, text))
    assert time.perf_counter() - started < 5.0


def test_values_with_distinct_first_characters_over_text_within_the_budget_are_masked_quickly() -> (
    None
):
    values = [chr(0x100 + i) + "abcdefg" for i in range(100)]
    text = values[-1][0] * 2_000_000 + values[3]
    started = time.perf_counter()
    masked = mask_record(many_keys_record(values, text))
    assert time.perf_counter() - started < 5.0
    assert (masked.results[0].message or "").endswith(REDACTED)
    assert values[3] not in (masked.results[0].message or "")


def many_keys_record(values: list[str], message: str) -> RunRecord:
    headers = {f"X-Api-Key-{i}": v for i, v in enumerate(values)}
    exchange = credential_exchanges(1)[0].model_copy(update={"request_headers": headers})
    return make_record("r", results=[make_result("failed", exchanges=[exchange], message=message)])


def test_a_long_value_and_text_that_repeats_its_start_are_refused() -> None:
    """Two values that begin with 4000 `a` and a text of `a`: each position compares up to 4000
    characters, with no branch to show for it."""
    values = ["a" * 4000 + "x", "a" * 4000 + "y", "bbbbbbbb"]
    started = time.perf_counter()
    with pytest.raises(Unmaskable, match="too much text"):
        mask_record(many_keys_record(values, "a" * 1_000_000))
    assert time.perf_counter() - started < 5.0


def test_a_long_token_over_a_large_text_is_masked_quickly() -> None:
    token = "tok_" + "aB3dE5gH7jK9mN1pQ3sT5vW7yZ".swapcase() * 38  # about 1000 characters
    text = "the quick brown fox jumps over the lazy dog\n" * 20_000 + token
    started = time.perf_counter()
    masked = mask_record(many_keys_record([token], text))
    assert time.perf_counter() - started < 5.0
    assert (masked.results[0].message or "").endswith(REDACTED)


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
