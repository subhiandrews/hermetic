import { describe, expect, it, vi } from "vitest";
import { refused, setCsrfCookie, stubApi } from "../test/helpers";
import { serverFieldErrors } from "../lib/authForms";
import { ApiError, api, auth, csrfToken, setUnauthorizedHandler } from "./client";

describe("ApiError", () => {
  it("keeps the old words when the server said nothing more", () => {
    expect(new ApiError(404).message).toBe("not found");
    expect(new ApiError(500).message).toBe("the server answered 500");
    expect(new ApiError(500).code).toBe("unknown");
  });

  it.each([
    [400, "this link is not valid, has expired or was already used: ask for a new one", "bad_link"],
    [401, "wrong email or password", "unauthorized"],
    [403, "missing or wrong CSRF token: send the hermetic_csrf cookie's value as X-CSRF-Token", "csrf"],
    [403, "verify your email first: open the link we sent, or ask for a new one", "unverified"],
    [403, "this account is no longer a member of the workspace: ask an admin", "removed"],
    [403, "the setup code is wrong: it is printed in the server log", "setup_code"],
    [403, "registration is closed: people join by invitation", "registration_closed"],
    [403, "this needs the admin role or higher", "forbidden"],
    [404, "accounts are not configured on this server: they need a database history", "no_accounts"],
    [404, "run not found", "not_found"],
    [422, "the body is not valid JSON", "validation"],
    [429, "too many attempts: wait before trying again", "throttled"],
    [503, "the server is busy checking passwords: try again in a moment", "busy"],
    [503, "this server cannot send email, so it cannot issue links", "no_mail"],
  ])("names %i %s as %s", (status, detail, code) => {
    const error = new ApiError(status, detail);
    expect(error.code).toBe(code);
    expect(error.detail).toBe(detail);
  });

  it("reads the problems of a 422 by field", () => {
    const error = new ApiError(422, [
      { loc: ["password"], msg: "too short" },
      { loc: ["body", "email"], msg: "bad" },
      { loc: [0], msg: "no field" },
      "junk",
      null,
    ]);
    expect(error.problems).toEqual([
      { field: "password", message: "too short" },
      { field: "email", message: "bad" },
    ]);
    expect(error.detail).toBeNull();
  });

  it("words only the fields it knows, never an inherited name", () => {
    const error = new ApiError(422, [
      { loc: ["constructor"], msg: "x" },
      { loc: ["__proto__"], msg: "x" },
      { loc: ["email"], msg: "bad" },
    ]);
    expect(Object.keys(serverFieldErrors(error))).toEqual(["email"]);
  });
});

