import { beforeEach, describe, expect, it, vi } from "vitest";
import { api } from "./api";
import { getServerReachability, getWriteOutcomeUncertain, reportServerReachability } from "./connectivity";

describe("API connectivity contract", () => {
  beforeEach(() => {
    vi.stubGlobal("fetch", vi.fn());
  });

  it("blocks mutations until a server response confirms reachability", async () => {
    expect(getServerReachability()).toBe("unknown");
    await expect(api.updateDailyNote("2026-10-25", "note")).rejects.toThrow(/not yet been confirmed/i);
    expect(fetch).not.toHaveBeenCalled();
  });

  it("treats validation responses as reachable server errors", async () => {
    reportServerReachability("reachable");
    vi.mocked(fetch).mockResolvedValueOnce(new Response(JSON.stringify({ detail: "Invalid note" }), { status: 422 }));
    await expect(api.updateDailyNote("2026-10-25", "note")).rejects.toThrow("Invalid note");
    expect(getServerReachability()).toBe("reachable");
    expect(getWriteOutcomeUncertain()).toBe(false);
  });

  it("uses a successful config response to recover and ignores older connection failures", async () => {
    let fail!: (error: Error) => void;
    vi.mocked(fetch).mockImplementationOnce(() => new Promise<Response>((_, reject) => { fail = reject; }));
    const oldRead = api.activityReminder();
    reportServerReachability("disconnected");

    vi.mocked(fetch).mockResolvedValueOnce(Response.json([]));
    await api.activities();
    expect(getServerReachability()).toBe("disconnected");

    vi.mocked(fetch).mockResolvedValueOnce(Response.json({ detail: "Unauthorized" }, { status: 401 }));
    await expect(api.config()).rejects.toThrow("Unauthorized");
    expect(getServerReachability()).toBe("disconnected");

    vi.mocked(fetch).mockResolvedValueOnce(Response.json({ today: "2026-10-25" }));
    await api.config();
    expect(getServerReachability()).toBe("reachable");

    fail(new TypeError("Failed to fetch"));
    await expect(oldRead).rejects.toThrow(/could not reach Rostam/i);
    expect(getServerReachability()).toBe("reachable");
  });

  it("ignores an older config response after the browser goes offline", async () => {
    let respond!: (response: Response) => void;
    vi.mocked(fetch).mockImplementationOnce(() => new Promise<Response>((resolve) => { respond = resolve; }));
    const oldCheck = api.config();
    reportServerReachability("disconnected");
    respond(Response.json({ today: "2026-10-25" }));
    await oldCheck;
    expect(getServerReachability()).toBe("disconnected");
  });

  it("locks further mutations after an interrupted write until the app reloads", async () => {
    reportServerReachability("reachable");
    vi.mocked(fetch).mockRejectedValueOnce(new TypeError("Failed to fetch"));
    await expect(api.updateDailyNote("2026-10-25", "note")).rejects.toThrow(/may have reached Rostam/i);
    expect(getServerReachability()).toBe("disconnected");
    expect(getWriteOutcomeUncertain()).toBe(true);
    await expect(api.updateDailyNote("2026-10-25", "retry")).rejects.toThrow(/reload Rostam to reconcile/i);
    expect(fetch).toHaveBeenCalledTimes(1);
  });
});

it("locks writes after an ambiguous server error", async () => {
  reportServerReachability("reachable");
  vi.stubGlobal("fetch", vi.fn().mockResolvedValue(new Response("Gateway timeout", { status: 504 })));
  await expect(api.updateDailyNote("2026-10-25", "note")).rejects.toThrow(/uncertain/i);
  expect(getWriteOutcomeUncertain()).toBe(true);
});
