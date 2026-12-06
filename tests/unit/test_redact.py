from __future__ import annotations

import json
from urllib.parse import unquote

import pytest

from hermetic.redact import MAX_BODY_CHARS, REDACTED, Secrets, redact_body, redact_headers


def test_sensitive_headers_are_masked_case_insensitively() -> None:
    headers = {"Authorization": "Bearer abc", "X-API-Key": "k", "Accept": "application/json"}
    assert redact_headers(headers) == {
        "Authorization": REDACTED,
        "X-API-Key": REDACTED,
        "Accept": "application/json",
    }


def test_empty_body_is_none() -> None:
    assert redact_body(b"") is None


def test_json_secret_fields_are_masked_recursively() -> None:
    raw = json.dumps({"user": "a", "password": "p", "items": [{"apiKey": "k", "n": 1}]}).encode()
    assert json.loads(redact_body(raw) or "") == {
        "user": "a",
        "password": REDACTED,
        "items": [{"apiKey": REDACTED, "n": 1}],
    }


def test_json_scalars_pass_through() -> None:
    assert redact_body(b"42") == "42"


def test_plain_text_is_kept() -> None:
    assert redact_body(b"hello") == "hello"


def test_binary_body_is_described() -> None:
    assert redact_body(b"\xff\xfe") == "<2 bytes of binary data>"


def test_long_body_is_truncated() -> None:
    result = redact_body(b"x" * (MAX_BODY_CHARS + 10)) or ""
    assert result.startswith("x" * MAX_BODY_CHARS)
    assert result.endswith(f"[truncated, {MAX_BODY_CHARS + 10} characters]")


def test_headers_are_matched_by_name_fragment() -> None:
    from hermetic.redact import is_sensitive_header

    for name in ("Api-Key", "apikey", "X-Access-Token", "Private-Token", "X-Amz-Security-Token"):
        assert is_sensitive_header(name)
    assert not is_sensitive_header("Content-Type")


def test_more_json_secret_names() -> None:
    raw = b'{"credentials": "c", "privateKey": "k", "access_key": "a", "ok": 1}'
    assert json.loads(redact_body(raw) or "") == {
        "credentials": REDACTED,
        "privateKey": REDACTED,
        "access_key": REDACTED,
        "ok": 1,
    }


def test_url_userinfo_is_dropped_and_secret_query_values_masked() -> None:
    from hermetic.redact import redact_url

    assert (
        redact_url("http://user:pw@host:8080/p?api_key=abc&q=1&flag=")
        == "http://host:8080/p?api_key=%5BREDACTED%5D&q=1&flag="
    )
    assert redact_url("http://host/p") == "http://host/p"


def test_secret_values_and_masking() -> None:
    from hermetic.redact import mask_secrets, secret_values

    secrets = secret_values(
        {"Authorization": "Bearer abc123", "Accept": "x", "X-Api-Key": "", "X-Auth-Token": "k123"}
    )
    assert secrets == Secrets(credentials={"Bearer abc123", "abc123", "k123"})
    assert mask_secrets("got Bearer abc123 and abc123", secrets) == f"got {REDACTED} and {REDACTED}"


def test_short_secrets_are_not_masked() -> None:
    from hermetic.redact import mask_secrets

    assert mask_secrets("a=1 and token", {"a=1", "x"}) == "a=1 and token"


def test_url_secrets() -> None:
    from hermetic.redact import url_secrets

    # The user info is a credential; a query value is learned, as a body field's is.
    assert url_secrets("http://u:pw123@h/p?api_key=K1&q=v&token=") == Secrets({"pw123"}, {"K1"})
    assert url_secrets("http://h/p") == Secrets()


def test_redact_body_reports_the_values_it_masked() -> None:
    found = Secrets()
    redact_body(
        b'{"password": "pw", "token": 123456, "secret_flag": true, "x": {"secret": "deep"}}',
        found,
    )
    # Numbers count, booleans do not; all are learned, not credentials.
    assert found == Secrets(learned={"pw", "deep", "123456"})


def test_json_nested_too_deeply_to_redact_is_omitted() -> None:
    from hermetic.redact import NESTED_BODY, capture_body

    nested = b"[" * 100_000 + b"]" * 100_000
    assert capture_body(nested) == (NESTED_BODY, False)
    # parses (the C parser allows more depth) but overflows the redaction walk
    near_limit = b'{"password": "pw99", "x": ' + b"[" * 3000 + b"]" * 3000 + b"}"
    assert capture_body(near_limit) == (NESTED_BODY, False)


