import { spawn } from "node:child_process";
import { existsSync } from "node:fs";
import { mkdtemp, rm } from "node:fs/promises";
import { tmpdir } from "node:os";
import { join, resolve } from "node:path";
import { expect, test } from "@playwright/test";

// Use an isolated real FastAPI/SQLite server: the missing choice must not be hidden by API mocks.
const liveTest = test.extend({
  liveApi: async ({ request }, use) => {
    const directory = await mkdtemp(join(tmpdir(), "rostam-rotation-test-"));
    const localPython = resolve("../.venv/bin/python");
    const child = spawn(existsSync(localPython) ? localPython : "python3", ["-c", 'import socket, uvicorn; sock = socket.socket(); sock.bind(("127.0.0.1", 0)); print(sock.getsockname()[1], flush=True); from app.main import app; uvicorn.Server(uvicorn.Config(app, log_level="error")).run(sockets=[sock])'], {
      env: { ...process.env, PYTHONPATH: resolve("../backend"), ROSTAM_DB: join(directory, "test.sqlite3"), TZ: "Europe/Warsaw" },
      stdio: ["ignore", "pipe", "pipe"],
    });
    let logs = "";
    child.stderr.on("data", (data) => { logs += data; });
    try {
      const port = await new Promise((resolvePort, reject) => {
        let output = "";
        child.stdout.on("data", (data) => {
          output += data;
          if (/^\d+\n/.test(output)) resolvePort(Number(output.split("\n")[0]));
        });
        child.once("error", reject);
        child.once("exit", () => reject(new Error(`Test API exited: ${logs}`)));
      });
      const url = `http://127.0.0.1:${port}`;
      await expect.poll(async () => {
        try { return (await request.get(`${url}/api/config`)).ok(); } catch { return false; }
      }).toBe(true);
      await use(url);
    } finally {
      const stopped = new Promise((resolveStop) => child.once("exit", resolveStop));
      if (child.exitCode === null) { child.kill("SIGTERM"); await stopped; }
      await rm(directory, { recursive: true, force: true });
    }
  },
});

