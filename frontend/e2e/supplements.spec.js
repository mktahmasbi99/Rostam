import { devices, expect, test } from "@playwright/test";
import sharp from "sharp";
import { startLedgerFixture } from "./ledger-fixture.mjs";

let ledger;
test.use({ ...devices["iPhone 14 Pro"], browserName: "chromium", serviceWorkers: "block" });
test.beforeAll(async () => { ledger = await startLedgerFixture(4188); });
test.afterAll(async () => { await ledger?.close(); });

test("replace and remove a bottle photo across the library, details and daily cards", async ({ page, request }) => {
  const { today } = await (await request.get(`${ledger.origin}/api/config`)).json();
  const created = await request.post(`${ledger.origin}/api/supplements`, { data: {
    name: "Bottle test", unit: "capsules", amountPerUnit: "100", amountUnit: "mg", startDate: today,
  } });
  expect(created.ok()).toBe(true);
  const image = async (color) => ({
    name: "bottle.png", mimeType: "image/png",
    buffer: await sharp({ create: { width: 120, height: 200, channels: 3, background: color } }).png().toBuffer(),
  });
  await page.goto(ledger.origin);
  const cards = page.getByRole("region", { name: "Supplements" });
  await cards.getByRole("button", { name: "View Bottle test details" }).click();
  const details = page.getByRole("dialog", { name: "Bottle test", exact: true });
  await details.getByRole("button", { name: "Add photo" }).click();
  const editor = page.getByRole("dialog", { name: "Supplement photo" });
  const gallery = editor.locator('input[type="file"]').nth(1);
  await gallery.setInputFiles(await image("red"));
  await expect(editor.getByRole("img", { name: "Photo preview" })).toBeVisible();
  await editor.getByRole("button", { name: "Cancel preview" }).click();
  await gallery.setInputFiles(await image("red"));
  await editor.getByRole("button", { name: "Save photo" }).click();
  await expect(details.getByRole("img", { name: "Bottle test bottle" })).toBeVisible();
  const firstSrc = await details.getByRole("img", { name: "Bottle test bottle" }).getAttribute("src");
  await details.getByRole("button", { name: "Manage photo" }).click();
  await gallery.setInputFiles(await image("blue"));
  await editor.getByRole("button", { name: "Save photo" }).click();
  await expect(details.getByRole("img", { name: "Bottle test bottle" })).not.toHaveAttribute("src", firstSrc);
  await details.getByRole("button", { name: "Close Bottle test" }).click();
  await expect(cards.locator(".supplement-photo-thumb")).toBeVisible();
  await page.getByRole("button", { name: "Add to day" }).click();
  await page.getByRole("menuitem", { name: "Supplement", exact: true }).click();
  const library = page.getByRole("dialog", { name: "Supplement library" });
  await expect(library.locator(".supplement-photo-thumb")).toBeVisible();
  await library.getByRole("button", { name: /Bottle test/ }).click();
  await details.getByRole("button", { name: "Manage photo" }).click();
  await editor.getByRole("button", { name: "Remove photo" }).click();
  await page.getByRole("dialog", { name: "Remove photo?" }).getByRole("button", { name: "Remove photo", exact: true }).click();
  await expect(details.getByRole("button", { name: "Add photo" })).toBeVisible();
  await details.getByRole("button", { name: "Close Bottle test" }).click();
  await expect(library.locator(".supplement-photo-thumb")).toHaveCount(0);
  await library.getByRole("button", { name: "Close Supplement library" }).click();
  await expect(cards.locator(".supplement-photo-thumb")).toHaveCount(0);
  await cards.getByRole("button", { name: "Log Bottle test intake" }).click();
  await expect(page.getByRole("dialog", { name: "Log Bottle test intake" })).toBeVisible();
  const { id } = await created.json();
  await request.delete(`${ledger.origin}/api/supplements/${id}`, { data: { confirmation: "DELETE" } });
});

