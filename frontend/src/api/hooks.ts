import { keepPreviousData, useInfiniteQuery, useQuery } from "@tanstack/react-query";
import { api, RESULT_LIMIT } from "./client";
import type { Cause, ResultSummary, TestStatus } from "./types";

export function useServices() {
  return useQuery({ queryKey: ["services"], queryFn: ({ signal }) => api.services(signal) });
}

export function useRuns(service: string) {
  return useQuery({ queryKey: ["runs", service], queryFn: ({ signal }) => api.runs(service, signal) });
}

/** The run's status counts, from a one-result page (the server counts the whole run for any page). */
export function useRunCounts(service: string, runId: string) {
  return useQuery({
    queryKey: ["counts", service, runId],
    queryFn: ({ signal }) => api.results(service, runId, { limit: 1 }, signal),
    select: (page) => page.counts,
  });
}

/** What the run covered, read apart from its results. */
export function useRunCoverage(service: string, runId: string) {
  return useQuery({
    queryKey: ["coverage", service, runId],
    queryFn: ({ signal }) => api.coverage(service, runId, signal),
  });
}

/** What the run's service canaries saw, read apart from its results. */
export function useRunCanary(service: string, runId: string) {
  return useQuery({
    queryKey: ["canary", service, runId],
    queryFn: ({ signal }) => api.canary(service, runId, signal),
  });
}

/** Results of one run with the given statuses, a page at a time. */
export function useResultPages(service: string, runId: string, statuses: TestStatus[], enabled = true) {
  const query = useInfiniteQuery({
    queryKey: ["results", service, runId, statuses],
    queryFn: ({ pageParam, signal }) =>
      api.results(service, runId, { statuses, limit: RESULT_LIMIT, offset: pageParam }, signal),
    initialPageParam: 0,
    getNextPageParam: (last) => (last.offset + last.items.length < last.total ? last.offset + last.items.length : undefined),
    placeholderData: keepPreviousData,
    enabled,
  });
  const items: ResultSummary[] = query.data?.pages.flatMap((page) => page.items) ?? [];
  const total = query.data?.pages[0]?.total ?? 0;
  return { ...query, items, total };
}

export function useResult(service: string, runId: string, testId: string) {
  return useQuery({
    queryKey: ["result", service, runId, testId],
    queryFn: ({ signal }) => api.result(service, runId, testId, signal),
  });
}

export type { Cause };
