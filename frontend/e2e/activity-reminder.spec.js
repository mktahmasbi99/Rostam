import { expect, test } from "@playwright/test";
import { startLedgerFixture } from "./ledger-fixture.mjs";

let ledger;
test.use({ serviceWorkers: "block" });
test.beforeAll(async () => { ledger = await startLedgerFixture(4188); });
test.afterAll(async () => { await ledger?.close(); });

test("opens a reminder activity and finishes its timer", async ({ page, request }) => {
  const activity = await (await request.post(`${ledger.origin}/api/activities`, { data: { name: "Reminder swim" } })).json();
  const startedAt = new Date(Date.now() - 30000).toISOString();
  const entry = await (await request.post(`${ledger.origin}/api/activities/${activity.id}/entries`, { data: { startedAt } })).json();
  await page.route("**/api/activity-reminder", (route) => route.fulfill({ json: { cutoffDate: entry.date, entries: [entry] } }));

  await page.goto(ledger.origin);
  await page.getByRole("button", { name: "Reminder swim", exact: true }).click();
  await expect(page.locator(`#activity-entry-${entry.id}`)).toBeVisible();
  await page.getByRole("button", { name: "Stop Reminder swim" }).click();
  await expect(page.getByRole("dialog", { name: "Finish Reminder swim" })).toBeVisible();
  await page.getByRole("button", { name: "Save session" }).click();
  await expect(page.getByRole("button", { name: "Stop Reminder swim" })).toHaveCount(0);
});
