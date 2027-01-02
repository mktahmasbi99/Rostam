import { Activity, Dumbbell, Images, ListChecks, NotebookPen, RotateCw, Ruler, Settings, X } from "lucide-react";
import { lazy, Suspense, useEffect, useLayoutEffect, useRef, useState, useSyncExternalStore } from "react";
import { DayPage } from "./components/DayPage";
import { DeferredBoundary } from "./components/DeferredBoundary";
import { Modal } from "./components/Modal";
import { PendingWorkoutSets } from "./components/PendingWorkoutSets";
import { getOfflineWorkout, readOfflineWorkout, subscribeOfflineWorkout, supportsOfflineWorkout, syncWorkoutSets } from "./lib/offlineWorkout";
import { UpdateBanner } from "./components/UpdateBanner";
import { DialogControlsContext, OfflineBrowsingContext } from "./components/dialogContext";
const ExercisesPage = lazy(() => import("./components/ExercisesPage").then((module) => ({ default: module.ExercisesPage })));
const ActivitiesPage = lazy(() => import("./components/ActivitiesPage").then((module) => ({ default: module.ActivitiesPage })));
const SettingsPage = lazy(() => import("./components/SettingsPage").then((module) => ({ default: module.SettingsPage })));
const NotesPage = lazy(() => import("./components/NotesPage").then((module) => ({ default: module.NotesPage })));
const PhotosPage = lazy(() => import("./components/PhotosPage").then((module) => ({ default: module.PhotosPage })));
const MeasurementsPage = lazy(() => import("./components/MeasurementsPage").then((module) => ({ default: module.MeasurementsPage })));
const RotationsPage = lazy(() => import("./components/RotationsPage").then((module) => ({ default: module.RotationsPage })));
const CalendarPage = lazy(() => import("./components/CalendarPage").then((module) => ({ default: module.CalendarPage })));
import { usePwaInstall } from "./hooks/usePwaInstall";
import { api } from "./lib/api";
import { clearRestartDrafts, getRestartSnapshot } from "./lib/restartSafety";
import type { ActivityReminder, Config } from "./lib/types";
import { artwork } from "./artwork";
import { getServerReachability, getWriteOutcomeUncertain, reportServerReachability, subscribeServerReachability } from "./lib/connectivity";
import { applyThemePreference, readThemePreference, saveThemePreference, systemThemeQuery, type ThemePreference } from "./lib/theme";

type Tab = "today" | "notes" | "photos" | "measurements" | "exercises" | "activities" | "rotations" | "settings";

function Backdrop() {
  return <picture className="site-backdrop">
    <source media="(max-width: 768px)" type="image/webp" srcSet={artwork.background768.webp} />
    <source media="(max-width: 768px)" type="image/jpeg" srcSet={artwork.background768.jpeg} />
    <source type="image/webp" srcSet={artwork.background1214.webp} />
    <img src={artwork.background1214.jpeg} alt="" />
  </picture>;
}

function Logo({ className, sizes }: { className: string; sizes: string }) {
  return <picture>
    <source type="image/webp" srcSet={artwork.logo.webp} sizes={sizes} />
    <img className={className} src={artwork.logo.src} srcSet={artwork.logo.png} sizes={sizes} alt="" />
  </picture>;
}

function shiftDay(day: string, amount: number): string {
  const value = new Date(`${day}T12:00:00Z`);
  value.setUTCDate(value.getUTCDate() + amount);
  return value.toISOString().slice(0, 10);
}

function checkConnection() {
  window.dispatchEvent(new Event("rostam-check-connection"));
}

