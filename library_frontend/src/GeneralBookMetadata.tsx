import { useEffect, useState } from "react";
import { useLocation } from "react-router-dom";
import { api, postJson } from "./api";
import { formatDateTime } from "./format";
import type { GeneralBookInfo } from "./types";
import "./GeneralBookMetadata.css";

type Candidate = GeneralBookInfo & { id: string };
type Row = {
  file_id: string; title: string; local_author: string; review_token: string; status: string;
  metadata: GeneralBookInfo | null; candidates: Candidate[]; attempted_at: string | null; retry_at: string | null; reason: string | null;
};
type Listing = { items: Row[]; total: number; next_cursor: string | null };

const labels: Record<string, string> = { review: "검토 필요", not_found: "찾지 못함", complete: "완료", error: "오류", retry: "재검사 대기", all: "전체" };
const sources: Record<string, string> = { aladin: "알라딘", yes24: "YES24", epub: "EPUB 내부" };

export function GeneralBookDetails({ metadata }: { metadata: GeneralBookInfo }) {
  const sourceUrl = /^https:\/\//i.test(metadata.url || "") ? metadata.url : "";
  const coverUrl = /^(?:https:\/\/|\/api\/general-books\/[^/]+\/cover$)/i.test(metadata.cover_url || "") ? metadata.cover_url : "";
  const source = metadata.source ? sources[metadata.source] || metadata.source : "";
  const format = metadata.format === "ebook" ? "전자책" : metadata.format === "print" ? "종이책" : "";
  return <div className="general-book-details">
    {coverUrl && <img src={coverUrl} alt={`${metadata.title || "도서"} 표지`} loading="lazy" />}
    <div>
      <strong>{metadata.title || "제목 미상"}</strong>
      <dl>{([["저자", metadata.author], ["출판사", metadata.publisher], ["번역", metadata.translator], ["ISBN", metadata.isbn], ["판형", format], ["분류", metadata.classification?.join(" · ")], ["한국십진분류", metadata.kdc]] as const).filter(([, value]) => value).map(([label, value]) => <div key={label}><dt>{label}</dt><dd>{value}</dd></div>)}</dl>
      {sourceUrl && <a href={sourceUrl} target="_blank" rel="noreferrer">{source || "출처"} 보기 ↗</a>}
      {!sourceUrl && source && <small>{source}</small>}
    </div>
  </div>;
}

