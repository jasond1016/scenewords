import { useEffect, useMemo, useState } from "react";
import { Navigate, Route, Routes, useLocation } from "react-router-dom";
import { useQuery } from "@tanstack/react-query";
import { fetchCatalog, fetchTasks } from "./api";
import { AppTopBar, HeaderSlotProvider } from "./components/AppTopBar";
import { useI18n } from "./i18n";
import { isDarkTheme, useAppSettingsStore } from "./state";
import type { VideoTaskDetail } from "./types";
import { CreatePage } from "./pages/CreatePage";
import { WorksPage } from "./pages/WorksPage";
import { SettingsPage } from "./pages/SettingsPage";
import { SubjectsPage } from "./pages/SubjectsPage";

const isActiveTask = (task: VideoTaskDetail) => task.status === "queued" || task.status === "running";

export default function App() {
  const { locale, t } = useI18n();
  const settings = useAppSettingsStore();
  const location = useLocation();
  const isCreateRoute = location.pathname === "/" || location.pathname === "/create";
  const [headerSlot, setHeaderSlot] = useState<HTMLDivElement | null>(null);
  const [mobileMenuSlot, setMobileMenuSlot] = useState<HTMLDivElement | null>(null);
  const [visible, setVisible] = useState(
    () => typeof document === "undefined" || document.visibilityState !== "hidden",
  );

  const tasksQuery = useQuery({
    queryKey: ["tasks", settings.gatewayToken],
    queryFn: () => fetchTasks(50, settings.gatewayToken, "summary"),
    refetchInterval: (q) => (!visible ? false : ((q.state.data as VideoTaskDetail[] | undefined) ?? []).some(isActiveTask) ? 4000 : 20000),
  });
  const catalogQuery = useQuery({
    queryKey: ["catalog", settings.gatewayToken],
    queryFn: () => fetchCatalog(settings.gatewayToken),
  });
  const inProgressCount = useMemo(() => (tasksQuery.data ?? []).filter(isActiveTask).length, [tasksQuery.data]);

  useEffect(() => {
    const onVisibility = () => setVisible(document.visibilityState !== "hidden");
    document.addEventListener("visibilitychange", onVisibility);
    return () => document.removeEventListener("visibilitychange", onVisibility);
  }, []);

  useEffect(() => {
    document.documentElement.lang = locale;
    document.documentElement.setAttribute("translate", "no");
    document.body.classList.add("notranslate");
    document.title = t("app.documentTitle");
  }, [locale, t]);

  useEffect(() => {
    document.documentElement.classList.toggle("dark", isDarkTheme(settings.theme));
  }, [settings.theme]);

  if (isCreateRoute) {
    return (
      <div className="app-shell">
        <CreatePage
          catalog={catalogQuery.data}
          loading={catalogQuery.isLoading}
          catalogError={catalogQuery.error?.message}
          onRetryCatalog={() => void catalogQuery.refetch()}
        />
      </div>
    );
  }

  const failedQuery = catalogQuery.isError ? catalogQuery : tasksQuery.isError ? tasksQuery : null;
  return (
    <div className="app-shell">
      <AppTopBar inProgressCount={inProgressCount} onSlotChange={setHeaderSlot} onMenuSlotChange={setMobileMenuSlot} />
      <HeaderSlotProvider value={{ header: headerSlot, mobileMenu: mobileMenuSlot }}>
        <main className="page-container">
          {failedQuery ? (
            <div className="card flex flex-wrap items-center gap-3" role="alert">
              <span className="min-w-0 break-words">{failedQuery.error?.message}</span>
              <button type="button" className="btn-secondary" onClick={() => void failedQuery.refetch()}>{t("create.failure.retry")}</button>
            </div>
          ) : null}
          <Routes>
            <Route path="/jobs" element={<Navigate to="/works" replace />} />
            <Route path="/assets" element={<Navigate to="/works" replace />} />
            <Route path="/subjects" element={<SubjectsPage tasks={tasksQuery.data ?? []} />} />
            <Route path="/scenes/*" element={<Navigate to="/create" replace />} />
            <Route path="/works" element={tasksQuery.isError && !tasksQuery.data ? null : <WorksPage tasks={tasksQuery.data ?? []} loading={tasksQuery.isLoading} />} />
            <Route path="/settings" element={<SettingsPage providers={catalogQuery.data?.providers} />} />
            <Route path="*" element={<Navigate to="/create" replace />} />
          </Routes>
        </main>
      </HeaderSlotProvider>
    </div>
  );
}
