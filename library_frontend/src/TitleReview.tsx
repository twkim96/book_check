import { memo, useCallback, useEffect, useMemo, useRef, useState } from "react";
import { NavLink, useSearchParams } from "react-router-dom";
import { ApiError, api, postJson } from "./api";
import { formatNumber } from "./format";
import { jobOutcome, jobOutcomeMessage, useJobOutcome } from "./jobOutcome";
import { useLatestRequest } from "./latestRequest";
import { useModalDismiss } from "./modalDismiss";
import { platformLabels, StatusBadge, PageHeader, acceptedJobMessage, Loading } from "./ui";
import type {
  JobRecord,
  TitleCase,
  TitleListing,
  TitlePlan,
  TitlePreview
} from "./types";

type Draft = {
  value: string;
  selected: boolean;
  loading: boolean;
  preview?: TitlePreview;
  error?: string;
};

type PendingTitleJob = {
  job_id: string;
  file_ids: string[];
};

export function TitleReview() {
  const [urlParams] = useSearchParams();
  const initialSearch = urlParams.get("search") ?? "";
  const [listing, setListing] = useState<TitleListing>();
  const [search, setSearch] = useState(initialSearch);
  const [submittedSearch, setSubmittedSearch] = useState(initialSearch);
  const [status, setStatus] = useState("all");
  const [sort, setSort] = useState("name");
  const [direction, setDirection] = useState("asc");
  const [cursor, setCursor] = useState<string | null>(null);
  const [cursorHistory, setCursorHistory] = useState<(string | null)[]>([]);
  const [drafts, setDrafts] = useState<Record<string, Draft>>({});
  // Stable, so typing in one row re-renders only that row.
  const updateDraft = useCallback((fileId: string, draft: Draft) => {
    setDrafts((current) => ({ ...current, [fileId]: draft }));
  }, []);
  const [error, setError] = useState("");
  const [plan, setPlan] = useState<TitlePlan>();
  const [planChanges, setPlanChanges] = useState<Array<{ file_id: string; source_revision: string; new_body: string }>>([]);
  const [planning, setPlanning] = useState(false);
  const [pendingJob, setPendingJob] = useState<PendingTitleJob>();
  const [jobNotice, setJobNotice] = useState<{ job_id: string; message: string }>();
  const { track, pending } = useLatestRequest();

  const load = () => {
    const params = new URLSearchParams({
      search: submittedSearch,
      status,
      sort,
      direction,
      limit: "50"
    });
    if (cursor) params.set("cursor", cursor);
    setError("");
    track(api<TitleListing>(`/api/review/titles?${params}`), setListing, setError);
  };
  useEffect(() => { load(); }, [submittedSearch, status, sort, direction, cursor]);

  useJobOutcome(pendingJob?.job_id, (record) => {
    const completed = new Set(pendingJob?.file_ids ?? []);
    setPendingJob(undefined);
    const outcome = jobOutcome(record);
    if (outcome === "not_applied") {
      setJobNotice(undefined);
      setError(jobOutcomeMessage(record, "제목 교정"));
      return;
    }
    setDrafts((current) => Object.fromEntries(
      Object.entries(current).filter(([fileId]) => !completed.has(fileId))
    ));
    setJobNotice({
      job_id: record.job_id,
      message: outcome === "applied"
        ? "제목 교정이 완료되었습니다. 현재 위치에서 계속 작업할 수 있습니다."
        : jobOutcomeMessage(record, "제목 교정")
    });
    load();
  }, (message) => { setPendingJob(undefined); setJobNotice(undefined); setError(message); });

  const selectedChanges = useMemo(() => {
    if (!listing) return [];
    return listing.items.flatMap((item) => {
      const draft = drafts[item.file_id];
      if (!draft?.selected || !draft.preview?.runnable) return [];
      return [{ file_id: item.file_id, source_revision: item.source_revision, new_body: draft.value }];
    });
  }, [listing, drafts]);

  const createPlan = async () => {
    setPlanning(true);
    setError("");
    try {
      // The plan is confirmed for exactly these changes; later checkbox edits
      // must not alter what "확인하고 실행" submits.
      const changes = [...selectedChanges];
      setPlan(await postJson<TitlePlan>("/api/review/titles/plan", { changes }));
      setPlanChanges(changes);
    } catch (reason) {
      setError(reason instanceof Error ? reason.message : "계획을 만들지 못했습니다.");
    } finally {
      setPlanning(false);
    }
  };

  const applyPlan = async () => {
    if (!plan) return;
    const appliedChanges = planChanges;
    setPlanning(true);
    setError("");
    try {
      const job = await postJson<JobRecord>("/api/review/titles/apply", {
        changes: appliedChanges,
        confirm_count: plan.item_count,
        confirm_plan_sha256: plan.plan_sha256
      });
      setPlan(undefined);
      setJobNotice({ job_id: job.job_id, message: `${acceptedJobMessage(job, "제목 교정")} 완료되면 이 목록만 갱신합니다.` });
      setPendingJob({ job_id: job.job_id, file_ids: appliedChanges.map((change) => change.file_id) });
      const appliedIds = new Set(appliedChanges.map((change) => change.file_id));
      setDrafts((current) => Object.fromEntries(
        Object.entries(current).map(([fileId, draft]) => [
          fileId,
          appliedIds.has(fileId) ? { ...draft, selected: false } : draft
        ])
      ));
    } catch (reason) {
      if (reason instanceof ApiError && reason.code === "confirmation_stale") {
        setError("파일이나 DB 상태가 바뀌었습니다. 계획을 다시 확인하세요.");
      } else {
        setError(reason instanceof Error ? reason.message : "실행하지 못했습니다.");
      }
    } finally {
      setPlanning(false);
    }
  };

  // Typed new names live only on this page; never drop them without asking.
  const unsavedDraftCount = Object.entries(drafts).filter(([fileId, draft]) =>
    draft.value.trim() && !pendingJob?.file_ids.includes(fileId)
  ).length;
  const confirmDiscardDrafts = () => !unsavedDraftCount || window.confirm(
    `이 페이지에 입력한 새 파일명 ${unsavedDraftCount}개가 사라집니다. 계속할까요?`
  );
  const confirmDiscardRef = useRef(confirmDiscardDrafts);
  confirmDiscardRef.current = confirmDiscardDrafts;
  useEffect(() => {
    if (!unsavedDraftCount) return;
    const warn = (event: BeforeUnloadEvent) => { event.preventDefault(); };
    // BrowserRouter has no navigation blocker: ask before an in-app link
    // (sidebar, job history) leaves this page. Browser back is not covered.
    const leave = (event: MouseEvent) => {
      if (event.defaultPrevented || event.button !== 0 || event.metaKey || event.ctrlKey || event.shiftKey || event.altKey) return;
      const link = event.target instanceof Element ? event.target.closest<HTMLAnchorElement>("a[href]") : null;
      if (!link || link.target === "_blank") return;
      const url = new URL(link.href);
      if (url.origin !== window.location.origin || url.pathname === window.location.pathname) return;
      if (!confirmDiscardRef.current()) { event.preventDefault(); event.stopPropagation(); }
    };
    window.addEventListener("beforeunload", warn);
    document.addEventListener("click", leave, true);
    return () => {
      window.removeEventListener("beforeunload", warn);
      document.removeEventListener("click", leave, true);
    };
  }, [unsavedDraftCount > 0]);

  /** Apply a list change that discards this page's drafts, after confirmation. */
  const resetPage = (change: () => void) => {
    if (!confirmDiscardDrafts()) return;
    change();
    setCursor(null);
    setCursorHistory([]);
    setDrafts({});
  };

  return (
    <>
      <PageHeader
        eyebrow="TITLE CORRECTION"
        title="실제 파일명 교정"
        description="기본값은 플랫폼에서 확인되지 않은 활성 파일입니다. 필터에서 메타데이터 있음 포함을 선택하면 분권 후보 여부와 무관하게 모든 활성 house 파일을 검색·교정할 수 있습니다."
        action={
          <button className="button primary" disabled={!selectedChanges.length || planning || Boolean(pendingJob)} onClick={createPlan}>
            선택 {selectedChanges.length}개 계획 확인
          </button>
        }
      />
      {jobNotice && <div className="inline-notice"><span>{jobNotice.message}</span><NavLink to={`/jobs/${jobNotice.job_id}`}>작업 이력 열기</NavLink></div>}
      <section className="toolbar">
        <form onSubmit={(event) => { event.preventDefault(); resetPage(() => setSubmittedSearch(search)); }} className="search-form">
          <input value={search} onChange={(event) => setSearch(event.target.value)} placeholder="파일명, core_title 검색" />
          <button className="button secondary">검색</button>
        </form>
        <select value={status} onChange={(event) => { const next = event.target.value; resetPage(() => setStatus(next)); }}>
          <option value="all">모든 미확인 상태</option>
          <option value="all_house">메타데이터 있음 포함 · 활성 house 전체</option>
          <option value="all_not_found">세 플랫폼 모두 없음</option>
          <option value="error">오류 포함</option>
          <option value="missing">미수집 포함</option>
        </select>
        <select value={sort} onChange={(event) => { const next = event.target.value; resetPage(() => setSort(next)); }}>
          <option value="name">파일명순</option>
          <option value="core">core_title순</option>
          <option value="path">경로순</option>
        </select>
        <button className="button ghost" onClick={() => resetPage(() => setDirection(direction === "asc" ? "desc" : "asc"))}>
          {direction === "asc" ? "오름차순" : "내림차순"}
        </button>
      </section>
      {error && <div className="inline-error">{error}</div>}
      {!listing ? <Loading /> : (
        <section className="table-panel" aria-busy={pending}>
          <div className="table-summary">
            <span>{status === "all_house" ? "활성 house 파일" : "검토 파일"} <strong>{formatNumber(listing.total)}</strong>개</span>
            <span>현재 페이지에서 입력한 항목만 변경됩니다. 페이지·조건을 바꾸면 입력 전에 확인합니다.</span>
          </div>
          <div className="table-scroll">
            <table>
              <thead><tr>
                <th className="select-col">선택</th>
                <th>현재 파일명</th>
                <th>현재 core_title</th>
                <th>플랫폼 상태</th>
                <th>새 파일명</th>
                <th>변경 후 core_title</th>
              </tr></thead>
              <tbody>
                {listing.items.map((item) => (
                  <TitleRow key={item.file_id} item={item} draft={drafts[item.file_id]}
                    pending={pendingJob?.file_ids.includes(item.file_id) ?? false}
                    onDraft={updateDraft} />
                ))}
              </tbody>
            </table>
          </div>
          <div className="pagination">
            <button className="button secondary" disabled={pending || !cursorHistory.length} onClick={() => {
              if (!confirmDiscardDrafts()) return;
              const history = [...cursorHistory];
              setCursor(history.pop() ?? null);
              setCursorHistory(history);
              setDrafts({});
            }}>이전</button>
            <button className="button secondary" disabled={pending || !listing.next_cursor} onClick={() => {
              if (!confirmDiscardDrafts()) return;
              // The shown page is older than cursor only when that page failed: retry it.
              if (listing.next_cursor === cursor) { setDrafts({}); load(); return; }
              setCursorHistory((history) => [...history, cursor]);
              setCursor(listing.next_cursor);
              setDrafts({});
            }}>다음</button>
          </div>
        </section>
      )}
      {plan && <PlanDialog plan={plan} busy={planning} error={error} onClose={() => setPlan(undefined)} onApply={applyPlan} />}
    </>
  );
}

