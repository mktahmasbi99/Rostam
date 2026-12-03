import { OfflineBrowsingContext } from "./dialogContext";
import { Check, Clock3, MoreVertical, NotebookPen, Pencil, Square, Trash2, X } from "lucide-react";
import { useContext, useCallback, useEffect, useRef, useState } from "react";
import { api } from "../lib/api";
import { activityTimeOnly } from "../lib/activityTime";
import type { ActivityEntry as Entry } from "../lib/types";
import { useOutsideClick } from "../lib/useOutsideClick";
import { Modal } from "./Modal";
import { ActivityNotePreview } from "./ActivityNotePreview";

const localNow = (timezone: string) => {
  const parts = new Intl.DateTimeFormat("en-CA", {
    timeZone: timezone, year: "numeric", month: "2-digit", day: "2-digit",
    hour: "2-digit", minute: "2-digit", second: "2-digit", hourCycle: "h23",
  }).formatToParts(new Date());
  const values = Object.fromEntries(parts.map((part) => [part.type, part.value]));
  return `${values.year}-${values.month}-${values.day}T${values.hour}:${values.minute}:${values.second}`;
};
const addWallSecond = (value: string) => {
  const date = new Date(`${value.slice(0, 19)}Z`);
  date.setUTCSeconds(date.getUTCSeconds() + 1);
  return date.toISOString().slice(0, 19);
};
const suggestedEnd = (startedAt: string, timezone: string) => localNow(timezone) > activityTimeOnly(startedAt) ? localNow(timezone) : addWallSecond(startedAt);
const durationLabel = (seconds: number) => {
  const minutes = Math.floor(seconds / 60);
  return `${Math.floor(minutes / 60)}h ${minutes % 60}m ${seconds % 60}s`;
};
const parseDuration = (value: string) => {
  const match = /^(\d+):([0-5]\d)$/.exec(value.trim());
  return match ? Number(match[1]) * 60 + Number(match[2]) : 0;
};
const durationInput = (seconds: number) => `${Math.floor(seconds / 60)}:${String(seconds % 60).padStart(2, "0")}`;

