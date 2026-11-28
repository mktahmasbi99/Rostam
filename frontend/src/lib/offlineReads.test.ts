import { beforeEach, describe, expect, it, vi } from "vitest";
import { readOfflineApi } from "./offlineReads";

const { getOfflineRecord } = vi.hoisted(() => ({ getOfflineRecord: vi.fn() }));
vi.mock("./offlineLedger", () => ({ getOfflineRecord }));

describe("offline rotation recommendations", () => {
  beforeEach(() => {
    vi.clearAllMocks();
    getOfflineRecord.mockImplementation(async (path: string) => {
      if (path === "/api/config") return { today: "2026-10-20" };
      if (path === "/api/rotations") return [{ id: 1, name: "Morning", active: true, members: [
        { exercise: { id: 1, name: "Older", recommendationPausedForever: false }, lastDoneDate: "2026-10-19", daysSinceLastDone: 1 },
        { exercise: { id: 2, name: "Never", recommendationPausedForever: false }, lastDoneDate: null, daysSinceLastDone: null },
        { exercise: { id: 3, name: "Workout history", recommendationPausedForever: false }, lastDoneDate: null, daysSinceLastDone: null },
      ] }];
      if (path === "/api/exercises/1/history") return [{ date: "2026-10-10", sets: [{}] }];
      if (path === "/api/exercises/2/history") return [];
      if (path === "/api/exercises/3/history") return [{ date: "2026-10-15", sets: [{ workoutExerciseId: 7 }] }];
      return undefined;
    });
  });

  it("rebuilds ranking from downloaded exercise history in an older snapshot", async () => {
    const rotations = await readOfflineApi("/api/rotations?status=active&day=2026-10-20") as Array<{ members: Array<{ exercise: { name: string }; lastDoneDate: string | null }> }>;
    expect(rotations[0].members.map((member) => member.exercise.name)).toEqual(["Never", "Older", "Workout history"]);
    expect(rotations[0].members[2].lastDoneDate).toBe("2026-10-15");
  });
});