liveTest.use({ serviceWorkers: "block", actionTimeout: 5000, timezoneId: "Europe/Warsaw" });
for (const choice of ["Just record it", "Add to rotation"]) {
  liveTest(`${choice} saves outside-rotation exercises against the real backend`, async ({ page, request, liveApi }) => {
    await page.setViewportSize({ width: 390, height: 844 });
    const exercises = await (await request.get(`${liveApi}/api/exercises`)).json();
    const member = exercises.find((item) => item.measurementType === "repetitions" && !item.equipment);
    const newcomer = await (await request.post(`${liveApi}/api/exercises`, { data: { baseName: "Checkbox regression", measurementType: "repetitions", equipment: null, allowBodyweight: true } })).json();
    const rotation = await (await request.post(`${liveApi}/api/rotations`, { data: { name: "Regression rotation" } })).json();
    await request.put(`${liveApi}/api/rotations/${rotation.id}/members`, { data: { exerciseIds: [member.id] } });
    await request.post(`${liveApi}/api/rotations/${rotation.id}/activate`, { data: {} });
    const { today } = await (await request.get(`${liveApi}/api/config`)).json();
    const offset = new Intl.DateTimeFormat("en", { timeZone: "Europe/Warsaw", timeZoneName: "shortOffset" })
      .formatToParts(new Date(`${today}T12:00:00Z`)).find((part) => part.type === "timeZoneName").value.replace("GMT", "").replace(/(\d)$/, "0$1") + ":00";
    await page.clock.setFixedTime(new Date(`${today}T08:00:00${offset}`));
    const missingChoice = await request.post(`${liveApi}/api/days/${today}/exercises/${newcomer.id}/sets`, { data: { repetitions: 8, resistanceKind: "bodyweight" } });
    expect(missingChoice.ok()).toBe(false);
    expect(await missingChoice.text()).toContain("Choose Add to rotation");
    await page.route("**/api/**", async (route) => {
      const url = new URL(route.request().url());
      const headers = { ...route.request().headers() };
    delete headers.origin;
    delete headers["sec-fetch-site"];
    await route.fulfill({ response: await route.fetch({ url: `${liveApi}${url.pathname}${url.search}`, headers }) });
    });
    await page.goto("/");
    await page.getByRole("button", { name: "Add to day", exact: true }).click();
    await page.getByRole("menuitem", { name: /Add exercise/ }).click();
    await expect(page.getByText("Up next", { exact: true })).toBeVisible();
    const upNext = page.locator(".rotation-result.due");
    const widths = await upNext.evaluate((button) => [button.parentElement.getBoundingClientRect().width, button.getBoundingClientRect().width]);
    expect(Math.abs(widths[0] - widths[1])).toBeLessThanOrEqual(1);
    await page.getByRole("button", { name: "Go to exercise library", exact: true }).click();
    await page.getByPlaceholder("Search exercises", { exact: true }).fill("Checkbox regression");
    await page.getByRole("button", { name: /Checkbox regression/ }).click();
    await page.getByRole("button", { name: choice, exact: true }).click();
    const card = page.locator(".exercise-card").filter({ hasText: newcomer.name });
    await expect(card.getByText("No sets recorded")).toBeVisible();
    await expect(page.getByRole("checkbox", { name: "Save set" })).toHaveCount(0);
    await page.reload();
    await expect(card.getByRole("button", { name: "Add set" })).toBeVisible();
    await expect(page.getByRole("checkbox", { name: "Save set" })).toHaveCount(0);
    expect(await page.evaluate(() => document.activeElement?.matches("input, textarea"))).toBe(false);
    await page.clock.setFixedTime(new Date(`${today}T16:21:00${offset}`));
    await card.getByRole("button", { name: "Add set" }).click();
    await expect(card.getByRole("button", { name: "Time", exact: true })).toHaveText("16:21");
    const planned = await (await request.get(`${liveApi}/api/days/${today}`)).json();
    expect(planned.sections.find((section) => section.exercise.id === newcomer.id).sets).toHaveLength(0);
    const draft = card.locator(".set-swipe-content").filter({ has: page.locator(".set-draft") });
    const box = await draft.boundingBox();
    await page.mouse.move(box.x + box.width - 3, box.y + 3);
    await page.mouse.down();
    await page.mouse.move(box.x + box.width - 93, box.y + 3, { steps: 8 });
    await page.mouse.up();
    await card.getByRole("button", { name: "Delete", exact: true }).click();
    await expect(card.getByRole("button", { name: "Add set" })).toBeVisible();
    await card.getByRole("button", { name: "Add set" }).click();
    await page.getByLabel("Reps", { exact: true }).fill("8");
    await page.getByRole("checkbox", { name: "Save set", exact: true }).click();
    await expect(page.getByRole("checkbox", { name: "Saved set 1; uncheck to edit" })).toBeChecked();
    await expect(page.getByRole("alert")).toHaveCount(0);
    const day = await (await request.get(`${liveApi}/api/days/${today}`)).json();
    expect(day.sections.find((section) => section.exercise.id === newcomer.id).sets).toHaveLength(1);
    const rotations = await (await request.get(`${liveApi}/api/rotations`)).json();
    expect(rotations[0].members.some((item) => item.exercise.id === newcomer.id)).toBe(choice === "Add to rotation");
  });
}