export function GeneralBookMetadata({ onMutation, collectionRevision }: {
  onMutation: () => void; collectionRevision: number;
}) {
  const { hash } = useLocation();
  const [status, setStatus] = useState("review");
  const [search, setSearch] = useState("");
  const [query, setQuery] = useState("");
  const [cursor, setCursor] = useState<string | null>(null);
  const [history, setHistory] = useState<(string | null)[]>([]);
  const [listing, setListing] = useState<Listing>();
  const [revision, setRevision] = useState(0);
  const [busy, setBusy] = useState(false);
  const [error, setError] = useState("");
  const [notice, setNotice] = useState("");

  useEffect(() => {
    if (hash === "#general-book-review") document.getElementById("general-book-review")?.scrollIntoView();
  }, [hash]);

  useEffect(() => {
    let active = true;
    const params = new URLSearchParams({ status, search: query, limit: "12", cursor: cursor || "" });
    setListing(undefined);
    setError("");
    api<Listing>(`/api/general-books?${params}`).then((data) => { if (active) setListing(data); }).catch((reason: unknown) => { if (active) setError(reason instanceof Error ? reason.message : "목록을 불러오지 못했습니다."); });
    return () => { active = false; };
  }, [status, query, cursor, revision, collectionRevision]);

  const resetPage = () => { setCursor(null); setHistory([]); };
  const mutate = async (row: Row, candidate?: Candidate) => {
    if (candidate && !window.confirm(`“${row.title}”에 “${candidate.title || "제목 미상"}” 후보를 적용할까요?`)) return;
    setBusy(true); setError(""); setNotice("");
    try {
      await postJson<Row>(candidate ? "/api/general-books/review" : "/api/general-books/recheck", candidate
        ? { file_id: row.file_id, candidate_id: candidate.id, review_token: row.review_token }
        : { file_id: row.file_id, review_token: row.review_token });
      setNotice(candidate ? "선택한 후보를 적용했습니다." : "재확인을 대기열에 넣었습니다. 다음 독립 서비스 실행에서 처리됩니다.");
      resetPage(); setRevision((value) => value + 1); onMutation();
    } catch (reason) {
      setError(reason instanceof Error ? reason.message : "요청을 처리하지 못했습니다.");
    } finally { setBusy(false); }
  };

  return <section className="panel general-book-review" id="general-book-review">
    <div className="panel-title"><div><span className="eyebrow">BOOK METADATA</span><h2>일반 도서 정보 검토</h2></div><span>{listing ? `${listing.total.toLocaleString("ko-KR")}건` : ""}</span></div>
    <div className="toolbar">
      <form className="search-form" onSubmit={(event) => { event.preventDefault(); resetPage(); setQuery(search); }}>
        <input aria-label="도서 검색" value={search} onChange={(event) => setSearch(event.target.value)} placeholder="제목 또는 저자 검색" />
        <button className="button secondary">검색</button>
      </form>
      <label>상태 <select value={status} onChange={(event) => { resetPage(); setStatus(event.target.value); }}>
        {Object.entries(labels).map(([value, label]) => <option value={value} key={value}>{label}</option>)}
      </select></label>
    </div>
    {notice && <p className="general-book-notice" role="status">{notice}</p>}
    {error && <p className="general-book-error" role="alert">{error} <button className="button secondary" onClick={() => setRevision((value) => value + 1)}>목록 다시 불러오기</button></p>}
    {!listing && !error && <p>불러오는 중…</p>}
    {listing && !listing.items.length && <div className="empty">해당하는 도서가 없습니다.</div>}
    {listing?.items.map((row) => <article className="general-book-row" key={row.file_id}>
      <div className="general-book-row-heading"><div><h3>{row.title}</h3><small>보유 정보 저자: {row.local_author || "미상"} · {labels[row.status] || row.status}</small></div>
        {["review", "not_found", "error", "held"].includes(row.status) && <button className="button secondary" disabled={busy} onClick={() => void mutate(row)}>재확인 요청</button>}
      </div>
      {row.reason && <p className="general-book-reason">{row.reason}</p>}
      {row.retry_at && <small>재시도 예정: {formatDateTime(row.retry_at)}</small>}
      {row.metadata && <div className="general-book-current"><h4>현재 정보</h4><GeneralBookDetails metadata={row.metadata} /></div>}
      {row.candidates?.length > 0 && <div className="general-book-candidates"><h4>검색 후보</h4>{row.candidates.map((candidate, index) => <div className="general-book-candidate" key={candidate.id}>
        <span className="general-book-rank">후보 {index + 1}</span><GeneralBookDetails metadata={candidate} />
        {row.status === "review" && <button className="button secondary" disabled={busy} onClick={() => void mutate(row, candidate)} aria-label={`${index + 1}번 후보 ${candidate.title || "제목 미상"} 선택`}>이 후보 확인</button>}
      </div>)}</div>}
    </article>)}
    {listing && <div className="general-book-pagination"><button className="button secondary" disabled={!history.length || busy} onClick={() => { setCursor(history[history.length - 1]); setHistory((value) => value.slice(0, -1)); }}>이전</button><span>{history.length + 1} 페이지</span><button className="button secondary" disabled={!listing.next_cursor || busy} onClick={() => { setHistory((value) => [...value, cursor]); setCursor(listing.next_cursor); }}>다음</button></div>}
  </section>;
}
