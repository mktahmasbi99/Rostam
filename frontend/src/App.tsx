import { Activity, Dumbbell, Images, ListChecks, NotebookPen, RotateCw, Ruler, Settings, X } from "lucide-react";
import { lazy, Suspense, useCallback, useEffect, useLayoutEffect, useRef, useState, useSyncExternalStore } from "react";
import { DayPage } from "./components/DayPage";
import { DeferredBoundary } from "./components/DeferredBoundary";
import { Modal } from "./components/Modal";
import { PendingWorkoutSets } from "./components/PendingWorkoutSets";
import { getOfflineWorkout, readOfflineWorkout, refreshActiveWorkout, subscribeOfflineWorkout, supportsOfflineWorkout, syncWorkoutSets } from "./lib/offlineWorkout";
import { UpdateBanner } from "./components/UpdateBanner";
import { DialogControlsContext, OfflineBrowsingContext } from "./components/dialogContext";
const WorkoutEditor = lazy(() => import("./components/WorkoutEditor").then((module) => ({ default: module.WorkoutEditor })));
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
import { getRestartSnapshot } from "./lib/restartSafety";
import { getOfflineCopy, getOfflineRecord, readOfflineCopy, subscribeOfflineCopy, validateOfflineGeneration } from "./lib/offlineLedger";
import type { ActivityReminder, Config } from "./lib/types";
import { workoutLocalTime } from "./lib/workoutTime";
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
  const { snapshot, pending } = useSyncExternalStore(subscribeOfflineWorkout, getOfflineWorkout, getOfflineWorkout);
  const copy = useSyncExternalStore(subscribeOfflineCopy, getOfflineCopy, getOfflineCopy);
  const [savedConfig, setSavedConfig] = useState<{ copyId: string; config: Config }>();
  const viewingOffline = Boolean(copy && reachability === "disconnected" && savedConfig?.copyId === copy.id);
  const config = viewingOffline ? {
    ...savedConfig!.config,
    today: workoutLocalTime(new Date().toISOString(), savedConfig!.config.timezone).slice(0, 10),
  } : liveConfig;
  const [offlineResume, setOfflineResume] = useState<typeof snapshot>();
  const [reviewPending, setReviewPending] = useState(false);
  const latestConfig = useRef(0);
  const dialogControlsDisabled = !viewingOffline && (reachability !== "reachable" || uncertainWrite);

  useEffect(() => {
    if (!copy) return;
    let active = true;
    void getOfflineRecord<Config>("/api/config").then((config) => {
      if (active && config) setSavedConfig({ copyId: copy.id, config });
    }).catch(() => {});
    return () => { active = false; };
  }, [copy]);

  useLayoutEffect(() => {
    const systemTheme = systemThemeQuery();
    const apply = () => applyThemePreference(themePreference);
    apply();
    if (themePreference !== "system") return;
    systemTheme.addEventListener("change", apply);
    return () => systemTheme.removeEventListener("change", apply);
  }, [themePreference]);

  const loadConfig = useCallback(async () => {
    const revision = ++latestConfig.current;
    try {
      const next = await api.config();
      if (revision !== latestConfig.current) return;
      reportServerReachability("reachable");
      void api.activityReminder().then(setActivityReminder).catch(() => setActivityReminder(null));
      setConfig((current) => {
        const { dirty, pendingWrites } = getRestartSnapshot();
        if (!selectedDay || (selectedDay === current?.today && !dirty.length && !pendingWrites)) setSelectedDay(next.today);
        return next;
      });
      setError("");
      if (next.ledgerGeneration) {
        void validateOfflineGeneration(next.ledgerGeneration).catch(() => {});
        if (supportsOfflineWorkout && !getWriteOutcomeUncertain()) await syncWorkoutSets().catch(() => {});
        if (revision !== latestConfig.current) return;
        window.dispatchEvent(new Event("rostam-workout-refresh"));
        if (supportsOfflineWorkout) void refreshActiveWorkout(next.ledgerGeneration, next.timezone).catch(() => {});
      }
    } catch (caught) {
      if (revision !== latestConfig.current) return;
      setActivityReminder(null);
      setError(caught instanceof Error ? caught.message : "Could not reach Rostam.");
    }
  }, [selectedDay]);

  useEffect(() => {
    if (supportsOfflineWorkout) void readOfflineWorkout().catch(() => {});
    void readOfflineCopy().catch(() => {});
    if (!navigator.onLine) reportServerReachability("disconnected");
    else void loadConfig();
  }, []); // eslint-disable-line react-hooks/exhaustive-deps
  useEffect(() => {
    const refresh = () => void loadConfig();
    const disconnect = () => { ++latestConfig.current; setActivityReminder(null); reportServerReachability("disconnected"); };
    window.addEventListener("focus", refresh);
    window.addEventListener("online", refresh);
    window.addEventListener("offline", disconnect);
    window.addEventListener("rostam-check-connection", refresh);
    window.addEventListener("rostam-activity-change", refresh);
    document.addEventListener("visibilitychange", refresh);
    const timer = window.setInterval(refresh, 30000);
    return () => { window.removeEventListener("focus", refresh); window.removeEventListener("online", refresh); window.removeEventListener("offline", disconnect); window.removeEventListener("rostam-check-connection", refresh); window.removeEventListener("rostam-activity-change", refresh); document.removeEventListener("visibilitychange", refresh); window.clearInterval(timer); };
  }, [loadConfig]);

  const offlineControls = <div className="offline-workout-controls">
    {reachability !== "reachable" && snapshot && !uncertainWrite &&
      <button className="secondary" onClick={() => setOfflineResume(snapshot)}>Resume {snapshot.workout.name} offline</button>}
    {pending.length > 0 &&
      <button className="secondary" onClick={() => setReviewPending(true)}>Pending workout sets ({pending.length})</button>}
  </div>;
  const workoutDialogs = <DialogControlsContext.Provider value={false}>
    {offlineResume && <WorkoutEditor id={offlineResume.workout.id} initialWorkout={offlineResume.workout}
      today={config?.today ?? workoutLocalTime(new Date().toISOString(), offlineResume.timezone).slice(0, 10)}
      timezone={offlineResume.timezone} onClose={() => setOfflineResume(undefined)} onChanged={() => {}} />}
    {reviewPending && <Modal title="Pending workout sets" onClose={() => setReviewPending(false)}>
      {pending.length ? <PendingWorkoutSets sets={pending} /> : <p>All workout sets have synced.</p>}
    </Modal>}
  </DialogControlsContext.Provider>;

  const goToToday = () => {
    if (!config) return;
    setSelectedDay(config.today);
    setTab("today");
    setCalendarOpen(false);
  };
  let reminderDismissed = false;
  try { reminderDismissed = Boolean(activityReminder && window.localStorage.getItem("rostam-activity-reminder-dismissed") === activityReminder.cutoffDate); } catch { /* Storage can be unavailable in private browsing. */ }

  const changeThemePreference = (preference: ThemePreference) => {
    saveThemePreference(preference);
    setThemePreference(preference);
  };

  return <OfflineBrowsingContext.Provider value={viewingOffline}><DialogControlsContext.Provider value={dialogControlsDisabled}><><Backdrop /><UpdateBanner />
    <Suspense fallback={<div role="status">Loading workout…</div>}>{workoutDialogs}</Suspense>
    {config && (reachability !== "reachable" || uncertainWrite) && <div className="connection-banner" role="alert"><span>{viewingOffline && copy ? `Viewing offline copy · Downloaded ${new Date(copy.downloadedAt).toLocaleString()}` : uncertainWrite ? "A save result is uncertain. Rostam is locked until you reload and reconcile the server data." : reachability === "unknown" ? "Confirming connection to Rostam…" : snapshot ? "Rostam is disconnected. You can log sets in your cached workout." : "Rostam is disconnected. Editing and saves are paused."}</span>{reachability !== "reachable" && <button className="secondary" onClick={() => void loadConfig()}>Check connection</button>}{uncertainWrite && <button className="secondary" onClick={() => window.location.reload()}>Reload to reconcile</button>}</div>}
    <div data-rostam-app className={config ? "app-shell" : "startup"}>
    {!config ? <>
      <Logo className="app-logo startup-logo" sizes="112px" /><h1>Rostam</h1>
      {error || reachability === "disconnected" ? <><p className="error">{error || "Could not reach Rostam. Check the server connection and retry."}</p><button onClick={() => void loadConfig()}>Retry</button></> : <p>Loading your ledger…</p>}
      {offlineControls}
    </> : <>
    {activityReminder?.entries.length && !reminderDismissed && !viewingOffline && <aside className="connection-banner activity-reminder" role="status"><span>Still running at 11:59 p.m. on {activityReminder.cutoffDate}: {activityReminder.entries.map((entry, index) => <span key={entry.id}>{index > 0 ? ", " : ""}<button className="activity-reminder-link" onClick={() => { try { window.sessionStorage.setItem("rostam-reminder-entry", String(entry.id)); } catch { /* Scroll targeting is optional when storage is unavailable. */ } setSelectedDay(entry.date); setTab("today"); document.getElementById(`activity-entry-${entry.id}`)?.scrollIntoView({ behavior: "smooth", block: "center" }); }} title={`Open ${entry.activityName}`}>{entry.activityName}</button></span>)}</span><button aria-label="Dismiss activity reminder" onClick={() => { try { window.localStorage.setItem("rostam-activity-reminder-dismissed", activityReminder.cutoffDate); } catch { /* The reminder still dismisses for this app session. */ } setActivityReminder(null); }}><X /></button></aside>}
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
        viewingOffline={viewingOffline}
        onPreviousDay={() => setSelectedDay(shiftDay(selectedDay || config.today, -1))}
        onNextDay={() => setSelectedDay(shiftDay(selectedDay || config.today, 1))}
        onChooseDay={(day) => setSelectedDay(day)}
      />}
      {tab === "notes" && <NotesPage />}
      {tab === "photos" && <PhotosPage today={config.today} onChooseDay={(day) => { setSelectedDay(day); setTab("today"); }} />}
      {tab === "measurements" && <MeasurementsPage today={config.today} />}
      {tab === "exercises" && <ExercisesPage />}
      {tab === "activities" && <ActivitiesPage />}
      {tab === "rotations" && <RotationsPage />}
      {tab === "settings" && <SettingsPage config={config} pwaInstall={pwaInstall} themePreference={themePreference} onThemePreferenceChange={changeThemePreference} connected={reachability === "reachable" && !uncertainWrite} />}
      </Suspense></DeferredBoundary>
    </div>
    {calendarOpen && <DeferredBoundary key="calendar"><Suspense fallback={<div className="deferred-loading" role="status">Loading calendar…</div>}><CalendarPage today={config.today} onChooseDay={(day) => { setSelectedDay(day); setTab("today"); setCalendarOpen(false); }} onClose={() => setCalendarOpen(false)} /></Suspense></DeferredBoundary>}
    </fieldset>
    <nav className="bottom-nav" aria-label="Primary navigation">
      <button aria-label="Today" title="Today" className={tab === "today" ? "active" : ""} onClick={goToToday}><ListChecks /></button>
      <button aria-label="Exercises" title="Exercises" className={tab === "exercises" ? "active" : ""} onClick={() => { setTab("exercises"); setCalendarOpen(false); }}><Dumbbell /></button>
      <button aria-label="Activities" title="Activities" className={tab === "activities" ? "active" : ""} onClick={() => { setTab("activities"); setCalendarOpen(false); }}><Activity /></button>
      <button aria-label="Rotations" title="Rotations" className={tab === "rotations" ? "active" : ""} onClick={() => { setTab("rotations"); setCalendarOpen(false); }}><RotateCw /></button>
      <button aria-label="Notes" title="Notes" className={tab === "notes" ? "active" : ""} onClick={() => { setTab("notes"); setCalendarOpen(false); }}><NotebookPen /></button>
      <button aria-label="Photos" title="Photos" className={tab === "photos" ? "active" : ""} onClick={() => { setTab("photos"); setCalendarOpen(false); }}><Images /></button>
      <button aria-label="Measurements" title="Measurements" className={tab === "measurements" ? "active" : ""} onClick={() => { setTab("measurements"); setCalendarOpen(false); }}><Ruler /></button>
      <button aria-label="Settings" title="Settings" className={tab === "settings" ? "active" : ""} onClick={() => { setTab("settings"); setCalendarOpen(false); }}><Settings /></button>
    </nav>
    </>}
    </div>
  </></DialogControlsContext.Provider></OfflineBrowsingContext.Provider>;
}
