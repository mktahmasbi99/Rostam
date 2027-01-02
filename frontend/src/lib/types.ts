export type MeasurementType = "repetitions" | "duration" | "timed_repetitions";
export type ResistanceKind = "bodyweight" | "external";
export type Equipment =
  | "resistance_band"
  | "resistance_tube"
  | "dumbbell"
  | "barbell"
  | "kettlebell"
  | "cable"
  | "weight_machine"
  | "weighted_vest"
  | "weight_plate"
  | "ankle_weights"
  | "sandbag"
  | "other";

export interface Config {
  today: string;
  timezone: string;
  version: string;
  ledgerGeneration?: string;
}

export interface Profile { heightCm: string | null; dateOfBirth: string | null; age: number | null; }
export interface ProfilePayload { heightCm: string | null; dateOfBirth: string | null; }
export interface BodyMeasurement { id: number; date: string; measurementType: "weight" | "waist"; weightKg: string | null; waistCm: string | null; createdAt: string; updatedAt: string; }
export interface BodyMeasurementPage { items: BodyMeasurement[]; nextBeforeDate: string | null; nextBeforeId: number | null; }
export interface MeasurementTrends { latest: { weight: { date: string; value: string } | null; waist: { date: string; value: string } | null }; trends: { weight: { date: string; value: string }[]; waist: { date: string; value: string }[] }; }
export interface BodyMeasurementPayload { date: string; weightKg: string | null; waistCm: string | null; }

export interface Exercise {
  id: number;
  name: string;
  baseName: string;
  measurementType: MeasurementType;
  equipment: Equipment | null;
  customEquipment: string | null;
  allowBodyweight: boolean;
  imageKey: string | null;
  exerciseNote: string | null;
  archivedAt: string | null;
  hasHistory: boolean;
  primaryMuscle?: string | null;
  secondaryMuscles?: string[];
  recommendationPausedUntil?: string | null;
  recommendationPausedForever?: boolean;
}

export interface MuscleGroup { slug: string; name: string; }
export interface RecommendationItem {
  exercise: Exercise;
  lastDoneDate: string | null;
  daysSinceLastDone: number | null;
  paused: boolean;
}
export interface RecommendationGroup {
  muscle: string;
  muscleName: string;
  lastTrainedDate: string | null;
  daysSinceLastTrained: number | null;
  exercises: RecommendationItem[];
}
export interface ExerciseRecommendations {
  groups: RecommendationGroup[];
  unclassified: RecommendationItem[];
  neverTried: RecommendationItem[];
  allExercises: RecommendationItem[];
  muscleGroups: MuscleGroup[];
}

export interface RotationMember {
  exercise: Exercise;
  position?: number;
  lastDoneDate: string | null;
  daysSinceLastDone: number | null;
  paused?: boolean;
  skippedUntil?: string | null;
}
export interface RotationRecommendation { exercise: Exercise; date: string; }
export interface Rotation {
  id: number;
  name: string;
  active: boolean;
  archivedAt?: string | null;
  members: RotationMember[];
}

export interface ExerciseSet {
  operationId?: string;
  workoutExerciseId?: number | null;
  id: number;
  exerciseId: number;
  date: string;
  occurredAt: string;
  time: string;
  repetitions: number | null;
  durationMinutes: number | null;
  durationSeconds: number | null;
  holdMinutes: number | null;
  holdSeconds: number | null;
  resistanceKind: ResistanceKind;
  weightKg: string | null;
  equipment: Equipment | null;
  customEquipment: string | null;
  createdAt: string;
}

export interface DaySection {
  exercise: Exercise;
  displayOrder: number;
  total: number;
  sets: ExerciseSet[];
}

export interface ExerciseHistorySession {
  date: string;
  total: number;
  sets: ExerciseSet[];
}

export interface ExerciseHistoryPage {
  sessions: ExerciseHistorySession[];
  nextBeforeDate: string | null;
}

export interface WorkoutSummary {
  id: number;
  name: string;
  startedAt: string;
  endedAt: string | null;
  exerciseCount: number;
  setCount: number;
}
export interface WorkoutExercise {
  id: number;
  position: number;
  exercise: Exercise;
  sets: ExerciseSet[];
}
export interface Workout extends WorkoutSummary { exercises: WorkoutExercise[]; ledgerGeneration?: string; }
export interface WorkoutPayload { moveToDate?: string; name?: string; startedAt?: string; endedAt?: string; }