def test_url_headers_are_redacted() -> None:
    headers = redact_headers(
        {
            "Location": "http://u:pw@h/cb?access_token=T&x=1",
            "Content-Location": "/p?api_key=K",
            "Refresh": "5; URL=http://h/r?token=T",
            "Retry-After": "5",
        }
    )
    assert "pw" not in headers["Location"] and "x=1" in headers["Location"]
    assert "K" not in headers["Content-Location"].replace("Content", "")
    assert "token=%5BREDACTED%5D" in headers["Refresh"] and headers["Refresh"].startswith("5; URL=")
    assert headers["Retry-After"] == "5"


def test_cookie_values_are_collected_and_a_malformed_cookie_is_ignored() -> None:
    from hermetic.redact import secret_values

    found = secret_values(
        {
            "Set-Cookie": "session=abc123; Path=/",
            "Cookie": "a=111111; b=222222",
            "Location": "/x?token=T1",
        }
    )
    assert {"abc123", "111111", "222222"} <= found.credentials and found.learned == {"T1"}
    # SimpleCookie rejects this header; the whole value is still masked.
    assert secret_values({"Cookie": "=="}) == Secrets(credentials={"=="})


def test_form_encoded_secrets_are_masked_and_collected() -> None:
    found = Secrets()
    text = redact_body(b"grant_type=password&username=a&password=hunter2xx&client_secret=cs", found)
    assert (
        text
        == "grant_type=password&username=a&password=%5BREDACTED%5D&client_secret=%5BREDACTED%5D"
    )
    assert found == Secrets(learned={"hunter2xx", "cs"})


@pytest.mark.parametrize("text", ["plain words here", "no_equals", "a=1 b=2", "a=1&b"])
def test_text_that_is_not_a_form_is_kept(text: str) -> None:
    assert redact_body(text.encode()) == text


def test_malformed_urls_do_not_raise() -> None:
    from hermetic.redact import redact_url, url_secrets

    assert url_secrets("http://[bad") == Secrets()
    assert redact_url("http://[bad") == "<unparseable URL>"
    assert redact_headers({"Location": "http://[bad"}) == {"Location": "<unparseable URL>"}


def test_a_credential_across_the_cut_is_masked() -> None:
    secret = "CROSSING-SECRET-123"
    text = redact_body(b"x" * (MAX_BODY_CHARS - 5) + secret.encode(), Secrets({secret})) or ""
    assert "CROSSING" not in text


def test_capture_reports_whether_the_body_is_complete() -> None:
    from hermetic.redact import capture_body

    assert capture_body(b"").complete and capture_body(b"{}").complete
    assert not capture_body(b"\xff").complete
    assert not capture_body(b"x" * (MAX_BODY_CHARS + 1)).complete


@pytest.mark.parametrize(
    "name", ["Ocp-Apim-Subscription-Key", "X-Functions-Key", "Authentication", "key", "SIG", "jwt"]
)
def test_more_credential_names_are_sensitive(name: str) -> None:
    from hermetic.redact import is_sensitive_header

    assert is_sensitive_header(name)


@pytest.mark.parametrize("name", ["monkey", "keyword", "sortKey", "Content-Type"])
def test_short_fragments_do_not_overmatch(name: str) -> None:
    from hermetic.redact import is_sensitive_header

    assert not is_sensitive_header(name)


def test_url_fragment_parameters_are_masked_and_collected() -> None:
    from hermetic.redact import redact_url, url_secrets

    url = "http://h/cb?sig=SIGV&x=1#access_token=FRAGTOK&state=ok"
    assert (
        redact_url(url) == "http://h/cb?sig=%5BREDACTED%5D&x=1#access_token=%5BREDACTED%5D&state=ok"
    )
    assert url_secrets(url) == Secrets(learned={"SIGV", "FRAGTOK"})
    assert redact_url("http://h/p#section-2") == "http://h/p#section-2"


