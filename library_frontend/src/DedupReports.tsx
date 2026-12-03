import { useEffect, useState } from "react";
import { NavLink, useParams } from "react-router-dom";
import { api } from "./api";
import { formatBytes, formatDate, formatDateTime, formatNumber, formatTime } from "./format";
import { useLatestRequest } from "./latestRequest";
import { PageHeader, Loading, ErrorPanel } from "./ui";
import type {
  DedupReportDetail,
  DedupReportListing
} from "./types";

function reportKindLabel(kind: "dedup" | "strong_candidates" | "cleanup"): string {
  if (kind === "dedup") return "Folderling 중복 정리";
  if (kind === "strong_candidates") return "강력 후보 감사";
  return "도서 정리·복구 기록";
}

export function DedupReports() {
  const [data, setData] = useState<DedupReportListing>();
  const [search, setSearch] = useState("");
  const [submittedSearch, setSubmittedSearch] = useState("");
  const [kind, setKind] = useState<"all" | "dedup" | "strong_candidates" | "cleanup">("all");
  const [cursor, setCursor] = useState("");
  const [error, setError] = useState("");
  const { track, pending } = useLatestRequest();
  const load = () => {
    const query = new URLSearchParams({ search: submittedSearch, kind, limit: "20" });
    if (cursor) query.set("cursor", cursor);
    track(api<DedupReportListing>(`/api/reports/dedup?${query}`), (result) => { setData(result); setError(""); }, setError);
  };
  useEffect(load, [submittedSearch, kind, cursor]);
  return <>
    <PageHeader
      eyebrow="HISTORICAL REPORTS"
      title="Folderling 보고서"
      description="새 실행은 JSON 원본만 보관하고, 필요할 때 화면에서 TXT로 내보냅니다. 기존 TXT 보고서도 계속 열람할 수 있습니다."
      action={<button className="button secondary" onClick={load}>새로고침</button>}
    />
    <section className="toolbar">
      <form className="search-form" onSubmit={(event) => { event.preventDefault(); setCursor(""); setSubmittedSearch(search.trim()); }}>
        <input value={search} onChange={(event) => setSearch(event.target.value)} placeholder="날짜·요약 내용 검색" />
        <button className="button secondary">검색</button>
      </form>
      <select value={kind} onChange={(event) => { setCursor(""); setKind(event.target.value as typeof kind); }}>
        <option value="all">전체 보고서</option>
        <option value="dedup">Folderling 중복 정리</option>
        <option value="strong_candidates">강력 후보 감사</option>
        <option value="cleanup">도서 정리·복구 기록</option>
      </select>
    </section>
    {error && <div className="inline-error">{error}</div>}
    <section className="panel" aria-busy={pending}>
      <div className="panel-title">
        <div><span className="eyebrow">DEDUP LOGS</span><h2>누적 보고서</h2></div>
        <span>{formatNumber(data?.total ?? 0)}개</span>
      </div>
      {!data ? <div className="empty">보고서 목록을 확인하고 있습니다.</div> : data.items.length ? <div className="report-list">
        {data.items.map((item) => <NavLink className="report-row" to={`/reports/dedup/${encodeURIComponent(item.report_id)}`} key={item.report_id}>
          <div className="report-tags">
            <span className={`report-kind report-kind-${item.kind}`}>{reportKindLabel(item.kind)}</span>
            {item.structured_available && <span className="report-format">JSON</span>}
          </div>
          <div><strong>{formatDateTime(item.created_at)}</strong><small>{item.summary || item.name}</small></div>
          <span>{formatBytes(item.size)}</span>
        </NavLink>)}
      </div> : <div className="empty">조건에 맞는 보고서가 없습니다.</div>}
      {data && <div className="pagination">
        <button className="button secondary" disabled={!cursor} onClick={() => { const previous = Math.max(0, Number(cursor || 0) - data.limit); setCursor(previous ? String(previous) : ""); }}>이전</button>
        <button className="button secondary" disabled={!data.next_cursor} onClick={() => data.next_cursor && setCursor(data.next_cursor)}>다음</button>
      </div>}
      {data && <small className="report-root">읽기 전용 경로 · {data.root}</small>}
    </section>
  </>;
}

export function DedupReport() {
  const { reportName = "" } = useParams();
  const [data, setData] = useState<DedupReportDetail>();
  const [filter, setFilter] = useState("");
  const [error, setError] = useState("");
  const [copied, setCopied] = useState(false);
  const encoded = encodeURIComponent(reportName);
  const load = () => api<DedupReportDetail>(`/api/reports/dedup/${encoded}`)
    .then((result) => { setData(result); setError(""); })
    .catch((reason) => setError(reason.message));
  useEffect(() => { load(); }, [reportName]);
  if (error && !data) return <ErrorPanel message={error} retry={load} />;
  if (!data) return <Loading />;
  const visible = filter
    ? data.text.split("\n").filter((line) => line.toLocaleLowerCase().includes(filter.toLocaleLowerCase())).join("\n")
    : data.text;
  const copy = async () => {
    await navigator.clipboard.writeText(visible);
    setCopied(true);
    window.setTimeout(() => setCopied(false), 1500);
  };
  return <>
    <PageHeader
      eyebrow="HISTORICAL REPORT"
      title={reportKindLabel(data.kind)}
      description={`${formatDateTime(data.created_at)} · ${data.name}`}
      action={<NavLink className="button secondary" to="/reports/dedup">보고서 목록</NavLink>}
    />
    {error && <div className="inline-error">{error}</div>}
    <section className="job-detail-summary">
      <article className="panel"><span>종류</span><strong>{reportKindLabel(data.kind)}</strong><small>읽기 전용</small></article>
      <article className="panel"><span>생성 시각</span><strong>{formatDate(data.created_at)}</strong><small>{formatTime(data.created_at)}</small></article>
      <article className="panel"><span>크기</span><strong>{formatBytes(data.size)}</strong><small>{data.name}</small></article>
    </section>
    {data.structured_summary && <section className="panel result-panel">
      <div className="panel-title">
        <div><span className="eyebrow">STRUCTURED SUMMARY</span><h2>구조화 실행 요약</h2></div>
        <span>schema {String(data.structured_metadata?.schema_version ?? "-")}</span>
      </div>
      <pre>{JSON.stringify(data.structured_summary, null, 2)}</pre>
    </section>}
    <section className="panel log-panel">
      <div className="panel-title">
        <div><span className="eyebrow">RAW REPORT</span><h2>보고서 원문</h2></div>
        <div className="log-actions">
          <button className="button secondary" onClick={copy}>{copied ? "복사됨" : "복사"}</button>
          <a className="button secondary" href={`/api/reports/dedup/${encoded}/download`}>TXT로 내보내기</a>
          {data.structured_available && <a className="button secondary" href={`/api/reports/dedup/${encoded}/download?format=json`}>JSON 다운로드</a>}
        </div>
      </div>
      <input value={filter} onChange={(event) => setFilter(event.target.value)} placeholder="보고서에서 검색" />
      <pre>{visible || "검색 조건에 맞는 줄이 없습니다."}</pre>
    </section>
  </>;
}
