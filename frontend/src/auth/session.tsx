import { useQuery, useQueryClient } from "@tanstack/react-query";
import { createContext, useCallback, useContext, useEffect, useMemo, useRef, useState, type ReactNode } from "react";
import { ApiError, auth, setUnauthorizedHandler } from "../api/client";
import type { AuthStatus, Me } from "../api/types";
import { atLeast, type Role } from "../lib/roles";

const STATUS_KEY = ["auth", "status"] as const;
const SESSION_KEY = ["auth", "session"] as const;

/** What a server without accounts (or an older one with no status route) is: open, as it always was. */
const NO_ACCOUNTS: AuthStatus = {
  accounts: false,
  setup: false,
  registration_open: false,
  email: false,
  signed_in: false,
};

async function fetchStatus(signal: AbortSignal): Promise<AuthStatus> {
  try {
    return await auth.status(signal);
  } catch (error) {
    if (error instanceof ApiError && error.status === 404) return NO_ACCOUNTS;
    throw error;
  }
}

export interface Session {
  /** The first answer from the server has not arrived yet. */
  loading: boolean;
  /** The server could not be asked who is signed in; `retry` asks again. */
  failed: boolean;
  retry: () => void;
  status: AuthStatus | null;
  /** The signed-in person, or null. */
  me: Me | null;
  role: Role | null;
  signedIn: boolean;
  /** Setup mode: accounts exist on the server but nobody has registered, so reads are open. */
  setup: boolean;
  /** Whether the dashboard can be read without signing in (no accounts on the server, or setup mode). */
  open: boolean;
  /** Whether a session that looked signed in was ended by the server (a 401), until the next sign-in. */
  ended: boolean;
  /** Whether the person left the workspace from this page, until the next sign-in: the sign-in page says so. */
  departed: boolean;
  /** Whether the signed-in person has `least` or a higher role. Signed out is never enough. */
  can: (least: Role) => boolean;
  /** Record a session that sign-in just opened. */
  started: (me: Me) => void;
  signOut: () => Promise<void>;
  /** The person just left the workspace: the server ended their session and cleared the cookie, so
   * forget them locally without asking it to sign out. */
  left: () => void;
  /** Ask the server again whether it is in setup mode and who is signed in, and with which role. */
  refresh: () => void;
}

const SessionContext = createContext<Session | null>(null);

export function SessionProvider({ children }: { children: ReactNode }) {
  const queryClient = useQueryClient();
  const [ended, setEnded] = useState(false);
  const [departed, setDeparted] = useState(false);
  const status = useQuery({ queryKey: STATUS_KEY, queryFn: ({ signal }) => fetchStatus(signal) });
  const looksSignedIn = Boolean(status.data?.accounts && status.data.signed_in);
  const session = useQuery({
    queryKey: SESSION_KEY,
    queryFn: ({ signal }) => auth.session(signal),
    enabled: looksSignedIn,
  });

  // Everything the last person read stays out of the next person's page.
  const forgetData = useCallback(() => {
    queryClient.removeQueries({ predicate: (query) => query.queryKey[0] !== "auth" });
  }, [queryClient]);

  const signedInRef = useRef(false);
  useEffect(() => {
    signedInRef.current = looksSignedIn;
  }, [looksSignedIn]);
  useEffect(() => {
    // A 401 for someone who looked signed in ends their session once; one for anyone else (setup
    // mode, a sign-in page) is not a sign-in problem, so nothing here sends them anywhere twice.
    setUnauthorizedHandler(() => {
      if (!signedInRef.current) return;
      signedInRef.current = false;
      setEnded(true);
      void queryClient.cancelQueries({ queryKey: STATUS_KEY }); // a read already in flight must not undo this
      queryClient.setQueryData<AuthStatus>(STATUS_KEY, (old) => (old ? { ...old, signed_in: false } : old));
      queryClient.removeQueries({ queryKey: SESSION_KEY });
      forgetData();
    });
    return () => setUnauthorizedHandler(null);
  }, [queryClient, forgetData]);

  const started = useCallback(
    (me: Me) => {
      forgetData();
      setEnded(false);
      setDeparted(false);
      queryClient.setQueryData<AuthStatus>(STATUS_KEY, (old) => ({ ...(old ?? NO_ACCOUNTS), accounts: true, signed_in: true }));
      queryClient.setQueryData(SESSION_KEY, me);
    },
    [queryClient, forgetData],
  );

  const signOut = useCallback(async () => {
    // Only when the server confirmed does this page stop acting as the person: a failed request leaves
    // the cookie valid, so the next status read would sign them straight back in.
    await auth.signOut();
    setEnded(false);
    setDeparted(false);
    await queryClient.cancelQueries({ queryKey: STATUS_KEY }); // a read already in flight must not undo this
    queryClient.setQueryData<AuthStatus>(STATUS_KEY, (old) => (old ? { ...old, signed_in: false } : old));
    queryClient.removeQueries({ queryKey: SESSION_KEY });
    forgetData();
  }, [queryClient, forgetData]);

  const left = useCallback(() => {
    setEnded(false);
    setDeparted(true);
    void queryClient.cancelQueries({ queryKey: STATUS_KEY });
    queryClient.setQueryData<AuthStatus>(STATUS_KEY, (old) => (old ? { ...old, signed_in: false } : old));
    queryClient.removeQueries({ queryKey: SESSION_KEY });
    forgetData();
  }, [queryClient, forgetData]);

  const refresh = useCallback(() => {
    void queryClient.invalidateQueries({ queryKey: STATUS_KEY });
    void queryClient.invalidateQueries({ queryKey: SESSION_KEY }); // the role may have changed
  }, [queryClient]);

  const retry = useCallback(() => {
    void status.refetch();
    if (looksSignedIn) void session.refetch();
  }, [status, session, looksSignedIn]);

  const me = looksSignedIn ? (session.data ?? null) : null;
  const value = useMemo<Session>(() => {
    const data = status.data ?? null;
    return {
      loading: status.isPending || (looksSignedIn && session.isPending),
      failed: status.isError || (looksSignedIn && session.isError),
      retry,
      status: data,
      me,
      role: me?.role ?? null,
      signedIn: me !== null,
      setup: Boolean(data?.setup),
      open: data !== null && (!data.accounts || data.setup),
      ended,
      departed,
      can: (least) => me !== null && atLeast(me.role, least),
      started,
      signOut,
      left,
      refresh,
    };
  }, [status.data, status.isPending, status.isError, session.isPending, session.isError, looksSignedIn, me, ended, departed, retry, started, signOut, left, refresh]);

  return <SessionContext.Provider value={value}>{children}</SessionContext.Provider>;
}

export function useSession(): Session {
  const value = useContext(SessionContext);
  if (!value) throw new Error("useSession needs a SessionProvider");
  return value;
}
