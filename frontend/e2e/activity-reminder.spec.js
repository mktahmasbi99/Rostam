import { expect, test } from "@playwright/test";
import { startLedgerFixture } from "./ledger-fixture.mjs";

let ledger;
test.use({ serviceWorkers: "block", hasTouch: true });
test.beforeAll(async () => { ledger = await startLedgerFixture(4188); });
test.afterAll(async () => { await ledger?.close(); });

test("opens a reminder activity and finishes its timer", async ({ page, request }) => {
  await page.setViewportSize({ width: 320, height: 780 });
  const activity = await (await request.post(`${ledger.origin}/api/activities`, { data: { name: "Reminder swim" } })).json();
  const startedAt = new Date(Date.now() - 30000).toISOString();
  const entry = await (await request.post(`${ledger.origin}/api/activities/${activity.id}/entries`, { data: { startedAt } })).json();
  await page.route("**/api/activity-reminder", (route) => route.fulfill({ json: { cutoffDate: entry.date, entries: [entry] } }));

  await page.goto(ledger.origin);
  await page.getByRole("button", { name: "Reminder swim", exact: true }).click();
  await expect(page.locator(`#activity-entry-${entry.id}`)).toBeVisible();
  await page.getByRole("button", { name: "Stop Reminder swim" }).click();
  const dialog = page.getByRole("dialog", { name: "Finish Reminder swim" });
  await expect(dialog).toBeVisible();
  const endTime = dialog.locator('.time-wheel-trigger[aria-label="End time"]');
  await endTime.tap();
  await expect(dialog.getByRole("spinbutton", { name: "Hour" })).toBeVisible();
  await expect(dialog.getByRole("spinbutton", { name: "Minute" })).toBeVisible();
  await expect(dialog.getByRole("spinbutton", { name: "Second" })).toBeVisible();
  expect(await dialog.evaluate((element) => element.scrollWidth <= element.clientWidth)).toBe(true);
  await dialog.locator(".time-wheel-actions").getByRole("button", { name: "Cancel" }).tap();
  await endTime.tap();
  await dialog.getByRole("spinbutton", { name: "Second" }).focus();
  await page.keyboard.press("ArrowUp");
  await dialog.getByRole("button", { name: "Set time" }).tap();
  await page.getByRole("button", { name: "Save session" }).click();
  await expect(page.getByRole("button", { name: "Stop Reminder swim" })).toHaveCount(0);
});