export function ActivityEntryCard({ entry, onChanged, timezone }: { entry: Entry; onChanged: () => void; timezone: string }) {
  const browsingOffline = useContext(OfflineBrowsingContext);
  const [now, setNow] = useState(0);
  const [finishing, setFinishing] = useState(false);
  const [editing, setEditing] = useState(false);
  const [editingNote, setEditingNote] = useState(false);
  const [renamingActivity, setRenamingActivity] = useState(false);
  const [activityNameDraft, setActivityNameDraft] = useState(entry.activityName);
  const [confirmDelete, setConfirmDelete] = useState(false);
  const [menuOpen, setMenuOpen] = useState(false);
  const optionsRef = useRef<HTMLDivElement>(null);
  const closeOptions = useCallback(() => setMenuOpen(false), []);
  useOutsideClick(optionsRef, menuOpen, closeOptions);
  const [end, setEnd] = useState("");
  const [start, setStart] = useState(activityTimeOnly(entry.startedAt));
  const [entryMode, setEntryMode] = useState<"end" | "duration">("end");
  const [duration, setDuration] = useState("1:00");
  const [note, setNote] = useState(entry.note);
  const [error, setError] = useState("");
  const started = new Date(entry.startedAt).getTime();
  const active = entry.endedAt === null;
  useEffect(() => {
    setNote(entry.note);
  }, [entry.id, entry.note]);
  useEffect(() => {
    try {
      if (window.sessionStorage.getItem("rostam-reminder-entry") === String(entry.id)) {
        window.sessionStorage.removeItem("rostam-reminder-entry");
        document.getElementById(`activity-entry-${entry.id}`)?.scrollIntoView({ behavior: "smooth", block: "center" });
      }
    } catch { /* Scroll targeting is optional when storage is unavailable. */ }
  }, [entry.id]);
  useEffect(() => {
    if (!active) return;
    setNow(Date.now());
    const timer = window.setInterval(() => setNow(Date.now()), 1000);
    return () => window.clearInterval(timer);
  }, [active]);
  const canStop = now >= started;
  async function saveFinish() {
    setError("");
    try { await api.finishActivity(entry.id, { startedAt: start, ...(entryMode === "end" ? { endedAt: end } : { durationSeconds: parseDuration(duration) }), note: entry.note }); setFinishing(false); window.dispatchEvent(new Event("rostam-activity-change")); onChanged(); }
    catch (caught) { setError(caught instanceof Error ? caught.message : "Could not save activity."); }
  }
  async function saveEdit() {
    setError("");
    try { await api.updateActivity(entry.id, { startedAt: start, ...(entryMode === "end" ? { endedAt: end } : { durationSeconds: parseDuration(duration) }), note }); setEditing(false); window.dispatchEvent(new Event("rostam-activity-change")); onChanged(); }
    catch (caught) { setError(caught instanceof Error ? caught.message : "Could not update activity."); }
  }
  async function deleteEntry() {
    setError("");
    try {
      await api.deleteActivity(entry.id);
      setConfirmDelete(false);
      window.dispatchEvent(new Event("rostam-activity-change"));
      onChanged();
    } catch (caught) {
      setError(caught instanceof Error ? caught.message : "Could not delete activity.");
    }
  }
  async function saveActivityName() {
    const nextName = activityNameDraft.trim();
    if (!nextName || nextName === entry.activityName) return;
    setError("");
    try {
      await api.updateActivityDefinition(entry.activityId, nextName);
      setRenamingActivity(false);
      onChanged();
    } catch (caught) {
      setError(caught instanceof Error ? caught.message : "Could not rename activity.");
    }
  }
  async function saveNote() {
    setError("");
    try {
      const saved = await api.updateActivityNote(entry.id, note);
      setNote(saved.note);
      setEditingNote(false);
      onChanged();
    } catch (caught) {
      setError(caught instanceof Error ? caught.message : "Could not save note.");
    }
  }
  function closeNote() {
    setNote(entry.note);
    setEditingNote(false);
  }
  return <article id={`activity-entry-${entry.id}`} className="activity-entry">
    <div className="activity-entry-heading"><strong className="entry-kind-title"><Clock3 className="entry-kind-icon" aria-hidden="true" /><span>{entry.activityName}</span></strong><div className="row-actions">
      {active && <button className="activity-stop-button" aria-label={`Stop ${entry.activityName}`} title="Stop session" disabled={browsingOffline || !canStop} onClick={() => { setStart(activityTimeOnly(entry.startedAt)); setEnd(suggestedEnd(entry.startedAt, timezone)); setDuration(durationInput(Math.max(1, Math.floor((Date.now() - started) / 1000)))); setEntryMode("end"); setFinishing(true); }}><Square /></button>}
      <div className="activity-options" ref={optionsRef}><button className="icon-button" disabled={browsingOffline} aria-label={`${entry.activityName} options`} aria-haspopup="menu" aria-expanded={menuOpen} onClick={() => setMenuOpen(!menuOpen)}><MoreVertical /></button>{menuOpen && !browsingOffline && <div className="activity-options-menu" role="menu"><button type="button" className="activity-menu-item" role="menuitem" aria-label="Rename activity" title="Rename activity" onClick={() => { setMenuOpen(false); setActivityNameDraft(entry.activityName); setError(""); setRenamingActivity(true); }}><Pencil aria-hidden="true" /></button><button type="button" className="activity-menu-item danger-text" role="menuitem" aria-label="Delete session" title="Delete session" onClick={() => { setMenuOpen(false); setError(""); setConfirmDelete(true); }}><Trash2 aria-hidden="true" /></button></div>}</div>
    </div></div>
    {active ? <div className="activity-entry-time">{entry.startedAt.slice(11, 19)} – In progress</div> : <button type="button" className="activity-entry-time activity-time-trigger" disabled={browsingOffline} aria-label={`Edit time for ${entry.activityName}`} onClick={() => { setStart(activityTimeOnly(entry.startedAt)); setEnd(activityTimeOnly(entry.endedAt!)); setDuration(durationInput(entry.durationSeconds ?? 1)); setEntryMode("end"); setNote(entry.note); setError(""); setEditing(true); }}>{entry.startedAt.slice(11, 19)}–{entry.endedAt!.slice(11, 19)}{entry.date !== entry.endedAt!.slice(0, 10) ? ` · ${entry.endedAt!.slice(0, 10)}` : ""} · {durationLabel(entry.durationSeconds ?? 0)}</button>}
    {note ? <section className="activity-note" aria-label={`Activity note for ${entry.activityName}`}><div className="exercise-note-heading"><strong>Activity note</strong><button type="button" className="icon-button" disabled={browsingOffline} aria-label="Edit activity note" onClick={() => setEditingNote(true)}><Pencil /></button></div><ActivityNotePreview key={entry.id} note={note} /></section> : <button type="button" className="activity-add-note" disabled={browsingOffline} onClick={() => { setNote(""); setEditingNote(true); }}><NotebookPen aria-hidden="true" /><span>Add activity note</span></button>}
    {error && !finishing && !editing && !editingNote && !renamingActivity && !confirmDelete && <p className="error" role="alert">{error}</p>}
    {confirmDelete && <Modal title={`Delete ${entry.activityName} session?`} onClose={() => setConfirmDelete(false)}><div className="stack"><p>Delete the {entry.activityName} session from {entry.date}? This cannot be undone.</p>{error && <p className="error" role="alert">{error}</p>}<div className="form-actions"><button className="secondary" onClick={() => setConfirmDelete(false)}>Cancel</button><button className="danger-button" onClick={() => void deleteEntry()}><Trash2 />Delete session</button></div></div></Modal>}
    {renamingActivity && <Modal title="Rename activity" onClose={() => setRenamingActivity(false)} dirtyLabel="Activity name"><div className="stack"><label>Activity name<input autoFocus maxLength={100} value={activityNameDraft} onChange={(event) => setActivityNameDraft(event.target.value)} /></label><p className="empty-copy">This name is used by past and future sessions.</p>{error && <p className="error" role="alert">{error}</p>}<div className="form-actions"><button className="secondary" onClick={() => setRenamingActivity(false)}>Cancel</button><button className="primary" disabled={!activityNameDraft.trim() || activityNameDraft.trim() === entry.activityName} onClick={() => void saveActivityName()}><Check />Save name</button></div></div></Modal>}
    {editingNote && <Modal title={`${note ? "Edit" : "Add"} activity note · ${entry.activityName}`} onClose={closeNote} dirtyLabel="Activity note"><div className="stack"><label>Activity note<textarea autoFocus rows={5} maxLength={20000} value={note} onChange={(event) => setNote(event.target.value)} placeholder="Techniques, moves, or an important takeaway" /></label>{error && <p className="error" role="alert">{error}</p>}<div className="form-actions"><button className="secondary" onClick={closeNote}>Cancel</button><button className="primary" onClick={() => void saveNote()}><Check />Save note</button></div></div></Modal>}
    {finishing && <Modal title={`Finish ${entry.activityName}`} onClose={() => setFinishing(false)} dirtyLabel="Activity session"><div className="stack"><label>Start time<input type="datetime-local" step="1" value={start} onChange={(event) => setStart(event.target.value)} /></label><div role="group" aria-label="Activity end method"><button type="button" className={entryMode === "end" ? "primary" : "secondary"} onClick={() => setEntryMode("end")}>End time</button><button type="button" className={entryMode === "duration" ? "primary" : "secondary"} onClick={() => setEntryMode("duration")}>Duration</button></div>{entryMode === "end" ? <label>End time<input type="datetime-local" step="1" value={end} onChange={(event) => setEnd(event.target.value)} /></label> : <label>Duration (M:SS)<input inputMode="numeric" placeholder="5:30" value={duration} onChange={(event) => setDuration(event.target.value)} /></label>}{error && <p className="error" role="alert">{error}</p>}<div className="form-actions"><button className="secondary" onClick={() => setFinishing(false)}><X />Cancel</button><button className="primary" disabled={entryMode === "end" ? !start || !end || end <= start : parseDuration(duration) < 1} onClick={() => void saveFinish()}><Check />Save session</button></div></div></Modal>}
    {editing && <Modal title={`Edit ${entry.activityName}`} onClose={() => setEditing(false)} dirtyLabel="Activity session"><div className="stack"><label>Start time<input type="datetime-local" step="1" value={start} onChange={(event) => setStart(event.target.value)} /></label><div role="group" aria-label="Activity end method"><button type="button" className={entryMode === "end" ? "primary" : "secondary"} onClick={() => setEntryMode("end")}>End time</button><button type="button" className={entryMode === "duration" ? "primary" : "secondary"} onClick={() => setEntryMode("duration")}>Duration</button></div>{entryMode === "end" ? <label>End time<input type="datetime-local" step="1" value={end} onChange={(event) => setEnd(event.target.value)} /></label> : <label>Duration (M:SS)<input inputMode="numeric" placeholder="5:30" value={duration} onChange={(event) => setDuration(event.target.value)} /></label>}{error && <p className="error" role="alert">{error}</p>}<div className="form-actions"><button className="secondary" onClick={() => setEditing(false)}>Cancel</button><button className="primary" disabled={entryMode === "end" ? !start || !end || end <= start : parseDuration(duration) < 1} onClick={() => void saveEdit()}><Check />Save changes</button></div></div></Modal>}
  </article>;
}
