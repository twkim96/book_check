import { useEffect, useMemo, useRef, useState } from "react";
import { NavLink, useParams } from "react-router-dom";
import { api, postJson } from "./api";
import { fileBasename, formatDateTime, formatNumber, formatTime } from "./format";
import { ACTIVE_JOB_STATES, TERMINAL_JOB_STATES } from "./jobOutcome";
import { jobStateLabel } from "./labels";
import { useLatestRequest } from "./latestRequest";
import { folderlingProgress, folderlingSteps } from "./folderlingProgress";
import { groupFolderlingTimelineEvents } from "./folderlingTimeline";
import { PageHeader, jobLabel, JobList, Loading, ErrorPanel } from "./ui";
import type {
  JobEvent,
  JobRecord,
  JobSummary
} from "./types";

const JOB_LIST_ACTIVE_POLL_MS = 1_500;

const JOB_LIST_IDLE_POLL_MS = 15_000;

export function Jobs() {
  const [jobs, setJobs] = useState<JobSummary[]>();
  const [error, setError] = useState("");
  const pending = useRef(false);
  const load = async () => {
    if (pending.current) return;
    pending.current = true;
    try {
      setJobs(await api<JobSummary[]>("/api/jobs"));
      setError("");
    } catch (reason) {
      setError(reason instanceof Error ? reason.message : "작업 이력을 불러오지 못했습니다.");
    } finally {
      pending.current = false;
    }
  };
  // Poll fast only while a job is queued or running, slowly otherwise (a job
  // may start from another screen), and never while the tab is hidden.
  const hasActiveJob = Boolean(jobs?.some((job) => ACTIVE_JOB_STATES.includes(job.state)));
  useEffect(() => {
    if (jobs === undefined) void load();
    const id = window.setInterval(() => {
      if (!document.hidden) void load();
    }, hasActiveJob ? JOB_LIST_ACTIVE_POLL_MS : JOB_LIST_IDLE_POLL_MS);
    const refreshWhenVisible = () => { if (!document.hidden) void load(); };
    document.addEventListener("visibilitychange", refreshWhenVisible);
    return () => {
      window.clearInterval(id);
      document.removeEventListener("visibilitychange", refreshWhenVisible);
    };
  }, [hasActiveJob]);
  return (
    <>
      <PageHeader eyebrow="JOB HISTORY" title="작업 이력" description="페이지를 닫거나 서버를 다시 열어도 실행 결과와 복구 근거가 남습니다." action={<button className="button secondary" onClick={load}>새로고침</button>} />
      {error && <div className="inline-error">{error}</div>}
      <section className="panel"><JobList jobs={jobs ?? []} empty="실행 이력이 없습니다." detailed /></section>
    </>
  );
}

const folderlingPhaseLabels: Record<string, string> = {
  preflight_start: "사전 검사",
  preflight_result: "사전 검사 완료",
  preflight_failed: "사전 검사 실패",
  volume_staging_recovery: "분권 staging 복구 확인",
  actual_run_started: "안전 실행 시작",
  review_actions_result: "기존 검토 처리함 반영",
  workflow_started: "입고 workflow 시작",
  legacy_pass_skipped: "legacy pass 보류",
  dedup_start: "중복 판정 시작",
  auditor_rebaseline: "cold cache 전체 재기준",
  auditor_rebaseline_result: "전체 재기준 완료",
  snapshot_result: "house snapshot 확인",
  dedup_result: "중복 판정 완료",
  intake_start: "temp 입고 시작",
  intake_result: "temp 입고 완료",
  index_start: "index 갱신 시작",
  index_result: "index 갱신 완료",
  folderling_summary: "결과 집계",
  final_doctor_result: "최종 무결성 검사",
  actual_run_finished: "안전 실행 종료",
  workflow_failed: "입고 workflow 실패"
};

