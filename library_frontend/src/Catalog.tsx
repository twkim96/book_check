import { Fragment, useEffect, useState, type FormEvent } from "react";
import { NavLink, useSearchParams } from "react-router-dom";
import { api } from "./api";
import { formatDateTime, formatNumber } from "./format";
import { TERMINAL_JOB_STATES, jobOutcome, jobOutcomeMessage, useJobOutcome } from "./jobOutcome";
import { useLatestRequest } from "./latestRequest";
import { CatalogExplorer, CatalogTabs, type CatalogTab } from "./Explorer";
import { GeneralBookDetails } from "./GeneralBookMetadata";
import { WorkManagementModal } from "./WorkManagementModal";
import { platformLabels, statusLabel, StatusBadge, PageHeader, acceptedJobMessage, Loading, ErrorPanel } from "./ui";
import type {
  CatalogItem,
  CatalogListing,
  JobRecord
} from "./types";

function catalogMetric(item: CatalogItem, platform: "series" | "kakao" | "novelpia"): string {
  const value = item.platforms[platform];
  if (value.status !== "ok") return statusLabel(value.status);
  const metrics = platform === "series"
    ? [["다운", value.download_count], ["평점", value.rating]]
    : platform === "kakao"
      ? [["조회", value.view_count], ["평점", value.rating]]
      : [["조회", value.view_count], ["좋아요", value.recommend_count]];
  return metrics
    .filter((entry) => entry[1] !== null && entry[1] !== undefined)
    .map(([label, metric]) => `${label} ${typeof metric === "number" ? formatNumber(metric) : metric}`)
    .join(" · ") || "확인";
}

export function Catalog() {
  const [params] = useSearchParams();
  const requested = params.get("tab") ?? "works";
  const tab: CatalogTab = requested === "files" || requested === "folders" || requested === "quarantine" ? requested : "works";
  if (tab !== "works") return <CatalogExplorer tab={tab} />;
  return <WorksCatalog />;
}

