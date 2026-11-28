import type { Exercise, RotationMember } from "./types";

export function compareLastDone(
  left: { exercise: Exercise; lastDoneDate: string | null },
  right: { exercise: Exercise; lastDoneDate: string | null },
): number {
  return Number(left.lastDoneDate !== null) - Number(right.lastDoneDate !== null) ||
    (left.lastDoneDate ?? "").localeCompare(right.lastDoneDate ?? "") ||
    left.exercise.name.toLocaleLowerCase().localeCompare(right.exercise.name.toLocaleLowerCase());
}

export function rankRotationMembers(members: RotationMember[]): RotationMember[] {
  return [...members].sort(compareLastDone);
}