test("create, log, note, and review a supplement at iPhone size", async ({ page, request }) => {
  const { today } = await (await request.get(`${ledger.origin}/api/config`)).json();
  await page.goto(ledger.origin);
  await expect(page.getByRole("button", { name: "Supplement library", exact: true })).toHaveCount(0);
  await page.getByRole("button", { name: "Add to day" }).click();
  await page.getByRole("menuitem", { name: "Supplement", exact: true }).click();
  await page.getByRole("button", { name: "Add supplement" }).click();
  const form = page.getByRole("dialog", { name: "New supplement" });
  await form.getByLabel("Name", { exact: true }).fill("Magnesium powder");
  await form.getByLabel("Brand").fill("Example");
  await expect(form.getByLabel("Form", { exact: true })).toHaveCount(0);
  await expect(form.getByLabel("Rating")).toHaveCount(0);
  const unit = form.getByLabel("Intake unit", { exact: true });
  const fields = form.locator("input");
  const fieldCount = await fields.count();
  await unit.selectOption({ label: "Other" });
  await expect(unit).toHaveValue("units");
  await expect(fields).toHaveCount(fieldCount);
  await unit.selectOption({ label: "Scoops" });
  await form.getByLabel("Amount per unit").fill("300");
  await form.getByLabel("Measurement unit").fill("mg");
  const target = form.getByLabel("Daily target (optional)", { exact: true });
  await expect(target).toHaveAttribute("placeholder", "Enter number of units");
  await target.fill("0.5");
  await form.getByRole("button", { name: "Save product" }).click();

  const library = page.getByRole("dialog", { name: "Supplement library" });
  await expect(library.getByRole("button", { name: /Magnesium powder/ })).toBeVisible();
  await library.getByRole("button", { name: "Close Supplement library" }).click();
  const cards = page.getByRole("region", { name: "Supplements" });
  await expect(cards.getByText("Due", { exact: true })).toBeVisible();
  await expect(cards.getByRole("button", { name: "Delete supplement" })).toHaveCount(0);
  await cards.getByRole("button", { name: "Log Magnesium powder intake" }).click();
  const intake = page.getByRole("dialog", { name: "Log Magnesium powder intake" });
  await expect(intake.getByRole("button", { name: "Time", exact: true })).toHaveText(/\d{2}:\d{2}/);
  await expect(intake.locator('input[type="datetime-local"], input[type="date"]')).toHaveCount(0);
  await intake.getByLabel("Quantity (scoops)").fill("0.5");
  await intake.getByRole("button", { name: "Save intake" }).click();
  await expect(cards.getByText("0.5 / 0.5 scoops")).toBeVisible();
  await expect(cards.getByText("Due", { exact: true })).toHaveCount(0);

  const emptyNote = cards.getByRole("button", { name: "Open Magnesium powder note", exact: true });
  await expect(emptyNote.locator("svg.lucide-file")).toBeVisible();
  await expect(emptyNote).not.toHaveClass(/journal-active/);
  await emptyNote.click();
  const note = page.getByRole("dialog", { name: "Magnesium powder note" });
  await note.getByLabel("Note", { exact: true }).fill("Mixed in water.");
  await note.getByRole("button", { name: "Save note" }).click();
  const savedNote = cards.getByRole("button", { name: "Open Magnesium powder note (saved)" });
  await expect(savedNote.locator("svg.lucide-file-text")).toBeVisible();
  await expect(savedNote).toHaveClass("journal-active");

  await cards.getByRole("article").click();
  const detail = page.getByRole("dialog", { name: "Magnesium powder", exact: true });
  await expect(detail.getByRole("region", { name: "Intake history" }).getByText("0.5 scoops · 150 mg").first()).toBeVisible();
  await expect(detail.getByRole("list", { name: "Recorded intake over 7 days" }).getByRole("listitem")).toHaveCount(7);
  await detail.getByRole("button", { name: "30 days" }).click();
  await expect(detail.getByRole("list", { name: "Recorded intake over 30 days" }).getByRole("listitem")).toHaveCount(30);
  await expect(detail.getByRole("listitem", { name: `${today}: 150 mg` })).toBeAttached();
  expect(await detail.locator(".modal-content").evaluate((element) => element.scrollWidth <= element.clientWidth)).toBe(true);

  await expect(detail.getByText("Rating · Unrated")).toBeVisible();
  await detail.getByRole("button", { name: "Edit rating" }).click();
  const rating = page.getByRole("dialog", { name: "Supplement rating" });
  await rating.getByRole("combobox", { name: "Rating", exact: true }).selectOption("4");
  await rating.getByRole("button", { name: "Save rating" }).click();
  await expect(detail.getByText("Rating · 4 / 5 stars")).toBeVisible();

  const notebookButton = detail.getByRole("button", { name: "Open supplement notebook" });
  await expect(notebookButton.locator("svg.lucide-notebook-pen")).toBeVisible();
  await notebookButton.click();
  const notebook = page.getByRole("dialog", { name: "Magnesium powder notebook" });
  await expect(notebook.getByText("Mixed in water.")).toBeVisible();
  const yesterday = new Date(Date.parse(today) - 86400000).toISOString().slice(0, 10);
  await notebook.getByLabel("Note date").fill(yesterday);
  await notebook.getByRole("button", { name: "Open note" }).click();
  await note.getByLabel("Note", { exact: true }).fill("Opened the package.");
  await note.getByRole("button", { name: "Save note" }).click();
  await expect(notebook.getByRole("article").first()).toContainText("Mixed in water.");
  await expect(notebook.getByRole("article").last()).toContainText("Opened the package.");
  await notebook.getByRole("button", { name: "Close Magnesium powder notebook" }).click();

  await detail.getByRole("button", { name: "Track stock" }).click();
  const stock = page.getByRole("dialog", { name: "Track stock" });
  await stock.getByLabel("Starting balance (scoops)").fill("0");
  await stock.getByRole("button", { name: "Save balance" }).click();
  await expect(detail.getByText("0 scoops remaining")).toBeVisible();
  await detail.getByRole("button", { name: "Log intake" }).click();
  await intake.getByLabel("Quantity (scoops)").fill("0.25");
  await intake.getByRole("button", { name: "Save intake" }).click();
  await expect(detail.getByText("-0.25 scoops remaining")).toBeVisible();
  await expect(detail.getByText("Negative balance. Reconcile stock.")).toBeVisible();

  await detail.getByRole("button", { name: "Close Magnesium powder", exact: true }).click();
  await savedNote.click();
  await note.getByRole("button", { name: "Delete note", exact: true }).click();
  const confirmDelete = page.getByRole("dialog", { name: "Delete note?", exact: true });
  await expect(confirmDelete).toBeVisible();
  await confirmDelete.getByRole("button", { name: "Cancel", exact: true }).click();
  await expect(note.getByRole("textbox", { name: "Note", exact: true })).toHaveValue("Mixed in water.");
  await note.getByRole("button", { name: "Delete note", exact: true }).click();
  await confirmDelete.getByRole("button", { name: "Delete note", exact: true }).click();
  await expect(note).toBeHidden();
  await expect(emptyNote.locator("svg.lucide-file")).toBeVisible();

  await cards.getByRole("button", { name: "View Magnesium powder details" }).click();
  await expect(detail.getByRole("button", { name: "Delete supplement" })).toHaveCount(0);
  await expect(detail.getByRole("button", { name: "Archive supplement" })).toHaveCount(0);
  const pencil = detail.locator(".modal-header-actions").getByRole("button", { name: "Edit product" });
  await expect(pencil.locator("svg.lucide-pencil")).toBeVisible();
  await pencil.click();
  const editor = page.getByRole("dialog", { name: "Edit supplement" });
  const trash = editor.getByRole("button", { name: "Delete supplement" });
  await expect(trash.locator("svg.lucide-trash-2")).toBeVisible();
  await trash.click();
  const deletion = page.getByRole("dialog", { name: "Delete supplement?" });
  const confirm = deletion.getByRole("button", { name: "Delete supplement", exact: true });
  const typed = deletion.getByRole("textbox", { name: "Type DELETE to confirm" });
  await expect(confirm).toBeDisabled();
  await typed.fill("delete");
  await expect(confirm).toBeDisabled();
  await typed.fill("DELETE");
  await deletion.getByRole("button", { name: "Cancel", exact: true }).click();
  await expect(editor).toBeVisible();
  await trash.click();
  await expect(typed).toHaveValue("");
  await typed.fill("DELETE");
  await confirm.click();
  await expect(detail).toBeHidden();
  await expect(cards.getByRole("button", { name: "View Magnesium powder details" })).toHaveCount(0);
  expect(await (await request.get(`${ledger.origin}/api/supplements`)).json()).toEqual([]);
});

