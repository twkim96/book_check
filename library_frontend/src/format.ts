const numberFormat = new Intl.NumberFormat("ko-KR");

export function formatNumber(value: number): string {
  return numberFormat.format(value);
}

export function formatBytes(value: number | null | undefined): string {
  if (value === null || value === undefined) return "-";
  if (value < 1024) return `${value} B`;
  if (value < 1024 * 1024) return `${Math.round(value / 1024)} KB`;
  return `${(value / (1024 * 1024)).toFixed(1)} MB`;
}

/** Last path segment for POSIX or Windows paths; the fallback is shown when there is none. */
export function fileBasename(path: string | null | undefined, fallback = "파일명 없음"): string {
  if (!path) return fallback;
  return path.split(/[\\/]/).filter(Boolean).at(-1) ?? path;
}