const folderlingStatusLabels: Record<string, string> = {
  ingested: "입고",
  pass_ingested: "승인 입고",
  exact_duplicate: "정확 중복",
  ordered_body_duplicate: "본문 95% 중복",
  suspected_duplicate: "검토 격리",
  warning: "경고 보류",
  author_conflict: "작가 충돌",
  metadata_only: "메타데이터 판정",
  epub_package_variant: "EPUB 패키지 변형 검토",
  skipped: "제외",
  failed: "실패",
  empty_directory_cleaned: "빈 폴더 정리"
};

const folderlingReasonLabels: Record<string, string> = {
  journaled_house_ingest: "journal을 남기고 house에 입고",
  exact_fingerprint: "파일 내용·크기 fingerprint 일치",
  ordered_body_match: "같은 작품·호환 좌표에서 본문 95% 이상 순서 일치",
  volume_coordinate_conflict: "기존 파일과 같은 권 좌표",
  volume_coordinate_hold_failed: "같은 권 좌표 보류 처리 실패",
  excluded_source_item: "운영 보조 파일 또는 제외 폴더",
  unsupported_extension: "지원하지 않는 확장자",
  source_missing_or_not_regular: "파일이 없거나 일반 파일이 아님",
  empty_normalized_name: "정규화 후 파일명이 비어 있음",
  empty_directory: "내용 없는 temp 폴더"
};

function eventText(value: unknown): string {
  return value === null || value === undefined ? "" : String(value);
}

function eventPaths(value: unknown): string[] {
  return Array.isArray(value) ? value.map((item) => String(item)).filter(Boolean) : [];
}

