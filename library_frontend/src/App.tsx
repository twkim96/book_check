import { useEffect, useState } from "react";
import { NavLink, Navigate, Route, Routes } from "react-router-dom";
import { SettingsPage } from "./Settings";
import { APP_VERSION } from "./version";
import { Dashboard } from "./Dashboard";
import { Catalog } from "./Catalog";
import { ReviewQueue } from "./ReviewQueue";
import { Services, ServiceDetail } from "./Services";
import { TitleReview } from "./TitleReview";
import { VolumeReview } from "./VolumeReview";
import { Jobs, JobDetail } from "./Jobs";
import { DedupReports, DedupReport } from "./DedupReports";

type DatabaseHealth = {
  ok: boolean;
  database: string;
  recovery?: { code: string; backup: string; doctor_issue_count?: number };
};

function DatabaseHealthNotice() {
  const [health, setHealth] = useState<DatabaseHealth>();
  useEffect(() => {
    let pending: AbortController | undefined;
    let disposed = false;
    async function refresh() {
      if (document.hidden || pending) return;
      const request = new AbortController();
      pending = request;
      const timeout = window.setTimeout(() => request.abort(), 8_000);
      try {
        const response = await fetch("/health", { cache: "no-store", signal: request.signal });
        const payload = await response.json() as DatabaseHealth;
        if (!disposed) setHealth(payload);
      } catch {
        if (!disposed) setHealth({ ok: false, database: "server_unreachable" });
      } finally {
        window.clearTimeout(timeout);
        pending = undefined;
      }
    }
    void refresh();
    const interval = window.setInterval(refresh, 15_000);
    document.addEventListener("visibilitychange", refresh);
    return () => {
      disposed = true;
      pending?.abort();
      window.clearInterval(interval);
      document.removeEventListener("visibilitychange", refresh);
    };
  }, []);

  if (!health || health.ok) return null;
  const recovery = health.recovery;
  const backupReady = recovery?.code === "wal_disconnected" &&
    recovery.backup === "ready" && recovery.doctor_issue_count === 0;
  let title = "도서 DB에 연결할 수 없습니다";
  let message = "컨트롤서버의 도서 관리 상태와 로그를 확인하세요.";
  if (recovery?.code === "wal_disconnected") {
    title = "도서 DB의 WAL 연결이 끊겼습니다";
    if (backupReady) {
      message = "복구용 백업을 확인했습니다. 프로젝트 폴더에서 아래 명령을 실행하면 컨트롤서버로 복구합니다.";
    } else if (recovery.backup === "failed" || recovery.backup === "ready") {
      message = "복구용 백업에 추가 확인이 필요합니다. 서버를 끄기 전에 도서 관리 로그를 확인하세요.";
    } else {
      message = "복구용 백업을 준비 중입니다. 백업이 준비될 때까지 서버를 켜 두세요.";
    }
  } else if (health.database === "maintenance") {
    title = "도서 DB를 점검 중입니다";
    message = "유지보수가 끝나면 연결 상태를 다시 확인합니다.";
  } else if (health.database === "server_unreachable") {
    title = "도서 관리 서버에 연결할 수 없습니다";
  }
  return <section className="database-health-notice" role="alert">
    <strong>{title}</strong>
    <span>{message}</span>
    {backupReady && <code>PYTHONPATH=backend .venv/bin/python tools/recover_library_wal.py --apply</code>}
  </section>;
}

function Shell() {
  return (
    <div className="shell">
      <aside className="sidebar">
        <div className="brand">
          <span className="brand-mark">書</span>
          <div>
            <strong>도서 관리</strong>
            <small>file_check {APP_VERSION}</small>
          </div>
        </div>
        <nav>
          <NavLink to="/" end>대시보드</NavLink>
          <NavLink to="/services">서비스</NavLink>
          <NavLink to="/catalog">카탈로그</NavLink>
          <NavLink to="/review/queue">검토 큐</NavLink>
          <NavLink to="/review/titles">제목 교정</NavLink>
          <NavLink to="/review/volumes">분권 묶기</NavLink>
          <NavLink to="/jobs">작업 이력</NavLink>
          <NavLink to="/reports/dedup">Folderling 보고서</NavLink>
          <NavLink to="/settings">설정</NavLink>
        </nav>
        <div className="sidebar-note">로컬 전용 · 실제 변경 전 계획 확인</div>
      </aside>
      <main className="main">
        <DatabaseHealthNotice />
        <Routes>
          <Route path="/" element={<Dashboard />} />
          <Route path="/services" element={<Services />} />
          <Route path="/services/:serviceId" element={<ServiceDetail />} />
          <Route path="/catalog" element={<Catalog />} />
          <Route path="/review/titles" element={<TitleReview />} />
          <Route path="/review/volumes" element={<VolumeReview />} />
          <Route path="/review/queue" element={<ReviewQueue />} />
          <Route path="/jobs" element={<Jobs />} />
          <Route path="/jobs/:jobId" element={<JobDetail />} />
          <Route path="/reports/dedup" element={<DedupReports />} />
          <Route path="/reports/dedup/:reportName" element={<DedupReport />} />
          <Route path="/settings" element={<SettingsPage />} />
          <Route path="*" element={<Navigate to="/" replace />} />
        </Routes>
      </main>
    </div>
  );
}

export function App() {
  return <Shell />;
}
