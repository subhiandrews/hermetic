import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { Route, Routes } from "react-router-dom";
import { ApiError } from "./api/client";
import { RequireRole, RequireSession } from "./auth/guards";
import { SessionProvider } from "./auth/session";
import { Layout } from "./components/Layout";
import { AccountPage } from "./pages/AccountPage";
import { AcceptInvitationPage } from "./pages/AcceptInvitationPage";
import { AuditPage } from "./pages/AuditPage";
import { HistoryPage } from "./pages/HistoryPage";
import { LoadPage } from "./pages/LoadPage";
import { LoadsPage } from "./pages/LoadsPage";
import { MembersPage } from "./pages/MembersPage";
import { RegisterPage } from "./pages/RegisterPage";
import { ResetPasswordPage } from "./pages/ResetPasswordPage";
import { RunPage } from "./pages/RunPage";
import { ServicesPage } from "./pages/ServicesPage";
import { SignInPage } from "./pages/SignInPage";
import { TestPage } from "./pages/TestPage";
import { TrendsPage } from "./pages/TrendsPage";
import { VerifyEmailPage } from "./pages/VerifyEmailPage";

export function makeQueryClient(): QueryClient {
  return new QueryClient({
    defaultOptions: {
      queries: {
        staleTime: 15_000,
        // A missing run will not appear by asking again; a server hiccup might.
        retry: (count, error) => !(error instanceof ApiError && error.status < 500) && count < 2,
        refetchOnWindowFocus: true,
      },
    },
  });
}

function NotFound() {
  return (
    <div className="card notice">
      <p>This page does not exist.</p>
    </div>
  );
}

export function App({ client }: { client: QueryClient }) {
  return (
    <QueryClientProvider client={client}>
      <SessionProvider>
        <Routes>
          {/* The signed-out screens: no dashboard frame, no session needed. */}
          <Route path="register" element={<RegisterPage />} />
          <Route path="verify-email" element={<VerifyEmailPage />} />
          <Route path="sign-in" element={<SignInPage />} />
          <Route path="reset-password" element={<ResetPasswordPage />} />
          <Route path="accept-invitation" element={<AcceptInvitationPage />} />
          {/* The dashboard: for whoever may read it (signed in, or the install is open). A page that
              needs a role goes inside <Route element={<RequireRole least="admin" />}>, and its link
              goes in NAV_ITEMS (src/lib/nav.ts). */}
          <Route element={<Layout />}>
            <Route element={<RequireSession />}>
              <Route index element={<ServicesPage />} />
              <Route path="services/:service" element={<HistoryPage />} />
              <Route path="services/:service/runs/:runId" element={<RunPage />} />
              <Route path="services/:service/runs/:runId/test" element={<TestPage />} />
              <Route path="services/:service/trends" element={<TrendsPage />} />
              <Route path="services/:service/loads" element={<LoadsPage />} />
              <Route path="services/:service/loads/:loadId" element={<LoadPage />} />
              {/* Signed in, any role: in setup mode nobody has one, so the 403 page answers. */}
              <Route element={<RequireRole least="viewer" />}>
                <Route path="account" element={<AccountPage />} />
              </Route>
              <Route element={<RequireRole least="admin" />}>
                <Route path="members" element={<MembersPage />} />
                <Route path="audit" element={<AuditPage />} />
              </Route>
            </Route>
            {/* Outside the session guard: an address that is no page reveals nothing. */}
            <Route path="*" element={<NotFound />} />
          </Route>
        </Routes>
      </SessionProvider>
    </QueryClientProvider>
  );
}
