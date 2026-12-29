import { render, screen, waitFor, within } from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import { afterEach, beforeEach, expect, it, vi } from "vitest";
import { api } from "../lib/api";
import type { SupplementCard, SupplementHistory } from "../lib/types";
import { SupplementLibrary, Supplements } from "./Supplements";

vi.mock("../lib/api", () => ({
  api: { supplements: vi.fn(), supplement: vi.fn(), uploadSupplementPhoto: vi.fn(), deleteSupplementPhoto: vi.fn() },
}));

const card: SupplementCard = {
  id: 1, name: "Magnesium", brand: "", unit: "capsules", amountPerUnit: "100",
  amountUnit: "mg", dailyTarget: "1", intervalDays: 1, startDate: "2026-11-17",
  rating: null, archived: false, photoRevision: null, quantity: "0", amount: "0", note: null, due: true,
};
const context = { day: "2026-11-17", today: "2026-11-17", timezone: "Europe/Warsaw", onChanged: vi.fn() };
const history = (product: SupplementCard) => ({ product, days: [], notes: [], chart: [], stock: null }) as unknown as SupplementHistory;

beforeEach(() => {
  vi.clearAllMocks();
  vi.stubGlobal("URL", Object.assign(class extends URL {}, {
    createObjectURL: vi.fn(() => "blob:preview"), revokeObjectURL: vi.fn(),
  }));
  vi.mocked(api.supplement).mockResolvedValue(history(card));
});
afterEach(() => vi.unstubAllGlobals());

it("previews, cancels and retries a photo without losing the saved image", async () => {
  const user = userEvent.setup();
  render(<Supplements cards={[card]} {...context} />);
  expect(screen.queryByRole("img")).not.toBeInTheDocument();
  await user.click(screen.getByRole("button", { name: "View Magnesium details" }));
  await user.click(await screen.findByRole("button", { name: "Add photo" }));
  const editor = screen.getByRole("dialog", { name: "Supplement photo" });
  expect(within(editor).getByText("No photo saved.")).toBeInTheDocument();
  const input = editor.querySelectorAll<HTMLInputElement>('input[type="file"]')[1];
  const file = new File(["image"], "bottle.png", { type: "image/png" });
  await user.upload(input, file);
  expect(within(editor).getByRole("img", { name: "Photo preview" })).toBeInTheDocument();
  await user.click(within(editor).getByRole("button", { name: "Cancel preview" }));
  expect(within(editor).getByText("No photo saved.")).toBeInTheDocument();
  await user.upload(input, file);
  vi.mocked(api.uploadSupplementPhoto).mockRejectedValueOnce(new Error("Upload failed"))
    .mockResolvedValueOnce({ ...card, photoRevision: "new" });
  await user.click(within(editor).getByRole("button", { name: "Save photo" }));
  expect(await within(editor).findByRole("alert")).toHaveTextContent("Upload failed");
  expect(within(editor).getByRole("img", { name: "Photo preview" })).toBeInTheDocument();
  await user.click(within(editor).getByRole("button", { name: "Save photo" }));
  await waitFor(() => expect(editor).not.toBeInTheDocument());
  expect(context.onChanged).toHaveBeenCalled();
});

it("shows saved photos in the library and details and confirms removal", async () => {
  const user = userEvent.setup();
  const product = { ...card, photoRevision: "old" };
  vi.mocked(api.supplements).mockResolvedValue([product]);
  vi.mocked(api.supplement).mockResolvedValue(history(product));
  vi.mocked(api.deleteSupplementPhoto).mockResolvedValue(undefined);
  render(<SupplementLibrary {...context} onClose={vi.fn()} />);
  await user.click(await screen.findByRole("button", { name: /Magnesium/ }));
  expect(await screen.findByRole("img", { name: "Magnesium bottle" })).toHaveAttribute("src", expect.stringContaining("revision=old"));
  await user.click(screen.getByRole("button", { name: "Manage photo" }));
  await user.click(screen.getByRole("button", { name: "Remove photo" }));
  const confirm = screen.getByRole("dialog", { name: "Remove photo?" });
  await user.click(within(confirm).getByRole("button", { name: "Cancel" }));
  expect(api.deleteSupplementPhoto).not.toHaveBeenCalled();
  await user.click(screen.getByRole("button", { name: "Remove photo" }));
  await user.click(within(screen.getByRole("dialog", { name: "Remove photo?" })).getByRole("button", { name: "Remove photo" }));
  await waitFor(() => expect(api.deleteSupplementPhoto).toHaveBeenCalledWith(1));
});