describe("requests", () => {
  it("send the cookie session on the same origin and no CSRF header on a read", async () => {
    setCsrfCookie("tok");
    const calls = stubApi({ "/api/services$": () => [] });
    await api.services();
    const fetchMock = vi.mocked(fetch);
    expect(fetchMock.mock.calls[0]?.[1]).toMatchObject({ method: "GET", credentials: "same-origin" });
    expect(calls.sent[0]?.headers["x-csrf-token"]).toBeUndefined();
  });

  it("send the CSRF cookie's value as X-CSRF-Token on every unsafe request, with a JSON body", async () => {
    setCsrfCookie("abc%3D123");
    const calls = stubApi({
      "/api/auth/sign-in$": () => ({}),
      "/api/auth/sign-out$": () => ({}),
      "/api/auth/password-reset$": () => ({}),
    });
    await auth.signIn("a@b.example", "s3cret-passphrase");
    await auth.signOut();
    await auth.requestReset("a@b.example");
    expect(calls.sent.map((sent) => [sent.method, sent.path, sent.headers["x-csrf-token"]])).toEqual([
      ["POST", "/api/auth/sign-in", "abc=123"],
      ["POST", "/api/auth/sign-out", "abc=123"],
      ["POST", "/api/auth/password-reset", "abc=123"],
    ]);
    expect(calls.sent[0]?.headers["content-type"]).toBe("application/json");
    expect(calls.sent[0]?.body).toEqual({ email: "a@b.example", password: "s3cret-passphrase" });
  });

  it("send no CSRF token, and do not throw, when the cookie holds a malformed value", async () => {
    setCsrfCookie("%E0%A4%A"); // not valid percent-encoding: the server never writes this
    expect(csrfToken()).toBeNull();
  });

  it("never put a password or a token in a URL", async () => {
    setCsrfCookie("tok");
    const calls = stubApi({ "/api/auth": () => ({}) });
    await auth.signIn("a@b.example", "s3cret-passphrase");
    await auth.confirmReset("link-token", "another-passphrase");
    await auth.verifyEmail("link-token");
    await auth.register({ email: "a@b.example", password: "s3cret-passphrase", workspace: "W", setup_code: "code-1" });
    for (const path of calls) expect(path).not.toMatch(/passphrase|link-token|code-1|a@b/);
  });

  it("fetch the CSRF cookie from the status route first when the browser has none", async () => {
    const calls = stubApi({
      "/api/auth/status$": () => {
        setCsrfCookie("fresh");
        return {};
      },
      "/api/auth/sign-out$": () => ({}),
    });
    await auth.signOut();
    expect(calls.sent.map((sent) => sent.path)).toEqual(["/api/auth/status", "/api/auth/sign-out"]);
    expect(calls.sent[1]?.headers["x-csrf-token"]).toBe("fresh");
  });

  it("refresh a refused CSRF token once and try again", async () => {
    setCsrfCookie("stale");
    let tries = 0;
    const calls = stubApi({
      "/api/auth/status$": () => {
        // As the server does: a cookie is handed out only when the browser has none.
        if (csrfToken() === null) setCsrfCookie("new");
        return {};
      },
      "/api/auth/sign-out$": () => {
        tries += 1;
        return tries === 1 ? refused(403, "missing or wrong CSRF token: send the cookie") : { detail: "signed out" };
      },
    });
    await expect(auth.signOut()).resolves.toEqual({ detail: "signed out" });
    expect(calls.sent.map((sent) => [sent.path, sent.headers["x-csrf-token"]])).toEqual([
      ["/api/auth/sign-out", "stale"],
      ["/api/auth/status", undefined],
      ["/api/auth/sign-out", "new"],
    ]);
  });

  it("recover from a CSRF cookie the server will not accept by expiring it first", async () => {
    setCsrfCookie("%E0%A4%A"); // malformed: no token is sent, the server refuses, the status route sets none while one exists
    let tries = 0;
    const calls = stubApi({
      "/api/auth/status$": () => {
        if (!document.cookie.includes("hermetic_csrf=")) setCsrfCookie("fresh");
        return {};
      },
      "/api/auth/sign-out$": () => {
        tries += 1;
        return tries === 1 ? refused(403, "missing or wrong CSRF token: send the cookie") : { detail: "signed out" };
      },
    });
    await expect(auth.signOut()).resolves.toEqual({ detail: "signed out" });
    expect(calls.sent.at(-1)?.headers["x-csrf-token"]).toBe("fresh");
  });

  it("do not retry a 403 that is not about CSRF", async () => {
    setCsrfCookie("tok");
    const calls = stubApi({ "/api/auth/sign-in$": () => refused(403, "verify your email first: open the link") });
    await expect(auth.signIn("a@b.example", "x")).rejects.toMatchObject({ status: 403, code: "unverified" });
    expect(calls).toHaveLength(1);
  });

  it("carry the status, the detail and the wait of a refusal", async () => {
    setCsrfCookie("tok");
    stubApi({ "/api/auth/sign-in$": () => refused(429, "too many attempts: wait before trying again", { "Retry-After": "900" }) });
    const error = await auth.signIn("a@b.example", "x").catch((caught: unknown) => caught);
    expect(error).toBeInstanceOf(ApiError);
    expect(error).toMatchObject({ status: 429, code: "throttled", retryAfter: 900 });
  });

  it("survive an answer that is not JSON", async () => {
    stubApi({ "/api/services$": () => new Response("<html>bad gateway</html>", { status: 502 }) });
    await expect(api.services()).rejects.toMatchObject({ status: 502, detail: null, retryAfter: null });
  });

  it("give up quietly when the CSRF refresh itself cannot reach the server", async () => {
    vi.stubGlobal(
      "fetch",
      vi.fn((input: RequestInfo | URL) => (String(input) === "/api/auth/status" ? Promise.reject(new TypeError("offline")) : Promise.resolve(new Response("{}")))),
    );
    await expect(auth.signOut()).resolves.toEqual({});
  });
});

describe("a 401", () => {
  it("is reported to the session layer for any request but a sign-in attempt", async () => {
    setCsrfCookie("tok");
    const handler = vi.fn();
    setUnauthorizedHandler(handler);
    stubApi({
      "/api/services$": () => refused(401, "sign in required"),
      "/api/auth/sign-in$": () => refused(401, "wrong email or password"),
    });
    await expect(auth.signIn("a@b.example", "x")).rejects.toMatchObject({ status: 401, code: "unauthorized" });
    expect(handler).not.toHaveBeenCalled();
    await expect(api.services()).rejects.toMatchObject({ status: 401 });
    expect(handler).toHaveBeenCalledOnce();
    setUnauthorizedHandler(null);
  });

  it("is only an error when no handler is set", async () => {
    stubApi({ "/api/services$": () => refused(401, "sign in required") });
    await expect(api.services()).rejects.toMatchObject({ status: 401 });
  });
});

describe("csrfToken", () => {
  it("is null without the cookie and reads it among others", () => {
    expect(csrfToken()).toBeNull();
    document.cookie = "other=1; path=/";
    setCsrfCookie("a=b");
    expect(csrfToken()).toBe("a=b");
    document.cookie = "other=; Max-Age=0; path=/";
  });
});
