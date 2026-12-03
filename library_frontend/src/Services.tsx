import { useEffect, useRef, useState } from "react";
import { NavLink, useParams } from "react-router-dom";
import { api, postJson } from "./api";
import { formatNumber } from "./format";
import { ACTIVE_JOB_STATES, useJobOutcome } from "./jobOutcome";
import { jobStateLabel } from "./labels";
import { GeneralBookMetadata } from "./GeneralBookMetadata";
import { PageHeader, JobList, Loading, ErrorPanel } from "./ui";
import type {
  JobRecord,
  ServiceDescriptor
} from "./types";

export function ServiceRunButton({ service, source, onGeneralBookFinished }: {
  service: ServiceDescriptor;
  source: "dashboard" | "service_detail";
  onGeneralBookFinished?: () => void;
}) {
  const [busy, setBusy] = useState(false);
  const [error, setError] = useState("");
  const [jobNotice, setJobNotice] = useState<JobRecord>();
  const finishedCallback = useRef(onGeneralBookFinished);
  finishedCallback.current = onGeneralBookFinished;
  const jobId = jobNotice?.job_id;
  const pending = service.id === "general-book-metadata" && jobNotice
    && ACTIVE_JOB_STATES.includes(jobNotice.state);
  const notice = jobNotice?.state === "succeeded" ? "작업 완료"
    : jobNotice?.state === "needs_review" ? "결과 확인 필요"
    : jobNotice?.state === "failed" || jobNotice?.state === "interrupted" ? "작업 중단"
    : jobNotice?.state === "cancelled" ? "작업 취소" : "작업 시작됨";
  useJobOutcome(service.id === "general-book-metadata" ? jobId : undefined, (job) => {
    setJobNotice(job);
    finishedCallback.current?.();
  }, (message) => { setJobNotice(undefined); setError(message); });
  const run = async () => {
    setBusy(true);
    setError("");
    try {
      const job = await postJson<JobRecord>(`/api/services/${service.id}/start`, { source });
      setJobNotice(job);
    } catch (reason) {
      setError(reason instanceof Error ? reason.message : "서비스를 시작하지 못했습니다.");
    } finally {
      setBusy(false);
    }
  };
  return <div className="service-run-control">
    <button
      className="button primary"
      disabled={busy || pending || !service.ready}
      title={service.blocked_reason ?? undefined}
      onClick={run}
    >{busy ? "등록 중…" : "실행"}</button>
    {error && <small className="control-error">{error}</small>}
    {jobNotice && <small className="control-success">{notice} · <NavLink to={`/jobs/${jobNotice.job_id}`}>이력 열기</NavLink></small>}
  </div>;
}

export function Services() {
  const [items, setItems] = useState<ServiceDescriptor[]>();
  const [error, setError] = useState("");
  const load = () => {
    setError("");
    api<ServiceDescriptor[]>("/api/services").then(setItems).catch((reason) => setError(reason.message));
  };
  useEffect(load, []);
  if (error) return <ErrorPanel message={error} retry={load} />;
  if (!items) return <Loading />;
  const categories = [...new Set(items.map((item) => item.category))];
  return <>
    <PageHeader
      eyebrow="OPERATION SERVICES"
      title="서비스"
      description="기존 컨트롤서버와 같은 도메인 로직을 실행합니다. 대상과 쓰기 범위, 사전 검사와 최근 결과를 확인할 수 있습니다."
      action={<button className="button secondary" onClick={load}>상태 새로고침</button>}
    />
    {categories.map((category) => <section className="service-section" key={category}>
      <div className="service-section-title"><span>{category}</span><small>{items.filter((item) => item.category === category).length}개 서비스</small></div>
      <div className="service-grid">
        {items.filter((item) => item.category === category).map((item) => <article className="service-card" key={item.id}>
          <div className="service-card-head">
            <span className={item.ready ? "service-ready" : "service-blocked"}>{item.ready ? "실행 가능" : "대기"}</span>
            <strong>{item.label}</strong>
          </div>
          <p>{item.summary}</p>
          <div className="service-count"><strong>{formatNumber(item.target_count)}</strong><span>{item.target_label}</span></div>
          {!item.ready && <div className="service-reason">{item.blocked_reason}</div>}
          {item.latest_job && <NavLink className="service-latest" to={`/jobs/${item.latest_job.job_id}`}>최근 실행 · {jobStateLabel(item.latest_job.state)}</NavLink>}
          <footer>
            <NavLink className="button secondary" to={`/services/${item.id}`}>자세히</NavLink>
            <ServiceRunButton service={item} source="service_detail" />
          </footer>
        </article>)}
      </div>
    </section>)}
  </>;
}

export function ServiceDetail() {
  const { serviceId = "" } = useParams();
  const [service, setService] = useState<ServiceDescriptor>();
  const [error, setError] = useState("");
  const [collectionRevision, setCollectionRevision] = useState(0);
  const load = () => {
    setError("");
    api<ServiceDescriptor>(`/api/services/${serviceId}`).then(setService).catch((reason) => setError(reason.message));
  };
  useEffect(load, [serviceId]);
  if (error) return <ErrorPanel message={error} retry={load} />;
  if (!service) return <Loading />;
  return <>
    <PageHeader
      eyebrow={`${service.category.toUpperCase()} SERVICE`}
      title={service.label}
      description={service.summary}
      action={<ServiceRunButton service={service} source="service_detail" onGeneralBookFinished={() => {
        load(); setCollectionRevision((current) => current + 1);
      }} />}
    />
    <section className="service-detail-grid">
      <article className="panel service-status-panel">
        <span className={service.ready ? "service-ready" : "service-blocked"}>{service.ready ? "실행 가능" : "현재 실행 불가"}</span>
        <strong>{service.target_label} {formatNumber(service.target_count)}개</strong>
        <p>{service.ready ? "운영 기본값으로 즉시 실행할 수 있습니다." : service.blocked_reason}</p>
      </article>
      <article className="panel service-scope-panel">
        <h2>읽는 범위</h2>
        <ul>{service.read_scope.map((value) => <li key={value}>{value}</li>)}</ul>
      </article>
      <article className="panel service-scope-panel">
        <h2>변경하는 범위</h2>
        <ul>{service.write_scope.map((value) => <li key={value}>{value}</li>)}</ul>
      </article>
    </section>
    {serviceId === "general-book-metadata" && <GeneralBookMetadata onMutation={load} collectionRevision={collectionRevision} />}
    <section className="panel service-defaults">
      <div className="panel-title"><div><span className="eyebrow">SAFE DEFAULTS</span><h2>이번 버전의 고정 실행 조건</h2></div></div>
      <ul>{service.defaults.map((value) => <li key={value}>{value}</li>)}</ul>
    </section>
    <section className="panel">
      <div className="panel-title"><div><span className="eyebrow">LATEST OUTPUT</span><h2>최근 실행</h2></div><NavLink className="text-link" to="/jobs">전체 이력</NavLink></div>
      {service.latest_job ? <JobList jobs={[service.latest_job]} empty="" detailed /> : <div className="empty">이 서비스의 실행 이력이 없습니다.</div>}
    </section>
  </>;
}