test("the time wheel logs intake on the card's day and edits keep the original day", async ({ page, request }) => {
  const { today } = await (await request.get(`${ledger.origin}/api/config`)).json();
  const yesterday = new Date(Date.parse(today) - 86400000).toISOString().slice(0, 10);
  const created = await request.post(`${ledger.origin}/api/supplements`, { data: {
    name: "Zinc", unit: "capsules", dailyTarget: "2", amountPerUnit: "20", amountUnit: "mg", startDate: yesterday,
  } });
  expect(created.ok()).toBe(true);
  await page.goto(ledger.origin);
  await page.getByRole("button", { name: "Previous day" }).click();
  await page.getByRole("button", { name: "Log Zinc intake" }).click();
  const intake = page.getByRole("dialog", { name: "Log Zinc intake" });
  await expect(intake.getByRole("button", { name: "Time", exact: true })).toHaveText("12:00");
  await setNextMinute(intake);
  await intake.getByRole("button", { name: "Save intake" }).click();
  await expect(page.getByText("1 / 2 capsules")).toBeVisible();

  await page.getByRole("button", { name: "Next day" }).click();
  await page.getByRole("article").filter({ hasText: "Zinc" }).click();
  await page.getByRole("button", { name: "Edit intake at 12:01" }).click();
  const edit = page.getByRole("dialog", { name: "Edit Zinc intake" });
  await setNextMinute(edit);
  await edit.getByRole("button", { name: "Save correction" }).click();
  await expect(page.getByRole("button", { name: "Edit intake at 12:02" })).toBeVisible();
  const past = await (await request.get(`${ledger.origin}/api/days/${yesterday}`)).json();
  const current = await (await request.get(`${ledger.origin}/api/days/${today}`)).json();
  expect(past.supplements.find((card) => card.name === "Zinc").quantity).toBe("1");
  expect(current.supplements.find((card) => card.name === "Zinc").quantity).toBe("0");
});

