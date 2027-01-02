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

export function projectRotationMembers(members: RotationMember[], day: string, presentIds: number[] = []): RotationMember[] {
  const ranked = rankRotationMembers(members);
  const sequence: RotationMember[] = [];
  const remaining = ranked.filter((member) => !member.paused && !presentIds.includes(member.exercise.id));
  const projectedDay = new Date(`${day}T00:00:00Z`);

  while (remaining.length) {
    const date = projectedDay.toISOString().slice(0, 10);
    const index = remaining.findIndex((member) => !member.skippedUntil || member.skippedUntil <= date);
    if (index >= 0) sequence.push(...remaining.splice(index, 1));
    projectedDay.setUTCDate(projectedDay.getUTCDate() + 1);
  }

  return [...sequence, ...ranked.filter((member) => member.paused || presentIds.includes(member.exercise.id))];
}