export default function App() {
  const [tab, setTab] = useState<Tab>("today");
  const [calendarOpen, setCalendarOpen] = useState(false);
  const [liveConfig, setConfig] = useState<Config | null>(null);
  const [activityReminder, setActivityReminder] = useState<ActivityReminder | null>(null);
  const [selectedDay, setSelectedDay] = useState("");
  const [error, setError] = useState("");
  const [themePreference, setThemePreference] = useState<ThemePreference>(readThemePreference);
  const reachability = useSyncExternalStore(subscribeServerReachability, getServerReachability, getServerReachability);
  const uncertainWrite = useSyncExternalStore(subscribeServerReachability, getWriteOutcomeUncertain, getWriteOutcomeUncertain);
  const pwaInstall = usePwaInstall();
  const { pending } = useSyncExternalStore(subscribeOfflineWorkout, getOfflineWorkout, getOfflineWorkout);
  const config = liveConfig;
  const viewingOffline = false;
  const [reviewPending, setReviewPending] = useState(false);
  const previousConfig = useRef<Config | null>(null);
  const dialogControlsDisabled = reachability !== "reachable" || uncertainWrite;

  useLayoutEffect(() => {
    const systemTheme = systemThemeQuery();
    const apply = () => applyThemePreference(themePreference);
    apply();
    if (themePreference !== "system") return;
    systemTheme.addEventListener("change", apply);
    return () => systemTheme.removeEventListener("change", apply);
  }, [themePreference]);

  useEffect(() => {
    let timer: number | undefined;
    let controller: AbortController | undefined;
    let checking = false;
    let lastReachability = getServerReachability();

    function schedule() {
      window.clearTimeout(timer);
      if (!checking && document.visibilityState === "visible") {
        timer = window.setTimeout(refresh, getServerReachability() === "reachable" ? 30000 : 5000);
      }
    }

    async function refreshWorkout(next: Config, signal: AbortSignal) {
      if (next.ledgerGeneration && supportsOfflineWorkout && !getWriteOutcomeUncertain()) {
        await syncWorkoutSets().catch(() => {});
        await readOfflineWorkout().catch(() => {});
      }
      if (!signal.aborted) window.dispatchEvent(new Event("rostam-workout-refresh"));
    }

    async function loadConfig(replace = false) {
      if (checking && !replace) return;
      window.clearTimeout(timer);
      controller?.abort();
      const attempt = new AbortController();
      controller = attempt;
      checking = true;
      const reconnecting = getServerReachability() === "disconnected";
      try {
        const next = await api.config(attempt.signal);
        if (attempt.signal.aborted) return;
        const previousToday = previousConfig.current?.today;
        const { dirty, pendingWrites } = getRestartSnapshot();
        previousConfig.current = next;
        setSelectedDay((day) => !day || (day === previousToday && !dirty.length && !pendingWrites) ? next.today : day);
        setConfig(next);
        setError("");
        void api.activityReminder(attempt.signal).then(
          (reminder) => { if (!attempt.signal.aborted) setActivityReminder(reminder); },
          () => { if (!attempt.signal.aborted) setActivityReminder(null); },
        );
        if (reconnecting || next.ledgerGeneration) void refreshWorkout(next, attempt.signal);
      } catch (caught) {
        if (attempt.signal.aborted) return;
        setActivityReminder(null);
        setError(caught instanceof Error ? caught.message : "Could not reach Rostam.");
      } finally {
        if (controller === attempt) {
          checking = false;
          schedule();
        }
      }
    }

    function refresh() {
      if (document.visibilityState === "visible") void loadConfig();
    }

    function cancelCheck() {
      controller?.abort();
      controller = undefined;
      checking = false;
      window.clearTimeout(timer);
    }

    const retry = () => void loadConfig(true);
    const reconnect = () => { if (document.visibilityState === "visible") retry(); };
    const disconnect = () => {
      cancelCheck();
      setActivityReminder(null);
      reportServerReachability("disconnected");
      schedule();
    };
    const visibilityChanged = () => {
      if (document.visibilityState === "visible") refresh();
      else cancelCheck();
    };
    const restorePage = (event: PageTransitionEvent) => { if (event.persisted) refresh(); };
    const unsubscribe = subscribeServerReachability(() => {
      const next = getServerReachability();
      if (next === lastReachability) return;
      lastReachability = next;
      schedule();
    });

    window.addEventListener("focus", refresh);
    window.addEventListener("pageshow", restorePage);
    window.addEventListener("online", reconnect);
    window.addEventListener("offline", disconnect);
    window.addEventListener("rostam-check-connection", retry);
    window.addEventListener("rostam-activity-change", refresh);
    document.addEventListener("visibilitychange", visibilityChanged);
    if (supportsOfflineWorkout) void readOfflineWorkout().catch(() => {});
    void loadConfig();
    return () => {
      cancelCheck();
      unsubscribe();
      window.removeEventListener("focus", refresh);
      window.removeEventListener("pageshow", restorePage);
      window.removeEventListener("online", reconnect);
      window.removeEventListener("offline", disconnect);
      window.removeEventListener("rostam-check-connection", retry);
      window.removeEventListener("rostam-activity-change", refresh);
      document.removeEventListener("visibilitychange", visibilityChanged);
    };
  }, []);

  const offlineControls = <div className="offline-workout-controls">
    {pending.length > 0 &&
      <button className="secondary" onClick={() => setReviewPending(true)}>Pending workout sets ({pending.length})</button>}
  </div>;
  const workoutDialogs = <DialogControlsContext.Provider value={false}>
    {reviewPending && <Modal title="Pending workout sets" onClose={() => setReviewPending(false)}>
      {pending.length ? <PendingWorkoutSets sets={pending} /> : <p>All workout sets have synced.</p>}
    </Modal>}
  </DialogControlsContext.Provider>;

  function navigate(action: () => void) {
    const { dirty, pendingWrites } = getRestartSnapshot();
    if (pendingWrites) return;
    if (dirty.length && !window.confirm("Discard your unsaved changes?")) return;
    if (dirty.length) clearRestartDrafts();
    action();
  }

  const goToToday = () => {
    if (!config) return;
    navigate(() => {
      setSelectedDay(config.today);
      setTab("today");
      setCalendarOpen(false);
    });
  };
  let reminderDismissed = false;
  try { reminderDismissed = Boolean(activityReminder && window.localStorage.getItem("rostam-activity-reminder-dismissed") === activityReminder.cutoffDate); } catch { /* Storage can be unavailable in private browsing. */ }

  const changeThemePreference = (preference: ThemePreference) => {
    saveThemePreference(preference);
    setThemePreference(preference);
  };

  return <OfflineBrowsingContext.Provider value={false}><DialogControlsContext.Provider value={dialogControlsDisabled}><><Backdrop /><UpdateBanner />
    <Suspense fallback={<div role="status">Loading workout…</div>}>{workoutDialogs}</Suspense>
    {config && (reachability !== "reachable" || uncertainWrite) && <div className="connection-banner" role="alert"><span>{uncertainWrite ? "A save result is uncertain. Rostam is locked until you reload and reconcile the server data." : "Rostam is disconnected. Ledger access and saves are paused."}</span>{reachability !== "reachable" && <button className="secondary" onClick={checkConnection}>Check connection</button>}{uncertainWrite && <button className="secondary" onClick={() => window.location.reload()}>Reload to reconcile</button>}</div>}
    <div data-rostam-app className={config ? "app-shell" : "startup"}>
    {!config ? <>
      <Logo className="app-logo startup-logo" sizes="112px" /><h1>Rostam</h1>
      {error || reachability === "disconnected" ? <><p className="error">{error || "Could not reach Rostam. Check the server connection and retry."}</p><button onClick={checkConnection}>Retry</button></> : <p>Loading your ledger…</p>}
      {offlineControls}
    </> : <>
    {Boolean(activityReminder?.entries?.length) && activityReminder && !reminderDismissed && !viewingOffline && <aside className="connection-banner activity-reminder" role="status"><span>Still running at 11:59 p.m. on {activityReminder.cutoffDate}: {activityReminder.entries.map((entry, index) => <span key={entry.id}>{index > 0 ? ", " : ""}<button className="activity-reminder-link" onClick={() => { try { window.sessionStorage.setItem("rostam-reminder-entry", String(entry.id)); } catch { /* Scroll targeting is optional when storage is unavailable. */ } setSelectedDay(entry.date); setTab("today"); document.getElementById(`activity-entry-${entry.id}`)?.scrollIntoView({ behavior: "smooth", block: "center" }); }} title={`Open ${entry.activityName}`}>{entry.activityName}</button></span>)}</span><button aria-label="Dismiss activity reminder" onClick={() => { try { window.localStorage.setItem("rostam-activity-reminder-dismissed", activityReminder.cutoffDate); } catch { /* The reminder still dismisses for this app session. */ } setActivityReminder(null); }}><X /></button></aside>}
    {offlineControls}
    <div className="brand"><button className="brand-home" aria-label="Go to Today" title="Go to Today" onClick={goToToday}><Logo className="app-logo brand-logo" sizes="44px" /></button></div>
    <fieldset className="app-content-controls" disabled={dialogControlsDisabled}>
    <div className="content">
      <DeferredBoundary key={tab}><Suspense fallback={<div className="deferred-loading" role="status">Loading page…</div>}>
      {tab === "today" && <DayPage key={selectedDay || config.today}
        day={selectedDay || config.today}
        today={config.today}
        timezone={config.timezone}
        onOpenCalendar={() => setCalendarOpen(true)}
        viewingOffline={false}
        onPreviousDay={() => navigate(() => setSelectedDay(shiftDay(selectedDay || config.today, -1)))}
        onNextDay={() => navigate(() => setSelectedDay(shiftDay(selectedDay || config.today, 1)))}
        onChooseDay={(day) => navigate(() => setSelectedDay(day))}
      />}
      {tab === "notes" && <NotesPage />}
      {tab === "photos" && <PhotosPage today={config.today} onChooseDay={(day) => navigate(() => { setSelectedDay(day); setTab("today"); })} />}
      {tab === "measurements" && <MeasurementsPage today={config.today} />}
      {tab === "exercises" && <ExercisesPage />}
      {tab === "activities" && <ActivitiesPage />}
      {tab === "rotations" && <RotationsPage />}
      {tab === "settings" && <SettingsPage config={config} pwaInstall={pwaInstall} themePreference={themePreference} onThemePreferenceChange={changeThemePreference} connected={reachability === "reachable" && !uncertainWrite} />}
      </Suspense></DeferredBoundary>
    </div>
    {calendarOpen && <DeferredBoundary key="calendar"><Suspense fallback={<div className="deferred-loading" role="status">Loading calendar…</div>}><CalendarPage today={config.today} onChooseDay={(day) => navigate(() => { setSelectedDay(day); setTab("today"); setCalendarOpen(false); })} onClose={() => setCalendarOpen(false)} /></Suspense></DeferredBoundary>}
    </fieldset>
    <nav className="bottom-nav" aria-label="Primary navigation">
      <button aria-label="Today" title="Today" className={tab === "today" ? "active" : ""} onClick={goToToday}><ListChecks /></button>
      <button aria-label="Exercises" title="Exercises" className={tab === "exercises" ? "active" : ""} onClick={() => navigate(() => { setTab("exercises"); setCalendarOpen(false); })}><Dumbbell /></button>
      <button aria-label="Activities" title="Activities" className={tab === "activities" ? "active" : ""} onClick={() => navigate(() => { setTab("activities"); setCalendarOpen(false); })}><Activity /></button>
      <button aria-label="Rotations" title="Rotations" className={tab === "rotations" ? "active" : ""} onClick={() => navigate(() => { setTab("rotations"); setCalendarOpen(false); })}><RotateCw /></button>
      <button aria-label="Notes" title="Notes" className={tab === "notes" ? "active" : ""} onClick={() => navigate(() => { setTab("notes"); setCalendarOpen(false); })}><NotebookPen /></button>
      <button aria-label="Photos" title="Photos" className={tab === "photos" ? "active" : ""} onClick={() => navigate(() => { setTab("photos"); setCalendarOpen(false); })}><Images /></button>
      <button aria-label="Measurements" title="Measurements" className={tab === "measurements" ? "active" : ""} onClick={() => navigate(() => { setTab("measurements"); setCalendarOpen(false); })}><Ruler /></button>
      <button aria-label="Settings" title="Settings" className={tab === "settings" ? "active" : ""} onClick={() => navigate(() => { setTab("settings"); setCalendarOpen(false); })}><Settings /></button>
    </nav>
    </>}
    </div>
  </></DialogControlsContext.Provider></OfflineBrowsingContext.Provider>;
}
