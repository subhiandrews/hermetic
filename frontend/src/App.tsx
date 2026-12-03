import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { Route, Routes } from "react-router-dom";
import { ApiError } from "./api/client";
import { Layout } from "./components/Layout";
import { HistoryPage } from "./pages/HistoryPage";
import { RunPage } from "./pages/RunPage";
import { ServicesPage } from "./pages/ServicesPage";
import { TestPage } from "./pages/TestPage";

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
      <Routes>
        <Route element={<Layout />}>
          <Route index element={<ServicesPage />} />
          <Route path="services/:service" element={<HistoryPage />} />
          <Route path="services/:service/runs/:runId" element={<RunPage />} />
          <Route path="services/:service/runs/:runId/test" element={<TestPage />} />
          <Route path="*" element={<NotFound />} />
        </Route>
      </Routes>
    </QueryClientProvider>
  );
}