export interface DayData {
  date: string;
  sections: DaySection[];
  workouts?: WorkoutSummary[];
  activeWorkout?: WorkoutSummary | null;
  activities?: ActivityEntry[];
  dailyNote?: string | null;
  photoCount?: number;
  supplements?: SupplementCard[];
}

export interface SupplementPayload {
  name: string;
  brand: string;
  unit: string;
  amountPerUnit: string;
  amountUnit: string;
  dailyTarget: string | null;
  intervalDays: number;
  startDate: string;
}

export interface SupplementProduct extends SupplementPayload {
  id: number;
  rating: number | null;
  archived: boolean;
  photoRevision?: string | null;
}

export interface SupplementCard extends SupplementProduct {
  quantity: string;
  amount: string;
  note: string | null;
  scheduled: boolean;
  due: boolean;
}

export interface SupplementIntakePayload {
  takenAt: string;
  quantity: string;
}

export interface SupplementIntake extends SupplementIntakePayload {
  id: number;
  amount: string;
}

export interface SupplementStockPayload {
  startingBalance: string;
  effectiveAt: string | null;
  packageSize: string | null;
  expiryDate: string | null;
}

interface SupplementDailyTotal {
  date: string;
  quantity: string;
  amount: string;
}

export interface SupplementHistory {
  product: SupplementProduct;
  stock: (SupplementStockPayload & { balance: string; effectiveAt: string }) | null;
  days: (SupplementDailyTotal & { intakes: SupplementIntake[] })[];
  chart: SupplementDailyTotal[];
  notes: { date: string; body: string }[];
}

export interface Activity { id: number; name: string; }
export interface ActivityEntry {
  id: number; activityId: number; activityName: string; date: string;
  startedAt: string; endedAt: string | null; durationSeconds: number | null;
  note: string; createdAt: string;
}
export interface ActivityReminder { cutoffDate: string; entries: ActivityEntry[]; }

export interface DailyNote { date: string; body: string; createdAt: string; updatedAt: string; }
export interface DailyNotePage { items: DailyNote[]; nextBeforeDate: string | null; }
export interface DailyPhoto { id: number; date: string; displayOrder: number; width: number; height: number; createdAt: string; thumbnailUrl: string; url: string; }
export interface PhotoGroup { date: string; photos: DailyPhoto[]; }
export interface PhotoPage { items: PhotoGroup[]; nextBeforeDate: string | null; }
export interface ActivityNotePage { items: ActivityEntry[]; nextBeforeStartedAt: string | null; nextBeforeId: number | null; }
export interface ActivityNoteGroup { activityId: number; activityName: string; noteCount: number; latestStartedAt: string; }

export interface SetPayload {
  occurredAt?: string | null;
  time: string | null;
  repetitions: number | null;
  durationMinutes: number | null;
  durationSeconds: number | null;
  holdMinutes: number | null;
  holdSeconds: number | null;
  resistanceKind: ResistanceKind;
  weightKg: string | null;
  enrollInRotation?: boolean | null;
}

export interface ExerciseCreatePayload {
  baseName: string;
  measurementType: MeasurementType;
  equipment: Equipment | null;
  customEquipment: string | null;
  allowBodyweight: boolean;
  imageKey: string | null;
  primaryMuscle: string | null;
  secondaryMuscles: string[];
}

export interface ExerciseUpdatePayload {
  baseName: string;
  imageKey: string | null;
  primaryMuscle: string | null;
  secondaryMuscles: string[];
}

export interface Backup {
  id: string;
  category: "daily" | "weekly" | "on-demand" | "pre-restore" | "pre-import" | "pre-delete";
  createdAt: string;
  sizeBytes: number;
  isSafety?: boolean;
}

export interface BackupSettings { dailyEnabled: boolean; dailyTime: string; dailyRetention: number; weeklyEnabled: boolean; weeklyWeekday: number; weeklyTime: string; weeklyRetention: number; safetyRetention: number; }

export interface RestoreResult {
  source: string;
  safetyBackup: Backup;
}
