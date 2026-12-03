import { useEffect, useState } from "react";
import { NavLink } from "react-router-dom";
import { api } from "./api";
import { formatNumber } from "./format";
import { PageHeader, JobList, Loading, ErrorPanel } from "./ui";
import { ServiceRunButton } from "./Services";
import type {
  DashboardData,
  ServiceDescriptor
} from "./types";

export function Dashboard() {
  const [data, setData] = useState<DashboardData>();
  const [services, setServices] = useState<ServiceDescriptor[]>();
  const [error, setError] = useState("");
  const [serviceError, setServiceError] = useState("");
  const load = () => {
    setError("");
    setServiceError("");
    api<DashboardData>("/api/dashboard")
      .then(setData)
      .catch((reason) => setError(reason.message));
    api<ServiceDescriptor[]>("/api/services")
      .then(setServices)
      .catch((reason) => setServiceError(reason.message));
  };
  useEffect(load, []);
  if (error && !data) return <ErrorPanel message={error} retry={load} />;
  if (!data) return <Loading />;
  const cards = [
    ["보유 도서", data.database.supported_house_files, "활성 지원 파일"],
    ["미확인 작품", data.database.titles_without_ok_metadata, "core_title 기준"],
    ["Folderling 대기", data.filesystem.folderling_pending, "txt_temp"],
    ["Warning", data.filesystem.warning_files, "사람 판단 필요"]
  ] as const;
  return (
    <>
      <PageHeader
        eyebrow="LIBRARY OVERVIEW"
        title="오늘의 도서 상태"
        description="명령이나 로그를 열기 전에 현재 DB와 입고 대기 상태를 확인합니다."
        action={<button className="button secondary" onClick={load}>새로고침</button>}
      />
      <section className="health-strip">
        <span className={data.database.doctor_ok ? "health-ok" : "health-bad"} />
        <strong>{data.database.doctor_ok ? "DB 운영 상태 정상" : `Doctor 문제 ${data.database.doctor_issue_count}건`}</strong>
        <span>{data.database.integrity === "deferred" ? "전체 무결성은 실행 전에 재검증" : `무결성 ${data.database.integrity}`}</span>
        <span>index {formatNumber(data.filesystem.index.files)}개</span>
        <span>normalizer {data.filesystem.index.normalizer_version ?? "-"}</span>
      </section>
      <section className="stat-grid">
        {cards.map(([label, value, note]) => (
          <article className="stat-card" key={label}>
            <span>{label}</span>
            <strong>{formatNumber(value)}</strong>
            <small>{note}</small>
          </article>
        ))}
      </section>
      <section className="panel next-actions-panel">
        <div className="panel-title"><div><span className="eyebrow">NEXT ACTIONS</span><h2>확인할 일</h2></div><span>{data.next_actions.length}건</span></div>
        {data.next_actions.length ? <div className="next-action-grid">{data.next_actions.map((item) => <NavLink className={`next-action next-action-${item.severity}`} to={item.href} key={item.code}>
          <strong>{item.label}</strong><span>{item.detail}</span><b>열기 →</b>
        </NavLink>)}</div> : <div className="all-clear">현재 바로 확인할 작업이 없습니다.</div>}
      </section>
      <section className="panel service-quick-panel">
        <div className="panel-title">
          <div><span className="eyebrow">QUICK SERVICES</span><h2>원버튼 실행</h2></div>
          <NavLink className="text-link" to="/services">서비스 상세</NavLink>
        </div>
        <div className="quick-service-grid">
          {services?.filter((item) => item.quick_action).map((item) => (
            <article className="quick-service" key={item.id}>
              <div>
                <strong>{item.label}</strong>
                <small>{item.target_label} {formatNumber(item.target_count)}개</small>
              </div>
              <ServiceRunButton service={item} source="dashboard" onGeneralBookFinished={load} />
              {item.id === "general-book-metadata" && <NavLink className="text-link" to="/services/general-book-metadata#general-book-review">도서 정보 검토 →</NavLink>}
              {!item.ready && <p>{item.blocked_reason}</p>}
            </article>
          ))}
          {!services && !serviceError && <div className="all-clear">서비스 실행 조건 확인 중…</div>}
          {serviceError && <div className="all-clear">서비스 상태를 불러오지 못했습니다: {serviceError}</div>}
        </div>
      </section>
      <section className="panel">
        <div className="panel-title">
          <div><span className="eyebrow">RECENT JOBS</span><h2>최근 작업</h2></div>
          <NavLink className="text-link" to="/jobs">전체 보기</NavLink>
        </div>
        <JobList jobs={data.jobs} empty="아직 도서 관리 서버에서 실행한 작업이 없습니다." />
      </section>
    </>
  );
}
