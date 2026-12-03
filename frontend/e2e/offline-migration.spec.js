import { expect, test } from "@playwright/test";
import { startLedgerFixture } from "./ledger-fixture.mjs";

test("upgrades old downloaded data, replays pending sets safely, and keeps rejected sets", async ({ page, request }) => {
  const ledger = await startLedgerFixture(4191);
  try {
    const origin = ledger.origin;
    const workout = await (await request.post(`${origin}/api/workouts`, { data: { name: "Recovered workout" } })).json();
    const exercises = await (await request.get(`${origin}/api/exercises?query=Push-ups`)).json();
    const active = await (await request.post(`${origin}/api/workouts/${workout.id}/exercises`, {
      data: { exerciseId: exercises.find((exercise) => exercise.name === "Push-ups").id },
    })).json();
    const operationId = "a69b0d7c-7c8f-4bb3-96b4-7e53a7a04da3";
    const rejectedId = "de4c38e1-5253-4f66-8e3f-f7d30f09a281";
    await page.goto(`${origin}/manifest.webmanifest`);
    await page.evaluate(async ({ workout, active, operationId, rejectedId }) => {
      const db = await new Promise((resolve, reject) => {
        const request = indexedDB.open("rostam-workout", 1);
        request.onupgradeneeded = () => {
          request.result.createObjectStore("activeWorkout");
          request.result.createObjectStore("pendingSets", { keyPath: "operationId" });
        };
        request.onsuccess = () => resolve(request.result);
        request.onerror = () => reject(request.error);
      });
      const transaction = db.transaction(["activeWorkout", "pendingSets"], "readwrite");
      transaction.objectStore("activeWorkout").put({ workout, timezone: "Europe/Warsaw" }, "active");
      for (const [id, generation] of [[operationId, workout.ledgerGeneration], [rejectedId, "00000000-0000-0000-0000-000000000000"]]) {
        transaction.objectStore("pendingSets").add({ operationId: id, ledgerGeneration: generation,
          workoutId: workout.id, workoutName: workout.name, entryId: active.exercises[0].id,
          exerciseName: active.exercises[0].exercise.name,
          payload: { occurredAt: workout.startedAt, repetitions: 13, resistanceKind: "bodyweight" },
          timezone: "Europe/Warsaw" });
      }
      await new Promise((resolve, reject) => { transaction.oncomplete = resolve; transaction.onerror = () => reject(transaction.error); });
      db.close();
      const legacy = await new Promise((resolve, reject) => {
        const request = indexedDB.open("rostam-offline-ledger", 1);
        request.onupgradeneeded = () => request.result.createObjectStore("records");
        request.onsuccess = () => resolve(request.result);
        request.onerror = () => reject(request.error);
      });
      legacy.close();
      const cache = await caches.open("rostam-offline-assets-old-build");
      await cache.put("/exercise-assets/old-build/frame.png", new Response("old asset"));
      await caches.open("rostam-public-artwork").then((cache) => cache.put("/assets/logo-old.webp", new Response("public asset")));
    }, { workout, active, operationId, rejectedId });

    let lostResponse = true;
    await page.route(`${origin}/api/workouts/${workout.id}/exercises/${active.exercises[0].id}/sets`, async (route) => {
      if (route.request().method() === "POST" && route.request().postDataJSON().operationId === operationId && lostResponse) {
        lostResponse = false;
        const response = await route.fetch();
        await response.body();
        await route.abort();
        return;
      }
      await route.continue();
    });

    await page.goto(origin);
    await expect(page.getByRole("button", { name: "Pending workout sets (2)" })).toBeVisible();
    await expect.poll(async () => page.evaluate(async () => (await caches.keys()).some((name) => name.startsWith("rostam-offline-assets-")))).toBe(false);
    await expect.poll(async () => page.evaluate(async () => (await indexedDB.databases()).some((database) => database.name === "rostam-offline-ledger"))).toBe(false);
    expect(await page.evaluate(async () => (await caches.keys()).includes("rostam-public-artwork"))).toBe(true);

    await page.evaluate(() => window.dispatchEvent(new Event("focus")));
    await expect(page.getByRole("button", { name: "Pending workout sets (1)" })).toBeVisible();
    await page.getByRole("button", { name: "Pending workout sets (1)" }).click();
    await expect(page.getByText(/Needs review\. This set was saved before the ledger was replaced\./)).toBeVisible();
    const detail = await (await request.get(`${origin}/api/workouts/${workout.id}`)).json();
    expect(detail.setCount).toBe(1);
    expect(detail.exercises[0].sets[0].operationId).toBe(operationId);
    const savedPending = await page.evaluate(() => new Promise((resolve, reject) => {
      const open = indexedDB.open("rostam-workout");
      open.onsuccess = () => {
        const request = open.result.transaction("pendingSets").objectStore("pendingSets").getAll();
        request.onsuccess = () => { open.result.close(); resolve(request.result); };
        request.onerror = () => reject(request.error);
      };
      open.onerror = () => reject(open.error);
    }));
    expect(savedPending.map((set) => set.operationId)).toEqual([rejectedId]);
    expect(savedPending[0].error).toContain("ledger was replaced");
    expect((await (await request.get(`${origin}/manifest.webmanifest`)).json()).start_url).toBe("/");
  } finally {
    await ledger.close();
  }
});

test("disconnected launch offers retry and an interrupted session keeps its draft", async ({ page }) => {
  const ledger = await startLedgerFixture(4192);
  try {
    await page.route(`${ledger.origin}/api/config`, (route) => route.abort());
    await page.goto(ledger.origin);
    await expect(page.getByRole("button", { name: "Retry" })).toBeVisible();
    await page.unrouteAll();
    await page.getByRole("button", { name: "Retry" }).click();
    await expect(page.getByRole("button", { name: "Add to day" })).toBeVisible();
    await page.getByRole("button", { name: "Open daily note" }).click();
    await page.getByRole("textbox", { name: "Note" }).fill("draft survives reconnect");
    await page.route(`${ledger.origin}/api/config`, (route) => route.abort());
    await page.evaluate(() => window.dispatchEvent(new Event("offline")));
    await expect(page.getByText("Rostam is disconnected. Ledger access and saves are paused.")).toBeVisible();
    await expect(page.getByRole("textbox", { name: "Note" })).toHaveValue("draft survives reconnect");
  } finally {
    await ledger.close();
  }
});
