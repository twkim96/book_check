import { useEffect, useState } from "react";
import { NavLink } from "react-router-dom";
import { ApiError, api, postJson } from "./api";
import { formatBytes, formatNumber } from "./format";
import { jobOutcome, jobOutcomeMessage, useJobOutcome } from "./jobOutcome";
import { useLatestRequest } from "./latestRequest";
import { useModalDismiss } from "./modalDismiss";
import { QuickTitleCorrectionManager } from "./ManagementModals";
import { PageHeader, acceptedJobMessage, Loading } from "./ui";
import type {
  JobRecord,
  VolumeCase,
  VolumeClassification,
  VolumeListing,
  VolumePreview
} from "./types";

type PendingVolumeJob = {
  job_id: string;
  kind: "volume" | "title";
};

const volumeClassLabels: Record<VolumeClassification, string> = {
  auto_ready: "자동 가능",
  review_required: "검토 필요",
  already_grouped: "이미 한 폴더",
  excluded: "제외"
};

const volumeBlockerLabels: Record<string, string> = {
  non_title_core: "제목으로 보기 어려운 core",
  mixed_coordinate_kind: "권과 부 등 서로 다른 본편 좌표 체계 혼합",
  duplicate_coordinate: "같은 권 좌표 중복",
  approved_duplicate_coordinate: "같은 작품으로 승인된 동일 권 판본",
  missing_coordinate: "중간 권 누락",
  author_conflict: "작가 충돌",
  work_conflict: "기존 work 충돌",
  disambig_conflict: "서로 다른 작품 표시 충돌",
  ambiguous_coordinate: "권 좌표 불명확",
  source_outside_house: "house 밖 파일",
  source_revision_stale: "파일 또는 DB 상태 변경",
  at_least_two_files_required: "두 파일 이상 필요",
  unknown_selected_file: "현재 그룹에 없는 파일 선택",
  target_filename_collision: "목적 폴더 파일명 충돌",
  target_path_registered: "목적지 경로를 다른 파일 이력이 사용 중",
  target_folder_invalid: "목적 폴더 경로가 안전하지 않음",
  source_missing_or_not_regular: "원본 파일 누락 또는 링크",
  source_identity_stale: "원본 파일 상태 변경",
  source_folder_contains_unselected_files: "기존 폴더에 선택하지 않은 파일 또는 부속 파일 존재",
  side_story_requires_two_main_coordinates: "외전끼리 자동 묶기에는 본편 좌표가 하나 이상 필요",
  no_files_to_move: "이미 결과 폴더에 정리됨"
};

function VolumeClassBadge({ value }: { value: VolumeClassification }) {
  return <span className={`volume-class class-${value}`}>{volumeClassLabels[value]}</span>;
}

const volumeCoordinateLabels: Record<string, string> = {
  volume: "권",
  part: "부",
  episode: "회차 분할본",
  symbol: "외전/부속"
};

