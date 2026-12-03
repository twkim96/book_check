// Korean labels for raw state and category codes; unknown codes are shown as-is.

const jobStateLabels: Record<string, string> = {
  queued: "대기",
  validating: "실행 전 확인",
  running: "실행 중",
  verifying: "결과 확인",
  succeeded: "완료",
  failed: "실패",
  needs_review: "재확인 필요",
  interrupted: "중단",
  cancelled: "취소",
  skipped: "건너뜀",
  passed: "통과",
};

/** Job state, job stage or event status. */
export function jobStateLabel(state: string | null | undefined): string {
  if (!state) return "-";
  return jobStateLabels[state] ?? state;
}

const reviewStateLabels: Record<string, string> = {
  pending: "검토 대기",
  deferred: "보류",
  decided: "결정됨",
  superseded: "교체됨",
  queued: "큐 파일",
};

export function reviewStateLabel(state: string | null | undefined): string {
  if (!state) return "-";
  return reviewStateLabels[state] ?? state;
}

const reviewCategoryLabels: Record<string, string> = {
  // review_items.classification
  text_equivalent: "본문 동일 추정",
  epub_equivalent: "EPUB 내용 동일 추정",
  epub_package_variant: "EPUB 동일판 패키지 변형",
  metadata_only: "제목·좌표 기반 검토",
  decode_lossy: "본문 디코딩 불확실",
  insufficient_text: "본문 부족",
  longer_unresolved: "더 긴 판본 여부 미확정",
  near_identical: "거의 동일한 본문",
  contained_exact: "본문 포함 관계",
  contained_version: "다른 범위를 포함한 판본",
  ordered_body_match: "본문 95% 순서 일치",
  ordered_body_review: "본문 순서 일치 검토",
  user_pair_review: "사용자 관계 검토",
  user_restore_review: "사용자 복원 검토",
  user_preferred_epub_replacement: "사용자 EPUB 교체",
  manual_false_positive_restore: "오탐 복원",
  manual_variant_preserve: "판본 보존",
  sweep_candidate: "서재 전체 점검 후보",
  // managed queue folders under trash_bin
  exact_quarantine: "정확 중복 격리",
  exact_duplicates: "legacy 정확 중복",
  suspected_duplicates: "중복 의심",
  strong_equivalent_duplicates: "강한 동일 중복",
  author_conflicts: "작가 충돌",
  ordered_body_duplicates: "본문 95% 자동 격리",
  warning: "warning",
};

/** Review classification or managed queue folder name. */
export function reviewCategoryLabel(value: string | null | undefined, fallback = "검토 관계"): string {
  if (!value) return fallback;
  return reviewCategoryLabels[value] ?? value;
}