function WorksCatalog() {
  const [params, setParams] = useSearchParams();
  const [listing, setListing] = useState<CatalogListing>();
  const [error, setError] = useState("");
  const [draft, setDraft] = useState(params.get("search") ?? "");
  const [expanded, setExpanded] = useState<Set<string>>(new Set());
  const [manageWorkId, setManageWorkId] = useState<number>();
  const [jobNotice, setJobNotice] = useState<JobRecord>();
  const search = params.get("search") ?? "";
  const status = params.get("status") ?? "all";
  const cursor = params.get("cursor") ?? "";
  const { track, pending } = useLatestRequest();
  const load = () => {
    const query = new URLSearchParams({ search, status, limit: "50" });
    if (cursor) query.set("cursor", cursor);
    track(api<CatalogListing>(`/api/catalog?${query}`), (value) => { setListing(value); setError(""); }, setError);
  };
  useEffect(load, [search, status, cursor]);
  // By id even if the 202 reply is already terminal (fast DB-only jobs); same id never re-polls.
  useJobOutcome(jobNotice?.job_id, (record) => {
    if (jobOutcome(record) === "not_applied") { setJobNotice(undefined); setError(jobOutcomeMessage(record, "작품 관계")); return; }
    setJobNotice(record);
    load();
  }, (message) => { setJobNotice(undefined); setError(message); });
  const jobNoticeText = !jobNotice ? ""
    : !TERMINAL_JOB_STATES.includes(jobNotice.state) ? `${acceptedJobMessage(jobNotice, "작품 관계")} 완료되면 목록을 갱신합니다.`
    : jobOutcome(jobNotice) === "applied" ? "작품 관계 작업이 완료되어 목록을 갱신했습니다."
    : jobOutcomeMessage(jobNotice, "작품 관계");
  const update = (next: Record<string, string>) => {
    const value = new URLSearchParams(params);
    Object.entries(next).forEach(([key, item]) => item ? value.set(key, item) : value.delete(key));
    value.delete("cursor");
    setParams(value);
  };
  const submit = (event: FormEvent) => {
    event.preventDefault();
    update({ search: draft.trim() });
  };
  if (error && !listing) return <ErrorPanel message={error} retry={load} />;
  return <>
    <PageHeader eyebrow="WORK CATALOG" title="보유 작품 카탈로그" description="현재 house 파일·core title·플랫폼 수집 상태를 찾고, DB work가 있는 작품은 병합·분리·별칭·입고 경로를 관리합니다." />
    <CatalogTabs active="works" />
    {error && <div className="inline-error">{error}</div>}
    {jobNotice && <div className="inline-notice"><span>{jobNoticeText}</span><NavLink to={`/jobs/${jobNotice.job_id}`}>작업 이력 열기</NavLink></div>}
    <div className="toolbar catalog-toolbar">
      <form className="search-form" onSubmit={submit}><input value={draft} onChange={(event) => setDraft(event.target.value)} placeholder="원본 제목·core title·작가 검색" /><button className="button secondary">검색</button></form>
      <select value={status} onChange={(event) => update({ status: event.target.value })}>
        <option value="all">전체 플랫폼 상태</option>
        <option value="found">하나 이상 확인</option>
        <option value="missing">확인된 플랫폼 없음</option>
        <option value="not_found">모두 검색 결과 없음</option>
        <option value="error">오류 포함</option>
      </select>
    </div>
    <section className="table-panel catalog-panel" aria-busy={pending}>
      <div className="table-summary"><span>현재 조건 <strong>{formatNumber(listing?.total ?? 0)}</strong>작품</span><span>행을 열면 실제 보유 파일과 마지막 수집 시각을 확인합니다.</span></div>
      {!listing ? <Loading /> : listing.items.length ? <div className="catalog-table-wrap"><table className="catalog-table">
        <thead><tr><th>작품·core title</th><th>보유</th><th>시리즈</th><th>카카오</th><th>노벨피아</th><th>상세</th></tr></thead>
        <tbody>{listing.items.map((item) => {
          const isOpen = expanded.has(item.title_key);
          return <Fragment key={item.title_key}>
            <tr>
              <td><strong>{item.display_title}</strong><code className="core">{item.title_key}</code>{item.author && <small>{item.author}</small>}{item.canonical_genre && <small className="catalog-genre">통합 장르 {item.canonical_genre}</small>}{item.genre_review_required && <small className="blocked">장르 검토 {item.genre_candidates.join(" · ")}</small>}{item.work_bucket_ids.length > 0 && <small>work {item.work_bucket_ids.join(", ")} · 판본 {item.variant_ids.length}</small>}</td>
              <td><b>{item.file_count}개</b><small>{item.effective_max ? `~${formatNumber(item.effective_max)}${item.unit}${item.complete ? " 완" : ""}` : "범위 미상"}</small><small>{item.folders.length > 1 ? `${item.folders.length}개 폴더 분산` : "한 폴더"}</small></td>
              {(["series", "kakao", "novelpia"] as const).map((platform) => { const value = item.platforms[platform]; const tags = value.tags?.length ? value.tags.map((tag) => `#${tag}`).join(" ") : ""; return <td key={platform}><StatusBadge status={value.status} /><span>{catalogMetric(item, platform)}</span>{value.genre && <small className="catalog-genre">장르 {value.genre}</small>}{tags && <small className="catalog-tags">{tags}</small>}{value.remote_url && /^https:\/\//i.test(value.remote_url) && <a href={value.remote_url} target="_blank" rel="noreferrer">원문 ↗</a>}</td>; })}
              <td><button className="button ghost" onClick={() => setExpanded((current) => { const next = new Set(current); if (next.has(item.title_key)) next.delete(item.title_key); else next.add(item.title_key); return next; })}>{isOpen ? "접기" : "파일 보기"}</button>{item.work_bucket_ids.length === 1 && <button className="button secondary" onClick={() => setManageWorkId(item.work_bucket_ids[0])}>작품 관리</button>}</td>
            </tr>
            {isOpen && <tr className="catalog-detail-row"><td colSpan={6}><div className="catalog-detail-grid">
              <section><strong>보유 파일 {item.files.length}개 · 판본 {item.variant_ids.length}개</strong>{item.work_bucket_ids.length > 1 && <div className="catalog-relation-note"><b>여러 work가 같은 제목 행에 표시됨</b>{item.work_bucket_ids.map((workId) => <button className="button secondary" key={workId} onClick={() => setManageWorkId(workId)}>work #{workId} 관리</button>)}</div>}{item.folders.length > 1 && <div className="catalog-relation-note"><b>여러 폴더에 분산</b>{item.folders.map((folder) => <small key={folder}>{folder}</small>)}</div>}{item.files.map((file) => <NavLink className="catalog-file" to={`/catalog?tab=files&search=${encodeURIComponent(file.file_id)}`} key={file.file_id}><b>{file.name}{item.representative_file_ids.includes(file.file_id) ? " · 대표" : ""}</b><small title={file.path}>{file.path}</small></NavLink>)}</section>
              <section><strong>플랫폼 수집 근거</strong>{(["series", "kakao", "novelpia"] as const).map((platform) => { const value = item.platforms[platform]; const tags = value.tags?.length ? value.tags.map((tag) => `#${tag}`).join(" ") : ""; return <div className="catalog-platform-detail" key={platform}><b>{platformLabels[platform]} · {statusLabel(value.status)}</b><small>{value.remote_title ?? "원문 제목 없음"}</small>{value.remote_author && <small>작가 {value.remote_author}</small>}{value.genre && <small className="catalog-genre">장르 {value.genre}</small>}{tags && <small className="catalog-tags">{tags}</small>}{value.synopsis && <p className="catalog-synopsis" aria-label="작품 소개글">{value.synopsis}</p>}<small>마지막 시도 {value.last_attempt_at ? formatDateTime(value.last_attempt_at) : "없음"}</small>{value.genre_collected_at && <small>장르 확인 {formatDateTime(value.genre_collected_at)}</small>}{value.tags_collected_at && <small>태그 확인 {formatDateTime(value.tags_collected_at)}</small>}{value.error_message && <small className="blocked">{value.error_message}</small>}</div>; })}</section>
              {item.files.some((file) => file.general_book_metadata) && <section>
                <strong>일반도서 정보</strong>
                {item.files.map((file) => file.general_book_metadata && <div className="catalog-platform-detail" key={file.file_id}>
                  <small>{file.name}</small><GeneralBookDetails metadata={file.general_book_metadata} />
                </div>)}
              </section>}
            </div></td></tr>}
          </Fragment>;
        })}</tbody>
      </table></div> : <div className="empty">조건에 맞는 보유 작품이 없습니다.</div>}
      {listing && <div className="pagination"><button className="button secondary" disabled={!cursor} onClick={() => { const value = new URLSearchParams(params); const previous = Math.max(0, Number(cursor || 0) - listing.limit); if (previous) value.set("cursor", String(previous)); else value.delete("cursor"); setParams(value); }}>이전</button><button className="button secondary" disabled={!listing.next_cursor} onClick={() => { const value = new URLSearchParams(params); if (listing.next_cursor) value.set("cursor", listing.next_cursor); setParams(value); }}>다음</button></div>}
    </section>
    {manageWorkId !== undefined && <WorkManagementModal workId={manageWorkId} close={() => setManageWorkId(undefined)} started={setJobNotice}/>}
  </>;
}