const TitleRow = memo(function TitleRow({ item, draft, pending, onDraft }: { item: TitleCase; draft?: Draft; pending: boolean; onDraft: (fileId: string, draft: Draft) => void }) {
  const onChange = (next: Draft) => onDraft(item.file_id, next);
  const timer = useRef<number | undefined>(undefined);
  const requestVersion = useRef(0);
  const titleInput = useRef<HTMLInputElement>(null);
  const value = draft?.value ?? "";
  const requestPreview = (nextValue: string) => {
    window.clearTimeout(timer.current);
    const version = ++requestVersion.current;
    const base: Draft = { value: nextValue, selected: draft?.selected ?? true, loading: Boolean(nextValue.trim()) };
    onChange(base);
    if (!nextValue.trim()) return;
    timer.current = window.setTimeout(async () => {
      try {
        const preview = await postJson<TitlePreview>("/api/review/titles/preview", {
          file_id: item.file_id,
          source_revision: item.source_revision,
          new_body: nextValue
        });
        if (version !== requestVersion.current) return;
        onChange({ ...base, loading: false, selected: preview.runnable, preview });
      } catch (reason) {
        if (version !== requestVersion.current) return;
        onChange({ ...base, loading: false, selected: false, error: reason instanceof Error ? reason.message : "미리보기 실패" });
      }
    }, 350);
  };
  useEffect(() => () => {
    requestVersion.current += 1;
    window.clearTimeout(timer.current);
  }, []);
  const importCurrentTitle = () => {
    window.clearTimeout(timer.current);
    requestVersion.current += 1;
    onChange({ value: item.current_body, selected: false, loading: false });
    window.requestAnimationFrame(() => {
      const input = titleInput.current;
      if (!input) return;
      input.focus();
      input.setSelectionRange(input.value.length, input.value.length);
    });
  };
  const blocked = pending || !item.editable || Boolean(draft?.preview && !draft.preview.runnable);
  return (
    <tr className={value ? "row-dirty" : ""}>
      <td className="select-col">
        <input type="checkbox" aria-label={`${item.current_name} 선택`}
          checked={Boolean(draft?.selected && draft.preview?.runnable)} disabled={blocked || !draft?.preview}
          onChange={(event) => onChange({ ...(draft ?? { value, loading: false }), selected: event.target.checked })} />
      </td>
      <td>
        <strong className="filename">{item.current_name}</strong>
        <small className="path" title={item.canonical_path}>{item.author ? `작가 ${item.author} · ` : ""}{item.effective_max ? `${item.effective_max}${item.unit}` : "범위 미상"}</small>
        {!item.editable && <small className="blocked">보호된 연결 파일 — 이번 버전에서는 수정 불가</small>}
      </td>
      <td><code className="core">{item.core_title}</code></td>
      <td><div className="platforms">
        {(Object.keys(platformLabels) as Array<keyof typeof platformLabels>).map((platform) => (
          <span key={platform}><small>{platformLabels[platform]}</small><StatusBadge status={item.platforms[platform]} /></span>
        ))}
      </div></td>
      <td>
        <div className="filename-input">
          <input ref={titleInput} value={value} disabled={pending || !item.editable} onChange={(event) => requestPreview(event.target.value)} placeholder="확장자 제외 · 제목 [[19금]] · 구조 {{힌트}}" />
          <span>{item.extension}</span>
        </div>
        <div className="title-input-helper">
          <small className="muted">실제 제목은 <code>[[단어]]</code>, 구조 정보는 <code>{'{{힌트}}'}</code>로 표시합니다.</small>
          <button type="button" className="button secondary title-import-button" disabled={pending || !item.editable} onClick={importCurrentTitle}>현재 제목 가져오기</button>
        </div>
        {pending && <small className="safe-note">제목 교정 작업 처리 중…</small>}
        {draft?.loading && <small className="muted">분석 중…</small>}
        {draft?.error && <small className="blocked">{draft.error}</small>}
        {draft?.preview?.blocked_reasons.map((reason) => <small className="blocked" key={reason}>{reason}</small>)}
      </td>
      <td>
        {draft?.preview ? <>
          <code className={draft.preview.runnable ? "core core-new" : "core core-bad"}>{draft.preview.after_core_title || "-"}</code>
          <small className="path">검색어: {draft.preview.after_query_title || "-"}</small>
          <small className="path">{draft.preview.after_author ? `작가 ${draft.preview.after_author} · ` : ""}{draft.preview.after_volume_coordinate ? `${draft.preview.after_volume_coordinate}권` : draft.preview.after_effective_max ? `${draft.preview.after_effective_max}${draft.preview.after_unit}` : "범위 미상"}{draft.preview.after_complete ? " · 완결" : ""}</small>
          {draft.preview.title_literal_tokens.length > 0 && <small className="safe-note">제목 보호: {draft.preview.title_literal_tokens.join(", ")} · 최종 파일명에서는 [[ ]] 제거</small>}
          {draft.preview.structure_hint_tokens.length > 0 && <small className="safe-note">구조 힌트: {draft.preview.structure_hint_tokens.join(", ")} · 최종 파일명에서는 {'{{ }}'} 제거</small>}
          {draft.preview.target_exists && <small className="collision">기존 core 존재{draft.preview.target_has_ok ? " · 플랫폼 정보 있음" : ""}</small>}
          {draft.preview.metadata_strategy === "preserve_same_core" && <small className="safe-note">core 유지 · 기존 플랫폼 메타데이터 유지</small>}
          {draft.preview.metadata_strategy === "fresh_platform_lookup" && <small className="collision">core 변경 · 기존 메타데이터 미승계 · Folderling 후 플랫폼 DB 업데이트 필요</small>}
          {draft.preview.metadata_strategy === "reuse_existing_target" && <small className="collision">core 변경 · 새 core의 기존 메타데이터 사용 예정 ({draft.preview.target_ok_platforms.join(", ")})</small>}
        </> : <span className="muted">입력 대기</span>}
      </td>
    </tr>
  );
});

