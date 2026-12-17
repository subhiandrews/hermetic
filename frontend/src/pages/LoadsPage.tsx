import { Link, useParams } from "react-router-dom";
import { LOAD_LIMIT } from "../api/client";
import { useLoads } from "../api/hooks";
import type { LoadSummary } from "../api/types";
import { Breadcrumb, ErrorNote, Loading } from "../components/Parts";
import { formatWhen, plural } from "../lib/format";
import { formatNumber, formatSpan, kindWords, loadPath, stoppedWords, trendsPath } from "../lib/load";
import { useTitle } from "../lib/useTitle";

function LoadRow({ load }: { load: LoadSummary }) {
  return (
    <tr className="row">
      <th scope="row" className="cell-name">
        <Link className="row-link" to={loadPath(load)}>
          {formatWhen(load.started_at)}
        </Link>
        <span className="mono muted small d-block">{load.load_id}</span>
      </th>
      <td>{kindWords(load.kind)}</td>
      <td className="tabular muted-2">
        {formatSpan(load.elapsed_s)} of {formatSpan(load.budget_s)}
      </td>
      <td>
        <span className="stacked">
          {stoppedWords(load.stopped_because)}
          {load.partial ? <span className="pill pill-skip">Partial</span> : null}
        </span>
      </td>
      <td className="tabular muted-2">{load.peak_rps > 0 ? `${formatNumber(load.peak_rps)} req/s` : "–"}</td>
      <td>
        {load.findings > 0 ? (
          <span className="stacked">
            <span className="strong c-fail">{plural(load.findings, "finding")}</span>
            <span className="small muted wrap">{load.first_finding}</span>
          </span>
        ) : (
          <span className="muted">None</span>
        )}
      </td>
    </tr>
  );
}

export function LoadsPage() {
  const { service = "" } = useParams();
  useTitle(`${service} load runs`);
  const loads = useLoads(service);
  const list = loads.data ?? [];

  return (
    <>
      <Breadcrumb
        items={[
          { label: "Services", to: "/" },
          { label: service, to: `/services/${encodeURIComponent(service)}` },
          { label: "Load runs" },
        ]}
      />
      <div>
        <h1>Load runs</h1>
        <p className="lead">Stress, soak, recovery, volume and concurrency runs of {service}, newest first.</p>
        <Link className="back" to={trendsPath(service)}>
          Trends →
        </Link>
      </div>
      {loads.isPending ? <Loading what="the load runs" /> : null}
      {loads.isError ? (
        <ErrorNote error={loads.error} what="the load runs" onRetry={() => void loads.refetch()} />
      ) : null}
      {loads.isSuccess && list.length === 0 ? (
        <div className="card notice">
          <p>This service has no load runs.</p>
          <p className="muted">
            Record one with <code>hermetic load --history-dir &lt;this server&gt;</code>.
          </p>
        </div>
      ) : null}
      {list.length > 0 ? (
        <div className="card table-wrap">
          <table className="grid">
            <thead>
              <tr>
                {["Run", "Kind", "Time used", "Why it stopped", "Peak rate", "Findings"].map((name) => (
                  <th key={name} scope="col">
                    {name}
                  </th>
                ))}
              </tr>
            </thead>
            <tbody>
              {list.map((load) => (
                <LoadRow key={load.load_id} load={load} />
              ))}
            </tbody>
          </table>
        </div>
      ) : null}
      {list.length > 0 ? (
        <p className="foot">
          Peak rate is the most requests completed without an error in any one second.
          {list.length >= LOAD_LIMIT ? ` Only the newest ${LOAD_LIMIT} runs are listed.` : ""}
        </p>
      ) : null}
    </>
  );
}
