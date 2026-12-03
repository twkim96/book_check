import { useEffect, useState } from "react";
import { NavLink, useSearchParams } from "react-router-dom";
import { api } from "./api";
import { fileBasename, formatBytes, formatNumber } from "./format";
import { reviewCategoryLabel, reviewStateLabel } from "./labels";
import { useLatestRequest } from "./latestRequest";
import { PageHeader, Loading } from "./ui";
import type {
  ReviewQueueItem,
  ReviewQueueListing
} from "./types";

export function ReviewQueue() {
  const [params, setParams] = useSearchParams();
  const [loaded, setLoaded] = useState<{ listing: ReviewQueueListing; offset: number }>();
  const listing = loaded?.listing;
  const [error, setError] = useState("");
  const [draft, setDraft] = useState(params.get("search") ?? "");
  const search = params.get("search") ?? "";
  const category = params.get("category") ?? "all";
  const physical = params.get("physical") ?? "all";
  const audience = params.get("audience") ?? "human";
  const cursor = params.get("cursor") ?? "";
  const { track, pending } = useLatestRequest();
  const load = () => {
    const query = new URLSearchParams({ search, category, physical, audience, limit: "100" });
    if (cursor) query.set("cursor", cursor);
    const requested = Math.max(0, Number.parseInt(cursor || "0", 10) || 0);
    track(api<ReviewQueueListing>(`/api/review/queue?${query}`), (value) => { setLoaded({ listing: value, offset: requested }); setError(""); }, setError);
  };
  useEffect(load, [search, category, physical, audience, cursor]);
  const update = (next: Record<string, string>) => {
    const value = new URLSearchParams(params);
    Object.entries(next).forEach(([key, item]) => item ? value.set(key, item) : value.delete(key));
    if (!("cursor" in next)) value.delete("cursor");
    // Same query again (e.g. 다음 after that page failed): retry it.
    if (value.toString() === params.toString()) { load(); return; }
    setParams(value);
  };
  const offset = loaded?.offset ?? 0;
  return <>
    <PageHeader eyebrow="REVIEW EVIDENCE" title="검토 큐·격리 현황" description="검토 관계와 격리 이력을 확인합니다." action={<span className="readonly-pill">READ ONLY</span>} />
    {error && <div className="inline-error">{error}</div>}
    <div className="toolbar">
      <form className="search-form" onSubmit={(event) => { event.preventDefault(); update({ search: draft.trim() }); }}><input value={draft} onChange={(event) => setDraft(event.target.value)} placeholder="파일명·후보 경로 검색" /><button className="button secondary">검색</button></form>
      <select value={audience} onChange={(event) => update({ audience: event.target.value })}>
        {([["human", "사람 검토"], ["ai_followup", "AI 후속"], ["preserve", "보존"], ["all", "전체"]] as const).map(([value, label]) => <option key={value} value={value}>{label} {formatNumber(listing?.audience_counts[value] ?? 0)}</option>)}
      </select>
      <select value={category} onChange={(event) => update({ category: event.target.value })}>
        <option value="all">전체 검토 큐</option><option value="database">DB review</option><option value="warning">warning</option><option value="author_conflicts">작가 충돌</option><option value="suspected_duplicates">중복 의심</option><option value="ordered_body_duplicates">본문 95% 자동 격리</option><option value="exact_quarantine">정확 중복 격리</option><option value="exact_duplicates">legacy 정확 중복</option>
      </select>
      <select value={physical} onChange={(event) => update({ physical: event.target.value })}>
        <option value="all">전체 보관 상태</option><option value="relation_only">관계 검토 · 미격리</option><option value="quarantined">실제 격리됨</option><option value="queue_missing">격리 경로 확인 필요</option>
      </select>
    </div>
    {listing && <section className="review-queue-summary">
      <button className={physical === "relation_only" ? "active" : ""} onClick={() => update({ physical: "relation_only" })}><span>관계 검토 · 미격리</span><strong>{formatNumber(listing.summary.relation_only)}</strong></button>
      <button className={physical === "quarantined" ? "active" : ""} onClick={() => update({ physical: "quarantined" })}><span>실제 격리됨</span><strong>{formatNumber(listing.summary.quarantined)}</strong></button>
      <button className={physical === "queue_missing" ? "active" : ""} onClick={() => update({ physical: "queue_missing" })}><span>격리 경로 확인</span><strong>{formatNumber(listing.summary.queue_missing)}</strong></button>
    </section>}
    <section className="table-panel review-queue-panel" aria-busy={pending}>
      <div className="table-summary"><span>현재 조건 <strong>{formatNumber(listing?.total_visible ?? 0)}</strong>건{listing?.items.length ? ` · ${formatNumber(offset + 1)}–${formatNumber(offset + listing.items.length)}번째 표시` : ""}</span><span>여기서는 파일을 바꾸지 않습니다 · 비교·검사 화면에서 처분</span></div>
      {!listing ? <Loading /> : listing.items.length ? <div className="review-queue-list">{listing.items.map((item, index) => <article key={`${item.kind}-${item.review_id ?? item.path}-${index}`}>
        <span className={`queue-kind queue-kind-${item.physical_state}`}>{item.physical_state === "relation_only" ? "관계 검토 · 미격리" : item.physical_state === "quarantined" ? "격리됨" : "격리 경로 확인"}</span>
        <div><strong>{item.name ?? fileBasename(item.candidate_path ?? item.path ?? item.queue_path ?? "검토 항목")}</strong><small>{reviewCategoryLabel(item.category)} · {reviewStateLabel(item.state)} · {({human: "사람 검토", ai_followup: "AI 후속", preserve: "보존", resolved: "완료", unclassified: "AI 미검토"} as const)[item.route]}</small></div>
        <div className="queue-paths">{item.candidate_path && <small>후보: {item.candidate_path}</small>}{item.reference_path && <small>비교: {item.reference_path}</small>}{item.path && <small>격리: {item.path}</small>}{item.queue_path && <small>큐: {item.queue_path}</small>}</div>
        {item.size !== undefined ? <b>{formatBytes(item.size)}</b> : <b />}
        <ReviewQueueAction item={item} />
      </article>)}</div> : <div className="empty">조건에 맞는 검토 항목이 없습니다.</div>}
      {listing && <div className="pagination">
        <button className="button secondary" disabled={!offset} onClick={() => update({ cursor: offset > listing.limit ? String(offset - listing.limit) : "" })}>이전</button>
        <button className="button secondary" disabled={!listing.next_cursor} onClick={() => update({ cursor: listing.next_cursor ?? "" })}>다음</button>
      </div>}
    </section>
  </>;
}

/** Where to act on a review item: the pair compare, the file inspector, or the quarantine archive. */
function ReviewQueueAction({ item }: { item: ReviewQueueItem }) {
  if (item.candidate_file_id && item.reference_file_id) {
    const ids = `${encodeURIComponent(item.candidate_file_id)},${encodeURIComponent(item.reference_file_id)}`;
    return <NavLink className="button secondary" to={`/catalog?tab=files&compare=${ids}`}>두 파일 비교</NavLink>;
  }
  const single = item.candidate_file_id ?? item.reference_file_id;
  if (single) {
    return <NavLink className="button secondary" to={`/catalog?tab=files&inspect=${encodeURIComponent(single)}`}>파일 검사</NavLink>;
  }
  if (item.path) {
    const query = new URLSearchParams({ tab: "quarantine", state: "all", search: fileBasename(item.path) });
    return <NavLink className="button secondary" to={`/catalog?${query}`}>격리 보관함에서 보기</NavLink>;
  }
  return <span />;
}