def test_url_secrets_read_a_percent_encoded_link_nested_in_a_query() -> None:
    from urllib.parse import quote

    from hermetic.redact import url_secrets

    for user in ("u", "me@corp.example"):
        nested = quote(f"http://{user}:pw-m4rker@h/p", safe="")
        assert url_secrets(f"http://svc/a?next={nested}").credentials == {"pw-m4rker"}
        assert url_secrets(f"http://svc/a#back={nested}").credentials == {"pw-m4rker"}
    assert url_secrets("//me@corp.example:pw2@h").credentials == {"pw2"}


# Every character a client encodes in a link inside a query, a raw `&` (which splits a query
# there) and an `@` (which may end the password or be inside it).
NESTED_PASSWORD = "Pw!$+@% x9&k7mq"


def nested_links(password: str) -> dict[str, str]:
    """The same link nested in a query, as three clients write it, and unencoded."""
    from urllib.parse import quote, quote_plus

    link = f"http://me@corp.example:{password}@h/p"
    return {
        "quote": quote(link, safe=""),
        "quote_plus": quote_plus(link),
        "encodeURIComponent": quote(link, safe="!'()*~"),
        "raw": link,
    }


NESTED_CASES = [
    (client, place, after)
    for client in ("quote", "quote_plus", "encodeURIComponent", "raw")
    for place in ("query", "fragment", "bare fragment")
    for after in ("", "&email=me@corp.example", "&email=me%40corp&a=b@c")
    if not (place == "bare fragment" and after)  # a fragment with no parameter is the link alone
]


@pytest.mark.parametrize(("client", "place", "after"), NESTED_CASES)
def test_a_password_of_a_nested_link_is_masked_in_the_stored_url_in_any_encoding(
    client: str, place: str, after: str
) -> None:
    from hermetic.redact import mask_secrets, redact_url, url_secrets

    nested = nested_links(NESTED_PASSWORD)[client]
    suffix = {"query": f"?next={nested}{after}", "fragment": f"#back={nested}{after}"}
    url = "http://svc/a" + suffix.get(place, f"#{nested}")
    found = url_secrets(url)
    assert NESTED_PASSWORD in found.credentials
    stored = mask_secrets(redact_url(url), found)
    assert not any(marker in stored for marker in ("Pw", "x9", "k7mq"))
    assert REDACTED in unquote(stored)
    assert mask_secrets(stored, found) == stored  # idempotent
    if after:
        assert "email=me" in stored  # what follows the link is kept


@pytest.mark.parametrize("place", ["?next=", "#"])
def test_a_raw_ampersand_in_a_nested_password_is_learned_whole_and_in_pieces(place: str) -> None:
    from hermetic.redact import url_secrets

    found = url_secrets(f"http://svc/a{place}http://u:pa55&w0rd@h")
    assert {"pa55&w0rd", "pa55", "w0rd"} <= found.credentials


def test_every_reading_of_a_nested_password_is_learned() -> None:
    from hermetic.redact import mask_secrets, redact_url, url_secrets

    url = "http://svc/a?next=http://u:pw-m4rker@h and x@y&z=1"
    found = url_secrets(url)
    assert {"pw-m4rker", "pw-m4rker@h and x"} <= found.credentials
    stored = mask_secrets(redact_url(url), found)
    assert "pw-m4rker" not in stored and "z=1" in stored
    assert "pw-m4rker" not in mask_secrets("echo: pw-m4rker and pw-m4rker@h and x", found)


def test_an_empty_reading_of_a_nested_password_is_not_learned() -> None:
    from hermetic.redact import url_secrets

    assert url_secrets("http://h/p?next=//u:@h").credentials == set()
    assert "@pw-m4rker" in url_secrets("http://h/p?next=//u:@pw-m4rker@h").credentials


def test_nested_readings_are_capped_per_link_and_per_url() -> None:
    from hermetic.redact import MAX_NESTED_ENDS, MAX_NESTED_PASSWORDS, TooManySecrets, url_secrets

    ats = "".join(f"a{i}@" for i in range(MAX_NESTED_ENDS + 5))
    found = url_secrets(f"http://h/p?next=//u:{ats}h").credentials
    assert "a0" in found and "a0@a1@a2@a3@a4@a5@a6@a7" in found
    assert not any(f"a{MAX_NESTED_ENDS}" in value for value in found)  # the first eight only
    many = "&".join(f"a=//:p{i:04d}@" for i in range(MAX_NESTED_PASSWORDS + 1))
    assert len(url_secrets(f"http://h/p?{many}").credentials) <= 16 * MAX_NESTED_PASSWORDS
    with pytest.raises(TooManySecrets):
        url_secrets(f"http://h/p?{many}", max_values=10_000)
    with pytest.raises(TooManySecrets):  # the values, or their length together
        url_secrets("http://h/p?" + "&".join(f"sig=v{i}" for i in range(20)), max_values=10)
    with pytest.raises(TooManySecrets):
        url_secrets("http://h/p?sig=" + "v" * 100, max_chars=50)