export function VolumeReview() {
  const [listing, setListing] = useState<VolumeListing>();
  const [search, setSearch] = useState("");
  const [submittedSearch, setSubmittedSearch] = useState("");
  const [classification, setClassification] = useState("all");
  const [sort, setSort] = useState("classification");
  const [direction, setDirection] = useState("asc");
  const [cursor, setCursor] = useState<string | null>(null);
  const [cursorHistory, setCursorHistory] = useState<(string | null)[]>([]);
  const [activeCase, setActiveCase] = useState<VolumeCase>();
  const [openingCaseId, setOpeningCaseId] = useState<string>();
  const openCase = (caseId: string) => {
    setOpeningCaseId(caseId);
    setError("");
    api<VolumeCase>(`/api/review/volumes/${encodeURIComponent(caseId)}`)
      .then(setActiveCase)
      .catch((reason: unknown) => setError(reason instanceof Error ? reason.message : "구성을 불러오지 못했습니다."))
      .finally(() => setOpeningCaseId(undefined));
  };
  const [pendingJob, setPendingJob] = useState<PendingVolumeJob>();
  const [jobNotice, setJobNotice] = useState<{ job_id: string; message: string }>();
  const [error, setError] = useState("");

  const resetPage = () => {
    setCursor(null);
    setCursorHistory([]);
  };
  const { track, pending } = useLatestRequest();
  const load = () => {
    const params = new URLSearchParams({
      search: submittedSearch,
      classification,
      sort,
      direction,
      limit: "30"
    });
    if (cursor) params.set("cursor", cursor);
    setError("");
    track(api<VolumeListing>(`/api/review/volumes?${params}`), setListing, setError);
  };
  useEffect(load, [submittedSearch, classification, sort, direction, cursor]);

  useJobOutcome(pendingJob?.job_id, (record) => {
    const actionLabel = pendingJob?.kind === "title" ? "제목 교정" : "분권 묶기";
    setPendingJob(undefined);
    const outcome = jobOutcome(record);
    if (outcome === "not_applied") {
      setJobNotice(undefined);
      setError(jobOutcomeMessage(record, actionLabel));
      return;
    }
    setJobNotice({
      job_id: record.job_id,
      message: outcome === "applied"
        ? `${pendingJob?.kind === "title" ? "제목 교정이" : "분권 묶기가"} 완료되었습니다. 현재 위치에서 계속 작업할 수 있습니다.`
        : jobOutcomeMessage(record, actionLabel)
    });
    load();
  }, (message) => { setPendingJob(undefined); setJobNotice(undefined); setError(message); });

  const handleJobStarted = (job: JobRecord) => {
    setActiveCase(undefined);
    setJobNotice({ job_id: job.job_id, message: `${acceptedJobMessage(job, "분권 묶기")} 완료되면 이 목록만 갱신합니다.` });
    setPendingJob({ job_id: job.job_id, kind: "volume" });
  };

  const handleTitleJobStarted = (job: JobRecord) => {
    setActiveCase(undefined);
    setJobNotice({ job_id: job.job_id, message: `${acceptedJobMessage(job, "제목 교정")} 완료되면 분권 목록만 갱신합니다.` });
    setPendingJob({ job_id: job.job_id, kind: "title" });
  };

  return (
    <>
      <PageHeader
        eyebrow="SERIES GROUPING"
        title="분권·다권본 묶기"
        description="권·부·회차 분할본과 기존 폴더를 분석합니다. Folderling은 본편 좌표가 하나 이상인 외전 관계까지 자동 적용하고, 외전끼리만 있는 관계는 승인 대기로 남깁니다."
        action={<span className="readonly-pill">STAGING + JOURNAL</span>}
      />
      {jobNotice && <div className="inline-notice"><span>{jobNotice.message}</span><NavLink to={`/jobs/${jobNotice.job_id}`}>작업 이력 열기</NavLink></div>}
      <section className="toolbar">
        <form onSubmit={(event) => { event.preventDefault(); setSubmittedSearch(search); resetPage(); }} className="search-form">
          <input value={search} onChange={(event) => setSearch(event.target.value)} placeholder="작품명, core_title, 폴더 검색" />
          <button className="button secondary">검색</button>
        </form>
        <select value={classification} onChange={(event) => { setClassification(event.target.value); resetPage(); }}>
          <option value="all">모든 분류</option>
          <option value="review_required">검토 필요</option>
          <option value="auto_ready">자동 가능</option>
          <option value="already_grouped">이미 한 폴더</option>
          <option value="excluded">제외</option>
        </select>
        <select value={sort} onChange={(event) => { setSort(event.target.value); resetPage(); }}>
          <option value="classification">분류순</option>
          <option value="title">작품명순</option>
          <option value="files">파일수순</option>
          <option value="parents">폴더수순</option>
        </select>
        <button className="button ghost" onClick={() => { setDirection(direction === "asc" ? "desc" : "asc"); resetPage(); }}>
          {direction === "asc" ? "오름차순" : "내림차순"}
        </button>
      </section>
      {error && <div className="inline-error">{error}</div>}
      {!listing ? <Loading /> : <>
        <section className="volume-summary-grid">
          {(Object.keys(volumeClassLabels) as VolumeClassification[]).map((key) => (
            <button key={key} className={classification === key ? "active" : ""} onClick={() => { setClassification(key); resetPage(); }}>
              <span>{volumeClassLabels[key]}</span><strong>{formatNumber(listing.summary[key])}</strong>
            </button>
          ))}
        </section>
        <section className="table-panel" aria-busy={pending}>
          <div className="table-summary">
            <span>분권 그룹 <strong>{formatNumber(listing.total)}</strong>개</span>
            <span>후보 분석은 DB와 파일을 변경하지 않습니다.</span>
          </div>
          <div className="table-scroll volume-scroll">
            <table className="volume-table">
              <thead><tr>
                <th>분류</th><th>제안 작품</th><th>권 범위</th><th>구성</th><th>확인할 점</th><th>계획</th>
              </tr></thead>
              <tbody>{listing.items.map((item) => (
                <tr key={item.case_id}>
                  <td><VolumeClassBadge value={item.classification} /></td>
                  <td>
                    <strong className="filename">{item.display_title}</strong>
                    <code className="core">{item.core_title}</code>
                    {item.authors.length > 0 && <small className="path">작가 {item.authors.join(", ")}</small>}
                  </td>
                  <td><strong>{item.coordinate_range.join(" → ")}</strong><small className="path">{item.coordinate_kinds.join(" + ")}</small></td>
                  <td><strong>{item.file_count}개 파일</strong><small className="path">{item.parent_count}개 위치</small></td>
                  <td>
                    {item.blocked_reasons.length === 0 ? <span className="safe-note">충돌 없음</span> : item.blocked_reasons.map((reason) => (
                      <small className="blocked" key={reason}>{volumeBlockerLabels[reason] ?? reason}</small>
                    ))}
                    {item.unapproved_duplicate_coordinates.length > 0 && <small className="collision">중복 좌표 {item.unapproved_duplicate_coordinates.join(", ")}</small>}
                    {item.approved_duplicate_coordinates.length > 0 && <small className="safe-note">승인된 동일 권 판본 {item.approved_duplicate_coordinates.join(", ")}</small>}
                    {item.missing_coordinates.length > 0 && <small className="collision">누락 {item.missing_coordinates.slice(0, 8).join(", ")}{item.missing_coordinates.length > 8 ? "…" : ""}</small>}
                  </td>
                  <td><button className="button secondary" disabled={Boolean(pendingJob) || Boolean(openingCaseId)} onClick={() => openCase(item.case_id)}>{openingCaseId === item.case_id ? "불러오는 중…" : "구성 보기"}</button></td>
                </tr>
              ))}</tbody>
            </table>
          </div>
          <div className="pagination">
            <button className="button secondary" disabled={pending || !cursorHistory.length} onClick={() => {
              const history = [...cursorHistory];
              setCursor(history.pop() ?? null);
              setCursorHistory(history);
            }}>이전</button>
            <button className="button secondary" disabled={pending || !listing.next_cursor} onClick={() => {
              // The shown page is older than cursor only when that page failed: retry it.
              if (listing.next_cursor === cursor) { load(); return; }
              setCursorHistory((history) => [...history, cursor]);
              setCursor(listing.next_cursor);
            }}>다음</button>
          </div>
        </section>
      </>}
      {activeCase && <VolumePreviewDialog value={activeCase} onClose={() => setActiveCase(undefined)} onStarted={handleJobStarted} onTitleStarted={handleTitleJobStarted} />}
    </>
  );
}