async function setNextMinute(dialog) {
  await dialog.getByRole("button", { name: "Time", exact: true }).click();
  await dialog.getByRole("spinbutton", { name: "Minute" }).press("ArrowUp");
  await dialog.getByRole("button", { name: "Set time" }).click();
}

test("stop and resume a brand without losing records or filling the break", async ({ page, request }) => {
  const { today } = await (await request.get(`${ledger.origin}/api/config`)).json();
  const shift = (days) => new Date(Date.parse(today) + days * 86400000).toISOString().slice(0, 10);
  const yesterday = shift(-1);
  const resumeDate = shift(2);
  const base = { name: "Whey", unit: "scoops", amountPerUnit: "30", amountUnit: "g",
    dailyTarget: "1", startDate: yesterday };
  const olymp = await (await request.post(`${ledger.origin}/api/supplements`, {
    data: { ...base, brand: "Olymp" },
  })).json();
  const optimum = await (await request.post(`${ledger.origin}/api/supplements`, {
    data: { ...base, brand: "Optimum Nutrition" },
  })).json();
  const path = `${ledger.origin}/api/supplements/${olymp.id}`;
  try {
    await page.goto(ledger.origin);
    const cards = page.getByRole("region", { name: "Supplements" });
    await cards.locator("article").filter({ hasText: "Olymp" }).getByRole("button", { name: "View Whey details" }).click();
    const detail = page.getByRole("dialog", { name: "Whey", exact: true });
    await detail.getByRole("button", { name: "Stop taking" }).click();
    let confirm = page.getByRole("dialog", { name: "Stop taking?" });
    await confirm.getByRole("button", { name: "Cancel" }).click();
    await expect(cards.locator("article").filter({ hasText: "Olymp" })).toBeVisible();
    await detail.getByRole("button", { name: "Stop taking" }).click();
    confirm = page.getByRole("dialog", { name: "Stop taking?" });
    await confirm.getByRole("button", { name: "Stop taking", exact: true }).click();
    await expect(detail.getByRole("button", { name: "Resume taking" })).toBeVisible();
    await detail.getByRole("button", { name: "Log intake" }).click();
    const intake = page.getByRole("dialog", { name: "Log Whey intake" });
    await intake.getByRole("button", { name: "Save intake" }).click();
    await detail.getByRole("button", { name: "Resume taking" }).click();
    const resume = page.getByRole("dialog", { name: "Resume taking" });
    await expect(resume.getByLabel("Resume date")).toHaveValue(today);
    await resume.getByLabel("Resume date").fill(resumeDate);
    await resume.getByRole("button", { name: "Resume taking", exact: true }).click();
    await detail.getByRole("button", { name: "Close Whey" }).click();
    await page.reload();
    await expect(cards.locator("article").filter({ hasText: "Olymp" })).toContainText("Outside schedule");
    await expect(cards.locator("article").filter({ hasText: "Optimum Nutrition" }).getByText("Due")).toBeVisible();
    const current = await (await request.get(`${ledger.origin}/api/days/${today}`)).json();
    expect(current.supplements.find((c) => c.id === olymp.id)).toMatchObject({ scheduled: false, due: false });
    const past = await (await request.get(`${ledger.origin}/api/days/${yesterday}`)).json();
    expect(past.supplements.find((c) => c.id === olymp.id)).toMatchObject({ scheduled: true, quantity: "0" });
  } finally {
    await request.delete(path, { data: { confirmation: "DELETE" } });
    await request.delete(`${ledger.origin}/api/supplements/${optimum.id}`, { data: { confirmation: "DELETE" } });
  }
});