function PlanDialog({ plan, busy, error, onClose, onApply }: { plan: TitlePlan; busy: boolean; error: string; onClose: () => void; onApply: () => void }) {
  const coreChanged = plan.items.filter((item) => item.core_changed);
  const existingTarget = coreChanged.filter((item) => item.metadata_strategy === "reuse_existing_target");
  const [metadataAcknowledged, setMetadataAcknowledged] = useState(coreChanged.length === 0);
  // Final confirmation: Escape cancels unless the request is in flight; the backdrop never does.
  useModalDismiss(onClose, { busy });
  return (
    <div className="modal-backdrop" role="presentation">
      <section className="modal" role="dialog" aria-modal="true" aria-labelledby="plan-title">
        <span className="eyebrow">FINAL CONFIRMATION</span>
        <h2 id="plan-title">{plan.item_count}개 파일을 txt_temp로 보냅니다</h2>
        <p>실제 파일명이 변경되고 기존 DB 행은 비활성 이력으로 남습니다. <code>[[ ]]·{'{{ }}'}</code> 표시는 temp에서만 분석값을 운반하고 다음 Folderling 입고 때 제거됩니다.</p>
        <div className="plan-summary">
          <span><small>대상</small><strong>{plan.item_count}</strong></span>
          <span><small>차단</small><strong>{plan.blocked_count}</strong></span>
          <span className="sha"><small>Plan SHA-256</small><code>{plan.plan_sha256}</code></span>
        </div>
        <div className="plan-list">
          {plan.items.map((item) => <div key={item.file_id}><span>{item.current_name}</span><b>→</b><strong>{item.materialized_candidate_name}</strong></div>)}
        </div>
        {coreChanged.length > 0 && <label className="title-metadata-confirm">
          <input type="checkbox" checked={metadataAcknowledged} onChange={(event) => setMetadataAcknowledged(event.target.checked)} />
          <span><strong>core_title 변경 {coreChanged.length}건의 메타데이터 처리를 확인했습니다</strong><small>옛 core의 공용 메타데이터는 삭제하지 않지만 새 core로 승계하지 않습니다. Folderling 재입고 뒤 플랫폼 DB 업데이트가 필요합니다.{existingTarget.length ? ` 이 중 ${existingTarget.length}건은 새 core에 기존 플랫폼 메타데이터가 있어 같은 작품인지 반드시 확인해야 합니다.` : ""}</small></span>
        </label>}
        {error && <div className="inline-error">{error}</div>}
        <footer>
          <button className="button secondary" disabled={busy} onClick={onClose}>취소</button>
          <button className="button danger" disabled={busy || !plan.runnable || !metadataAcknowledged} onClick={onApply}>{busy ? "등록 중…" : "확인하고 실행"}</button>
        </footer>
      </section>
    </div>
  );
}