function VolumePreviewDialog({ value, onClose, onStarted, onTitleStarted }: { value: VolumeCase; onClose: () => void; onStarted: (job: JobRecord) => void; onTitleStarted: (job: JobRecord) => void }) {
  const [selected, setSelected] = useState(() => new Set(value.items.map((item) => item.file_id)));
  const [folderName, setFolderName] = useState(value.target_folder_name);
  const [allowDuplicateCoordinates, setAllowDuplicateCoordinates] = useState(false);
  const [allowRiskySideStory, setAllowRiskySideStory] = useState(false);
  const [preview, setPreview] = useState<VolumePreview>();
  const [busy, setBusy] = useState(false);
  const [confirmed, setConfirmed] = useState(false);
  const [error, setError] = useState("");
  const [correctionFileId, setCorrectionFileId] = useState<string>();
  // The preview builds itself on open; only the user's own edits are kept from a stray backdrop click.
  const edited = confirmed || folderName !== value.target_folder_name || selected.size !== value.items.length
    || allowDuplicateCoordinates || allowRiskySideStory;
  const backdrop = useModalDismiss(onClose, { busy, keepOnBackdrop: edited });


  const refresh = async () => {
    setBusy(true);
    setError("");
    try {
      setPreview(await postJson<VolumePreview>("/api/review/volumes/preview", {
        case_id: value.case_id,
        source_revision: value.source_revision,
        selected_file_ids: [...selected],
        target_folder_name: folderName,
        allow_duplicate_coordinates: allowDuplicateCoordinates,
        allow_side_story_without_two_main_coordinates: allowRiskySideStory
      }));
      setConfirmed(false);
    } catch (reason) {
      // Never keep a previous preview runnable after a failed refresh.
      setPreview(undefined);
      setConfirmed(false);
      setError(reason instanceof Error ? reason.message : "분권 계획을 만들지 못했습니다.");
    } finally {
      setBusy(false);
    }
  };
  useEffect(() => { void refresh(); }, []);

  const apply = async () => {
    if (!preview?.apply_available || !confirmed) return;
    setBusy(true);
    setError("");
    try {
      const job = await postJson<JobRecord>("/api/review/volumes/apply", {
        case_id: value.case_id,
        source_revision: value.source_revision,
        selected_file_ids: preview.selected_file_ids,
        target_folder_name: preview.target_folder_name,
        allow_duplicate_coordinates: preview.allow_duplicate_coordinates,
        allow_side_story_without_two_main_coordinates: preview.allow_side_story_without_two_main_coordinates,
        confirm_count: preview.item_count,
        confirm_plan_sha256: preview.plan_sha256
      });
      onStarted(job);
    } catch (reason) {
      if (reason instanceof ApiError && reason.code === "confirmation_stale") {
        setError("파일이나 DB 상태가 바뀌었습니다. 미리보기를 다시 확인하세요.");
      } else {
        setError(reason instanceof Error ? reason.message : "분권 묶기를 시작하지 못했습니다.");
      }
    } finally {
      setBusy(false);
    }
  };

  return <div className="modal-backdrop" role="presentation" {...backdrop}>
    <section className="modal volume-modal" role="dialog" aria-modal="true" aria-labelledby="volume-plan-title">
      <header className="volume-modal-topbar">
        <div className="volume-modal-heading">
          <span className="eyebrow">STAGED GROUP PLAN</span>
          <h2 id="volume-plan-title">{value.display_title}</h2>
        </div>
        <div className="volume-modal-actions">
          <button className="button secondary" disabled={busy} onClick={onClose}>닫기</button>
          <button className="button primary" disabled={busy} onClick={refresh}>{busy ? "계산 중…" : "미리보기 갱신"}</button>
          <button className="button danger" disabled={busy || !confirmed || !preview?.apply_available} onClick={apply}>
            {busy ? "등록 중…" : `${preview?.item_count ?? 0}개 묶기`}
          </button>
        </div>
      </header>
      <p>포함할 파일과 결과 폴더를 검토합니다. 실행하면 staging 복사 검증 후 원본과 DB를 함께 이동합니다.</p>
      <label className="field-label">결과 폴더명
        <input value={folderName} onChange={(event) => { setFolderName(event.target.value); setPreview(undefined); setConfirmed(false); }} />
      </label>
      <div className="volume-file-table-wrap">
        <table className="volume-file-table">
          <thead><tr><th>선택</th><th>원본 제목</th><th>좌표·분류</th><th>작가</th><th>파일</th><th>확인할 점</th></tr></thead>
          <tbody>{value.items.map((item) => <tr key={item.file_id}>
            <td><input aria-label={`${item.name} 선택`} type="checkbox" checked={selected.has(item.file_id)} onChange={(event) => {
              setSelected((current) => {
                const next = new Set(current);
                if (event.target.checked) next.add(item.file_id); else next.delete(item.file_id);
                return next;
              });
              setPreview(undefined);
              setConfirmed(false);
            }} /></td>
            <td><div className="volume-file-title">
              <strong title={item.canonical_path}>{item.name}</strong>
              <small>{item.parent}</small>
              <button type="button" className="button secondary volume-correction-button" onClick={() => setCorrectionFileId(item.file_id)}>제목 교정</button>
            </div></td>
            <td><b>{item.coordinate}</b><small>{volumeCoordinateLabels[item.coordinate_kind] ?? item.coordinate_kind}{item.complete ? " · 완결" : ""}</small></td>
            <td>{item.author ?? <span className="muted-value">미상</span>}</td>
            <td><b>{item.extension.replace(".", "").toUpperCase()}</b><small>{formatBytes(item.size)}</small></td>
            <td>{item.issues.length === 0 ? <span className="safe-note">없음</span> : item.issues.map((reason) => (
              <small className={reason === "approved_duplicate_coordinate" ? "safe-note" : "blocked"} key={reason}>{volumeBlockerLabels[reason] ?? reason}{reason === "duplicate_coordinate" || reason === "approved_duplicate_coordinate" ? ` (${item.same_coordinate_count}개)` : ""}</small>
            ))}</td>
          </tr>)}</tbody>
        </table>
      </div>
      {value.unapproved_duplicate_coordinates.length > 0 && <label className="volume-override">
        <input type="checkbox" checked={allowDuplicateCoordinates} onChange={(event) => {
          setAllowDuplicateCoordinates(event.target.checked);
          setPreview(undefined);
          setConfirmed(false);
        }} />
        <span><strong>같은 좌표 파일도 서로 다른 판본으로 함께 보관</strong><small>중복 격리에서 동일 파일로 확정되지 않은 파일만 대상으로, 삭제하지 않고 같은 작품 폴더의 별도 variant로 연결합니다.</small></span>
      </label>}
      {value.blocked_reasons.includes("side_story_requires_two_main_coordinates") && <label className="volume-override">
        <input type="checkbox" checked={allowRiskySideStory} onChange={(event) => {
          setAllowRiskySideStory(event.target.checked);
          setPreview(undefined);
          setConfirmed(false);
        }} />
        <span><strong>외전끼리만 있는 관계를 직접 승인</strong><small>본편 좌표가 없는 예외입니다. 실제로 한 작품임을 확인한 경우에만 같은 폴더로 묶습니다.</small></span>
      </label>}
      {error && <div className="inline-error">{error}</div>}
      {preview && <div className="volume-tree">
        <div><strong>{preview.item_count}개 중 {preview.moved_count}개 이동</strong><code>{preview.plan_sha256}</code></div>
        {preview.tree.map((path) => <span key={path}>{path}</span>)}
        {preview.preserved_source_items.length > 0 && <div className="volume-preserved">
          <strong>선택하지 않아 원래 폴더에 남겨둘 항목 {preview.preserved_source_items.length}개</strong>
          {preview.preserved_source_items.slice(0, 8).map((path) => <small key={path}>{path}</small>)}
          {preview.preserved_source_items.length > 8 && <small>외 {preview.preserved_source_items.length - 8}개</small>}
        </div>}
        {preview.blocked_reasons.map((reason) => <small className="blocked" key={reason}>{volumeBlockerLabels[reason] ?? reason}</small>)}
      </div>}
      {preview?.apply_available && <label className="volume-confirm">
        <input type="checkbox" checked={confirmed} onChange={(event) => setConfirmed(event.target.checked)} />
        파일 {preview.item_count}개와 결과 폴더를 확인했습니다
      </label>}
    </section>
    {correctionFileId && <QuickTitleCorrectionManager fileId={correctionFileId} close={() => setCorrectionFileId(undefined)} started={onTitleStarted} />}
  </div>;
}