def test_settle_url_writes_the_placeholder_as_a_second_pass_reads_it() -> None:
    from hermetic.redact import redact_url, settle_url

    masked = "http://svc/a?next=http%3A%2F%2Fu%3A[REDACTED]%40h&x=1"
    settled = settle_url(masked)
    assert settled == "http://svc/a?next=http%3A%2F%2Fu%3A%5BREDACTED%5D%40h&x=1"
    assert settle_url(settled) == settled == redact_url(settled)
    host = "http://[REDACTED].svc/x"  # not a URL a second pass can read: kept as it is
    assert settle_url(host) == host


def test_url_secrets_include_the_encoded_form() -> None:
    from hermetic.redact import url_secrets

    found = url_secrets("http://h/p?sig=a%2Bb%2Fc%3D&q=1#access_token=x%20y").everything()
    assert {"a%2Bb%2Fc%3D", "a+b/c=", "x%20y", "x y"} <= found
    assert not any(value in ("1", "q") for value in found)


def test_known_secrets_are_masked_inside_json_despite_escaping() -> None:
    secrets = Secrets({'pässword"\\x'})
    body = json.dumps({"note": 'pässword"\\x', "list": ['pässword"\\x'], "n": 1}).encode()
    text = redact_body(body, secrets) or ""
    assert "pässword" not in text and "p\\u00e4ssword" not in text and REDACTED in text


def test_a_numeric_credential_echoed_as_a_number_is_masked() -> None:
    secrets = Secrets({"123456"})
    body = json.dumps({"echo": 123456, "list": [123456.0, 123456], "short": 12, "ok": True})
    found = json.loads(redact_body(body.encode(), secrets) or "")
    assert found == {"echo": REDACTED, "list": [123456.0, REDACTED], "short": 12, "ok": True}


@pytest.mark.parametrize("name", ["pwd", "passphrase", "passcode", "user_pwd"])
def test_more_password_field_names_are_masked(name: str) -> None:
    assert json.loads(redact_body(json.dumps({name: "v"}).encode()) or "") == {name: REDACTED}


def test_credentials_nested_under_a_secret_key_are_collected() -> None:
    found = Secrets()
    body = b'{"credentials": {"refresh": "RT-1234", "list": ["a-secret", 987654, true]}, "ok": 1}'
    text = redact_body(body, found) or ""
    assert json.loads(text) == {"credentials": REDACTED, "ok": 1}
    assert found == Secrets(learned={"RT-1234", "a-secret", "987654"})


# --- how sure Hermetic is that a value is a credential ----------------------------------------


def test_a_short_learned_value_is_masked_in_its_field_and_nowhere_else_in_a_body() -> None:
    found = Secrets()
    body = b'{"username": "theUser", "password": "12345", "phone": "12345", "id": 12345}'
    assert json.loads(redact_body(body, found) or "") == {
        "username": "theUser",
        "password": REDACTED,
        "phone": "12345",  # the same digits, but not the field that held the password
        "id": 12345,
    }
    assert found == Secrets(learned={"12345"})


def test_a_long_learned_value_is_masked_wherever_it_appears() -> None:
    from hermetic.redact import mask_secrets

    found = Secrets()
    body = b'{"password": "hunter2hunter2", "note": "set to hunter2hunter2!", "n": 123456789}'
    assert json.loads(redact_body(body, found) or "") == {
        "password": REDACTED,
        "note": f"set to {REDACTED}!",
        "n": 123456789,
    }
    assert mask_secrets("xhunter2hunter2y", found) == f"x{REDACTED}y"  # inside a word too
    numeric = Secrets(learned={"123456789"})
    assert json.loads(redact_body(b'{"n": 123456789}', numeric) or "") == {"n": REDACTED}