liveTest("a selected exercise survives refresh and is removed using its trash button", async ({ page, request, liveApi }) => {
  const { today } = await (await request.get(`${liveApi}/api/config`)).json();
  const yesterday = new Date(Date.parse(today) - 86400000).toISOString().slice(0, 10);
  const exercises = await (await request.get(`${liveApi}/api/exercises`)).json();
  const exercise = exercises.find((item) => item.name === "Push-ups");
  for (const [time, repetitions] of [["12:00", 12], ["13:00", 8]]) {
    const result = await request.post(`${liveApi}/api/days/${yesterday}/exercises/${exercise.id}/sets`, {
      data: { time, repetitions, resistanceKind: "bodyweight" },
    });
    expect(result.ok()).toBe(true);
  }
  await page.setViewportSize({ width: 393, height: 844 });
  await page.route("**/api/**", async (route) => {
    const url = new URL(route.request().url());
    const headers = { ...route.request().headers() };
    delete headers.origin;
    delete headers["sec-fetch-site"];
    await route.fulfill({ response: await route.fetch({ url: `${liveApi}${url.pathname}${url.search}`, headers }) });
  });
  await page.goto("/");

  await page.getByRole("button", { name: "Add to day", exact: true }).click();
  await page.getByRole("menuitem", { name: /Add exercise/ }).click();
  await page.getByRole("button", { name: /Push-ups/ }).first().click();
  await expect(page.locator(".exercise-card.pending-card")).toBeVisible();
  await expect(page.getByRole("checkbox", { name: "Save set", exact: true })).toHaveCount(0);

  await page.reload();
  const card = page.locator(".exercise-card.pending-card");
  await expect(card.getByText(/Last session · .* · 20 reps total · Last set: 8 reps, BW/)).toBeVisible();
  await expect(card.getByRole("button", { name: "Add set", exact: true })).toBeVisible();
  const box = await card.locator(".exercise-card-header").boundingBox();
  const x = box.x + box.width - 5;
  const y = box.y + 7;
  await page.mouse.move(x, y);
  await page.mouse.down();
  await page.mouse.move(x - 260, y, { steps: 8 });
  await page.mouse.up();
  await expect(card).toHaveCount(1);
  await expect(page.getByRole("button", { name: "Delete", exact: true })).toHaveCount(0);
  await card.getByRole("button", { name: "Remove Push-ups from this day" }).click();
  await expect(card).toHaveCount(0);
  await page.reload();
  await expect(page.getByText("No activity recorded")).toBeVisible();
  expect((await (await request.get(`${liveApi}/api/days/${yesterday}`)).json()).sections[0].sets).toHaveLength(2);
});