function FolderlingJobOutput({ events, result }: { events: JobEvent[]; result: Record<string, unknown> | null }) {
  const [statusFilter, setStatusFilter] = useState("all");
  const [search, setSearch] = useState("");
  const fileEvents = useMemo(
    () => events.filter((event) => event.phase === "file_result"),
    [events]
  );
  const timelineEvents = useMemo(
    () => events.filter((event) => event.phase !== "file_result"),
    [events]
  );
  const timelineGroups = useMemo(
    () => groupFolderlingTimelineEvents(timelineEvents),
    [timelineEvents]
  );
  const counts = useMemo(() => fileEvents.reduce<Record<string, number>>((acc, event) => {
    const status = eventText(event.status) || "unknown";
    acc[status] = (acc[status] ?? 0) + 1;
    return acc;
  }, {}), [fileEvents]);
  const statusOptions = useMemo(
    () => Object.keys(counts).sort((left, right) => (folderlingStatusLabels[left] ?? left).localeCompare(folderlingStatusLabels[right] ?? right, "ko")),
    [counts]
  );
  const visibleFiles = useMemo(() => {
    const needle = search.trim().toLocaleLowerCase();
    return fileEvents.filter((event) => {
      const status = eventText(event.status) || "unknown";
      if (statusFilter !== "all" && status !== statusFilter) return false;
      if (!needle) return true;
      const haystack = [
        event.source_name,
        event.source_path,
        event.destination_path,
        event.reason,
        event.error,
        event.next_action,
        ...eventPaths(event.existing_paths)
      ].map(eventText).join(" ").toLocaleLowerCase();
      return haystack.includes(needle);
    });
  }, [fileEvents, search, statusFilter]);
  const moveCount = Number(result?.move_count ?? counts.ingested ?? 0) + Number(result?.pass_count ?? counts.pass_ingested ?? 0);
  const duplicateCount = Number((result?.dedup_summary as Record<string, unknown> | undefined)?.exact_count ?? counts.exact_duplicate ?? 0);
  const reviewCount = Number(
    (result?.dedup_summary as Record<string, unknown> | undefined)?.review_queue_move_count
    ?? (counts.suspected_duplicate ?? 0) + (counts.author_conflict ?? 0)
  ) + Number(result?.volume_conflict_hold_count ?? counts.warning ?? 0);
  const failureCount = Number(result?.failure_count ?? counts.failed ?? 0);

  return <>
    <section className="folderling-summary-grid" aria-label="Folderling 결과 요약">
      <article className="panel"><span>house 입고</span><strong>{formatNumber(moveCount)}</strong><small>정상 이동</small></article>
      <article className="panel"><span>정확 중복</span><strong>{formatNumber(duplicateCount)}</strong><small>기존 파일 유지</small></article>
      <article className="panel"><span>검토 필요</span><strong>{formatNumber(reviewCount)}</strong><small>격리·충돌·경고</small></article>
      <article className="panel"><span>실패</span><strong>{formatNumber(failureCount)}</strong><small>재확인 필요</small></article>
    </section>
    <section className="panel folderling-timeline-panel">
      <div className="panel-title"><div><span className="eyebrow">FOLDERLING TIMELINE</span><h2>입고 단계</h2></div><span>{timelineGroups.length}개 단계</span></div>
      {timelineGroups.length ? <div className="folderling-timeline">{timelineGroups.map((group, index) => {
        const event = group.event;
        const status = eventText(event.status) || "running";
        const grouped = group.count > 1;
        return <article key={`${group.firstRecordedAt}-${event.phase}-${index}`}>
          <i className={`folderling-dot folderling-dot-${status}`} />
          <div><strong>{folderlingPhaseLabels[event.phase] ?? event.phase}</strong><small>{formatTime(event.recorded_at)}</small></div>
          {grouped
            ? <span className="folderling-event-count" title={`연속 이벤트 ${group.count}개`}>×{formatNumber(group.count)}</span>
            : <span className={`folderling-status folderling-status-${status}`}>{jobStateLabel(status)}</span>}
          {Boolean(event.fallback_reason) && <p>{eventText(event.fallback_reason)}</p>}
          {Boolean(event.error) && <p className="blocked">{eventText(event.error)}</p>}
        </article>;
      })}</div> : <div className="empty">아직 Folderling 단계 이벤트가 없습니다.</div>}
    </section>
    <section className="panel folderling-results-panel">
      <div className="panel-title"><div><span className="eyebrow">FILE RESULTS</span><h2>파일별 판정</h2></div><span>{visibleFiles.length}/{fileEvents.length}개 표시</span></div>
      <div className="folderling-toolbar">
        <input value={search} onChange={(event) => setSearch(event.target.value)} placeholder="파일명·경로·판정 검색" />
        <select value={statusFilter} onChange={(event) => setStatusFilter(event.target.value)}>
          <option value="all">모든 판정</option>
          {statusOptions.map((status) => <option key={status} value={status}>{folderlingStatusLabels[status] ?? status} ({counts[status]})</option>)}
        </select>
      </div>
      {visibleFiles.length ? <div className="folderling-table-wrap"><table className="folderling-result-table">
        <thead><tr><th>판정</th><th>원본 후보</th><th>기존 유지·비교 대상</th><th>목적지·다음 조치</th></tr></thead>
        <tbody>{visibleFiles.map((event, index) => {
          const status = eventText(event.status) || "unknown";
          const sourcePath = eventText(event.source_path);
          const destinationPath = eventText(event.destination_path);
          const existingPaths = eventPaths(event.existing_paths);
          const reason = eventText(event.reason);
          return <tr key={`${event.recorded_at}-${sourcePath}-${index}`}>
            <td><span className={`folderling-status folderling-status-${status}`}>{folderlingStatusLabels[status] ?? status}</span><small>{folderlingReasonLabels[reason] ?? reason}</small></td>
            <td><strong title={sourcePath}>{eventText(event.source_name) || fileBasename(sourcePath)}</strong><small title={sourcePath}>{sourcePath}</small></td>
            <td>{existingPaths.length ? existingPaths.map((path) => <div className="folderling-path" key={path}><strong>{fileBasename(path)}</strong><small title={path}>{path}</small></div>) : <span className="muted-value">없음</span>}</td>
            <td>{destinationPath ? <div className="folderling-path"><strong>{fileBasename(destinationPath)}</strong><small title={destinationPath}>{destinationPath}</small></div> : <span className="muted-value">이동 없음</span>}{Boolean(event.next_action) && <em>{eventText(event.next_action)}</em>}{Boolean(event.error) && <em className="blocked">{eventText(event.error)}</em>}</td>
          </tr>;
        })}</tbody>
      </table></div> : <div className="empty">조건에 맞는 파일 판정이 없습니다.</div>}
    </section>
  </>;
}