def test_a_credential_is_masked_from_four_characters_inside_words_and_numbers() -> None:
    from hermetic.redact import mask_prose, mask_secrets

    secrets = Secrets(credentials={"k9Zq", "4242"})
    assert mask_secrets("pre-k9Zq-post xk9Zqx", secrets) == f"pre-{REDACTED}-post x{REDACTED}x"
    found = json.loads(redact_body(b'{"phone": "k9Zq", "n": 4242}', secrets) or "")
    assert found == {"phone": REDACTED, "n": REDACTED}
    assert mask_prose("xk9Zqx", secrets) == f"x{REDACTED}x"
    # A plain set is all credentials, the strict reading.
    assert mask_secrets("xk9Zqx", {"k9Zq"}) == f"x{REDACTED}x"


def test_a_value_both_learned_and_a_credential_is_a_credential() -> None:
    from hermetic.redact import mask_secrets

    both = Secrets(credentials={"k9Zq"}, learned={"k9Zq"})
    assert mask_secrets("phone xk9Zq", both) == f"phone x{REDACTED}"
    assert (Secrets({"a"}) | Secrets(learned={"b"})) == Secrets({"a"}, {"b"})


def test_free_text_masks_a_short_learned_value_as_a_whole_word() -> None:
    from hermetic.redact import mask_prose

    secrets = Secrets(learned={"12345", "wrong", "abc"})
    text = "{'password': '12345', 'phone': '123456'} wrong; wrongly test_login_wrong_creds abc"
    assert mask_prose(text, secrets) == (
        f"{{'password': '{REDACTED}', 'phone': '123456'}} {REDACTED}; wrongly "
        "test_login_wrong_creds abc"  # "abc" is too short to mask at all
    )
    assert mask_prose("x12345", {"12345"}) == f"x{REDACTED}"  # a plain set: credentials


def test_a_whole_word_is_one_bounded_by_non_word_characters_or_the_ends() -> None:
    from hermetic.redact import mask_whole

    assert mask_whole("test_admin_login", {"admin"}) == "test_admin_login"
    assert mask_whole("t[x-admin-1]", {"admin"}) == f"t[x-{REDACTED}-1]"
    assert mask_whole("admin", {"admin"}) == REDACTED
    # An end that is not a word character needs no boundary of its own.
    assert mask_whole("t[x-tok.en!y]", {"-tok.en!"}) == f"t[x{REDACTED}y]"
    assert mask_whole("t[abc]", {"abc"}) == "t[abc]"  # too short to mask


def test_a_test_id_is_masked_in_its_parametrize_part_only() -> None:
    from hermetic.redact import mask_test_id

    assert mask_test_id("t.py::test_admin_login", {"admin"}) == "t.py::test_admin_login"
    assert mask_test_id("t.py::C::test_admin[xadminy-2]", {"admin"}) == (
        f"t.py::C::test_admin[x{REDACTED}y-2]"
    )


def test_a_parametrize_part_masks_learned_values_too() -> None:
    # A suite parametrized with a real password it sends only in a body field.
    from hermetic.redact import mask_test_id

    learned = Secrets(learned={"Pa55word-from-env", "wrong"})
    assert mask_test_id("t.py::test_wrong_login[Pa55word-from-env]", learned) == (
        f"t.py::test_wrong_login[{REDACTED}]"
    )
    # A short one only as a whole word, and never in the function name.
    assert mask_test_id("t.py::test_wrong_login[wrong-wrongly]", learned) == (
        f"t.py::test_wrong_login[{REDACTED}-wrongly]"
    )


def test_a_masked_test_id_carries_its_case_and_an_unmasked_one_does_not() -> None:
    from hermetic.redact import mask_test_id

    secrets = {"s3cret-token"}
    assert mask_test_id("t.py::test_x[s3cret-token]", secrets, "3") == f"t.py::test_x[{REDACTED}#3]"
    # Masking changed nothing: the id is returned as it came, whatever the case.
    assert mask_test_id("t.py::test_x[plain]", secrets, "3") == "t.py::test_x[plain]"
    assert mask_test_id("t.py::test_x", secrets, "3") == "t.py::test_x"
    # No case known (no parametrization), or no closing bracket left to put it in.
    assert mask_test_id("d[s3cret-token]/t.py::test_x", secrets) == f"d[{REDACTED}]/t.py::test_x"
    assert mask_test_id("t.py::test_x[abc]", {"abc]"}, "3") == f"t.py::test_x[{REDACTED}"
