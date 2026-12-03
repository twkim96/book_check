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

// SQLite CURRENT_TIMESTAMP values ("2026-12-03 02:36:03") carry no zone but are UTC.
const ZONELESS_TIMESTAMP = /^\d{4}-\d{2}-\d{2}[ T]\d{2}:\d{2}(:\d{2}(\.\d+)?)?$/;

export function parseTimestamp(value: string | null | undefined): Date | null {
  if (!value) return null;
  const text = value.trim();
  const date = new Date(ZONELESS_TIMESTAMP.test(text) ? `${text.replace(" ", "T")}Z` : text);
  return Number.isNaN(date.getTime()) ? null : date;
}

function formatWith(value: string | null | undefined, fallback: string, format: (date: Date) => string): string {
  if (!value) return fallback;
  const date = parseTimestamp(value);
  return date ? format(date) : value;
}

/** Local date and time; unparseable values are shown as given. */
export function formatDateTime(value: string | null | undefined, fallback = "-"): string {
  return formatWith(value, fallback, (date) => date.toLocaleString("ko-KR"));
}

export function formatDate(value: string | null | undefined, fallback = "-"): string {
  return formatWith(value, fallback, (date) => date.toLocaleDateString("ko-KR"));
}

export function formatTime(value: string | null | undefined, fallback = "-"): string {
  return formatWith(value, fallback, (date) => date.toLocaleTimeString("ko-KR"));
}