function formatDuration(value: unknown): string {
  const seconds = Number(value);
  if (!Number.isFinite(seconds) || seconds < 0) return "-";
  if (seconds < 60) return `${Math.round(seconds)}초`;
  const hours = Math.floor(seconds / 3600);
  const minutes = Math.floor((seconds % 3600) / 60);
  const rest = Math.round(seconds % 60);
  return [hours ? `${hours}시간` : "", minutes ? `${minutes}분` : "", `${rest}초`].filter(Boolean).join(" ");
}

const platformPhaseLabels: Record<string, string> = {
  validating: "실행 준비",
  file_analysis: "파일 분석 DB 동기화",
  sync_start: "카탈로그 제목 동기화",
  start: "신규·미수집 조회 시작",
  progress: "플랫폼 조회 진행",
  auth_start: "인증 노벨피아 조회 시작",
  auth_progress: "인증 노벨피아 조회 진행",
  existing_start: "기존 인기값 갱신 시작",
  existing_progress: "기존 인기값 갱신 진행",
  platform_result: "검증·저장 완료",
  job_failed: "작업 실패",
  job_interrupted: "서버 중단 감지"
};

function PlatformJobOutput({ events, result }: { events: JobEvent[]; result: Record<string, unknown> | null }) {
  const progressEvents = events.filter((event) => ["progress", "auth_progress", "existing_progress"].includes(event.phase));
  const latestProgress = progressEvents.at(-1);
  const statusCounts = (result?.status_counts ?? latestProgress?.status_counts ?? {}) as Record<string, unknown>;
  const outcomeCounts = (result?.outcome_counts ?? latestProgress?.outcome_counts ?? {}) as Record<string, unknown>;
  const selectedTitles = Number(result?.selected_titles ?? latestProgress?.selected_titles ?? 0);
  const selectedPlatforms = Number(result?.selected_platforms ?? latestProgress?.selected_platforms ?? 0);
  const resultEvent = [...events].reverse().find((event) => event.phase === "platform_result");
  const elapsed = resultEvent?.elapsed_seconds ?? latestProgress?.elapsed_seconds;
  const eta = latestProgress?.eta_seconds;
  const cards = outcomeCounts.updated !== undefined ? [
    ["갱신 작품", selectedTitles, `${selectedPlatforms.toLocaleString("ko-KR")}개 플랫폼`],
    ["상향 반영", Number(outcomeCounts.updated ?? 0), "기존 값보다 증가"],
    ["변경 없음", Number(outcomeCounts.unchanged ?? 0), "기존 값 유지"],
    ["오류", Number(outcomeCounts.error ?? 0), "원본 값 보존"]
  ] : [
    ["조회 작품", selectedTitles, `${selectedPlatforms.toLocaleString("ko-KR")}개 플랫폼`],
    ["확인", Number(statusCounts.ok ?? 0), "ok"],
    ["검색 결과 없음", Number(statusCounts.not_found ?? 0), "not_found"],
    ["오류", Number(statusCounts.error ?? 0), "error"]
  ];
  return <>
    <section className="platform-summary-grid">
      {cards.map(([label, value, note]) => <article className="panel" key={String(label)}><span>{label}</span><strong>{formatNumber(Number(value))}</strong><small>{note}</small></article>)}
    </section>
    <section className="panel platform-progress-panel">
      <div className="panel-title"><div><span className="eyebrow">PLATFORM PROGRESS</span><h2>수집 진행 근거</h2></div><span>경과 {formatDuration(elapsed)}{eta !== null && eta !== undefined ? ` · 예상 잔여 ${formatDuration(eta)}` : ""}</span></div>
      <div className="platform-facts">
        <span>인증 노벨피아 시도 <strong>{formatNumber(Number(result?.authenticated_novelpia_attempts ?? 0))}</strong></span>
        <span>자동 재로그인 <strong>{formatNumber(Number(result?.authenticated_novelpia_relogins ?? 0))}</strong></span>
        {Boolean(result?.schema_backup) && <span>DB backup <strong title={eventText(result?.schema_backup)}>{fileBasename(eventText(result?.schema_backup))}</strong></span>}
      </div>
      {events.length ? <div className="platform-event-list">{events.map((event, index) => {
        const current = Number(event.completed_titles ?? event.completed ?? 0);
        const total = Number(event.selected_titles ?? event.total ?? 0);
        const percent = Number(event.percent ?? (total ? current / total * 100 : 0));
        return <article key={`${event.recorded_at}-${event.phase}-${index}`}>
          <time>{formatTime(event.recorded_at)}</time>
          <strong>{platformPhaseLabels[event.phase] ?? event.phase}</strong>
          <div>{total > 0 && <><span>{formatNumber(current)}/{formatNumber(total)}</span><div className="progress"><i style={{ width: `${Math.min(100, percent)}%` }} /></div></>}</div>
          {Boolean(event.error_message) && <small className="blocked">{eventText(event.error_message)}</small>}
        </article>;
      })}</div> : <div className="empty">아직 플랫폼 진행 이벤트가 없습니다.</div>}
    </section>
  </>;
}

