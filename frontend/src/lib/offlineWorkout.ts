import { api, ApiError } from "./api";
import type { SetPayload } from "./types";

export interface PendingWorkoutSet {
  operationId: string;
  ledgerGeneration: string;
  workoutId: number;
  workoutName: string;
  entryId: number;
  exerciseName: string;
  payload: SetPayload & { occurredAt: string };
  timezone: string;
  error?: string;
}

export const supportsOfflineWorkout = typeof indexedDB !== "undefined";
const listeners = new Set<() => void>();
let view = { pending: [] as PendingWorkoutSet[] };
let connection: Promise<IDBDatabase> | undefined;
let syncing: Promise<void> | undefined;

export function subscribeOfflineWorkout(listener: () => void) {
  listeners.add(listener);
  return () => listeners.delete(listener);
}

export function getOfflineWorkout() { return view; }

function openDatabase(): Promise<IDBDatabase> {
  connection ??= new Promise<IDBDatabase>((resolve, reject) => {
    const request = indexedDB.open("rostam-workout", 1);
    request.onupgradeneeded = () => request.result.createObjectStore("pendingSets", { keyPath: "operationId" });
    request.onsuccess = () => {
      const db = request.result;
      db.onversionchange = () => { db.close(); connection = undefined; };
      resolve(db);
    };
    request.onerror = () => reject(request.error);
  }).catch((error) => { connection = undefined; throw error; });
  return connection;
}

export async function readOfflineWorkout(): Promise<void> {
  const db = await openDatabase();
  const transaction = db.transaction("pendingSets");
  const request = transaction.objectStore("pendingSets").getAll();
  await new Promise<void>((resolve, reject) => {
    transaction.oncomplete = () => resolve();
    transaction.onabort = () => reject(transaction.error ?? new Error("Local set read interrupted."));
  });
  view = { pending: request.result };
  listeners.forEach((listener) => listener());
}

async function updatePendingSet(operationId: string, error?: string): Promise<void> {
  const db = await openDatabase();
  const transaction = db.transaction("pendingSets", "readwrite");
  const store = transaction.objectStore("pendingSets");
  if (error) {
    const request = store.get(operationId);
    request.onsuccess = () => { if (request.result) store.put({ ...request.result, error }); };
  } else store.delete(operationId);
  await new Promise<void>((resolve, reject) => {
    transaction.oncomplete = () => resolve();
    transaction.onabort = () => reject(transaction.error ?? new Error("Local set update interrupted."));
  });
  await readOfflineWorkout();
}

export function discardPendingSet(operationId: string) { return updatePendingSet(operationId); }

export function syncWorkoutSets(): Promise<void> {
  syncing ??= (async () => {
    await readOfflineWorkout();
    for (const set of view.pending) {
      if (set.error) continue;
      try {
        const saved = await api.syncWorkoutSet(set.workoutId, set.entryId, {
          ...set.payload, operationId: set.operationId, ledgerGeneration: set.ledgerGeneration,
        });
        if (saved.operationId !== set.operationId) break;
      } catch (error) {
        if (!(error instanceof ApiError) || ![400, 404, 409, 410, 422].includes(error.status)) break;
        await updatePendingSet(set.operationId, error.message);
        continue;
      }
      await updatePendingSet(set.operationId);
    }
  })().finally(() => { syncing = undefined; });
  return syncing;
}
