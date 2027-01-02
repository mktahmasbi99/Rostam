import { describe, expect, it } from "vitest";
import type { Exercise, RotationMember } from "./types";
import { projectRotationMembers } from "./recommendationOrder";

const member = (id: number, skippedUntil: string | null = null): RotationMember => ({
  exercise: { id, name: `Exercise ${id}` } as Exercise,
  lastDoneDate: null,
  daysSinceLastDone: null,
  skippedUntil,
});

describe("projectRotationMembers", () => {
  it("moves a one-day skip to the second projected slot", () => {
    expect(projectRotationMembers([member(1, "2026-09-18"), member(2), member(3)], "2026-09-17").map(({ exercise }) => exercise.id)).toEqual([2, 1, 3]);
  });

  it("projects a five-day skip after five available slots", () => {
    const members = [member(1, "2026-09-22"), ...[2, 3, 4, 5, 6].map((id) => member(id))];
    expect(projectRotationMembers(members, "2026-09-17").map(({ exercise }) => exercise.id)).toEqual([2, 3, 4, 5, 6, 1]);
  });

  it("puts a long skip last in a short rotation and keeps its eligibility date", () => {
    const longSkip = member(1, "2026-10-01");
    const ordered = projectRotationMembers([longSkip, member(2), member(3)], "2026-09-17");
    expect(ordered.map(({ exercise }) => exercise.id)).toEqual([2, 3, 1]);
    expect(ordered[2].skippedUntil).toBe("2026-10-01");
  });

  it("orders overlapping skips by the first calendar day each becomes eligible", () => {
    const members = [member(1, "2026-09-20"), member(2, "2026-09-19"), member(3)];
    expect(projectRotationMembers(members, "2026-09-17").map(({ exercise }) => exercise.id)).toEqual([3, 2, 1]);
  });

  it("returns to normal ranking on the eligibility date, including an all-skipped rotation", () => {
    const members = [member(1, "2026-09-19"), member(2, "2026-09-18")];
    expect(projectRotationMembers(members, "2026-09-17").map(({ exercise }) => exercise.id)).toEqual([2, 1]);
    expect(projectRotationMembers(members, "2026-09-18").map(({ exercise }) => exercise.id)).toEqual([2, 1]);
  });

  it("keeps skipped exercises manually ordered and moves paused or added rows after the sequence", () => {
    const paused = { ...member(4), paused: true };
    expect(projectRotationMembers([member(1, "2026-09-19"), member(2), paused], "2026-09-17", [2]).map(({ exercise }) => exercise.id)).toEqual([1, 2, 4]);
  });
});