const sheetPhaseLabels: Record<string, string> = {
  validating: "실행 준비",
  sheet_snapshot: "SQLite 읽기 전용 snapshot",
  sheet_write_start: "임시 탭 쓰기 시작",
  sheet_temp_tabs_created: "임시 탭 생성",
  sheet_values_written: "값 쓰기 완료",
  sheet_links_written: "하이퍼링크 쓰기 완료",
  sheet_swap_completed: "공개 탭 교체 완료",
  sheet_result: "동기화 검증 완료",
  job_failed: "동기화 실패",
  job_interrupted: "서버 중단 감지"
};

function SheetJobOutput({ events, result }: { events: JobEvent[]; result: Record<string, unknown> | null }) {
  const resultEvent = [...events].reverse().find((event) => event.phase === "sheet_result");
  return <>
    <section className="sheet-summary-grid">
      <article className="panel"><span>도서 목록</span><strong>{formatNumber(Number(result?.works_rows ?? 0))}</strong><small>작품 행</small></article>
      <article className="panel"><span>수집 오류</span><strong>{formatNumber(Number(result?.error_rows ?? 0))}</strong><small>error 행</small></article>
      <article className="panel"><span>방향</span><strong>단방향</strong><small>SQLite는 읽기 전용</small></article>
      <article className="panel"><span>경과</span><strong>{formatDuration(resultEvent?.elapsed_seconds)}</strong><small>{result?.synced_at ? formatDateTime(eventText(result.synced_at)) : "동기화 시각 대기"}</small></article>
    </section>
    <section className="panel sheet-timeline-panel">
      <div className="panel-title"><div><span className="eyebrow">SHEET TIMELINE</span><h2>안전 교체 단계</h2></div><span>기존 Spreadsheet 링크 유지</span></div>
      <div className="sheet-timeline">{events.map((event, index) => <article key={`${event.recorded_at}-${event.phase}-${index}`}>
        <i className={`folderling-dot folderling-dot-${eventText(event.status) || (event.phase === "job_failed" ? "failed" : "succeeded")}`} />
        <div><strong>{sheetPhaseLabels[event.phase] ?? event.phase}</strong><small>{formatTime(event.recorded_at)}</small></div>
        {event.works_rows !== undefined && <span>도서 {formatNumber(Number(event.works_rows))}행</span>}
        {event.error_rows !== undefined && <span>오류 {formatNumber(Number(event.error_rows))}행</span>}
        {Boolean(event.error_message) && <p className="blocked">{eventText(event.error_message)}</p>}
      </article>)}</div>
    </section>
  </>;
}

