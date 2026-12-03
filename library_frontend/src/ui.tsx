import { NavLink } from "react-router-dom";
import { formatDateTime } from "./format";
import { jobStateLabel } from "./labels";
import type {
  JobRecord,
  JobSummary,
  PlatformStatus
} from "./types";

export const platformLabels = { series: "시리즈", kakao: "카카오", novelpia: "노벨피아" };

export function statusLabel(status: PlatformStatus): string {
  return {
    ok: "확인",
    not_found: "없음",
    error: "오류",
    skipped: "제외",
    missing: "미수집"
  }[status];
}

export function StatusBadge({ status }: { status: PlatformStatus }) {
  return <span className={`status status-${status}`}>{statusLabel(status)}</span>;
}

export function PageHeader({ eyebrow, title, description, action }: {
  eyebrow: string;
  title: string;
  description: string;
  action?: React.ReactNode;
}) {
  return (
    <header className="page-header">
      <div>
        <span className="eyebrow">{eyebrow}</span>
        <h1>{title}</h1>
        <p>{description}</p>
      </div>
      {action}
    </header>
  );
}

export function jobLabel(jobType: string): string {
  const labels: Record<string, string> = {
    title_requeue: "제목 교정 재입고",
    volume_group_merge: "분권 묶기",
    management_relationship: "두 파일 관계 저장",
    management_relationship_cancel: "두 파일 관계 취소",
    management_quarantine: "사용자 승인 격리",
    management_restore: "격리 복원",
    management_purge: "격리 영구 삭제",
    management_file_relocate: "파일 이름·위치 정리",
    management_folder_create: "관리 폴더 생성",
    management_folder_relocate: "관리 폴더 정리",
    management_folder_adopt: "현재 폴더 관리 등록",
    management_folder_quarantine: "폴더 전체 격리",
    management_work_merge: "작품 병합",
    management_work_split: "작품 분리",
    management_work_alias: "작품 별칭 저장",
    management_work_alias_retire: "작품 별칭 해제",
    management_representative: "대표 파일 변경",
    service_folderling: "Folderling 실제 입고",
    service_scanner: "Scanner / index 갱신",
    service_general_book_metadata: "일반도서 메타데이터 채우기",
    service_platform_update: "플랫폼 인기 DB 업데이트",
    service_platform_retry: "플랫폼 실패 결과 재검사",
    service_platform_refresh: "기존 인기값 상향 갱신",
    service_novelpia_auth_retry: "노벨피아 인증 누락 재검사",
    service_google_sheet: "Google Sheet 동기화"
  };
  return labels[jobType] ?? jobType;
}

export function acceptedJobMessage(job: JobRecord, label: string): string {
  if (job.state === "queued") {
    return `${label} 작업을 대기열 ${job.queue_position ?? "?"}번째에 등록했습니다.`;
  }
  return `${label} 작업을 시작했습니다.`;
}

export function JobList({ jobs, empty, detailed = false }: { jobs: JobSummary[]; empty: string; detailed?: boolean }) {
  if (!jobs.length) return <div className="empty">{empty}</div>;
  return <div className="job-list">{jobs.map((job) => {
    const percent = job.progress.total ? Math.round(job.progress.current / job.progress.total * 100) : 0;
    return <NavLink className="job job-link" to={`/jobs/${job.job_id}`} key={job.job_id}>
      <div className={`job-state state-${job.state}`}>{jobStateLabel(job.state)}</div>
      <div className="job-main">
        <strong>{jobLabel(job.job_type)}</strong>
        <span>{job.state === "queued" ? `대기열 ${job.queue_position ?? "?"}번째 · 앞 작업 ${job.jobs_ahead ?? 0}개` : job.message}</span>
        {job.progress.total > 0 && <div className="progress"><i style={{ width: `${percent}%` }} /><small>{job.progress.current}/{job.progress.total}</small></div>}
        {job.error && <div className="job-error">{job.error.message}</div>}
        {detailed && job.has_result && <div className="job-result">완료 결과가 저장되었습니다 · 작업 ID {job.job_id}</div>}
      </div>
      <time>{formatDateTime(job.updated_at)}</time>
    </NavLink>;
  })}</div>;
}

export function Loading() {
  return <div className="loading"><span />데이터를 확인하고 있습니다.</div>;
}

export function ErrorPanel({ message, retry }: { message: string; retry: () => void }) {
  return <div className="error-panel"><h2>화면을 불러오지 못했습니다</h2><p>{message}</p><button className="button secondary" onClick={retry}>다시 시도</button></div>;
}