liveTest("skip promotes Up next in daily and workout pickers while skipped exercises stay selectable", async ({ page, request, liveApi }) => {
  const exercises = await (await request.get(`${liveApi}/api/exercises`)).json();
  const members = exercises.filter((item) => item.measurementType === "repetitions").slice(0, 3);
  const rotation = await (await request.post(`${liveApi}/api/rotations`, { data: { name: "Skip flow" } })).json();
  await request.put(`${liveApi}/api/rotations/${rotation.id}/members`, { data: { exerciseIds: members.map((item) => item.id) } });
  await request.post(`${liveApi}/api/rotations/${rotation.id}/activate`, { data: {} });
  const { today } = await (await request.get(`${liveApi}/api/config`)).json();
  await page.route("**/api/**", async (route) => {
    const url = new URL(route.request().url());
    const headers = { ...route.request().headers() };
    delete headers.origin;
    delete headers["sec-fetch-site"];
    await route.fulfill({ response: await route.fetch({ url: `${liveApi}${url.pathname}${url.search}`, headers }) });
  });
  await page.goto("/");
  await page.getByRole("button", { name: "Add to day", exact: true }).click();
  await page.getByRole("menuitem", { name: /Add exercise/ }).click();
  const picker = page.getByRole("dialog").last();
  await expect(picker.locator(".rotation-result")).toHaveCount(members.length);
  const initialOrder = await picker.locator(".rotation-result strong").allTextContents();
  await picker.getByRole("button", { name: "Skip", exact: true }).click();
  await expect(picker.getByRole("spinbutton", { name: "Skip for days" })).toHaveValue("1");
  await picker.getByRole("spinbutton", { name: "Skip for days" }).fill("2");
  await picker.getByRole("button", { name: "Save skip", exact: true }).click();
  await expect(picker.getByText(/Eligible again/).first()).toBeVisible();
  let ordered;
  await expect.poll(async () => {
    ordered = await (await request.get(`${liveApi}/api/rotations?day=${today}`)).json();
    return ordered[0].members.some((member) => member.skippedUntil);
  }).toBe(true);
  const skippedId = ordered[0].members.find((member) => member.skippedUntil).exercise.id;
  const skippedName = members.find((item) => item.id === skippedId).name;
  const promotedName = initialOrder.find((name) => name !== skippedName);
  await expect(picker.locator(".rotation-result.due strong")).toHaveText(promotedName);
  const dailyOrder = await picker.locator(".rotation-result strong").allTextContents();
  expect(dailyOrder[0]).toBe(promotedName);
  await picker.getByRole("searchbox", { name: /Search exercises in/ }).fill(skippedName);
  await expect(picker.locator(".rotation-result strong")).toHaveText(skippedName);
  await picker.getByRole("searchbox", { name: /Search exercises in/ }).fill("");
  await expect(picker.locator(".rotation-result strong").first()).toHaveText(promotedName);
  const skippedRow = picker.locator(".rotation-result").filter({ has: page.locator("strong", { hasText: new RegExp(`^${skippedName}$`) }) });
  await expect(skippedRow).toContainText("Eligible again");
  await expect(skippedRow).toBeEnabled();
  await skippedRow.click();
  await expect.poll(async () => {
    const data = await (await request.get(`${liveApi}/api/days/${today}`)).json();
    return data.sections.some((section) => section.exercise.name === skippedName);
  }).toBe(true);

  await page.getByRole("button", { name: "Add to day", exact: true }).click();
  await page.getByRole("menuitem", { name: /Add exercise/ }).click();
  const secondDailyPicker = page.getByRole("dialog").last();
  await expect(secondDailyPicker.locator(".rotation-result")).toHaveCount(members.length);
  await secondDailyPicker.getByText(promotedName, { exact: true }).click();
  await expect.poll(async () => {
    const data = await (await request.get(`${liveApi}/api/days/${today}`)).json();
    return data.sections.some((section) => section.exercise.name === promotedName);
  }).toBe(true);

  await page.getByRole("button", { name: "Add to day", exact: true }).click();
  await page.getByRole("menuitem", { name: /Start workout/ }).click();
  await expect(page.getByText("Workout in progress", { exact: true })).toBeVisible();
  await page.getByRole("button", { name: "Add exercise", exact: true }).click();
  const workoutPicker = page.getByRole("dialog").last();
  const currentNext = workoutPicker.locator(".rotation-result.due");
  await expect(currentNext).toHaveCount(1);
  const alreadyNextName = (await currentNext.locator("strong").textContent()).trim();
  const workoutOrder = await workoutPicker.locator(".rotation-result strong").allTextContents();
  expect(workoutOrder[0]).toBe(alreadyNextName);
  expect(alreadyNextName).not.toBe(skippedName);
  expect(alreadyNextName).not.toBe(promotedName);
  await expect(currentNext).toContainText("Up next");
  await workoutPicker.getByRole("button", { name: "Skip", exact: true }).click();
  await expect(workoutPicker.getByRole("spinbutton", { name: "Skip for days" })).toHaveValue("1");
  await workoutPicker.getByRole("button", { name: "Save skip", exact: true }).click();
  await expect(workoutPicker.getByText("No exercise is up next")).toBeVisible();
  const skippedWorkoutRow = workoutPicker.locator(".rotation-result").filter({ has: page.getByText(alreadyNextName, { exact: true }) });
  await expect(skippedWorkoutRow).toBeEnabled();
  await skippedWorkoutRow.click();
  await expect(page.getByRole("button", { name: "Add exercise", exact: true })).toBeVisible();
  await page.getByRole("button", { name: "Add exercise", exact: true }).click();
  const reopened = page.getByRole("dialog").last();
  const existingRow = reopened.locator(".rotation-result").filter({ has: page.getByText(alreadyNextName, { exact: true }) });
  await expect(existingRow).toBeDisabled();
});