export function JobDetail() {
  const { jobId = "" } = useParams();
  const [job, setJob] = useState<JobRecord>();
  const [log, setLog] = useState("");
  const [events, setEvents] = useState<JobEvent[]>([]);
  const [filter, setFilter] = useState("");
  const [error, setError] = useState("");
  const [copied, setCopied] = useState(false);
  const [cancelling, setCancelling] = useState(false);
  // undefined: the default for the job type (closed for Folderling's long event list).
  const [eventsOpen, setEventsOpen] = useState<boolean>();
  const { track, pending } = useLatestRequest();
  const pendingRef = useRef(false);
  pendingRef.current = pending;
  const load = () => {
    track(Promise.all([
      api<JobRecord>(`/api/jobs/${jobId}`),
      api<{ job_id: string; text: string }>(`/api/jobs/${jobId}/log`),
      api<{ job_id: string; items: JobEvent[] }>(`/api/jobs/${jobId}/events`)
    ]), ([record, logResult, eventResult]) => {
      setJob(record);
      setLog(logResult.text);
      setEvents(eventResult.items);
      setError("");
    }, setError);
  };
  useEffect(() => {
    // Another job: drop the previous one's view; a late reply for it is ignored.
    setEventsOpen(undefined);
    setJob(undefined);
    setLog("");
    setEvents([]);
    setError("");
    load();
  }, [jobId]);
  useEffect(() => {
    if (!job || TERMINAL_JOB_STATES.includes(job.state)) return;
    // A poll is skipped while the previous one (up to 2 MiB of log) is still loading.
    const poll = () => { if (!document.hidden && !pendingRef.current) load(); };
    const id = window.setInterval(poll, 1500);
    const refreshWhenVisible = poll;
    document.addEventListener("visibilitychange", refreshWhenVisible);
    return () => {
      window.clearInterval(id);
      document.removeEventListener("visibilitychange", refreshWhenVisible);
    };
  }, [job?.state, jobId]);
  // Up to 2 MiB of log: filter only when the log or the filter changes.
  const visibleLog = useMemo(() => {
    if (!filter) return log;
    const needle = filter.toLocaleLowerCase();
    return log.split("\n").filter((line) => line.toLocaleLowerCase().includes(needle)).join("\n");
  }, [log, filter]);
  if (error && !job) return <ErrorPanel message={error} retry={load} />;
  if (!job) return <Loading />;
  const percent = job.progress.total ? Math.round(job.progress.current / job.progress.total * 100) : 0;
  const overall = job.job_type === "service_folderling" ? folderlingProgress(job, events) : null;
  const showEvents = eventsOpen ?? job.job_type !== "service_folderling";
  const copy = async () => {
    await navigator.clipboard.writeText(visibleLog);
    setCopied(true);
    window.setTimeout(() => setCopied(false), 1500);
  };
  const cancelQueued = async () => {
    if (!window.confirm("아직 실행되지 않은 이 대기 작업을 취소할까요?")) return;
    setCancelling(true); setError("");
    try {
      setJob(await postJson<JobRecord>(`/api/jobs/${job.job_id}/cancel`, {}));
      await load();
    } catch (reason) {
      setError(reason instanceof Error ? reason.message : "대기 작업을 취소하지 못했습니다.");
    } finally { setCancelling(false); }
  };
  return <>
    <PageHeader
      eyebrow="JOB OUTPUT"
      title={jobLabel(job.job_type)}
      description={`작업 ID ${job.job_id}`}
      action={<div className="page-actions">{job.state === "queued" && <button className="button danger" disabled={cancelling} onClick={cancelQueued}>{cancelling ? "취소 중…" : "대기 취소"}</button>}<NavLink className="button secondary" to="/jobs">작업 이력</NavLink></div>}
    />
    {error && <div className="inline-error">{error}</div>}
    {job.state === "queued" && <div className="inline-notice"><span>단일 변경 대기열 {job.queue_position ?? "?"}번째 · 앞 작업 {job.jobs_ahead ?? 0}개</span><strong>실행 차례에 계획과 fingerprint를 다시 확인합니다.</strong></div>}
    {overall && <section className="panel folderling-overall" aria-label="Folderling 전체 작업 진행">
      <div className="panel-title"><div><span className="eyebrow">OVERALL PROGRESS</span><h2>{overall.heading}</h2></div></div>
      <ol className="folderling-stepper">{folderlingSteps.map((label, index) => <li key={label} className={index === overall.current && !overall.complete ? (overall.stopped ? "is-current is-stopped" : "is-current") : ["완료", "통과"].includes(overall.states[index]) ? "is-complete" : ""} aria-current={index === overall.current && !overall.complete ? "step" : undefined}>
        <span className="folderling-step-track" aria-hidden="true" />
        <span className="folderling-step-label">{label}</span>
        <small className="folderling-step-state">{index + 1}단계 · {overall.states[index]}</small>
      </li>)}</ol>
      <p>{overall.complete ? "최종 검사와 작업 종료가 확인되었습니다." : overall.stopped ? "작업 상태와 오류 내용을 확인해 주세요." : "단계별 작업량과 소요 시간은 다릅니다. 세부 단계가 100%여도 전체 작업은 계속 진행됩니다."}{overall.retrying && " 본문 감사 재검사 중입니다."}</p>
    </section>}
    <section className="job-detail-summary">
      <article className="panel"><span>상태</span><strong className={`state-text state-text-${job.state}`}>{jobStateLabel(job.state)}</strong><small>{job.message}</small></article>
      <article className="panel"><span>현재 단계</span><strong>{jobStateLabel(job.stage)}</strong><small>{job.updated_at ? formatDateTime(job.updated_at) : "-"}</small></article>
      <article className="panel"><span>{overall ? "현재 세부 단계 진행률" : "진행률"}</span><strong>{job.progress.total ? `${percent}%` : overall ? (overall.complete ? "완료" : overall.stopped ? "중단" : overall.waiting ? "대기" : "진행 중") : "대기"}</strong><small>{overall && !job.progress.total ? "이 단계는 수량을 집계하지 않습니다" : `${job.progress.current}/${job.progress.total}`}</small></article>
    </section>
    {job.progress.total > 0 && <div className="progress job-detail-progress"><i style={{ width: `${percent}%` }} /><small>{job.progress.current}/{job.progress.total}</small></div>}
    {job.error && <section className="inline-error"><strong>{job.error.code}</strong><div>{job.error.message}</div></section>}
    {job.job_type === "service_folderling" && <FolderlingJobOutput events={events} result={job.result} />}
    {(job.job_type.startsWith("service_platform_") || job.job_type === "service_novelpia_auth_retry") && <PlatformJobOutput events={events} result={job.result} />}
    {job.job_type === "service_google_sheet" && <SheetJobOutput events={events} result={job.result} />}
    <details className="panel event-panel" open={showEvents} onToggle={(event) => setEventsOpen(event.currentTarget.open)}>
      <summary className="panel-title"><div><span className="eyebrow">STRUCTURED EVENTS</span><h2>전체 구조화 이벤트</h2></div><span>{events.length}개 이벤트</span></summary>
      {!showEvents ? null : events.length ? <div className="event-list">{events.map((event, index) => <article key={`${event.recorded_at}-${index}`}>
        <time>{formatTime(event.recorded_at)}</time>
        <strong>{String(event.phase ?? "event")}</strong>
        <code>{JSON.stringify(event)}</code>
      </article>)}</div> : <div className="empty">아직 구조화 이벤트가 없습니다.</div>}
    </details>
    {job.result && <section className="panel result-panel">
      <div className="panel-title"><div><span className="eyebrow">RESULT</span><h2>완료 결과</h2></div></div>
      <pre>{JSON.stringify(job.result, null, 2)}</pre>
    </section>}
    <section className="panel log-panel">
      <div className="panel-title">
        <div><span className="eyebrow">RAW LOG</span><h2>전체 원본 로그</h2></div>
        <div className="log-actions">
          <button className="button secondary" onClick={copy}>{copied ? "복사됨" : "복사"}</button>
          <a className="button secondary" href={`/api/jobs/${job.job_id}/log/download`}>다운로드</a>
        </div>
      </div>
      <input value={filter} onChange={(event) => setFilter(event.target.value)} placeholder="로그에서 검색" />
      <pre>{visibleLog || "아직 로그가 없습니다."}</pre>
    </section>
  </>;
}
