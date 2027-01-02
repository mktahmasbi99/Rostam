from __future__ import annotations

import json
import os
import re
import sqlite3
import tempfile
import threading
import unicodedata
import uuid
from collections import defaultdict
from collections.abc import Iterator
from contextlib import contextmanager
from datetime import UTC, date, datetime, time, timedelta
from decimal import ROUND_HALF_UP, Decimal, InvalidOperation, localcontext
from io import BytesIO
from pathlib import Path

from PIL import Image, ImageOps, UnidentifiedImageError
from pillow_heif import register_heif_opener

from .config import Settings

EQUIPMENT = {
    "resistance_band",
    "resistance_tube",
    "dumbbell",
    "barbell",
    "kettlebell",
    "cable",
    "weight_machine",
    "weighted_vest",
    "weight_plate",
    "ankle_weights",
    "sandbag",
    "other",
}

EQUIPMENT_TITLES = {
    "resistance_band": "Resistance Bands",
    "resistance_tube": "Resistance tubes",
    "dumbbell": "Dumbbells",
    "barbell": "Barbell",
    "kettlebell": "Kettlebell",
    "cable": "Cable",
    "weight_machine": "Weight Machine",
    "weighted_vest": "Weighted Vest",
    "weight_plate": "Weight Plate",
    "ankle_weights": "Ankle Weights",
    "sandbag": "Sandbag",
}

SEED_EXERCISES = (
    ("squats", "Squats", "repetitions", "bodyweight", None, "bodyweight-squat"),
    ("push-ups", "Push-ups", "repetitions", "bodyweight", None, "push-up"),
    ("pull-ups", "Pull-ups", "repetitions", "bodyweight", None, "pull-up"),
    ("bicep-curls", "Bicep curls", "repetitions", "external", "dumbbell", "bicep-curl"),
    (
        "band-pull-aparts",
        "Band pull-aparts",
        "repetitions",
        "external",
        "resistance_band",
        "band-pull-apart",
    ),
    ("deadlifts", "Deadlifts", "repetitions", "external", "barbell", "deadlift"),
    ("plank", "Plank", "duration", "bodyweight", None, "plank"),
    (
        "hollow-body-hold",
        "Hollow-body hold",
        "duration",
        "bodyweight",
        None,
        "hollow-body-hold",
    ),
)

BACKUP_APP_ID = "rostam"
BACKUP_FORMAT_VERSION = 1
SCHEMA_VERSION = 22
MUSCLE_GROUPS = (
    ("abs", "Abs"),
    ("back", "Back"),
    ("biceps", "Biceps"),
    ("calves", "Calves"),
    ("chest", "Chest"),
    ("forearms", "Forearms"),
    ("glutes", "Glutes"),
    ("hamstrings", "Hamstrings"),
    ("hip_flexors", "Hip Flexors"),
    ("quadriceps", "Quadriceps"),
    ("shoulders", "Shoulders"),
    ("triceps", "Triceps"),
)
MUSCLE_SLUGS = {slug for slug, _ in MUSCLE_GROUPS}
MAX_DAILY_NOTE_LENGTH = 20_000
MAX_PHOTOS_PER_DAY = 10
MAX_REPETITIONS = 1_000_000
MAX_WEIGHT_KG = Decimal(10000)
MAX_HEIGHT_CM = Decimal(300)
MAX_WAIST_CM = Decimal(500)
# Source files may be large camera originals. The stored JPEG is capped separately.
MAX_PHOTO_BYTES = 50 * 1024 * 1024
MAX_PHOTO_UPLOAD_TOTAL_BYTES = 100 * 1024 * 1024
MAX_STORED_PHOTO_BYTES = 5 * 1024 * 1024
MAX_PHOTO_EDGE = 2560
MAX_EXERCISE_IMAGE_EDGE = 512
MAX_DECODED_IMAGE_PIXELS = 80_000_000
THUMBNAIL_EDGE = 480
IMAGE_PROCESSING_SLOTS = threading.BoundedSemaphore(2)
PHOTO_SUMMARY_COLUMNS = (
    "id",
    "entry_date",
    "display_order",
    "width",
    "height",
    "created_at",
)
PHOTO_SUMMARY_SELECT = ", ".join(PHOTO_SUMMARY_COLUMNS)

register_heif_opener()


class DomainError(ValueError):
    pass


class WorkoutSetConflict(DomainError):
    pass


def normalize_name(value: str) -> tuple[str, str]:
    display = " ".join(unicodedata.normalize("NFKC", value).strip().split())
    if not display:
        raise DomainError("Exercise name is required.")
    if len(display) > 100:
        raise DomainError("Exercise name must be at most 100 characters.")
    return display, display.casefold()


def exercise_title(base_name: str, equipment: str | None, custom_equipment: str | None) -> str:
    base, _ = normalize_name(base_name)
    if equipment is None:
        return base
    suffix = custom_equipment if equipment == "other" else EQUIPMENT_TITLES[equipment]
    return normalize_name(f"{base} ({suffix})")[0]


def parse_weight_grams(value: str | None, *, allow_blank: bool) -> int | None:
    if value is None or not value.strip():
        if allow_blank:
            return None
        raise DomainError("Weight is required for external resistance.")
    try:
        kilograms = Decimal(value.strip().replace(",", "."))
    except InvalidOperation as exc:
        raise DomainError("Weight must be a valid number.") from exc
    if not kilograms.is_finite():
        raise DomainError("Weight must be a finite number.")
    if kilograms == 0:
        return 0
    if kilograms < 0:
        raise DomainError("Weight cannot be negative.")
    if kilograms > MAX_WEIGHT_KG:
        raise DomainError(f"Weight must be at most {MAX_WEIGHT_KG:,} kg.")
    grams = int((kilograms * 1000).quantize(Decimal(1), rounding=ROUND_HALF_UP))
    if grams <= 0:
        raise DomainError("Weight is too small.")
    return grams


def format_weight(grams: int | None) -> str | None:
    if grams is None:
        return None
    value = Decimal(grams) / Decimal(1000)
    return format(value.normalize(), "f")


class RostamDatabase:
    def __init__(self, settings: Settings):
        self.settings = settings
        self.path = settings.database_path
        self._backup_lock = threading.RLock()
        self._database_lock = threading.RLock()
        self._backup_notifications: list[dict[str, str]] = []
        self.path.parent.mkdir(parents=True, exist_ok=True)
        self.migrate()

    @contextmanager
    def connect(self, path: Path | None = None) -> Iterator[sqlite3.Connection]:
        with self._database_lock:
            connection = sqlite3.connect(path or self.path, timeout=5)
            connection.row_factory = sqlite3.Row
            connection.execute("PRAGMA foreign_keys = ON")
            connection.execute("PRAGMA busy_timeout = 5000")
            connection.execute(
                "PRAGMA journal_mode = WAL" if path is None else "PRAGMA journal_mode = DELETE"
            )
            try:
                yield connection
            finally:
                connection.close()

    def migrate(self) -> None:
        def execute_script(connection: sqlite3.Connection, script: str) -> None:
            # sqlite3.executescript commits implicitly, which splits migrations on failure.
            if script.lstrip().startswith("BEGIN"):
                connection.commit()
            elif not connection.in_transaction:
                connection.execute("BEGIN IMMEDIATE")
            statement = ""
            for character in script:
                statement += character
                if character == ";" and sqlite3.complete_statement(statement):
                    connection.execute(statement)
                    statement = ""

        with self.connect() as connection:
            if connection.execute(
                "SELECT 1 FROM sqlite_master WHERE type='table' AND name='schema_migrations'"
            ).fetchone():
                newest = connection.execute(
                    "SELECT MAX(version) FROM schema_migrations"
                ).fetchone()[0]
                if newest is not None and newest > SCHEMA_VERSION:
                    raise DomainError("Database schema is newer than this Rostam version.")
            execute_script(
                connection,
                """
                CREATE TABLE IF NOT EXISTS schema_migrations (
                    version INTEGER PRIMARY KEY,
                    applied_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP
                );
                CREATE TABLE IF NOT EXISTS exercises (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    seed_key TEXT UNIQUE,
                    name TEXT NOT NULL,
                    normalized_name TEXT NOT NULL UNIQUE,
                    measurement_type TEXT NOT NULL
                        CHECK (measurement_type IN ('repetitions', 'duration')),
                    default_resistance_kind TEXT NOT NULL
                        CHECK (default_resistance_kind IN ('bodyweight', 'external')),
                    default_equipment TEXT,
                    default_custom_equipment TEXT,
                    default_weight_grams INTEGER CHECK (default_weight_grams > 0),
                    image_key TEXT,
                    archived_at TEXT,
                    created_at TEXT NOT NULL,
                    updated_at TEXT NOT NULL
                );
                CREATE TABLE IF NOT EXISTS day_exercises (
                    entry_date TEXT NOT NULL,
                    exercise_id INTEGER NOT NULL,
                    display_order INTEGER NOT NULL,
                    created_at TEXT NOT NULL,
                    PRIMARY KEY (entry_date, exercise_id),
                    UNIQUE (entry_date, display_order),
                    FOREIGN KEY (exercise_id) REFERENCES exercises(id) ON DELETE RESTRICT
                );
                CREATE TABLE IF NOT EXISTS exercise_sets (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    exercise_id INTEGER NOT NULL,
                    entry_date TEXT NOT NULL,
                    occurred_at TEXT NOT NULL,
                    repetitions INTEGER CHECK (repetitions > 0),
                    duration_seconds INTEGER CHECK (duration_seconds > 0),
                    resistance_kind TEXT NOT NULL
                        CHECK (resistance_kind IN ('bodyweight', 'external')),
                    weight_grams INTEGER CHECK (weight_grams > 0),
                    equipment TEXT,
                    custom_equipment TEXT,
                    created_at TEXT NOT NULL,
                    updated_at TEXT NOT NULL,
                    CHECK ((repetitions IS NOT NULL) != (duration_seconds IS NOT NULL)),
                    FOREIGN KEY (exercise_id) REFERENCES exercises(id) ON DELETE RESTRICT
                );
                CREATE INDEX IF NOT EXISTS idx_sets_day_exercise_order
                    ON exercise_sets(entry_date, exercise_id, occurred_at, created_at, id);
                CREATE INDEX IF NOT EXISTS idx_sets_exercise_order
                    ON exercise_sets(exercise_id, occurred_at, created_at, id);
                CREATE INDEX IF NOT EXISTS idx_sets_day ON exercise_sets(entry_date);
                CREATE TABLE IF NOT EXISTS backup_runs (
                    category TEXT PRIMARY KEY,
                    last_scheduled_date TEXT NOT NULL
                );
                CREATE TABLE IF NOT EXISTS backup_settings (
                    id INTEGER PRIMARY KEY CHECK (id = 1),
                    daily_enabled INTEGER NOT NULL DEFAULT 1 CHECK (daily_enabled IN (0, 1)),
                    daily_time TEXT NOT NULL DEFAULT '01:00',
                    daily_retention INTEGER NOT NULL DEFAULT 7 CHECK (daily_retention BETWEEN 1 AND 365),
                    weekly_enabled INTEGER NOT NULL DEFAULT 1 CHECK (weekly_enabled IN (0, 1)),
                    weekly_weekday INTEGER NOT NULL DEFAULT 6 CHECK (weekly_weekday BETWEEN 0 AND 6),
                    weekly_time TEXT NOT NULL DEFAULT '01:00',
                    weekly_retention INTEGER NOT NULL DEFAULT 8 CHECK (weekly_retention BETWEEN 1 AND 365),
                    safety_retention INTEGER NOT NULL DEFAULT 8 CHECK (safety_retention BETWEEN 1 AND 365)
                );
                CREATE TABLE IF NOT EXISTS system_notifications (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    message TEXT NOT NULL,
                    created_at TEXT NOT NULL
                );
                CREATE TABLE IF NOT EXISTS backup_metadata (
                    id INTEGER PRIMARY KEY CHECK (id = 1),
                    app_id TEXT NOT NULL,
                    format_version INTEGER NOT NULL,
                    created_at TEXT NOT NULL,
                    category TEXT NOT NULL
                );
                """,
            )
            if (
                connection.execute("SELECT 1 FROM schema_migrations WHERE version = 1").fetchone()
                is None
            ):
                now = self._utc_now()
                for seed_key, name, measurement, resistance, equipment, image_key in SEED_EXERCISES:
                    display, normalized = normalize_name(name)
                    connection.execute(
                        """
                        INSERT INTO exercises(
                            seed_key, name, normalized_name, measurement_type,
                            default_resistance_kind, default_equipment, image_key,
                            created_at, updated_at
                        ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)
                        """,
                        (
                            seed_key,
                            display,
                            normalized,
                            measurement,
                            resistance,
                            equipment,
                            image_key,
                            now,
                            now,
                        ),
                    )
                connection.execute("INSERT INTO schema_migrations(version) VALUES (1)")
            if (
                connection.execute("SELECT 1 FROM schema_migrations WHERE version = 2").fetchone()
                is None
            ):
                execute_script(
                    connection,
                    """
                    ALTER TABLE exercises ADD COLUMN base_name TEXT;
                    ALTER TABLE exercises ADD COLUMN equipment TEXT;
                    ALTER TABLE exercises ADD COLUMN custom_equipment TEXT;
                    ALTER TABLE exercises ADD COLUMN allow_bodyweight INTEGER
                        NOT NULL DEFAULT 0 CHECK (allow_bodyweight IN (0, 1));

                    UPDATE exercises SET
                        base_name = name,
                        equipment = CASE
                            WHEN default_resistance_kind = 'external' THEN default_equipment
                            ELSE NULL
                        END,
                        custom_equipment = CASE
                            WHEN default_resistance_kind = 'external'
                                THEN default_custom_equipment
                            ELSE NULL
                        END,
                        allow_bodyweight = CASE
                            WHEN default_resistance_kind = 'bodyweight' THEN 1
                            ELSE 0
                        END;
                    """,
                )
                special_exercises = (
                    ("overhead press rb", "Overhead Press", "Overhead Press (Resistance Bands)"),
                    ("squats", "Squats", "Squats (Resistance Bands)"),
                    (
                        "band pull-aparts",
                        "Band pull-aparts",
                        "Band pull-aparts (Resistance Bands)",
                    ),
                    ("bicep curls", "Bicep curls", "Bicep curls (Resistance Bands)"),
                )
                now = self._utc_now()
                for old_normalized, base_name, name in special_exercises:
                    row = connection.execute(
                        """
                        SELECT id FROM exercises
                        WHERE normalized_name = ? AND default_equipment = 'resistance_band' AND EXISTS(
                            SELECT 1 FROM exercise_sets WHERE exercise_id = exercises.id
                        )
                        """,
                        (old_normalized,),
                    ).fetchone()
                    if (
                        row is None
                        or connection.execute(
                            "SELECT 1 FROM exercises WHERE normalized_name = ?", (name.casefold(),)
                        ).fetchone()
                    ):
                        continue
                    connection.execute(
                        """
                        UPDATE exercises SET base_name = ?, name = ?, normalized_name = ?,
                            equipment = 'resistance_band', custom_equipment = NULL,
                            allow_bodyweight = 1, updated_at = ? WHERE id = ?
                        """,
                        (base_name, name, name.casefold(), now, row["id"]),
                    )
                    connection.execute(
                        """
                        UPDATE exercise_sets SET equipment = 'resistance_band',
                            custom_equipment = NULL
                        WHERE exercise_id = ? AND resistance_kind = 'external'
                        """,
                        (row["id"],),
                    )
                connection.execute(
                    """
                    UPDATE exercises SET base_name = 'Ab Rollouts', equipment = NULL,
                        custom_equipment = NULL, allow_bodyweight = 1, updated_at = ?
                    WHERE normalized_name = 'ab rollouts'
                    """,
                    (now,),
                )
                connection.execute("INSERT INTO schema_migrations(version) VALUES (2)")
            if (
                connection.execute("SELECT 1 FROM schema_migrations WHERE version = 3").fetchone()
                is None
            ):
                connection.execute("ALTER TABLE exercises ADD COLUMN exercise_note TEXT")
                connection.execute("INSERT INTO schema_migrations(version) VALUES (3)")
            if (
                connection.execute("SELECT 1 FROM schema_migrations WHERE version = 4").fetchone()
                is None
            ):
                execute_script(
                    connection,
                    """
                    CREATE TABLE daily_notes (
                        entry_date TEXT PRIMARY KEY,
                        body TEXT NOT NULL,
                        created_at TEXT NOT NULL,
                        updated_at TEXT NOT NULL
                    );
                    CREATE TABLE daily_photos (
                        id INTEGER PRIMARY KEY AUTOINCREMENT,
                        entry_date TEXT NOT NULL,
                        display_order INTEGER NOT NULL,
                        jpeg BLOB NOT NULL,
                        thumbnail_jpeg BLOB NOT NULL,
                        width INTEGER NOT NULL,
                        height INTEGER NOT NULL,
                        created_at TEXT NOT NULL,
                        UNIQUE(entry_date, display_order)
                    );
                    CREATE INDEX idx_daily_notes_date ON daily_notes(entry_date DESC);
                    CREATE INDEX idx_daily_photos_date_order
                        ON daily_photos(entry_date DESC, display_order ASC);
                    """,
                )
                connection.execute("INSERT INTO schema_migrations(version) VALUES (4)")
            if (
                connection.execute("SELECT 1 FROM schema_migrations WHERE version = 5").fetchone()
                is None
            ):
                execute_script(
                    connection,
                    """
                    CREATE TABLE profile_settings (
                        id INTEGER PRIMARY KEY CHECK (id = 1),
                        height_mm INTEGER CHECK (height_mm > 0),
                        date_of_birth TEXT
                    );
                    CREATE TABLE body_measurements (
                        id INTEGER PRIMARY KEY AUTOINCREMENT,
                        entry_date TEXT NOT NULL UNIQUE,
                        weight_grams INTEGER CHECK (weight_grams > 0),
                        waist_mm INTEGER CHECK (waist_mm > 0),
                        created_at TEXT NOT NULL,
                        updated_at TEXT NOT NULL,
                        CHECK (weight_grams IS NOT NULL OR waist_mm IS NOT NULL)
                    );
                    CREATE INDEX idx_body_measurements_date
                        ON body_measurements(entry_date DESC);
                    """,
                )
                connection.execute("INSERT INTO schema_migrations(version) VALUES (5)")
            if (
                connection.execute("SELECT 1 FROM schema_migrations WHERE version = 6").fetchone()
                is None
            ):
                execute_script(
                    connection,
                    """
                    CREATE TABLE body_measurements_v6 (
                        id INTEGER PRIMARY KEY AUTOINCREMENT,
                        entry_date TEXT NOT NULL,
                        measurement_type TEXT NOT NULL CHECK (measurement_type IN ('weight', 'waist')),
                        weight_grams INTEGER CHECK (weight_grams > 0),
                        waist_mm INTEGER CHECK (waist_mm > 0),
                        created_at TEXT NOT NULL,
                        updated_at TEXT NOT NULL,
                        UNIQUE(entry_date, measurement_type),
                        CHECK (
                            (measurement_type = 'weight' AND weight_grams IS NOT NULL AND waist_mm IS NULL)
                            OR (measurement_type = 'waist' AND waist_mm IS NOT NULL AND weight_grams IS NULL)
                        )
                    );
                    INSERT INTO body_measurements_v6(
                        id, entry_date, measurement_type, weight_grams, created_at, updated_at
                    ) SELECT id, entry_date, 'weight', weight_grams, created_at, updated_at
                    FROM body_measurements WHERE weight_grams IS NOT NULL;
                    INSERT INTO body_measurements_v6(
                        entry_date, measurement_type, waist_mm, created_at, updated_at
                    ) SELECT entry_date, 'waist', waist_mm, created_at, updated_at
                    FROM body_measurements WHERE waist_mm IS NOT NULL;
                    DROP TABLE body_measurements;
                    ALTER TABLE body_measurements_v6 RENAME TO body_measurements;
                    CREATE INDEX idx_body_measurements_date
                        ON body_measurements(entry_date DESC);
                    """,
                )
                connection.execute("INSERT INTO schema_migrations(version) VALUES (6)")
            if (
                connection.execute("SELECT 1 FROM schema_migrations WHERE version = 7").fetchone()
                is None
            ):
                connection.execute("UPDATE exercises SET default_weight_grams = NULL")
                connection.execute("INSERT INTO schema_migrations(version) VALUES (7)")
            if (
                connection.execute("SELECT 1 FROM schema_migrations WHERE version = 8").fetchone()
                is None
            ):
                connection.commit()
                connection.execute("PRAGMA foreign_keys = OFF")
                execute_script(
                    connection,
                    """
                    CREATE TABLE exercises_v8 (
                        id INTEGER PRIMARY KEY AUTOINCREMENT,
                        seed_key TEXT UNIQUE,
                        name TEXT NOT NULL,
                        normalized_name TEXT NOT NULL UNIQUE,
                        measurement_type TEXT NOT NULL CHECK (
                            measurement_type IN ('repetitions', 'duration', 'timed_repetitions')
                        ),
                        default_resistance_kind TEXT NOT NULL
                            CHECK (default_resistance_kind IN ('bodyweight', 'external')),
                        default_equipment TEXT,
                        default_custom_equipment TEXT,
                        default_weight_grams INTEGER CHECK (default_weight_grams > 0),
                        image_key TEXT,
                        archived_at TEXT,
                        created_at TEXT NOT NULL,
                        updated_at TEXT NOT NULL,
                        base_name TEXT,
                        equipment TEXT,
                        custom_equipment TEXT,
                        allow_bodyweight INTEGER NOT NULL DEFAULT 0
                            CHECK (allow_bodyweight IN (0, 1)),
                        exercise_note TEXT
                    );
                    INSERT INTO exercises_v8(
                        id, seed_key, name, normalized_name, measurement_type,
                        default_resistance_kind, default_equipment, default_custom_equipment,
                        default_weight_grams, image_key, archived_at, created_at, updated_at,
                        base_name, equipment, custom_equipment, allow_bodyweight, exercise_note
                    ) SELECT
                        id, seed_key, name, normalized_name, measurement_type,
                        default_resistance_kind, default_equipment, default_custom_equipment,
                        default_weight_grams, image_key, archived_at, created_at, updated_at,
                        base_name, equipment, custom_equipment, allow_bodyweight, exercise_note
                    FROM exercises;
                    CREATE TABLE exercise_sets_v8 (
                        id INTEGER PRIMARY KEY AUTOINCREMENT,
                        exercise_id INTEGER NOT NULL,
                        entry_date TEXT NOT NULL,
                        occurred_at TEXT NOT NULL,
                        repetitions INTEGER CHECK (repetitions > 0),
                        duration_seconds INTEGER CHECK (duration_seconds > 0),
                        hold_seconds INTEGER CHECK (hold_seconds > 0),
                        resistance_kind TEXT NOT NULL
                            CHECK (resistance_kind IN ('bodyweight', 'external')),
                        weight_grams INTEGER CHECK (weight_grams > 0),
                        equipment TEXT,
                        custom_equipment TEXT,
                        created_at TEXT NOT NULL,
                        updated_at TEXT NOT NULL,
                        CHECK (
                            (repetitions IS NOT NULL AND duration_seconds IS NULL)
                            OR (
                                repetitions IS NULL AND duration_seconds IS NOT NULL
                                AND hold_seconds IS NULL
                            )
                        ),
                        FOREIGN KEY (exercise_id) REFERENCES exercises(id) ON DELETE RESTRICT
                    );
                    INSERT INTO exercise_sets_v8(
                        id, exercise_id, entry_date, occurred_at, repetitions, duration_seconds,
                        resistance_kind, weight_grams, equipment, custom_equipment, created_at,
                        updated_at
                    ) SELECT
                        id, exercise_id, entry_date, occurred_at, repetitions, duration_seconds,
                        resistance_kind, weight_grams, equipment, custom_equipment, created_at,
                        updated_at
                    FROM exercise_sets;
                    DROP TABLE exercise_sets;
                    DROP TABLE exercises;
                    ALTER TABLE exercises_v8 RENAME TO exercises;
                    ALTER TABLE exercise_sets_v8 RENAME TO exercise_sets;
                    CREATE INDEX idx_sets_day_exercise_order
                        ON exercise_sets(entry_date, exercise_id, occurred_at, created_at, id);
                    CREATE INDEX idx_sets_exercise_order
                        ON exercise_sets(exercise_id, occurred_at, created_at, id);
                    CREATE INDEX idx_sets_day ON exercise_sets(entry_date);
                    """,
                )
                connection.execute(
                    """
                    UPDATE exercises SET measurement_type = 'timed_repetitions', updated_at = ?
                    WHERE normalized_name = 'side plank leg lift' AND measurement_type = 'repetitions'
                    """,
                    (self._utc_now(),),
                )
                connection.execute(
                    """
                    UPDATE exercise_sets SET hold_seconds = 10
                    WHERE exercise_id IN (
                        SELECT id FROM exercises WHERE normalized_name = 'side plank leg lift'
                    ) AND repetitions IS NOT NULL
                    """
                )
                connection.execute("INSERT INTO schema_migrations(version) VALUES (8)")
                connection.commit()
                connection.execute("PRAGMA foreign_keys = ON")
            if (
                connection.execute("SELECT 1 FROM schema_migrations WHERE version = 9").fetchone()
                is None
            ):
                connection.execute("INSERT OR IGNORE INTO backup_settings(id) VALUES (1)")
                connection.execute("INSERT INTO schema_migrations(version) VALUES (9)")
            if (
                connection.execute("SELECT 1 FROM schema_migrations WHERE version = 10").fetchone()
                is None
            ):
                execute_script(
                    connection,
                    """
                    CREATE TABLE IF NOT EXISTS muscle_groups (
                        slug TEXT PRIMARY KEY,
                        name TEXT NOT NULL,
                        display_order INTEGER NOT NULL UNIQUE
                    );
                    CREATE TABLE IF NOT EXISTS exercise_muscles (
                        exercise_id INTEGER NOT NULL REFERENCES exercises(id) ON DELETE CASCADE,
                        muscle_slug TEXT NOT NULL REFERENCES muscle_groups(slug) ON DELETE RESTRICT,
                        role TEXT NOT NULL CHECK (role IN ('primary', 'secondary')),
                        PRIMARY KEY (exercise_id, muscle_slug)
                    );
                    CREATE UNIQUE INDEX IF NOT EXISTS idx_exercise_one_primary
                        ON exercise_muscles(exercise_id) WHERE role = 'primary';
                    CREATE INDEX IF NOT EXISTS idx_exercise_muscles_lookup
                        ON exercise_muscles(muscle_slug, role, exercise_id);
                    """,
                )
                columns = {
                    row["name"] for row in connection.execute("PRAGMA table_info(exercises)")
                }
                if "recommendation_paused_until" not in columns:
                    connection.execute(
                        "ALTER TABLE exercises ADD COLUMN recommendation_paused_until TEXT"
                    )
                if "recommendation_paused_forever" not in columns:
                    connection.execute(
                        "ALTER TABLE exercises ADD COLUMN recommendation_paused_forever INTEGER "
                        "NOT NULL DEFAULT 0 CHECK (recommendation_paused_forever IN (0, 1))"
                    )
                for index, (slug, name) in enumerate(MUSCLE_GROUPS):
                    connection.execute(
                        "INSERT OR IGNORE INTO muscle_groups(slug, name, display_order) VALUES (?, ?, ?)",
                        (slug, name, index),
                    )
                seed_muscles = {
                    "band-pull-aparts": ("back", ("shoulders",)),
                    "bicep-curls": ("biceps", ("forearms",)),
                    "deadlifts": ("hamstrings", ("glutes", "back", "forearms")),
                    "hollow-body-hold": ("abs", ("hip_flexors",)),
                    "plank": ("abs", ("shoulders", "glutes")),
                    "pull-ups": ("back", ("biceps", "forearms")),
                    "push-ups": ("chest", ("triceps", "shoulders", "abs")),
                    "squats": ("quadriceps", ("glutes", "hamstrings", "abs")),
                }
                for seed_key, (primary, secondary) in seed_muscles.items():
                    exercise = connection.execute(
                        "SELECT id FROM exercises WHERE seed_key = ?", (seed_key,)
                    ).fetchone()
                    if exercise is None:
                        continue
                    connection.execute(
                        "INSERT OR IGNORE INTO exercise_muscles(exercise_id, muscle_slug, role) VALUES (?, ?, 'primary')",
                        (exercise["id"], primary),
                    )
                    connection.executemany(
                        "INSERT OR IGNORE INTO exercise_muscles(exercise_id, muscle_slug, role) VALUES (?, ?, 'secondary')",
                        [(exercise["id"], slug) for slug in secondary],
                    )
                connection.execute("INSERT INTO schema_migrations(version) VALUES (10)")
            if (
                connection.execute("SELECT 1 FROM schema_migrations WHERE version = 11").fetchone()
                is None
            ):
                connection.execute(
                    "UPDATE backup_metadata SET app_id = ? WHERE id = 1", (BACKUP_APP_ID,)
                )
                connection.execute("INSERT INTO schema_migrations(version) VALUES (11)")
            if (
                connection.execute("SELECT 1 FROM schema_migrations WHERE version = 12").fetchone()
                is None
            ):
                execute_script(
                    connection,
                    """
                    CREATE TABLE activities (
                        id INTEGER PRIMARY KEY AUTOINCREMENT,
                        name TEXT NOT NULL,
                        normalized_name TEXT NOT NULL UNIQUE,
                        archived_at TEXT,
                        created_at TEXT NOT NULL
                    );
                    CREATE TABLE activity_entries (
                        id INTEGER PRIMARY KEY AUTOINCREMENT,
                        activity_id INTEGER NOT NULL REFERENCES activities(id) ON DELETE RESTRICT,
                        started_at TEXT NOT NULL,
                        ended_at TEXT,
                        note TEXT NOT NULL DEFAULT '',
                        created_at TEXT NOT NULL,
                        updated_at TEXT NOT NULL
                    );
                    CREATE INDEX idx_activity_entries_start ON activity_entries(started_at, id);
                    CREATE INDEX idx_activity_entries_activity ON activity_entries(activity_id, started_at);
                    """,
                )
                connection.execute("INSERT INTO schema_migrations(version) VALUES (12)")
            if (
                connection.execute("SELECT 1 FROM schema_migrations WHERE version = 13").fetchone()
                is None
            ):
                connection.execute(
                    """
                    CREATE TABLE IF NOT EXISTS exercise_images (
                        image_key TEXT PRIMARY KEY,
                        jpeg BLOB NOT NULL,
                        created_at TEXT NOT NULL
                    )
                    """
                )
                connection.execute("INSERT INTO schema_migrations(version) VALUES (13)")
            if (
                connection.execute("SELECT 1 FROM schema_migrations WHERE version = 14").fetchone()
                is None
            ):
                execute_script(
                    connection,
                    """
                    CREATE TABLE rotations (
                        id INTEGER PRIMARY KEY AUTOINCREMENT,
                        name TEXT NOT NULL,
                        active INTEGER NOT NULL DEFAULT 0 CHECK (active IN (0, 1)),
                        due_exercise_id INTEGER,
                        resolved_date TEXT,
                        resolved_kind TEXT CHECK (resolved_kind IN ('completed', 'skipped'))
                    );
                    CREATE UNIQUE INDEX one_active_rotation ON rotations(active) WHERE active = 1;
                    CREATE TABLE rotation_members (
                        rotation_id INTEGER NOT NULL REFERENCES rotations(id) ON DELETE CASCADE,
                        exercise_id INTEGER NOT NULL REFERENCES exercises(id) ON DELETE CASCADE,
                        position INTEGER NOT NULL,
                        enrolled_date TEXT,
                        enroll_sequence INTEGER,
                        auto_order INTEGER NOT NULL DEFAULT 0,
                        skipped_until TEXT,
                        PRIMARY KEY (rotation_id, exercise_id)
                    );
                    """,
                )
                connection.execute("INSERT INTO schema_migrations(version) VALUES (14)")
            if (
                connection.execute("SELECT 1 FROM schema_migrations WHERE version = 15").fetchone()
                is None
            ):
                rotation_columns = {
                    row["name"] for row in connection.execute("PRAGMA table_info(rotations)")
                }
                if "due_position" not in rotation_columns:
                    connection.execute("ALTER TABLE rotations ADD COLUMN due_position INTEGER")
                    connection.execute(
                        """UPDATE rotations SET due_position = (
                            SELECT position FROM rotation_members
                            WHERE rotation_id = rotations.id
                              AND exercise_id = rotations.due_exercise_id
                            ORDER BY position LIMIT 1
                        )"""
                    )
                member_columns = {
                    row["name"] for row in connection.execute("PRAGMA table_info(rotation_members)")
                }
                enrolled_date = (
                    "enrolled_date"
                    if "enrolled_date" in member_columns
                    else "substr(enrolled_at, 1, 10)"
                    if "enrolled_at" in member_columns
                    else "NULL"
                )
                enroll_sequence = (
                    "enroll_sequence" if "enroll_sequence" in member_columns else "NULL"
                )
                auto_order = "auto_order" if "auto_order" in member_columns else "0"
                skipped_until = "skipped_until" if "skipped_until" in member_columns else "NULL"
                execute_script(
                    connection,
                    f"""
                    DROP TABLE IF EXISTS rotation_members_new;
                    CREATE TABLE rotation_members_new (
                        member_id INTEGER PRIMARY KEY AUTOINCREMENT,
                        rotation_id INTEGER NOT NULL REFERENCES rotations(id) ON DELETE CASCADE,
                        exercise_id INTEGER NOT NULL REFERENCES exercises(id) ON DELETE CASCADE,
                        position INTEGER NOT NULL,
                        enrolled_date TEXT,
                        enroll_sequence INTEGER,
                        auto_order INTEGER NOT NULL DEFAULT 0,
                        skipped_until TEXT,
                        UNIQUE (rotation_id, position)
                    );
                    INSERT INTO rotation_members_new(
                        rotation_id, exercise_id, position, enrolled_date,
                        enroll_sequence, auto_order, skipped_until
                    ) SELECT rotation_id, exercise_id, position, {enrolled_date},
                        {enroll_sequence}, {auto_order}, {skipped_until} FROM rotation_members ORDER BY rotation_id, position;
                    DROP TABLE rotation_members;
                    ALTER TABLE rotation_members_new RENAME TO rotation_members;
                    CREATE INDEX idx_rotation_members_exercise
                        ON rotation_members(exercise_id, rotation_id);
                    """,
                )
                connection.execute("INSERT INTO schema_migrations(version) VALUES (15)")
            if (
                connection.execute("SELECT 1 FROM schema_migrations WHERE version = 16").fetchone()
                is None
            ):
                rotation_columns = {
                    row["name"] for row in connection.execute("PRAGMA table_info(rotations)")
                }
                if "archived_at" not in rotation_columns:
                    connection.execute("ALTER TABLE rotations ADD COLUMN archived_at TEXT")
                connection.execute("INSERT INTO schema_migrations(version) VALUES (16)")
            if (
                connection.execute("SELECT 1 FROM schema_migrations WHERE version = 17").fetchone()
                is None
            ):
                execute_script(
                    connection,
                    """
                    BEGIN IMMEDIATE;
                    CREATE TABLE workouts (
                        id INTEGER PRIMARY KEY AUTOINCREMENT,
                        name TEXT NOT NULL,
                        started_at TEXT NOT NULL,
                        ended_at TEXT,
                        CHECK (ended_at IS NULL OR ended_at >= started_at)
                    );
                    CREATE UNIQUE INDEX idx_one_active_workout ON workouts((1))
                        WHERE ended_at IS NULL;
                    CREATE TABLE workout_exercises (
                        id INTEGER PRIMARY KEY AUTOINCREMENT,
                        workout_id INTEGER NOT NULL REFERENCES workouts(id) ON DELETE CASCADE,
                        exercise_id INTEGER NOT NULL REFERENCES exercises(id),
                        position INTEGER NOT NULL,
                        UNIQUE (workout_id, exercise_id)
                    );
                    ALTER TABLE exercise_sets ADD COLUMN workout_exercise_id INTEGER
                        REFERENCES workout_exercises(id) ON DELETE CASCADE;
                    CREATE INDEX idx_sets_workout ON exercise_sets(workout_exercise_id, occurred_at);
                    CREATE INDEX idx_workouts_started ON workouts(started_at);
                    INSERT INTO schema_migrations(version) VALUES (17);
                    COMMIT;
                """,
                )
            if (
                connection.execute("SELECT 1 FROM schema_migrations WHERE version = 18").fetchone()
                is None
            ):
                execute_script(
                    connection,
                    """
                    BEGIN IMMEDIATE;
                    CREATE TABLE supplement_products (
                        id INTEGER PRIMARY KEY AUTOINCREMENT,
                        name TEXT NOT NULL, brand TEXT NOT NULL DEFAULT '', form TEXT NOT NULL DEFAULT '',
                        unit TEXT NOT NULL, amount_per_unit TEXT NOT NULL, amount_unit TEXT NOT NULL,
                        daily_target TEXT, interval_days INTEGER NOT NULL DEFAULT 1,
                        start_date TEXT NOT NULL, rating INTEGER, stock TEXT, stock_effective_at TEXT,
                        package_size TEXT, expiry_date TEXT, archived_at TEXT,
                        created_at TEXT NOT NULL, updated_at TEXT NOT NULL
                    );
                    CREATE TABLE supplement_intakes (
                        id INTEGER PRIMARY KEY AUTOINCREMENT,
                        product_id INTEGER NOT NULL REFERENCES supplement_products(id),
                        taken_at TEXT NOT NULL, quantity TEXT NOT NULL,
                        created_at TEXT NOT NULL, updated_at TEXT NOT NULL
                    );
                    CREATE INDEX idx_supplement_intakes_product
                        ON supplement_intakes(product_id, taken_at);
                    CREATE INDEX idx_supplement_intakes_time ON supplement_intakes(taken_at);
                    CREATE TABLE supplement_notes (
                        product_id INTEGER NOT NULL REFERENCES supplement_products(id),
                        entry_date TEXT NOT NULL, body TEXT NOT NULL,
                        PRIMARY KEY(product_id, entry_date)
                    );
                    INSERT INTO schema_migrations(version) VALUES (18);
                    COMMIT;
                """,
                )
            if not connection.execute(
                "SELECT 1 FROM schema_migrations WHERE version = 19"
            ).fetchone():
                execute_script(
                    connection,
                    """
                    BEGIN IMMEDIATE;
                    CREATE TABLE workout_sync_generation (
                        id INTEGER PRIMARY KEY CHECK (id = 1),
                        generation TEXT NOT NULL
                    );
                    ALTER TABLE exercise_sets ADD COLUMN operation_id TEXT;
                    CREATE TABLE workout_set_receipts (
                        operation_id TEXT PRIMARY KEY,
                        request TEXT NOT NULL,
                        response TEXT NOT NULL
                    );
                """,
                )
                connection.execute(
                    "INSERT INTO workout_sync_generation VALUES (1, ?)", (str(uuid.uuid4()),)
                )
                connection.execute("INSERT INTO schema_migrations(version) VALUES (19)")
                connection.commit()
            if not connection.execute(
                "SELECT 1 FROM schema_migrations WHERE version = 20"
            ).fetchone():
                member_columns = {
                    row["name"] for row in connection.execute("PRAGMA table_info(rotation_members)")
                }
                if "skipped_until" not in member_columns:
                    connection.execute("ALTER TABLE rotation_members ADD COLUMN skipped_until TEXT")
                connection.execute("INSERT INTO schema_migrations(version) VALUES (20)")
            if not connection.execute(
                "SELECT 1 FROM schema_migrations WHERE version = 21"
            ).fetchone():
                execute_script(
                    connection,
                    """
                    BEGIN IMMEDIATE;
                    ALTER TABLE supplement_products ADD COLUMN photo_revision TEXT;
                    CREATE TABLE supplement_photos (
                        product_id INTEGER PRIMARY KEY REFERENCES supplement_products(id)
                            ON DELETE CASCADE,
                        jpeg BLOB NOT NULL,
                        thumbnail_jpeg BLOB NOT NULL
                    );
                    INSERT INTO schema_migrations(version) VALUES (21);
                    COMMIT;
                """,
                )
            if not connection.execute(
                "SELECT 1 FROM schema_migrations WHERE version = 22"
            ).fetchone():
                connection.commit()
                with connection:
                    connection.execute("BEGIN IMMEDIATE")
                    connection.execute("""
                        CREATE TABLE supplement_schedule_periods (
                            id INTEGER PRIMARY KEY,
                            product_id INTEGER NOT NULL REFERENCES supplement_products(id)
                                ON DELETE CASCADE,
                            start_date TEXT NOT NULL, end_date TEXT,
                            anchor_date TEXT NOT NULL,
                            interval_days INTEGER NOT NULL CHECK(interval_days > 0),
                            daily_target TEXT,
                            CHECK(end_date IS NULL OR end_date > start_date),
                            UNIQUE(product_id, start_date)
                        )
                    """)
                    connection.execute("""
                        CREATE UNIQUE INDEX idx_supplement_open_period
                        ON supplement_schedule_periods(product_id) WHERE end_date IS NULL
                    """)
                    for row in connection.execute("SELECT * FROM supplement_products"):
                        end = (
                            self._supplement_date(row["archived_at"])
                            if row["archived_at"]
                            else None
                        )
                        if end is None or end > row["start_date"]:
                            self._insert_supplement_period(
                                connection,
                                row["id"],
                                row["start_date"],
                                end,
                                row["start_date"],
                                row["interval_days"],
                                row["daily_target"],
                            )
                    connection.execute("INSERT INTO schema_migrations(version) VALUES (22)")
            connection.execute(
                """
                INSERT OR IGNORE INTO backup_metadata(
                    id, app_id, format_version, created_at, category
                ) VALUES (1, ?, ?, ?, 'live')
                """,
                (BACKUP_APP_ID, BACKUP_FORMAT_VERSION, self._utc_now()),
            )
            connection.commit()

    def ledger_generation(self, connection: sqlite3.Connection | None = None) -> str:
        if connection is None:
            with self.connect() as current:
                return self.ledger_generation(current)
        return connection.execute("SELECT generation FROM workout_sync_generation").fetchone()[0]

    def _workout_timestamp(self, value: str) -> str:
        try:
            parsed = datetime.fromisoformat(value)
        except ValueError as exc:
            raise DomainError("Workout time must be an ISO date and time.") from exc
        if parsed.tzinfo is None:
            parsed = self._resolve_local_occurrence(parsed.date(), parsed.time())
        if parsed > self.now_local():
            raise DomainError("Workout times cannot be in the future.")
        return parsed.astimezone(UTC).isoformat(timespec="microseconds")

    def _workout_row(self, connection: sqlite3.Connection, workout_id: int) -> sqlite3.Row:
        row = connection.execute("SELECT * FROM workouts WHERE id = ?", (workout_id,)).fetchone()
        if row is None:
            raise DomainError("Workout not found.")
        return row

    def _workout_summary(self, connection: sqlite3.Connection, row: sqlite3.Row) -> dict:
        counts = connection.execute(
            "SELECT COUNT(DISTINCT x.id), COUNT(s.id) FROM workout_exercises x "
            "LEFT JOIN exercise_sets s ON s.workout_exercise_id = x.id WHERE x.workout_id = ?",
            (row["id"],),
        ).fetchone()
        return {
            "id": row["id"],
            "name": row["name"],
            "startedAt": row["started_at"],
            "endedAt": row["ended_at"],
            "exerciseCount": counts[0],
            "setCount": counts[1],
        }

    def workout(self, workout_id: int) -> dict:
        with self.connect() as connection:
            return self._workout_detail(connection, workout_id)

    def _workout_detail(self, connection: sqlite3.Connection, workout_id: int) -> dict:
        result = self._workout_summary(connection, self._workout_row(connection, workout_id))
        result["ledgerGeneration"] = self.ledger_generation(connection)
        result["exercises"] = []
        for row in connection.execute(
            "SELECT * FROM workout_exercises WHERE workout_id = ? ORDER BY position, id",
            (workout_id,),
        ).fetchall():
            exercise = self._exercise_row(connection, row["exercise_id"])
            serialized = self._serialize_exercise(exercise, connection)
            serialized["hasHistory"] = (
                connection.execute(
                    "SELECT 1 FROM exercise_sets WHERE exercise_id = ? LIMIT 1", (exercise["id"],)
                ).fetchone()
                is not None
            )
            result["exercises"].append(
                {
                    "id": row["id"],
                    "position": row["position"],
                    "exercise": serialized,
                    "sets": [
                        self._serialize_set(item)
                        for item in connection.execute(
                            "SELECT * FROM exercise_sets WHERE workout_exercise_id = ? "
                            "ORDER BY occurred_at, created_at, id",
                            (row["id"],),
                        ).fetchall()
                    ],
                }
            )
        return result

    def active_workout(self) -> dict | None:
        with self.connect() as connection:
            row = connection.execute("SELECT id FROM workouts WHERE ended_at IS NULL").fetchone()
            return self._workout_detail(connection, row["id"]) if row else None

    def list_workouts(self, before_id: int | None = None, limit: int = 20) -> dict:
        if not 1 <= limit <= 50:
            raise DomainError("Limit must be between 1 and 50.")
        with self.connect() as connection:
            rows = connection.execute(
                "SELECT * FROM workouts WHERE (? IS NULL OR id < ?) ORDER BY id DESC LIMIT ?",
                (before_id, before_id, limit + 1),
            ).fetchall()
            return {
                "items": [self._workout_summary(connection, row) for row in rows[:limit]],
                "nextBeforeId": rows[limit - 1]["id"] if len(rows) > limit else None,
            }

    def _workouts_for_day(self, connection: sqlite3.Connection, day_value: str) -> list[dict]:
        selected = date.fromisoformat(day_value)
        start = datetime.combine(selected, time.min, self.settings.timezone).astimezone(UTC)
        end = datetime.combine(
            selected + timedelta(days=1), time.min, self.settings.timezone
        ).astimezone(UTC)
        rows = connection.execute(
            "SELECT w.* FROM workouts w WHERE (w.started_at >= ? AND w.started_at < ?) "
            "OR EXISTS (SELECT 1 FROM workout_exercises x JOIN exercise_sets s "
            "ON s.workout_exercise_id = x.id WHERE x.workout_id = w.id AND s.entry_date = ?) "
            "ORDER BY w.started_at, w.id",
            (
                start.isoformat(timespec="microseconds"),
                end.isoformat(timespec="microseconds"),
                day_value,
            ),
        ).fetchall()
        return [self._workout_summary(connection, row) for row in rows]

    def _validate_workout_range(self, start: str, end: str | None) -> None:
        if end is not None and end < start:
            raise DomainError("Workout end must be at or after its start.")

    def create_workout(self, payload) -> dict:
        start = self._workout_timestamp(payload.startedAt) if payload.startedAt else self._utc_now()
        end = self._workout_timestamp(payload.endedAt) if payload.endedAt else None
        name = " ".join((payload.name or "Workout").split()) or "Workout"
        self._validate_workout_range(start, end)
        with self.connect() as connection:
            connection.execute("BEGIN IMMEDIATE")
            if end is None:
                active = connection.execute(
                    "SELECT id FROM workouts WHERE ended_at IS NULL"
                ).fetchone()
                if active:
                    return self._workout_detail(connection, active["id"])
            cursor = connection.execute(
                "INSERT INTO workouts(name, started_at, ended_at) VALUES (?, ?, ?)",
                (name, start, end),
            )
            result = self._workout_detail(connection, cursor.lastrowid)
            connection.commit()
            return result

    def _move_workout(
        self, connection: sqlite3.Connection, row: sqlite3.Row, target: date
    ) -> tuple[str, str]:
        zone = self.settings.timezone
        original = datetime.fromisoformat(row["started_at"]).astimezone(zone).date()
        offset = target - original

        def shift(timestamp: str) -> str:
            local = datetime.fromisoformat(timestamp).astimezone(zone)
            try:
                shifted = self._resolve_local_occurrence(local.date() + offset, local.time())
                return self._workout_timestamp(shifted.isoformat())
            except OverflowError as exc:
                raise DomainError("Workout date is out of range.") from exc

        start = shift(row["started_at"])
        end = shift(row["ended_at"])
        sets = connection.execute(
            "SELECT s.id, s.occurred_at FROM exercise_sets s "
            "JOIN workout_exercises x ON x.id = s.workout_exercise_id WHERE x.workout_id = ?",
            (row["id"],),
        ).fetchall()
        now = self._utc_now()
        for item in sets:
            occurred = shift(item["occurred_at"])
            day = datetime.fromisoformat(occurred).astimezone(zone).date()
            connection.execute(
                "UPDATE exercise_sets SET occurred_at=?, entry_date=?, updated_at=? WHERE id=?",
                (occurred, day.isoformat(), now, item["id"]),
            )
        return start, end

    def update_workout(self, workout_id: int, payload, *, finish: bool = False) -> dict:
        with self.connect() as connection:
            connection.execute("BEGIN IMMEDIATE")
            row = self._workout_row(connection, workout_id)
            if finish and row["ended_at"] is not None:
                return self._workout_detail(connection, workout_id)
            start = (
                self._workout_timestamp(payload.startedAt)
                if payload.startedAt
                else row["started_at"]
            )
            end = self._workout_timestamp(payload.endedAt) if payload.endedAt else row["ended_at"]
            target = getattr(payload, "moveToDate", None)
            if target is not None:
                if finish or row["ended_at"] is None:
                    raise DomainError("Finish the workout before moving it.")
                if payload.startedAt or payload.endedAt:
                    raise DomainError("Edit workout times separately from moving the workout.")
                start, end = self._move_workout(connection, row, self._parse_day(target))
            elif payload.startedAt:
                zone = self.settings.timezone
                original = datetime.fromisoformat(row["started_at"]).astimezone(zone)
                if datetime.fromisoformat(start).astimezone(zone).date() != original.date():
                    raise DomainError("Use the workout date to move a completed workout.")
            if finish:
                end = end or self._utc_now()
            self._validate_workout_range(start, end)
            bounds = connection.execute(
                "SELECT MIN(s.occurred_at), MAX(s.occurred_at), COUNT(s.id) FROM exercise_sets s "
                "JOIN workout_exercises x ON x.id = s.workout_exercise_id WHERE x.workout_id = ?",
                (workout_id,),
            ).fetchone()
            if (finish or (row["ended_at"] is None and end is not None)) and not bounds[2]:
                raise DomainError("Log at least one set or discard this empty workout.")
            if bounds[2] and (bounds[0] < start or (end is not None and bounds[1] > end)):
                raise DomainError("Workout times must contain all its saved sets.")
            name = (
                row["name"]
                if payload.name is None
                else (" ".join(payload.name.split()) or "Workout")
            )
            connection.execute(
                "UPDATE workouts SET name = ?, started_at = ?, ended_at = ? WHERE id = ?",
                (name, start, end, workout_id),
            )
            result = self._workout_detail(connection, workout_id)
            connection.commit()
            return result

    def delete_workout(self, workout_id: int, confirmation: str | None) -> None:
        with self.connect() as connection:
            connection.execute("BEGIN IMMEDIATE")
            summary = self._workout_summary(connection, self._workout_row(connection, workout_id))
            if summary["setCount"] and confirmation != "DELETE":
                raise DomainError("Confirm deletion of this workout and its sets.")
            connection.execute("DELETE FROM workouts WHERE id = ?", (workout_id,))
            connection.commit()

    def add_workout_exercise(self, workout_id: int, exercise_id: int) -> dict:
        with self.connect() as connection:
            connection.execute("BEGIN IMMEDIATE")
            self._workout_row(connection, workout_id)
            if self._exercise_row(connection, exercise_id)["archived_at"]:
                raise DomainError("Restore this exercise before adding it to a workout.")
            connection.execute(
                "INSERT OR IGNORE INTO workout_exercises(workout_id, exercise_id, position) "
                "VALUES (?, ?, (SELECT COALESCE(MAX(position), -1) + 1 FROM workout_exercises "
                "WHERE workout_id = ?))",
                (workout_id, exercise_id, workout_id),
            )
            result = self._workout_detail(connection, workout_id)
            connection.commit()
            return result

    def reorder_workout_exercises(self, workout_id: int, ids: list[int]) -> dict:
        with self.connect() as connection:
            connection.execute("BEGIN IMMEDIATE")
            self._workout_row(connection, workout_id)
            existing = [
                row[0]
                for row in connection.execute(
                    "SELECT id FROM workout_exercises WHERE workout_id = ?", (workout_id,)
                )
            ]
            if len(ids) != len(existing) or set(ids) != set(existing):
                raise DomainError("Include each workout exercise exactly once.")
            connection.executemany(
                "UPDATE workout_exercises SET position = ? WHERE id = ?",
                [(index, item) for index, item in enumerate(ids)],
            )
            result = self._workout_detail(connection, workout_id)
            connection.commit()
            return result

    def remove_workout_exercise(
        self, workout_id: int, entry_id: int, confirmation: str | None
    ) -> None:
        with self.connect() as connection:
            connection.execute("BEGIN IMMEDIATE")
            self._workout_member(connection, workout_id, entry_id)
            if (
                confirmation != "DELETE"
                and connection.execute(
                    "SELECT 1 FROM exercise_sets WHERE workout_exercise_id = ? LIMIT 1", (entry_id,)
                ).fetchone()
            ):
                raise DomainError("Confirm removal of this exercise and its sets.")
            connection.execute("DELETE FROM workout_exercises WHERE id = ?", (entry_id,))
            connection.commit()

    def _workout_member(
        self, connection: sqlite3.Connection, workout_id: int, entry_id: int
    ) -> sqlite3.Row:
        row = connection.execute(
            "SELECT * FROM workout_exercises WHERE id = ? AND workout_id = ?",
            (entry_id, workout_id),
        ).fetchone()
        if row is None:
            raise DomainError("Workout exercise not found.")
        return row

    def _validate_workout_set(
        self, connection: sqlite3.Connection, entry_id: int, exercise_id: int, occurred_at: str
    ) -> None:
        row = connection.execute(
            "SELECT w.* FROM workouts w JOIN workout_exercises x ON x.workout_id = w.id "
            "WHERE x.id = ? AND x.exercise_id = ?",
            (entry_id, exercise_id),
        ).fetchone()
        if row is None:
            raise DomainError("Workout exercise not found.")
        if occurred_at < row["started_at"] or (row["ended_at"] and occurred_at > row["ended_at"]):
            raise DomainError("Set time must be within the workout's start and end times.")

    def add_workout_set(self, workout_id: int, entry_id: int, payload) -> dict:
        with self.connect() as connection:
            connection.execute("BEGIN IMMEDIATE")
            receipt = None
            if getattr(payload, "operationId", None) is not None:
                if str(payload.ledgerGeneration) != self.ledger_generation(connection):
                    raise WorkoutSetConflict("This set was saved before the ledger was replaced.")
                operation_id = str(payload.operationId)
                request = json.dumps(
                    [workout_id, entry_id, payload.model_dump(mode="json")], sort_keys=True
                )
                existing = connection.execute(
                    "SELECT request, response FROM workout_set_receipts WHERE operation_id = ?",
                    (operation_id,),
                ).fetchone()
                if existing is not None:
                    if existing["request"] != request:
                        raise WorkoutSetConflict("This save ID belongs to a different set.")
                    return json.loads(existing["response"])
                receipt = (operation_id, request)
            member = self._workout_member(connection, workout_id, entry_id)
            return self._add_set(
                connection,
                member["exercise_id"],
                "",
                payload,
                workout_exercise_id=entry_id,
                receipt=receipt,
            )

    def _utc_now(self) -> str:
        return datetime.now(UTC).isoformat(timespec="microseconds")

    def now_local(self) -> datetime:
        return datetime.now(self.settings.timezone)

    def today(self) -> date:
        return self.now_local().date()

    def _parse_day(self, value: str) -> date:
        if not re.fullmatch(r"\d{4}-\d{2}-\d{2}", value):
            raise DomainError("Date must use YYYY-MM-DD.")
        try:
            parsed = date.fromisoformat(value)
        except ValueError as exc:
            raise DomainError("Date must use YYYY-MM-DD.") from exc
        if parsed > self.today():
            raise DomainError("Future dates cannot contain journal entries or exercise sets.")
        return parsed

    @staticmethod
    def _parse_positive_millimetres(
        value: str | None, label: str, maximum_centimetres: Decimal
    ) -> int | None:
        if value is None or not value.strip():
            return None
        try:
            centimetres = Decimal(value.strip().replace(",", "."))
        except InvalidOperation as exc:
            raise DomainError(f"{label} must be a valid number.") from exc
        if not centimetres.is_finite():
            raise DomainError(f"{label} must be a finite number.")
        if centimetres <= 0:
            raise DomainError(f"{label} must be positive.")
        if centimetres > maximum_centimetres:
            raise DomainError(f"{label} must be at most {maximum_centimetres:,} cm.")
        millimetres = int((centimetres * 10).quantize(Decimal(1), rounding=ROUND_HALF_UP))
        if millimetres <= 0:
            raise DomainError(f"{label} is too small.")
        return millimetres

    @staticmethod
    def _format_millimetres(value: int | None) -> str | None:
        if value is None:
            return None
        return format((Decimal(value) / Decimal(10)).normalize(), "f")

    def profile(self) -> dict:
        with self.connect() as connection:
            row = connection.execute(
                "SELECT height_mm, date_of_birth FROM profile_settings WHERE id = 1"
            ).fetchone()
        birth_date = (
            date.fromisoformat(row["date_of_birth"]) if row and row["date_of_birth"] else None
        )
        age = None
        if birth_date:
            today = self.today()
            age = (
                today.year
                - birth_date.year
                - ((today.month, today.day) < (birth_date.month, birth_date.day))
            )
        return {
            "heightCm": self._format_millimetres(row["height_mm"]) if row else None,
            "dateOfBirth": birth_date.isoformat() if birth_date else None,
            "age": age,
        }

    def update_profile(self, payload) -> dict:
        height_mm = self._parse_positive_millimetres(payload.heightCm, "Height", MAX_HEIGHT_CM)
        birth_date = None
        if payload.dateOfBirth:
            if not re.fullmatch(r"\d{4}-\d{2}-\d{2}", payload.dateOfBirth):
                raise DomainError("Date of birth must use YYYY-MM-DD.")
            try:
                birth_date = date.fromisoformat(payload.dateOfBirth)
            except ValueError as exc:
                raise DomainError("Date of birth must use YYYY-MM-DD.") from exc
            if birth_date > self.today():
                raise DomainError("Date of birth cannot be in the future.")
        with self.connect() as connection:
            connection.execute(
                """INSERT INTO profile_settings(id, height_mm, date_of_birth) VALUES (1, ?, ?)
                ON CONFLICT(id) DO UPDATE SET height_mm=excluded.height_mm,
                    date_of_birth=excluded.date_of_birth""",
                (height_mm, birth_date.isoformat() if birth_date else None),
            )
            connection.commit()
        return self.profile()

    @staticmethod
    def _measurement_summary(row: sqlite3.Row) -> dict:
        return {
            "id": row["id"],
            "date": row["entry_date"],
            "measurementType": row["measurement_type"],
            "weightKg": format_weight(row["weight_grams"]),
            "waistCm": RostamDatabase._format_millimetres(row["waist_mm"]),
            "createdAt": row["created_at"],
            "updatedAt": row["updated_at"],
        }

    @staticmethod
    def _bounded_limit(limit: int, maximum: int) -> int:
        if limit < 1 or limit > maximum:
            raise DomainError(f"Limit must be between 1 and {maximum}.")
        return limit

    def body_measurement_page(
        self, before_date: str | None, before_id: int | None, limit: int
    ) -> dict:
        limit = self._bounded_limit(limit, 100)
        if (before_date is None) != (before_id is None):
            raise DomainError("Both measurement cursor values are required.")
        if before_date is not None:
            self._parse_day(before_date)
        where = "WHERE (entry_date < ? OR (entry_date = ? AND id < ?))" if before_date else ""
        params = (before_date, before_date, before_id, limit + 1) if before_date else (limit + 1,)
        with self.connect() as connection:
            rows = connection.execute(
                f"SELECT * FROM body_measurements {where} ORDER BY entry_date DESC, id DESC LIMIT ?",
                params,
            ).fetchall()
        has_more = len(rows) > limit
        items = rows[:limit]
        last = items[-1] if has_more and items else None
        return {
            "items": [self._measurement_summary(row) for row in items],
            "nextBeforeDate": last["entry_date"] if last else None,
            "nextBeforeId": last["id"] if last else None,
        }

    def body_measurement_trends(self) -> dict:
        """Return latest values and at most 100 chronological trend buckets per metric."""
        with self.connect() as connection:
            latest = {}
            trends = {}
            for metric, column in (
                ("weight", "weight_grams"),
                ("waist", "waist_mm"),
            ):
                rows = connection.execute(
                    f"""WITH ranked AS (
                        SELECT entry_date, {column} AS value,
                            NTILE(100) OVER (ORDER BY entry_date, id) AS bucket
                        FROM body_measurements WHERE {column} IS NOT NULL
                    ) SELECT MIN(entry_date) AS date, AVG(value) AS value
                    FROM ranked GROUP BY bucket ORDER BY MIN(entry_date)"""
                ).fetchall()
                current = connection.execute(
                    f"SELECT entry_date, {column} AS value FROM body_measurements "
                    f"WHERE {column} IS NOT NULL ORDER BY entry_date DESC, id DESC LIMIT 1"
                ).fetchone()
                latest[metric] = (
                    {
                        "date": current["entry_date"],
                        "value": format_weight(current["value"])
                        if metric == "weight"
                        else self._format_millimetres(current["value"]),
                    }
                    if current
                    else None
                )
                trends[metric] = [
                    {
                        "date": row["date"],
                        "value": format_weight(round(row["value"]))
                        if metric == "weight"
                        else self._format_millimetres(round(row["value"])),
                    }
                    for row in rows
                ]
        return {"latest": latest, "trends": trends}

    def create_body_measurement(self, payload) -> dict:
        self._parse_day(payload.date)
        weight_grams = parse_weight_grams(payload.weightKg, allow_blank=True)
        if weight_grams == 0:
            raise DomainError("Weight must be positive.")
        waist_mm = self._parse_positive_millimetres(
            payload.waistCm, "Waist circumference", MAX_WAIST_CM
        )
        if (weight_grams is None) == (waist_mm is None):
            raise DomainError("Record exactly one measurement.")
        measurement_type = "weight" if weight_grams is not None else "waist"
        now = self._utc_now()
        try:
            with self.connect() as connection:
                cursor = connection.execute(
                    """INSERT INTO body_measurements(
                        entry_date, measurement_type, weight_grams, waist_mm, created_at, updated_at
                    ) VALUES (?, ?, ?, ?, ?, ?)""",
                    (payload.date, measurement_type, weight_grams, waist_mm, now, now),
                )
                connection.commit()
                row = connection.execute(
                    "SELECT * FROM body_measurements WHERE id = ?", (cursor.lastrowid,)
                ).fetchone()
        except sqlite3.IntegrityError as exc:
            raise DomainError(
                f"A {measurement_type} measurement already exists for this date."
            ) from exc
        return self._measurement_summary(row)

    def update_body_measurement(self, measurement_id: int, payload) -> dict:
        self._parse_day(payload.date)
        weight_grams = parse_weight_grams(payload.weightKg, allow_blank=True)
        if weight_grams == 0:
            raise DomainError("Weight must be positive.")
        waist_mm = self._parse_positive_millimetres(
            payload.waistCm, "Waist circumference", MAX_WAIST_CM
        )
        if (weight_grams is None) == (waist_mm is None):
            raise DomainError("Record exactly one measurement.")
        measurement_type = "weight" if weight_grams is not None else "waist"
        try:
            with self.connect() as connection:
                cursor = connection.execute(
                    """UPDATE body_measurements SET entry_date = ?, measurement_type = ?, weight_grams = ?,
                    waist_mm = ?, updated_at = ? WHERE id = ?""",
                    (
                        payload.date,
                        measurement_type,
                        weight_grams,
                        waist_mm,
                        self._utc_now(),
                        measurement_id,
                    ),
                )
                if cursor.rowcount == 0:
                    raise DomainError("Measurement not found.")
                connection.commit()
                row = connection.execute(
                    "SELECT * FROM body_measurements WHERE id = ?", (measurement_id,)
                ).fetchone()
        except sqlite3.IntegrityError as exc:
            raise DomainError(
                f"A {measurement_type} measurement already exists for this date."
            ) from exc
        return self._measurement_summary(row)

    def delete_body_measurement(self, measurement_id: int) -> None:
        with self.connect() as connection:
            cursor = connection.execute(
                "DELETE FROM body_measurements WHERE id = ?", (measurement_id,)
            )
            if cursor.rowcount == 0:
                raise DomainError("Measurement not found.")
            connection.commit()

    @staticmethod
    def _photo_summary(row: sqlite3.Row) -> dict:
        return {
            "id": row["id"],
            "date": row["entry_date"],
            "displayOrder": row["display_order"],
            "width": row["width"],
            "height": row["height"],
            "createdAt": row["created_at"],
            "thumbnailUrl": f"/api/photos/{row['id']}/thumbnail",
            "url": f"/api/photos/{row['id']}",
        }

    def update_daily_note(self, day_value: str, body: str) -> dict:
        self._parse_day(day_value)
        if len(body) > MAX_DAILY_NOTE_LENGTH:
            raise DomainError(f"Daily notes must be at most {MAX_DAILY_NOTE_LENGTH:,} characters.")
        with self.connect() as connection:
            if not body.strip():
                connection.execute("DELETE FROM daily_notes WHERE entry_date = ?", (day_value,))
                connection.commit()
                return {"date": day_value, "dailyNote": None}
            now = self._utc_now()
            connection.execute(
                """INSERT INTO daily_notes(entry_date, body, created_at, updated_at) VALUES (?, ?, ?, ?)
                ON CONFLICT(entry_date) DO UPDATE SET body=excluded.body, updated_at=excluded.updated_at""",
                (day_value, body, now, now),
            )
            connection.commit()
        return {"date": day_value, "dailyNote": body}

    def delete_daily_note(self, day_value: str) -> None:
        self._parse_day(day_value)
        with self.connect() as connection:
            connection.execute("DELETE FROM daily_notes WHERE entry_date = ?", (day_value,))
            connection.commit()

    def list_daily_notes(self, before_date: str | None = None, limit: int = 30) -> dict:
        limit = self._bounded_limit(limit, 100)
        if before_date is not None:
            self._parse_day(before_date)
        where = "WHERE entry_date < ?" if before_date else ""
        params = (before_date, limit + 1) if before_date else (limit + 1,)
        with self.connect() as connection:
            rows = connection.execute(
                f"SELECT * FROM daily_notes {where} ORDER BY entry_date DESC LIMIT ?", params
            ).fetchall()
        has_more = len(rows) > limit
        items = [
            {
                "date": row["entry_date"],
                "body": row["body"],
                "createdAt": row["created_at"],
                "updatedAt": row["updated_at"],
            }
            for row in rows[:limit]
        ]
        return {"items": items, "nextBeforeDate": items[-1]["date"] if has_more else None}

    def _process_photo(
        self, source: bytes, *, max_edge: int = MAX_PHOTO_EDGE
    ) -> tuple[bytes, bytes, int, int]:
        if not source:
            raise DomainError("Choose an image to upload.")
        if len(source) > MAX_PHOTO_BYTES:
            raise DomainError("Each source photo must be 50 MiB or smaller.")
        with IMAGE_PROCESSING_SLOTS:
            try:
                with Image.open(BytesIO(source)) as opened:
                    if opened.format not in {"JPEG", "PNG", "HEIF", "WEBP"}:
                        raise DomainError("Photos must be JPEG, PNG, HEIC, or WebP images.")
                    if opened.width * opened.height > MAX_DECODED_IMAGE_PIXELS:
                        raise DomainError("Images must be 80 megapixels or smaller.")
                    image = ImageOps.exif_transpose(opened)
                    if image.mode in {"RGBA", "LA"} or "transparency" in image.info:
                        background = Image.new("RGB", image.size, "#fffaf0")
                        alpha = image.convert("RGBA")
                        background.paste(alpha, mask=alpha.getchannel("A"))
                        image = background
                    else:
                        image = image.convert("RGB")
                    image.thumbnail((max_edge, max_edge), Image.Resampling.LANCZOS)
                    width, height = image.size
                    full = BytesIO()
                    image.save(full, format="JPEG", quality=82, optimize=True)
                    if full.tell() > MAX_STORED_PHOTO_BYTES:
                        raise DomainError("This photo is still too large after compression.")
                    thumbnail = image.copy()
                    thumbnail.thumbnail((THUMBNAIL_EDGE, THUMBNAIL_EDGE), Image.Resampling.LANCZOS)
                    thumb = BytesIO()
                    thumbnail.save(thumb, format="JPEG", quality=82, optimize=True)
                    return full.getvalue(), thumb.getvalue(), width, height
            except DomainError:
                raise
            except (
                Image.DecompressionBombError,
                UnidentifiedImageError,
                OSError,
                ValueError,
            ) as exc:
                raise DomainError("Photos must be valid JPEG, PNG, HEIC, or WebP images.") from exc

    def _prune_exercise_images(self, connection: sqlite3.Connection) -> None:
        # Keep recent uploads available while an exercise editor is still open.
        connection.execute(
            "DELETE FROM exercise_images WHERE julianday(created_at) < julianday('now', '-1 day') "
            "AND NOT EXISTS (SELECT 1 FROM exercises WHERE image_key = exercise_images.image_key)"
        )

    def _validate_exercise_image(self, connection: sqlite3.Connection, key: str | None) -> None:
        if (
            key
            and key.startswith("custom:")
            and not connection.execute(
                "SELECT 1 FROM exercise_images WHERE image_key = ?", (key,)
            ).fetchone()
        ):
            raise DomainError("Custom exercise picture not found.")

    def store_exercise_image(self, source: bytes) -> str:
        jpeg, _, _, _ = self._process_photo(source, max_edge=MAX_EXERCISE_IMAGE_EDGE)
        image_key = f"custom:{uuid.uuid4().hex}"
        with self.connect() as connection:
            self._prune_exercise_images(connection)
            connection.execute(
                "INSERT INTO exercise_images(image_key, jpeg, created_at) VALUES (?, ?, ?)",
                (image_key, jpeg, self._utc_now()),
            )
            connection.commit()
        return image_key

    def exercise_image_data(self, image_key: str) -> bytes:
        with self.connect() as connection:
            row = connection.execute(
                "SELECT jpeg FROM exercise_images WHERE image_key = ?", (image_key,)
            ).fetchone()
        if row is None:
            raise DomainError("Exercise picture not found.")
        return row["jpeg"]

    def add_daily_photos(self, day_value: str, uploads: list[bytes]) -> list[dict]:
        self._parse_day(day_value)
        if not uploads:
            raise DomainError("Choose at least one photo.")
        processed = [self._process_photo(upload) for upload in uploads]
        with self.connect() as connection:
            connection.execute("BEGIN IMMEDIATE")
            count = connection.execute(
                "SELECT COUNT(*) FROM daily_photos WHERE entry_date = ?", (day_value,)
            ).fetchone()[0]
            if count + len(processed) > MAX_PHOTOS_PER_DAY:
                raise DomainError(f"A day can contain at most {MAX_PHOTOS_PER_DAY} photos.")
            now = self._utc_now()
            for offset, (jpeg, thumbnail, width, height) in enumerate(processed):
                connection.execute(
                    """INSERT INTO daily_photos(entry_date, display_order, jpeg, thumbnail_jpeg, width, height, created_at)
                    VALUES (?, ?, ?, ?, ?, ?, ?)""",
                    (day_value, count + offset + 1, jpeg, thumbnail, width, height, now),
                )
            connection.commit()
            rows = connection.execute(
                f"SELECT {PHOTO_SUMMARY_SELECT} FROM daily_photos "
                "WHERE entry_date = ? ORDER BY display_order",
                (day_value,),
            ).fetchall()
        return [self._photo_summary(row) for row in rows]

    def list_daily_photos(self, day_value: str) -> list[dict]:
        self._parse_day(day_value)
        with self.connect() as connection:
            rows = connection.execute(
                f"SELECT {PHOTO_SUMMARY_SELECT} FROM daily_photos "
                "WHERE entry_date = ? ORDER BY display_order",
                (day_value,),
            ).fetchall()
        return [self._photo_summary(row) for row in rows]

    def list_photos(self, before_date: str | None = None, limit: int = 20) -> dict:
        limit = self._bounded_limit(limit, 100)
        if before_date is not None:
            self._parse_day(before_date)
        where = "WHERE entry_date < ?" if before_date else ""
        params = (before_date, limit + 1) if before_date else (limit + 1,)
        with self.connect() as connection:
            dates = connection.execute(
                f"SELECT DISTINCT entry_date FROM daily_photos {where} "
                "ORDER BY entry_date DESC LIMIT ?",
                params,
            ).fetchall()
            has_more = len(dates) > limit
            selected_dates = [row["entry_date"] for row in dates[:limit]]
            rows = (
                connection.execute(
                    f"SELECT {PHOTO_SUMMARY_SELECT} FROM daily_photos "
                    f"WHERE entry_date IN ({','.join('?' for _ in selected_dates)}) "
                    "ORDER BY entry_date DESC, display_order",
                    selected_dates,
                ).fetchall()
                if selected_dates
                else []
            )
        grouped: dict[str, list[dict]] = {}
        for row in rows:
            grouped.setdefault(row["entry_date"], []).append(self._photo_summary(row))
        items = [{"date": day, "photos": photos} for day, photos in grouped.items()]
        return {"items": items, "nextBeforeDate": items[-1]["date"] if has_more else None}

    def photo_data(self, photo_id: int, *, thumbnail: bool) -> bytes:
        column = "thumbnail_jpeg" if thumbnail else "jpeg"
        with self.connect() as connection:
            row = connection.execute(
                f"SELECT {column} FROM daily_photos WHERE id = ?", (photo_id,)
            ).fetchone()
        if row is None:
            raise DomainError("Photo not found.")
        return row[column]

    def delete_daily_photo(self, photo_id: int) -> None:
        with self.connect() as connection:
            row = connection.execute(
                "SELECT entry_date, display_order FROM daily_photos WHERE id = ?", (photo_id,)
            ).fetchone()
            if row is None:
                raise DomainError("Photo not found.")
            self._parse_day(row["entry_date"])
            connection.execute("DELETE FROM daily_photos WHERE id = ?", (photo_id,))
            connection.execute(
                "UPDATE daily_photos SET display_order = display_order - 1 WHERE entry_date = ? AND display_order > ?",
                (row["entry_date"], row["display_order"]),
            )
            connection.commit()

    def _resolve_local_occurrence(self, day: date, parsed_time: time) -> datetime:
        naive = datetime.combine(day, parsed_time)
        candidates: dict[datetime, datetime] = {}
        for fold in (0, 1):
            candidate = naive.replace(tzinfo=self.settings.timezone, fold=fold)
            round_trip = candidate.astimezone(UTC).astimezone(self.settings.timezone)
            if round_trip.replace(tzinfo=None) == naive:
                candidates[candidate.astimezone(UTC)] = candidate
        if not candidates:
            raise DomainError("Time does not exist in the configured timezone on this date.")
        if len(candidates) > 1:
            raise DomainError("Time is ambiguous in the configured timezone on this date.")
        return next(iter(candidates.values()))

    def _occurrence(self, day_value: str, time_value: str | None) -> str:
        day = self._parse_day(day_value)
        now = self.now_local()
        if time_value is None:
            local = now if day == now.date() else self._resolve_local_occurrence(day, now.time())
        else:
            if not re.fullmatch(r"\d{2}:\d{2}", time_value):
                raise DomainError("Time must use HH:MM.")
            try:
                parsed_time = time.fromisoformat(time_value)
            except ValueError as exc:
                raise DomainError("Time must be valid.") from exc
            local = self._resolve_local_occurrence(day, parsed_time)
        if local > now:
            raise DomainError("Exercise sets cannot occur in the future.")
        return local.astimezone(UTC).isoformat(timespec="microseconds")

    def _local_time(self, occurred_at: str) -> str:
        parsed = datetime.fromisoformat(occurred_at)
        return parsed.astimezone(self.settings.timezone).strftime("%H:%M")

    def _exercise_row(self, connection: sqlite3.Connection, exercise_id: int) -> sqlite3.Row:
        row = connection.execute("SELECT * FROM exercises WHERE id = ?", (exercise_id,)).fetchone()
        if row is None:
            raise DomainError("Exercise not found.")
        return row

    def _validate_exercise_features(
        self,
        equipment: str | None,
        custom_equipment: str | None,
        allow_bodyweight: bool,
    ) -> tuple[str | None, str | None]:
        if equipment is None:
            if not allow_bodyweight:
                raise DomainError("An exercise must allow bodyweight or use equipment.")
            return None, None
        if equipment not in EQUIPMENT:
            raise DomainError("Choose equipment.")
        custom = " ".join((custom_equipment or "").split()) or None
        if equipment == "other" and custom is None:
            raise DomainError("Name the custom equipment.")
        if equipment != "other":
            custom = None
        return equipment, custom

    def _validate_set(
        self,
        exercise: sqlite3.Row,
        repetitions: int | None,
        duration_minutes: int | None,
        duration_seconds: int | None,
        hold_minutes: int | None,
        hold_seconds: int | None,
        resistance_kind: str,
        weight_kg: str | None,
    ) -> tuple[int | None, int | None, int | None, str, int | None, str | None, str | None]:
        if exercise["measurement_type"] == "repetitions":
            if any(
                value is not None
                for value in (duration_minutes, duration_seconds, hold_minutes, hold_seconds)
            ):
                raise DomainError("A repetition exercise cannot contain a duration.")
            if repetitions is None or repetitions <= 0:
                raise DomainError("Repetitions must be a positive whole number.")
            if repetitions > MAX_REPETITIONS:
                raise DomainError(f"Repetitions must be at most {MAX_REPETITIONS:,}.")
            measured_reps, measured_duration, measured_hold = repetitions, None, None
        elif exercise["measurement_type"] == "duration":
            if repetitions is not None or hold_minutes is not None or hold_seconds is not None:
                raise DomainError("A duration exercise cannot contain repetitions.")
            minutes = duration_minutes or 0
            seconds = duration_seconds or 0
            if minutes < 0 or seconds < 0 or seconds > 59:
                raise DomainError("Duration seconds must be between 0 and 59.")
            total = minutes * 60 + seconds
            if total <= 0 or total > 86400:
                raise DomainError("Duration must be between 1 second and 24 hours.")
            measured_reps, measured_duration, measured_hold = None, total, None
        else:
            if duration_minutes is not None or duration_seconds is not None:
                raise DomainError("A timed repetition exercise cannot contain a duration.")
            if repetitions is None or repetitions <= 0:
                raise DomainError("Repetitions must be a positive whole number.")
            if repetitions > MAX_REPETITIONS:
                raise DomainError(f"Repetitions must be at most {MAX_REPETITIONS:,}.")
            minutes = hold_minutes or 0
            seconds = hold_seconds or 0
            if minutes < 0 or seconds < 0 or seconds > 59:
                raise DomainError("Hold seconds must be between 0 and 59.")
            total = minutes * 60 + seconds
            if total <= 0 or total > 86400:
                raise DomainError("Hold duration must be between 1 second and 24 hours.")
            measured_reps, measured_duration, measured_hold = repetitions, None, total

        if resistance_kind == "bodyweight":
            if not exercise["allow_bodyweight"]:
                raise DomainError("Bodyweight is not allowed for this exercise.")
            return measured_reps, measured_duration, measured_hold, "bodyweight", None, None, None
        equipment = exercise["equipment"]
        custom = exercise["custom_equipment"]
        if equipment is None:
            raise DomainError("This exercise does not use equipment.")
        weight = parse_weight_grams(weight_kg, allow_blank=False)
        if weight == 0:
            if not exercise["allow_bodyweight"]:
                raise DomainError("Weight must be greater than zero for this exercise.")
            return measured_reps, measured_duration, measured_hold, "bodyweight", None, None, None
        return (
            measured_reps,
            measured_duration,
            measured_hold,
            "external",
            weight,
            equipment,
            custom,
        )

    def _exercise_muscles(
        self, connection: sqlite3.Connection, exercise_id: int
    ) -> tuple[str | None, list[str]]:
        rows = connection.execute(
            "SELECT muscle_slug, role FROM exercise_muscles "
            "WHERE exercise_id = ? ORDER BY role, muscle_slug",
            (exercise_id,),
        ).fetchall()
        primary = next((row["muscle_slug"] for row in rows if row["role"] == "primary"), None)
        return primary, [row["muscle_slug"] for row in rows if row["role"] == "secondary"]

    def _validate_muscles(
        self, primary: str | None, secondary: list[str]
    ) -> tuple[str | None, list[str]]:
        primary = primary or None
        if primary is not None and primary not in MUSCLE_SLUGS:
            raise DomainError("Choose a valid primary muscle group.")
        if any(muscle not in MUSCLE_SLUGS for muscle in secondary):
            raise DomainError("Choose valid secondary muscle groups.")
        if len(set(secondary)) != len(secondary):
            raise DomainError("Secondary muscle groups must be unique.")
        if primary in secondary:
            raise DomainError("A primary muscle group cannot also be secondary.")
        return primary, sorted(secondary)

    def _replace_exercise_muscles(
        self,
        connection: sqlite3.Connection,
        exercise_id: int,
        primary: str | None,
        secondary: list[str],
    ) -> None:
        primary, secondary = self._validate_muscles(primary, secondary)
        connection.execute("DELETE FROM exercise_muscles WHERE exercise_id = ?", (exercise_id,))
        if primary:
            connection.execute(
                "INSERT INTO exercise_muscles(exercise_id, muscle_slug, role) VALUES (?, ?, 'primary')",
                (exercise_id, primary),
            )
        connection.executemany(
            "INSERT INTO exercise_muscles(exercise_id, muscle_slug, role) "
            "VALUES (?, ?, 'secondary')",
            [(exercise_id, muscle) for muscle in secondary],
        )

    def _serialize_exercise(self, row: sqlite3.Row, connection: sqlite3.Connection) -> dict:
        try:
            has_history = bool(row["has_history"])
        except IndexError:
            has_history = False
        primary, secondary = self._exercise_muscles(connection, row["id"])
        return {
            "id": row["id"],
            "name": row["name"],
            "baseName": row["base_name"],
            "measurementType": row["measurement_type"],
            "equipment": row["equipment"],
            "customEquipment": row["custom_equipment"],
            "allowBodyweight": bool(row["allow_bodyweight"]),
            "imageKey": row["image_key"],
            "exerciseNote": row["exercise_note"],
            "archivedAt": row["archived_at"],
            "hasHistory": has_history,
            "primaryMuscle": primary,
            "secondaryMuscles": secondary,
            "recommendationPausedUntil": row["recommendation_paused_until"],
            "recommendationPausedForever": bool(row["recommendation_paused_forever"]),
        }

    def _serialize_set(self, row: sqlite3.Row) -> dict:
        duration = row["duration_seconds"]
        hold = row["hold_seconds"]
        return {
            **({"operationId": row["operation_id"]} if row["operation_id"] else {}),
            "id": row["id"],
            "exerciseId": row["exercise_id"],
            "workoutExerciseId": row["workout_exercise_id"],
            "date": row["entry_date"],
            "occurredAt": row["occurred_at"],
            "time": self._local_time(row["occurred_at"]),
            "repetitions": row["repetitions"],
            "durationMinutes": None if duration is None else duration // 60,
            "durationSeconds": None if duration is None else duration % 60,
            "holdMinutes": None if hold is None else hold // 60,
            "holdSeconds": None if hold is None else hold % 60,
            "resistanceKind": row["resistance_kind"],
            "weightKg": format_weight(row["weight_grams"]),
            "equipment": row["equipment"],
            "customEquipment": row["custom_equipment"],
            "createdAt": row["created_at"],
        }

    def list_exercises(self, status: str, query: str, measurement_type: str | None) -> list[dict]:
        if status not in {"active", "archived", "all"}:
            raise DomainError("Invalid exercise status.")
        clauses: list[str] = []
        params: list[str] = []
        if status == "active":
            clauses.append("archived_at IS NULL")
        elif status == "archived":
            clauses.append("archived_at IS NOT NULL")
        if query.strip():
            clauses.append("normalized_name LIKE ?")
            params.append(f"%{normalize_name(query)[1]}%")
        if measurement_type:
            if measurement_type not in {"repetitions", "duration", "timed_repetitions"}:
                raise DomainError("Invalid measurement type.")
            clauses.append("measurement_type = ?")
            params.append(measurement_type)
        where = f"WHERE {' AND '.join(clauses)}" if clauses else ""
        with self.connect() as connection:
            rows = connection.execute(
                f"""
                SELECT e.*, EXISTS(
                    SELECT 1 FROM exercise_sets s WHERE s.exercise_id = e.id
                ) AS has_history
                FROM exercises e {where} ORDER BY normalized_name
                """,
                params,
            ).fetchall()
            return [self._serialize_exercise(row, connection) for row in rows]

    def _last_done_dates(
        self, connection: sqlite3.Connection, exercise_ids: list[int], day_value: str
    ) -> dict[int, str]:
        if not exercise_ids:
            return {}
        placeholders = ",".join("?" for _ in exercise_ids)
        return {
            row["exercise_id"]: row["last_done_date"]
            for row in connection.execute(
                f"SELECT exercise_id, MAX(entry_date) AS last_done_date FROM exercise_sets "
                f"WHERE exercise_id IN ({placeholders}) AND entry_date <= ? GROUP BY exercise_id",
                (*exercise_ids, day_value),
            )
        }

    def exercise_recommendations(
        self,
        day_value: str,
        query: str,
        measurement_type: str | None,
        muscle_group: str | None,
        muscle_role: str,
        include_paused: bool,
        sort: str,
    ) -> dict:
        day = self._parse_day(day_value)
        if measurement_type and measurement_type not in {
            "repetitions",
            "duration",
            "timed_repetitions",
        }:
            raise DomainError("Invalid measurement type.")
        if muscle_group and muscle_group not in MUSCLE_SLUGS:
            raise DomainError("Invalid muscle group.")
        if muscle_role not in {"any", "primary", "secondary"}:
            raise DomainError("Invalid muscle role.")
        if sort not in {"recommended", "muscle", "exercise"}:
            raise DomainError("Invalid recommendation sort.")
        normalized_query = normalize_name(query)[1] if query.strip() else ""
        today = self.today()
        with self.connect() as connection:
            rows = connection.execute(
                """
                SELECT e.*,
                    EXISTS(SELECT 1 FROM exercise_sets h WHERE h.exercise_id = e.id) AS has_history
                FROM exercises e
                WHERE e.archived_at IS NULL
                GROUP BY e.id
                """
            ).fetchall()
            last_done_dates = self._last_done_dates(
                connection, [row["id"] for row in rows], day_value
            )
            items = []
            for row in rows:
                exercise = self._serialize_exercise(row, connection)
                primary, secondary = exercise["primaryMuscle"], exercise["secondaryMuscles"]
                if normalized_query and normalized_query not in row["normalized_name"]:
                    continue
                if measurement_type and exercise["measurementType"] != measurement_type:
                    continue
                matches_muscle = (
                    not muscle_group
                    or (muscle_role in {"any", "primary"} and primary == muscle_group)
                    or (muscle_role in {"any", "secondary"} and muscle_group in secondary)
                )
                if not matches_muscle:
                    continue
                paused_until = exercise["recommendationPausedUntil"]
                paused = exercise["recommendationPausedForever"] or (
                    paused_until is not None and date.fromisoformat(paused_until) > today
                )
                if paused and not (include_paused or normalized_query):
                    continue
                last_done = last_done_dates.get(row["id"])
                items.append(
                    {
                        "exercise": exercise,
                        "lastDoneDate": last_done,
                        "daysSinceLastDone": (day - date.fromisoformat(last_done)).days
                        if last_done
                        else None,
                        "paused": paused,
                    }
                )
            primary_dates = {
                row["muscle_slug"]: row["last_date"]
                for row in connection.execute(
                    """
                    SELECT em.muscle_slug, MAX(s.entry_date) AS last_date
                    FROM exercise_muscles em JOIN exercise_sets s ON s.exercise_id = em.exercise_id
                    WHERE em.role = 'primary' AND s.entry_date <= ?
                    GROUP BY em.muscle_slug
                    """,
                    (day_value,),
                )
            }
        performed = [item for item in items if item["lastDoneDate"]]
        never_tried = [item for item in items if not item["lastDoneDate"]]
        by_primary: dict[str, list[dict]] = {}
        unclassified: list[dict] = []
        for item in performed:
            primary = item["exercise"]["primaryMuscle"]
            (unclassified if primary is None else by_primary.setdefault(primary, [])).append(item)
        item_key = lambda item: (-item["daysSinceLastDone"], item["exercise"]["name"].casefold())
        for group_items in by_primary.values():
            group_items.sort(key=item_key)
        unclassified.sort(key=item_key)
        never_tried.sort(key=lambda item: item["exercise"]["name"].casefold())
        names = dict(MUSCLE_GROUPS)
        groups = [
            {
                "muscle": slug,
                "muscleName": names[slug],
                "lastTrainedDate": primary_dates.get(slug),
                "daysSinceLastTrained": (
                    (day - date.fromisoformat(primary_dates[slug])).days
                    if slug in primary_dates
                    else None
                ),
                "exercises": group_items,
            }
            for slug, group_items in by_primary.items()
        ]
        if sort == "muscle":
            groups.sort(key=lambda group: group["muscleName"])
        else:
            groups.sort(
                key=lambda group: (
                    group["daysSinceLastTrained"] is None,
                    -(group["daysSinceLastTrained"] or 0),
                    group["muscleName"],
                )
            )
        all_exercises = (
            [item for group in groups for item in group["exercises"]] + unclassified + never_tried
        )
        if sort == "exercise":
            all_exercises.sort(key=lambda item: item["exercise"]["name"].casefold())
        return {
            "groups": groups,
            "unclassified": unclassified,
            "neverTried": never_tried,
            "allExercises": all_exercises,
            "muscleGroups": [{"slug": slug, "name": name} for slug, name in MUSCLE_GROUPS],
        }

    @staticmethod
    def _add_calendar_months(value: date, months: int) -> date:
        month_index = value.month - 1 + months
        year, month = value.year + month_index // 12, month_index % 12 + 1
        next_month = date(year + (month == 12), 1 if month == 12 else month + 1, 1)
        return date(year, month, min(value.day, (next_month - timedelta(days=1)).day))

    def update_recommendation_pause(self, exercise_id: int, period: str) -> dict:
        periods = {"week", "month", "six_months", "year", "forever", "resume"}
        if period not in periods:
            raise DomainError("Invalid recommendation pause period.")
        today = self.today()
        if period == "week":
            until = today + timedelta(days=7)
        elif period == "month":
            until = self._add_calendar_months(today, 1)
        elif period == "six_months":
            until = self._add_calendar_months(today, 6)
        elif period == "year":
            until = self._add_calendar_months(today, 12)
        else:
            until = None
        with self.connect() as connection:
            self._exercise_row(connection, exercise_id)
            connection.execute(
                "UPDATE exercises SET recommendation_paused_until = ?, "
                "recommendation_paused_forever = ?, updated_at = ? WHERE id = ?",
                (
                    until.isoformat() if until else None,
                    int(period == "forever"),
                    self._utc_now(),
                    exercise_id,
                ),
            )
            connection.commit()
            return self._serialize_exercise(self._exercise_row(connection, exercise_id), connection)

    def exercise(self, exercise_id: int) -> dict:
        with self.connect() as connection:
            self._exercise_row(connection, exercise_id)
            row = connection.execute(
                """
                SELECT e.*, EXISTS(
                    SELECT 1 FROM exercise_sets s WHERE s.exercise_id = e.id
                ) AS has_history FROM exercises e WHERE e.id = ?
                """,
                (exercise_id,),
            ).fetchone()
            return self._serialize_exercise(row, connection)

    def create_exercise(self, payload) -> dict:
        base_name, _ = normalize_name(payload.baseName)
        equipment, custom = self._validate_exercise_features(
            payload.equipment,
            payload.customEquipment,
            payload.allowBodyweight,
        )
        name, normalized = normalize_name(exercise_title(base_name, equipment, custom))
        resistance = "external" if equipment is not None else "bodyweight"
        now = self._utc_now()
        try:
            with self.connect() as connection:
                self._validate_exercise_image(connection, payload.imageKey)
                cursor = connection.execute(
                    """
                    INSERT INTO exercises(
                        name, normalized_name, base_name, measurement_type,
                        default_resistance_kind, default_equipment,
                        default_custom_equipment, image_key,
                        equipment, custom_equipment, allow_bodyweight,
                        created_at, updated_at
                    ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                    """,
                    (
                        name,
                        normalized,
                        base_name,
                        payload.measurementType,
                        resistance,
                        equipment,
                        custom,
                        payload.imageKey,
                        equipment,
                        custom,
                        int(payload.allowBodyweight),
                        now,
                        now,
                    ),
                )
                self._replace_exercise_muscles(
                    connection,
                    cursor.lastrowid,
                    getattr(payload, "primaryMuscle", None),
                    getattr(payload, "secondaryMuscles", []),
                )
                connection.commit()
                row = self._exercise_row(connection, cursor.lastrowid)
                return self._serialize_exercise(row, connection)
        except sqlite3.IntegrityError as exc:
            raise DomainError("An exercise with this name already exists.") from exc

    def update_exercise(self, exercise_id: int, payload) -> dict:
        fields = getattr(payload, "model_fields_set", set(vars(payload)))
        try:
            with self.connect() as connection:
                current = self._exercise_row(connection, exercise_id)
                if "imageKey" in fields:
                    self._validate_exercise_image(connection, payload.imageKey)
                base_name, _ = normalize_name(payload.baseName)
                current_generated_title = exercise_title(
                    current["base_name"], current["equipment"], current["custom_equipment"]
                )
                updated_title = (
                    exercise_title(base_name, current["equipment"], current["custom_equipment"])
                    if current["name"] == current_generated_title
                    else base_name
                )
                name, normalized = normalize_name(updated_title)
                self._validate_exercise_features(
                    current["equipment"],
                    current["custom_equipment"],
                    bool(current["allow_bodyweight"]),
                )
                connection.execute(
                    """
                    UPDATE exercises SET name = ?, normalized_name = ?, base_name = ?,
                        image_key = ?, updated_at = ? WHERE id = ?
                    """,
                    (
                        name,
                        normalized,
                        base_name,
                        payload.imageKey if "imageKey" in fields else current["image_key"],
                        self._utc_now(),
                        exercise_id,
                    ),
                )
                if {"primaryMuscle", "secondaryMuscles"} & fields:
                    primary, secondary = self._exercise_muscles(connection, exercise_id)
                    self._replace_exercise_muscles(
                        connection,
                        exercise_id,
                        payload.primaryMuscle if "primaryMuscle" in fields else primary,
                        payload.secondaryMuscles if "secondaryMuscles" in fields else secondary,
                    )
                self._prune_exercise_images(connection)
                connection.commit()
                return self._serialize_exercise(
                    self._exercise_row(connection, exercise_id), connection
                )
        except sqlite3.IntegrityError as exc:
            raise DomainError("An exercise with this name already exists.") from exc

    def update_exercise_note(self, exercise_id: int, body: str) -> dict:
        note = None if not body.strip() else body
        with self.connect() as connection:
            self._exercise_row(connection, exercise_id)
            connection.execute(
                "UPDATE exercises SET exercise_note = ?, updated_at = ? WHERE id = ?",
                (note, self._utc_now(), exercise_id),
            )
            connection.commit()
            row = connection.execute(
                """
                SELECT e.*, EXISTS(
                    SELECT 1 FROM exercise_sets s WHERE s.exercise_id = e.id
                ) AS has_history FROM exercises e WHERE e.id = ?
                """,
                (exercise_id,),
            ).fetchone()
            return self._serialize_exercise(row, connection)

    def archive_exercise(self, exercise_id: int) -> dict:
        with self.connect() as connection:
            row = self._exercise_row(connection, exercise_id)
            if row["archived_at"] is None:
                self._remove_from_rotations(connection, exercise_id)
                connection.execute(
                    "UPDATE exercises SET archived_at = ?, updated_at = ? WHERE id = ?",
                    (self._utc_now(), self._utc_now(), exercise_id),
                )
                connection.commit()
            return self._serialize_exercise(self._exercise_row(connection, exercise_id), connection)

    def restore_exercise(self, exercise_id: int) -> dict:
        with self.connect() as connection:
            self._exercise_row(connection, exercise_id)
            connection.execute(
                "UPDATE exercises SET archived_at = NULL, updated_at = ? WHERE id = ?",
                (self._utc_now(), exercise_id),
            )
            connection.commit()
            return self._serialize_exercise(self._exercise_row(connection, exercise_id), connection)

    def delete_exercise(self, exercise_id: int, confirmation: str) -> None:
        if confirmation != "DELETE":
            raise DomainError("Type DELETE to permanently delete this exercise.")
        with self._backup_lock:
            with self.connect() as connection:
                self._exercise_row(connection, exercise_id)
                if connection.execute(
                    "SELECT 1 FROM workout_exercises WHERE exercise_id = ? LIMIT 1", (exercise_id,)
                ).fetchone():
                    raise DomainError("Remove this exercise from its workouts before deleting it.")
            self.create_backup("pre-delete")
            with self.connect() as connection:
                connection.execute("BEGIN IMMEDIATE")
                self._remove_from_rotations(connection, exercise_id)
                connection.execute(
                    "DELETE FROM exercise_sets WHERE exercise_id = ?", (exercise_id,)
                )
                connection.execute(
                    "DELETE FROM day_exercises WHERE exercise_id = ?", (exercise_id,)
                )
                connection.execute("DELETE FROM exercises WHERE id = ?", (exercise_id,))
                self._prune_exercise_images(connection)
                connection.commit()

    def _set_rows(
        self, connection: sqlite3.Connection, day: str, exercise_id: int
    ) -> list[sqlite3.Row]:
        return connection.execute(
            """
            SELECT * FROM exercise_sets
            WHERE entry_date = ? AND exercise_id = ?
            ORDER BY occurred_at, created_at, id
            """,
            (day, exercise_id),
        ).fetchall()

    @staticmethod
    def _supplement_decimal(
        value: str | None, label: str, *, zero: bool = False, grouped: bool = False
    ) -> str | None:
        if value is None:
            return None
        value = value.strip()
        if grouped and re.fullmatch(r"[1-9][0-9]{0,2}(?:,[0-9]{3})+(?:\.[0-9]+)?", value):
            value = value.replace(",", "")
        else:
            value = value.replace(",", ".")
        if not re.fullmatch(r"(?:[0-9]{1,12}(?:\.[0-9]{1,8})?|\.[0-9]{1,8})", value):
            raise DomainError(f"{label} must have up to 12 whole digits and 8 decimal places.")
        number = Decimal(value)
        if not zero and number == 0:
            raise DomainError(f"{label} must be greater than zero.")
        return format(number.normalize(), "f")

    @staticmethod
    def _supplement_product(row: sqlite3.Row) -> dict:
        return {
            "id": row["id"],
            "name": row["name"],
            "brand": row["brand"],
            "form": row["form"],
            "unit": row["unit"],
            "amountPerUnit": row["amount_per_unit"],
            "amountUnit": row["amount_unit"],
            "dailyTarget": row["daily_target"],
            "intervalDays": row["interval_days"],
            "startDate": row["start_date"],
            "rating": row["rating"],
            "archived": row["archived_at"] is not None,
            "photoRevision": row["photo_revision"],
        }

    def save_supplement_photo(self, product_id: int, source: bytes) -> dict:
        jpeg, thumbnail, _, _ = self._process_photo(source)
        with self.connect() as connection, connection:
            self._supplement_row(connection, product_id)
            connection.execute(
                """INSERT INTO supplement_photos(product_id, jpeg, thumbnail_jpeg) VALUES (?, ?, ?)
                   ON CONFLICT(product_id) DO UPDATE SET
                       jpeg=excluded.jpeg, thumbnail_jpeg=excluded.thumbnail_jpeg""",
                (product_id, jpeg, thumbnail),
            )
            connection.execute(
                "UPDATE supplement_products SET photo_revision=? WHERE id=?",
                (uuid.uuid4().hex, product_id),
            )
            return self._supplement_product(self._supplement_row(connection, product_id))

    def supplement_photo(self, product_id: int, *, thumbnail: bool) -> bytes:
        column = "thumbnail_jpeg" if thumbnail else "jpeg"
        with self.connect() as connection:
            row = connection.execute(
                f"SELECT {column} FROM supplement_photos WHERE product_id=?", (product_id,)
            ).fetchone()
            if row is None:
                raise DomainError("Supplement photo not found.")
            return row[0]

    def delete_supplement_photo(self, product_id: int) -> None:
        with self.connect() as connection, connection:
            self._supplement_row(connection, product_id)
            connection.execute("DELETE FROM supplement_photos WHERE product_id=?", (product_id,))
            connection.execute(
                "UPDATE supplement_products SET photo_revision=NULL WHERE id=?", (product_id,)
            )

    @staticmethod
    def _supplement_row(connection: sqlite3.Connection, product_id: int) -> sqlite3.Row:
        row = connection.execute(
            "SELECT * FROM supplement_products WHERE id = ?", (product_id,)
        ).fetchone()
        if row is None:
            raise DomainError("Supplement product not found.")
        return row

    def list_supplements(self) -> list[dict]:
        with self.connect() as connection:
            return [
                self._supplement_product(row)
                for row in connection.execute(
                    "SELECT * FROM supplement_products "
                    "ORDER BY archived_at IS NOT NULL, name COLLATE NOCASE, brand, id"
                )
            ]

    @staticmethod
    def _insert_supplement_period(
        connection: sqlite3.Connection,
        product_id: int,
        start: str,
        end: str | None,
        anchor: str,
        interval: int,
        target: str | None,
    ) -> None:
        if end is not None and end <= start:
            raise DomainError("A schedule period must end after it starts.")
        if connection.execute(
            """SELECT 1 FROM supplement_schedule_periods WHERE product_id=?
               AND (end_date IS NULL OR end_date > ?)
               AND (? IS NULL OR start_date < ?)""",
            (product_id, start, end, end),
        ).fetchone():
            raise DomainError("Supplement schedule periods cannot overlap.")
        connection.execute(
            """INSERT INTO supplement_schedule_periods
               (product_id, start_date, end_date, anchor_date, interval_days, daily_target)
               VALUES (?, ?, ?, ?, ?, ?)""",
            (product_id, start, end, anchor, interval, target),
        )

    @staticmethod
    def _close_supplement_period(connection: sqlite3.Connection, period: sqlite3.Row, day: str):
        if day <= period["start_date"]:
            connection.execute(
                "DELETE FROM supplement_schedule_periods WHERE id=?", (period["id"],)
            )
        else:
            connection.execute(
                "UPDATE supplement_schedule_periods SET end_date=? WHERE id=?", (day, period["id"])
            )

    @staticmethod
    def _open_supplement_period(connection: sqlite3.Connection, product_id: int):
        return connection.execute(
            "SELECT * FROM supplement_schedule_periods WHERE product_id=? AND end_date IS NULL",
            (product_id,),
        ).fetchone()

    def save_supplement(self, payload, product_id: int | None = None) -> dict:
        name, unit, amount_unit = (
            payload.name.strip(),
            payload.unit.strip(),
            payload.amountUnit.strip(),
        )
        if not name or not unit or not amount_unit:
            raise DomainError("Name, intake unit, and measurement unit are required.")
        values = (
            name,
            payload.brand.strip(),
            unit,
            self._supplement_decimal(payload.amountPerUnit, "Amount per unit", grouped=True),
            amount_unit,
            self._supplement_decimal(payload.dailyTarget, "Daily target"),
            payload.intervalDays,
            payload.startDate.isoformat(),
        )
        form = payload.form.strip()
        now = self._utc_now()
        with self.connect() as connection, connection:
            connection.execute("BEGIN IMMEDIATE")
            if product_id is None:
                product_id = connection.execute(
                    """INSERT INTO supplement_products(
                        name, brand, unit, amount_per_unit, amount_unit, daily_target,
                        interval_days, start_date, form, rating, created_at, updated_at
                    ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)""",
                    (*values, form, payload.rating, now, now),
                ).lastrowid
                self._insert_supplement_period(
                    connection, product_id, values[7], None, values[7], values[6], values[5]
                )
            else:
                previous = self._supplement_row(connection, product_id)
                target, interval, start = values[5:8]
                if previous["archived_at"] is None and (
                    target != previous["daily_target"]
                    or interval != previous["interval_days"]
                    or start != previous["start_date"]
                ):
                    period = self._open_supplement_period(connection, product_id)
                    if period is None:
                        raise DomainError("Active supplement has no schedule period.")
                    today = self.today().isoformat()
                    start_changed = start != previous["start_date"]
                    interval_changed = interval != previous["interval_days"]
                    anchor = (
                        start
                        if start_changed
                        else max(today, period["start_date"])
                        if interval_changed
                        else period["anchor_date"]
                    )
                    effective = (
                        max(today, start) if start_changed else max(today, period["start_date"])
                    )
                    self._close_supplement_period(connection, period, today)
                    self._insert_supplement_period(
                        connection, product_id, effective, None, anchor, interval, target
                    )
                connection.execute(
                    """UPDATE supplement_products SET name=?, brand=?, unit=?,
                        amount_per_unit=?, amount_unit=?, daily_target=?, interval_days=?,
                        start_date=?, form=COALESCE(?, form), rating=CASE WHEN ? THEN ? ELSE rating END,
                        updated_at=? WHERE id=?""",
                    (
                        *values,
                        form if "form" in payload.model_fields_set else None,
                        "rating" in payload.model_fields_set,
                        payload.rating,
                        now,
                        product_id,
                    ),
                )
            return self._supplement_product(self._supplement_row(connection, product_id))

    def rate_supplement(self, product_id: int, rating: int | None) -> None:
        with self.connect() as connection, connection:
            if not connection.execute(
                "UPDATE supplement_products SET rating=?, updated_at=? WHERE id=?",
                (rating, self._utc_now(), product_id),
            ).rowcount:
                raise DomainError("Supplement product not found.")

    def archive_supplement(
        self, product_id: int, archived: bool, resume_date: date | None = None
    ) -> None:
        with self.connect() as connection, connection:
            connection.execute("BEGIN IMMEDIATE")
            local_now = self.now_local()
            today = local_now.date()
            now = local_now.astimezone(UTC).isoformat(timespec="microseconds")
            product = self._supplement_row(connection, product_id)
            if archived == (product["archived_at"] is not None):
                raise DomainError(
                    "Supplement is already stopped."
                    if archived
                    else "Supplement is already active."
                )
            if archived:
                period = self._open_supplement_period(connection, product_id)
                if period is None:
                    raise DomainError("Active supplement has no schedule period.")
                self._close_supplement_period(connection, period, today.isoformat())
            else:
                start = (resume_date or today).isoformat()
                if start < self._supplement_date(product["archived_at"]):
                    raise DomainError("Resume date cannot be before the stop date.")
                self._insert_supplement_period(
                    connection,
                    product_id,
                    start,
                    None,
                    start,
                    product["interval_days"],
                    product["daily_target"],
                )
                connection.execute(
                    "UPDATE supplement_products SET start_date=? WHERE id=?", (start, product_id)
                )
            connection.execute(
                "UPDATE supplement_products SET archived_at=?, updated_at=? WHERE id=?",
                (now if archived else None, now, product_id),
            )

    def delete_supplement(self, product_id: int, confirmation: str) -> None:
        if confirmation != "DELETE":
            raise DomainError("Type DELETE to permanently delete this supplement.")
        with self._backup_lock:
            with self.connect() as connection:
                self._supplement_row(connection, product_id)
            self.create_backup("pre-delete")
            with self.connect() as connection, connection:
                connection.execute("BEGIN IMMEDIATE")
                connection.execute(
                    "DELETE FROM supplement_intakes WHERE product_id = ?", (product_id,)
                )
                connection.execute(
                    "DELETE FROM supplement_notes WHERE product_id = ?", (product_id,)
                )
                connection.execute("DELETE FROM supplement_products WHERE id = ?", (product_id,))

    def _supplement_timestamp(self, value: str) -> str:
        try:
            if "T" not in value:
                raise ValueError
            parsed = datetime.fromisoformat(value)
        except ValueError as exc:
            raise DomainError("Enter a valid intake or stock date and time.") from exc
        try:
            if parsed.tzinfo is None:
                parsed = self._resolve_local_occurrence(parsed.date(), parsed.time())
            instant = parsed.astimezone(UTC)
            instant.astimezone(self.settings.timezone)
        except OverflowError as exc:
            raise DomainError("Intake or stock time is outside the supported date range.") from exc
        if instant > self.now_local().astimezone(UTC):
            raise DomainError("Intake and stock times cannot be in the future.")
        return instant.isoformat(timespec="microseconds")

    def reset_supplement_stock(self, product_id: int, payload) -> None:
        balance = self._supplement_decimal(payload.startingBalance, "Starting balance", zero=True)
        size = self._supplement_decimal(payload.packageSize, "Package size")
        expiry = payload.expiryDate.isoformat() if payload.expiryDate else None
        with self.connect() as connection, connection:
            self._supplement_row(connection, product_id)
            now = self._utc_now()
            effective = (
                self._supplement_timestamp(payload.effectiveAt) if payload.effectiveAt else now
            )
            connection.execute(
                """UPDATE supplement_products SET stock=?, stock_effective_at=?, package_size=?,
                    expiry_date=?, updated_at=? WHERE id=?""",
                (balance, effective, size, expiry, now, product_id),
            )

    def save_supplement_intake(
        self, product_id: int, payload, intake_id: int | None = None
    ) -> None:
        taken_at = self._supplement_timestamp(payload.takenAt)
        quantity = self._supplement_decimal(payload.quantity, "Intake quantity")
        now = self._utc_now()
        with self.connect() as connection, connection:
            self._supplement_row(connection, product_id)
            if intake_id is None:
                connection.execute(
                    """INSERT INTO supplement_intakes(product_id, taken_at, quantity, created_at, updated_at)
                    VALUES (?, ?, ?, ?, ?)""",
                    (product_id, taken_at, quantity, now, now),
                )
            elif not connection.execute(
                """UPDATE supplement_intakes SET taken_at=?, quantity=?, updated_at=?
                WHERE product_id=? AND id=?""",
                (taken_at, quantity, now, product_id, intake_id),
            ).rowcount:
                raise DomainError("Supplement intake not found.")

    def delete_supplement_intake(self, product_id: int, intake_id: int) -> None:
        with self.connect() as connection, connection:
            if not connection.execute(
                "DELETE FROM supplement_intakes WHERE product_id=? AND id=?",
                (product_id, intake_id),
            ).rowcount:
                raise DomainError("Supplement intake not found.")

    def save_supplement_note(self, product_id: int, day_value: str, body: str) -> None:
        self._parse_day(day_value)
        if len(body) > MAX_DAILY_NOTE_LENGTH:
            raise DomainError(
                f"Supplement notes must be at most {MAX_DAILY_NOTE_LENGTH:,} characters."
            )
        with self.connect() as connection, connection:
            self._supplement_row(connection, product_id)
            if body.strip():
                connection.execute(
                    """INSERT INTO supplement_notes(product_id, entry_date, body) VALUES (?, ?, ?)
                    ON CONFLICT(product_id, entry_date) DO UPDATE SET body=excluded.body""",
                    (product_id, day_value, body),
                )
            else:
                connection.execute(
                    "DELETE FROM supplement_notes WHERE product_id=? AND entry_date=?",
                    (product_id, day_value),
                )

    def _supplement_date(self, timestamp: str) -> str:
        return (
            datetime.fromisoformat(timestamp).astimezone(self.settings.timezone).date().isoformat()
        )

    def _supplement_intakes_between(
        self, connection: sqlite3.Connection, first: date, end: date
    ) -> list[sqlite3.Row]:
        bounds = tuple(
            (
                datetime.min.replace(tzinfo=UTC)
                if day == date.min
                else datetime.combine(day, time.min, self.settings.timezone).astimezone(UTC)
            ).isoformat(timespec="microseconds")
            for day in (first, end)
        )
        return connection.execute(
            "SELECT * FROM supplement_intakes WHERE taken_at >= ? AND taken_at < ?", bounds
        ).fetchall()

    def _supplements_for_day(self, connection: sqlite3.Connection, day: date) -> list[dict]:
        today = day == self.today()
        notes = {
            row["product_id"]: row["body"]
            for row in connection.execute(
                "SELECT product_id, body FROM supplement_notes WHERE entry_date=?",
                (day.isoformat(),),
            )
        }
        totals: dict[int, Decimal] = defaultdict(Decimal)
        with localcontext(prec=64):
            for row in self._supplement_intakes_between(connection, day, day + timedelta(days=1)):
                totals[row["product_id"]] += Decimal(row["quantity"])
            cards = []
            periods = {
                period["product_id"]: period
                for period in connection.execute(
                    """SELECT * FROM supplement_schedule_periods
                       WHERE start_date <= ? AND (end_date IS NULL OR end_date > ?)""",
                    (day.isoformat(), day.isoformat()),
                )
            }
            for row in connection.execute(
                "SELECT * FROM supplement_products ORDER BY name COLLATE NOCASE, brand, id"
            ):
                product_id = row["id"]
                period = periods.get(product_id)
                elapsed = (day - date.fromisoformat(period["anchor_date"])).days if period else -1
                scheduled = (
                    period is not None and elapsed >= 0 and elapsed % period["interval_days"] == 0
                )
                if not scheduled and product_id not in totals and product_id not in notes:
                    continue
                quantity = totals[product_id]
                target = period["daily_target"] if period else None
                cards.append(
                    {
                        **self._supplement_product(row),
                        "dailyTarget": target,
                        "intervalDays": period["interval_days"] if period else row["interval_days"],
                        "quantity": format(quantity.normalize(), "f"),
                        "amount": format(
                            (quantity * Decimal(row["amount_per_unit"])).normalize(), "f"
                        ),
                        "note": notes.get(product_id),
                        "scheduled": scheduled,
                        "due": today
                        and scheduled
                        and target is not None
                        and quantity < Decimal(target),
                    }
                )
        return cards

    def supplement_history(self, product_id: int) -> dict:
        with self.connect() as connection, localcontext(prec=64):
            product = self._supplement_row(connection, product_id)
            entries_by_day: dict[str, list[dict]] = defaultdict(list)
            totals: dict[str, Decimal] = defaultdict(Decimal)
            used = Decimal(0)
            per_unit = Decimal(product["amount_per_unit"])
            effective = product["stock_effective_at"]
            for row in connection.execute(
                """SELECT id, taken_at, quantity FROM supplement_intakes WHERE product_id=?
                ORDER BY taken_at DESC, id DESC""",
                (product_id,),
            ):
                day = self._supplement_date(row["taken_at"])
                quantity = Decimal(row["quantity"])
                totals[day] += quantity
                if effective is not None and row["taken_at"] >= effective:
                    used += quantity
                entries_by_day[day].append(
                    {
                        "id": row["id"],
                        "takenAt": row["taken_at"],
                        "quantity": row["quantity"],
                        "amount": format((quantity * per_unit).normalize(), "f"),
                    }
                )

            def daily_total(day: str) -> dict:
                quantity = totals.get(day, Decimal(0))
                return {
                    "date": day,
                    "quantity": format(quantity.normalize(), "f"),
                    "amount": format((quantity * per_unit).normalize(), "f"),
                }

            notes = connection.execute(
                "SELECT entry_date AS date, body FROM supplement_notes "
                "WHERE product_id=? ORDER BY entry_date DESC",
                (product_id,),
            )
            today = self.today()
            return {
                "product": self._supplement_product(product),
                "stock": None
                if effective is None
                else {
                    "startingBalance": product["stock"],
                    "balance": format((Decimal(product["stock"]) - used).normalize(), "f"),
                    "effectiveAt": effective,
                    "packageSize": product["package_size"],
                    "expiryDate": product["expiry_date"],
                },
                "days": [
                    {**daily_total(day), "intakes": entries_by_day[day]}
                    for day in sorted(entries_by_day, reverse=True)
                ],
                "chart": [
                    daily_total((today - timedelta(days=i)).isoformat()) for i in range(29, -1, -1)
                ],
                "notes": [dict(row) for row in notes],
            }

    def day(self, day_value: str) -> dict:
        day = self._parse_day(day_value)
        with self.connect() as connection:
            note = connection.execute(
                "SELECT body FROM daily_notes WHERE entry_date = ?", (day_value,)
            ).fetchone()
            photo_count = connection.execute(
                "SELECT COUNT(*) FROM daily_photos WHERE entry_date = ?", (day_value,)
            ).fetchone()[0]
            supplements = self._supplements_for_day(connection, day)
            activities = self._activity_entries_for_day(connection, day_value)
            workouts = self._workouts_for_day(connection, day_value)
            active_row = connection.execute(
                "SELECT * FROM workouts WHERE ended_at IS NULL"
            ).fetchone()
            active_workout = self._workout_summary(connection, active_row) if active_row else None
            rows = connection.execute(
                """
                SELECT e.*, d.display_order,
                    EXISTS(SELECT 1 FROM exercise_sets s WHERE s.exercise_id = e.id)
                    AS has_history
                FROM day_exercises d JOIN exercises e ON e.id = d.exercise_id
                WHERE d.entry_date = ? ORDER BY d.display_order
                """,
                (day_value,),
            ).fetchall()
            sections = []
            for exercise in rows:
                sets = [
                    self._serialize_set(row)
                    for row in self._set_rows(connection, day_value, exercise["id"])
                    if row["workout_exercise_id"] is None
                ]
                total = sum(
                    (item["repetitions"] or 0)
                    if exercise["measurement_type"] in {"repetitions", "timed_repetitions"}
                    else (item["durationMinutes"] or 0) * 60 + (item["durationSeconds"] or 0)
                    for item in sets
                )
                sections.append(
                    {
                        "exercise": self._serialize_exercise(exercise, connection),
                        "displayOrder": exercise["display_order"],
                        "total": total,
                        "sets": sets,
                    }
                )
        return {
            "date": day_value,
            "sections": sections,
            "activities": activities,
            "workouts": workouts,
            "activeWorkout": active_workout,
            "dailyNote": note["body"] if note else None,
            "photoCount": photo_count,
            "supplements": supplements,
        }

    def _activity_time(self, value: str) -> datetime:
        try:
            parsed = datetime.fromisoformat(value)
        except ValueError as exc:
            raise DomainError("Activity time must be a valid date and time.") from exc
        if parsed.tzinfo is None:
            candidates: dict[datetime, datetime] = {}
            for fold in (0, 1):
                candidate = parsed.replace(tzinfo=self.settings.timezone, fold=fold)
                round_trip = candidate.astimezone(UTC).astimezone(self.settings.timezone)
                if round_trip.replace(tzinfo=None) == parsed:
                    candidates[candidate.astimezone(UTC)] = candidate
            if not candidates:
                raise DomainError("Activity time does not exist in the configured timezone.")
            if len(candidates) > 1:
                raise DomainError("Activity time is ambiguous in the configured timezone.")
            parsed = next(iter(candidates.values()))
        return parsed.astimezone(UTC)

    def _serialize_activity_entry(self, row: sqlite3.Row) -> dict:
        start = datetime.fromisoformat(row["started_at"]).astimezone(self.settings.timezone)
        end = (
            datetime.fromisoformat(row["ended_at"]).astimezone(self.settings.timezone)
            if row["ended_at"]
            else None
        )
        return {
            "id": row["id"],
            "activityId": row["activity_id"],
            "activityName": row["name"],
            "date": start.date().isoformat(),
            "startedAt": start.isoformat(timespec="seconds"),
            "endedAt": end.isoformat(timespec="seconds") if end else None,
            "durationSeconds": int((end.astimezone(UTC) - start.astimezone(UTC)).total_seconds())
            if end
            else None,
            "note": row["note"],
            "createdAt": row["created_at"],
        }

    def _activity_entries_for_day(
        self, connection: sqlite3.Connection, day_value: str
    ) -> list[dict]:
        selected = self._parse_day(day_value)
        start = datetime.combine(selected, time.min, self.settings.timezone).astimezone(UTC)
        end = datetime.combine(
            selected + timedelta(days=1), time.min, self.settings.timezone
        ).astimezone(UTC)
        rows = connection.execute(
            """SELECT x.*, a.name FROM activity_entries x JOIN activities a ON a.id=x.activity_id
            WHERE x.started_at >= ? AND x.started_at < ? ORDER BY x.started_at, x.id""",
            (start.isoformat(timespec="microseconds"), end.isoformat(timespec="microseconds")),
        ).fetchall()
        return [self._serialize_activity_entry(row) for row in rows]

    def list_activities(self, status: str = "active") -> list[dict]:
        if status not in {"active", "archived"}:
            raise DomainError("Activity status must be active or archived.")
        archived_filter = "IS NULL" if status == "active" else "IS NOT NULL"
        with self.connect() as connection:
            rows = connection.execute(
                f"SELECT * FROM activities WHERE archived_at {archived_filter} ORDER BY normalized_name"
            ).fetchall()
        return [{"id": row["id"], "name": row["name"]} for row in rows]

    def create_activity(self, name: str) -> dict:
        display, normalized = normalize_name(name)
        now = self._utc_now()
        try:
            with self.connect() as connection:
                cursor = connection.execute(
                    "INSERT INTO activities(name, normalized_name, created_at) VALUES (?, ?, ?)",
                    (display, normalized, now),
                )
                connection.commit()
                return {"id": cursor.lastrowid, "name": display}
        except sqlite3.IntegrityError as exc:
            raise DomainError("An activity with this name already exists.") from exc

    def update_activity_definition(self, activity_id: int, name: str) -> dict:
        display, normalized = normalize_name(name)
        try:
            with self.connect() as connection:
                row = connection.execute(
                    "SELECT id FROM activities WHERE id = ?", (activity_id,)
                ).fetchone()
                if row is None:
                    raise DomainError("Activity not found.")
                connection.execute(
                    "UPDATE activities SET name = ?, normalized_name = ? WHERE id = ?",
                    (display, normalized, activity_id),
                )
                connection.commit()
                return {"id": activity_id, "name": display}
        except sqlite3.IntegrityError as exc:
            raise DomainError("An activity with this name already exists.") from exc

    def archive_activity(self, activity_id: int) -> dict:
        with self.connect() as connection:
            row = connection.execute(
                "SELECT id, name, archived_at FROM activities WHERE id = ?", (activity_id,)
            ).fetchone()
            if row is None:
                raise DomainError("Activity not found.")
            if row["archived_at"] is None:
                connection.execute(
                    "UPDATE activities SET archived_at = ? WHERE id = ?",
                    (self._utc_now(), activity_id),
                )
                connection.commit()
            return {"id": activity_id, "name": row["name"]}

    def restore_activity(self, activity_id: int) -> dict:
        with self.connect() as connection:
            row = connection.execute(
                "SELECT id, name FROM activities WHERE id = ?", (activity_id,)
            ).fetchone()
            if row is None:
                raise DomainError("Activity not found.")
            connection.execute(
                "UPDATE activities SET archived_at = NULL WHERE id = ?", (activity_id,)
            )
            connection.commit()
            return {"id": activity_id, "name": row["name"]}

    def delete_activity(self, activity_id: int, confirmation: str) -> None:
        if confirmation != "DELETE":
            raise DomainError("Type DELETE to permanently delete this activity.")
        with self._backup_lock:
            with self.connect() as connection:
                exists = connection.execute(
                    "SELECT 1 FROM activities WHERE id = ?", (activity_id,)
                ).fetchone()
                if exists is None:
                    raise DomainError("Activity not found.")
            self.create_backup("pre-delete")
            with self.connect() as connection:
                connection.execute("BEGIN IMMEDIATE")
                connection.execute(
                    "DELETE FROM activity_entries WHERE activity_id = ?", (activity_id,)
                )
                deleted = connection.execute(
                    "DELETE FROM activities WHERE id = ?", (activity_id,)
                ).rowcount
                if deleted == 0:
                    connection.rollback()
                    raise DomainError("Activity not found.")
                connection.commit()

    def start_activity_entry(self, activity_id: int, started_at: str) -> dict:
        start = self._activity_time(started_at)
        if start > self.now_local().astimezone(UTC):
            raise DomainError("Activity cannot start in the future.")
        now = self._utc_now()
        with self.connect() as connection:
            activity = connection.execute(
                "SELECT id, name FROM activities WHERE id=? AND archived_at IS NULL",
                (activity_id,),
            ).fetchone()
            if activity is None:
                raise DomainError("Activity not found.")
            self._ensure_activity_interval_available(
                connection, activity_id, start, None, activity["name"]
            )
            cursor = connection.execute(
                "INSERT INTO activity_entries(activity_id, started_at, created_at, updated_at) VALUES (?, ?, ?, ?)",
                (activity_id, start.isoformat(timespec="microseconds"), now, now),
            )
            row = connection.execute(
                "SELECT x.*, a.name FROM activity_entries x JOIN activities a ON a.id=x.activity_id WHERE x.id=?",
                (cursor.lastrowid,),
            ).fetchone()
            connection.commit()
            return self._serialize_activity_entry(row)

    def finish_activity_entry(
        self,
        entry_id: int,
        started_at: str,
        ended_at: str | None,
        note: str,
        duration_seconds: int | None = None,
    ) -> dict:
        return self.update_activity_entry(entry_id, started_at, ended_at, note, duration_seconds)

    def delete_activity_entry(self, entry_id: int) -> None:
        with self.connect() as connection:
            if (
                connection.execute("DELETE FROM activity_entries WHERE id=?", (entry_id,)).rowcount
                == 0
            ):
                raise DomainError("Activity entry not found.")
            connection.commit()

    def update_activity_entry(
        self,
        entry_id: int,
        started_at: str,
        ended_at: str | None,
        note: str,
        duration_seconds: int | None = None,
    ) -> dict:
        start = self._activity_time(started_at)
        end = (
            self._activity_time(ended_at)
            if ended_at is not None
            else start + timedelta(seconds=duration_seconds or 0)
        )
        self._validate_activity_range(start, end)
        with self.connect() as connection:
            connection.execute("BEGIN IMMEDIATE")
            row = connection.execute(
                "SELECT x.*, a.name FROM activity_entries x JOIN activities a ON a.id=x.activity_id WHERE x.id=?",
                (entry_id,),
            ).fetchone()
            if row is None:
                raise DomainError("Activity entry not found.")
            zone = self.settings.timezone
            original = datetime.fromisoformat(row["started_at"]).astimezone(zone).date()
            target = start.astimezone(zone).date()
            if target != original:
                if row["ended_at"] is None:
                    raise DomainError("Finish the session before moving it.")
                if target > self.today():
                    raise DomainError("Cannot move a session to a future day.")
            self._ensure_activity_interval_available(
                connection, row["activity_id"], start, end, row["name"], entry_id
            )
            connection.execute(
                "UPDATE activity_entries SET started_at=?, ended_at=?, note=?, updated_at=? WHERE id=?",
                (
                    start.isoformat(timespec="microseconds"),
                    end.isoformat(timespec="microseconds"),
                    note.strip(),
                    self._utc_now(),
                    entry_id,
                ),
            )
            row = connection.execute(
                "SELECT x.*, a.name FROM activity_entries x JOIN activities a ON a.id=x.activity_id WHERE x.id=?",
                (entry_id,),
            ).fetchone()
            connection.commit()
            return self._serialize_activity_entry(row)

    def _validate_activity_range(self, start: datetime, end: datetime) -> None:
        if end - start < timedelta(seconds=1):
            raise DomainError("End time must be at least one second after start time.")
        local_start = start.astimezone(self.settings.timezone)
        local_end = end.astimezone(self.settings.timezone)
        if local_start.date() != local_end.date():
            raise DomainError("Activity must finish on the selected day.")

    def activity_reminder(self) -> dict:
        now = self.now_local()
        at_cutoff = (now.hour, now.minute) >= (23, 59)
        cutoff_date = now.date() if at_cutoff else now.date() - timedelta(days=1)
        cutoff = (
            now.astimezone(UTC)
            if at_cutoff
            else datetime.combine(
                cutoff_date, time(23, 59, 59, 999999), self.settings.timezone
            ).astimezone(UTC)
        )
        with self.connect() as connection:
            rows = connection.execute(
                """SELECT x.*, a.name FROM activity_entries x JOIN activities a ON a.id=x.activity_id
                WHERE x.ended_at IS NULL AND x.started_at <= ? ORDER BY x.started_at, x.id""",
                (cutoff.isoformat(timespec="microseconds"),),
            ).fetchall()
        return {
            "cutoffDate": cutoff_date.isoformat(),
            "entries": [self._serialize_activity_entry(row) for row in rows],
        }

    def _ensure_activity_interval_available(
        self,
        connection: sqlite3.Connection,
        activity_id: int,
        start: datetime,
        end: datetime | None,
        activity_name: str,
        exclude_entry_id: int | None = None,
    ) -> None:
        query = "SELECT id, started_at, ended_at FROM activity_entries WHERE activity_id = ?"
        parameters: tuple[int, ...] = (activity_id,)
        if exclude_entry_id is not None:
            query += " AND id != ?"
            parameters += (exclude_entry_id,)
        rows = connection.execute(query, parameters).fetchall()
        now = datetime.fromisoformat(self._utc_now()).astimezone(UTC)
        for row in rows:
            other_start = datetime.fromisoformat(row["started_at"]).astimezone(UTC)
            other_end = (
                datetime.fromisoformat(row["ended_at"]).astimezone(UTC) if row["ended_at"] else None
            )
            if end is None:
                if other_end is None:
                    raise DomainError(
                        f"A {activity_name} session is already running. Stop it before starting another."
                    )
                candidate_end = max(now, start + timedelta(seconds=1))
                if start < other_end and other_start < candidate_end:
                    raise DomainError(
                        f"That start time overlaps another {activity_name} session. Choose a different time."
                    )
                continue

            effective_end = other_end or now
            if start < effective_end and other_start < end:
                raise DomainError(
                    f"That time range overlaps another {activity_name} session. Choose a different time."
                )

    def update_activity_note(self, entry_id: int, note: str) -> dict:
        with self.connect() as connection:
            if (
                connection.execute(
                    "SELECT 1 FROM activity_entries WHERE id=?", (entry_id,)
                ).fetchone()
                is None
            ):
                raise DomainError("Activity entry not found.")
            connection.execute(
                "UPDATE activity_entries SET note=?, updated_at=? WHERE id=?",
                (note.strip(), self._utc_now(), entry_id),
            )
            row = connection.execute(
                "SELECT x.*, a.name FROM activity_entries x JOIN activities a ON a.id=x.activity_id WHERE x.id=?",
                (entry_id,),
            ).fetchone()
            connection.commit()
            return self._serialize_activity_entry(row)

    def activity_notes(
        self,
        before_started_at: str | None = None,
        before_id: int | None = None,
        limit: int = 30,
        activity_id: int | None = None,
    ) -> dict:
        limit = self._bounded_limit(limit, 100)
        if (before_started_at is None) != (before_id is None):
            raise DomainError("Both activity note cursor values are required.")
        filters = ["x.note != ''"]
        values: list[object] = []
        if activity_id is not None:
            filters.append("x.activity_id = ?")
            values.append(activity_id)
        if before_started_at:
            filters.append("(x.started_at < ? OR (x.started_at = ? AND x.id < ?))")
            values.extend((before_started_at, before_started_at, before_id))
        values.append(limit + 1)
        with self.connect() as connection:
            rows = connection.execute(
                f"SELECT x.*, a.name FROM activity_entries x JOIN activities a ON a.id=x.activity_id "
                f"WHERE {' AND '.join(filters)} ORDER BY x.started_at DESC, x.id DESC LIMIT ?",
                values,
            ).fetchall()
        has_more = len(rows) > limit
        items = [self._serialize_activity_entry(row) for row in rows[:limit]]
        last = rows[limit - 1] if has_more and items else None
        return {
            "items": items,
            "nextBeforeStartedAt": last["started_at"] if last else None,
            "nextBeforeId": last["id"] if last else None,
        }

    def activity_note_groups(self) -> list[dict]:
        with self.connect() as connection:
            rows = connection.execute(
                """SELECT a.id AS activity_id, a.name AS activity_name, COUNT(*) AS note_count,
                MAX(x.started_at) AS latest_started_at
                FROM activities a JOIN activity_entries x ON x.activity_id = a.id
                WHERE x.note != '' GROUP BY a.id, a.name
                ORDER BY latest_started_at DESC, a.id"""
            ).fetchall()
        return [
            {
                "activityId": row["activity_id"],
                "activityName": row["activity_name"],
                "noteCount": row["note_count"],
                "latestStartedAt": row["latest_started_at"],
            }
            for row in rows
        ]

    def calendar(self, month: str) -> dict:
        if not re.fullmatch(r"\d{4}-\d{2}", month):
            raise DomainError("Month must use YYYY-MM.")
        try:
            first = date.fromisoformat(f"{month}-01")
        except ValueError as exc:
            raise DomainError("Month must be valid.") from exc
        next_month = (first.replace(day=28) + timedelta(days=4)).replace(day=1)
        local_start = datetime.combine(first, time.min, self.settings.timezone).astimezone(UTC)
        local_end = datetime.combine(next_month, time.min, self.settings.timezone).astimezone(UTC)
        with self.connect() as connection:
            rows = connection.execute(
                """
                SELECT DISTINCT entry_date FROM exercise_sets
                WHERE entry_date >= ? AND entry_date < ? ORDER BY entry_date
                """,
                (first.isoformat(), next_month.isoformat()),
            ).fetchall()
            activity_rows = connection.execute(
                "SELECT started_at FROM activity_entries WHERE started_at >= ? AND started_at < ?",
                (
                    local_start.isoformat(timespec="microseconds"),
                    local_end.isoformat(timespec="microseconds"),
                ),
            ).fetchall()
            supplement_dates = {
                self._supplement_date(row["taken_at"])
                for row in self._supplement_intakes_between(connection, first, next_month)
            }
            supplement_dates.update(
                row["entry_date"]
                for row in connection.execute(
                    "SELECT DISTINCT entry_date FROM supplement_notes "
                    "WHERE entry_date >= ? AND entry_date < ?",
                    (first.isoformat(), next_month.isoformat()),
                )
            )
        active_dates = supplement_dates | {row["entry_date"] for row in rows}
        active_dates.update(
            datetime.fromisoformat(row["started_at"])
            .astimezone(self.settings.timezone)
            .date()
            .isoformat()
            for row in activity_rows
        )
        # Future-dated entries can exist (for example, after an imported or
        # scheduled record), but the calendar marks only days that have passed
        # or are today as completed activity.
        today = self.today().isoformat()
        return {"month": month, "activeDates": sorted(day for day in active_dates if day <= today)}

    def exercise_history(self, exercise_id: int, before_date: str | None, limit: int) -> dict:
        if not 1 <= limit <= 50:
            raise DomainError("History limit must be between 1 and 50.")
        if before_date is not None:
            before = self._parse_day(before_date)
        else:
            before = None
        with self.connect() as connection:
            exercise = self._exercise_row(connection, exercise_id)
            params: list[object] = [exercise_id]
            cutoff = ""
            if before is not None:
                cutoff = " AND entry_date < ?"
                params.append(before.isoformat())
            dates = connection.execute(
                f"""
                SELECT DISTINCT entry_date FROM exercise_sets
                WHERE exercise_id = ?{cutoff}
                ORDER BY entry_date DESC LIMIT ?
                """,
                (*params, limit + 1),
            ).fetchall()
            has_more = len(dates) > limit
            dates = dates[:limit]
            sessions = []
            for date_row in dates:
                session_date = date_row["entry_date"]
                rows = self._set_rows(connection, session_date, exercise_id)
                sets = [self._serialize_set(row) for row in rows]
                total = sum(
                    (item["repetitions"] or 0)
                    if exercise["measurement_type"] in {"repetitions", "timed_repetitions"}
                    else (item["durationMinutes"] or 0) * 60 + (item["durationSeconds"] or 0)
                    for item in sets
                )
                sessions.append({"date": session_date, "total": total, "sets": sets})
        next_before = sessions[-1]["date"] if has_more else None
        return {"sessions": sessions, "nextBeforeDate": next_before}

    def prefill(self, exercise_id: int, day_value: str, time_value: str | None) -> dict:
        before = self._occurrence(day_value, time_value)
        with self.connect() as connection:
            exercise = self._exercise_row(connection, exercise_id)
            row = connection.execute(
                """
                SELECT * FROM exercise_sets
                WHERE exercise_id = ? AND occurred_at < ?
                ORDER BY occurred_at DESC, created_at DESC, id DESC LIMIT 1
                """,
                (exercise_id, before),
            ).fetchone()
            if row:
                result = self._serialize_set(row)
                if result["resistanceKind"] == "bodyweight" and not exercise["allow_bodyweight"]:
                    result["resistanceKind"] = "external"
                    result["weightKg"] = None
                elif result["resistanceKind"] == "external" and exercise["equipment"] is None:
                    result["resistanceKind"] = "bodyweight"
                    result["weightKg"] = None
                result["source"] = "previous"
                return result
            return {
                "source": "defaults",
                "repetitions": None,
                "durationMinutes": None,
                "durationSeconds": None,
                "holdMinutes": None,
                "holdSeconds": None,
                "resistanceKind": (
                    "external" if exercise["equipment"] is not None else "bodyweight"
                ),
                "weightKg": None,
            }

    def _ensure_day_exercise(
        self, connection: sqlite3.Connection, day: str, exercise_id: int, now: str
    ) -> None:
        connection.execute(
            """
            INSERT INTO day_exercises (entry_date, exercise_id, display_order, created_at)
            SELECT ?, ?, COALESCE(MAX(display_order), 0) + 1, ?
            FROM day_exercises WHERE entry_date = ?
            ON CONFLICT(entry_date, exercise_id) DO NOTHING
            """,
            (day, exercise_id, now, day),
        )

    def add_day_exercise(self, day: str, exercise_id: int) -> None:
        self._parse_day(day)
        with self.connect() as connection:
            connection.execute("BEGIN IMMEDIATE")
            exercise = self._exercise_row(connection, exercise_id)
            if exercise["archived_at"] is not None:
                raise DomainError("Restore this exercise before adding it to a day.")
            self._ensure_day_exercise(connection, day, exercise_id, self._utc_now())
            connection.commit()

    def remove_day_exercise(self, day: str, exercise_id: int) -> None:
        self._parse_day(day)
        with self.connect() as connection:
            connection.execute("BEGIN IMMEDIATE")
            if connection.execute(
                """
                SELECT 1 FROM exercise_sets
                WHERE entry_date = ? AND exercise_id = ? AND workout_exercise_id IS NULL
                LIMIT 1
                """,
                (day, exercise_id),
            ).fetchone():
                raise DomainError("Remove the recorded sets before removing this exercise.")
            connection.execute(
                "DELETE FROM day_exercises WHERE entry_date = ? AND exercise_id = ?",
                (day, exercise_id),
            )
            connection.commit()

    def add_set(self, exercise_id: int, day_value: str, payload) -> dict:
        with self.connect() as connection:
            connection.execute("BEGIN IMMEDIATE")
            return self._add_set(connection, exercise_id, day_value, payload)

    def _add_set(
        self,
        connection: sqlite3.Connection,
        exercise_id: int,
        day_value: str,
        payload,
        *,
        workout_exercise_id: int | None = None,
        receipt: tuple[str, str] | None = None,
    ) -> dict:
        if workout_exercise_id is not None:
            occurred_at = (
                self._workout_timestamp(payload.occurredAt)
                if payload.occurredAt
                else self._utc_now()
            )
            day_value = (
                datetime.fromisoformat(occurred_at)
                .astimezone(self.settings.timezone)
                .date()
                .isoformat()
            )
        else:
            if getattr(payload, "occurredAt", None):
                raise DomainError("Use time for standalone exercise sets.")
            occurred_at = self._occurrence(day_value, payload.time)
        now = self._utc_now()
        if workout_exercise_id is not None:
            self._validate_workout_set(connection, workout_exercise_id, exercise_id, occurred_at)
        exercise = self._exercise_row(connection, exercise_id)
        if exercise["archived_at"] is not None:
            raise DomainError("Restore this exercise before adding a set.")
        active = connection.execute(
            "SELECT * FROM rotations WHERE active = 1 AND ? IS NULL", (workout_exercise_id,)
        ).fetchone()
        first_today = (
            connection.execute(
                "SELECT 1 FROM exercise_sets WHERE entry_date = ? AND exercise_id = ? AND workout_exercise_id IS NULL",
                (day_value, exercise_id),
            ).fetchone()
            is None
        )
        member = (
            active
            and connection.execute(
                "SELECT 1 FROM rotation_members WHERE rotation_id = ? AND exercise_id = ?",
                (active["id"], exercise_id),
            ).fetchone()
        )
        if (
            active
            and first_today
            and not member
            and day_value == self.today().isoformat()
            and getattr(payload, "enrollInRotation", None) is None
        ):
            raise DomainError("Choose Add to rotation or Just record it before saving.")
        reps, duration, hold, resistance, weight, equipment, custom = self._validate_set(
            exercise,
            payload.repetitions,
            payload.durationMinutes,
            payload.durationSeconds,
            payload.holdMinutes,
            payload.holdSeconds,
            payload.resistanceKind,
            payload.weightKg,
        )
        if workout_exercise_id is None:
            self._ensure_day_exercise(connection, day_value, exercise_id, now)
        cursor = connection.execute(
            """
            INSERT INTO exercise_sets(
                exercise_id, entry_date, occurred_at, repetitions,
                duration_seconds, hold_seconds, resistance_kind, weight_grams, equipment,
                custom_equipment, created_at, updated_at, workout_exercise_id, operation_id
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            """,
            (
                exercise_id,
                day_value,
                occurred_at,
                reps,
                duration,
                hold,
                resistance,
                weight,
                equipment,
                custom,
                now,
                now,
                workout_exercise_id,
                receipt[0] if receipt else None,
            ),
        )
        if (
            active
            and day_value == self.today().isoformat()
            and first_today
            and not member
            and getattr(payload, "enrollInRotation", None)
        ):
            self._enroll_today(connection, active["id"], exercise_id, day_value)
        row = connection.execute(
            "SELECT * FROM exercise_sets WHERE id = ?", (cursor.lastrowid,)
        ).fetchone()
        result = self._serialize_set(row)
        if receipt is not None:
            connection.execute(
                "INSERT INTO workout_set_receipts VALUES (?, ?, ?)",
                (*receipt, json.dumps(result)),
            )
        connection.commit()
        return result

    def update_set(self, set_id: int, payload) -> dict:
        with self.connect() as connection:
            connection.execute("BEGIN IMMEDIATE")
            current = connection.execute(
                "SELECT * FROM exercise_sets WHERE id = ?", (set_id,)
            ).fetchone()
            if current is None:
                raise DomainError("Set not found.")
            exercise = self._exercise_row(connection, current["exercise_id"])
            occurred_at = (
                current["occurred_at"]
                if payload.time is None
                else self._occurrence(current["entry_date"], payload.time)
            )
            if current["workout_exercise_id"] is not None:
                if getattr(payload, "occurredAt", None):
                    occurred_at = self._workout_timestamp(payload.occurredAt)
                self._validate_workout_set(
                    connection, current["workout_exercise_id"], current["exercise_id"], occurred_at
                )
            elif getattr(payload, "occurredAt", None):
                raise DomainError("Use time for standalone exercise sets.")
            reps, duration, hold, resistance, weight, equipment, custom = self._validate_set(
                exercise,
                payload.repetitions,
                payload.durationMinutes,
                payload.durationSeconds,
                payload.holdMinutes,
                payload.holdSeconds,
                payload.resistanceKind,
                payload.weightKg,
            )
            connection.execute(
                """
                UPDATE exercise_sets SET entry_date = ?, occurred_at = ?, repetitions = ?,
                    duration_seconds = ?, hold_seconds = ?, resistance_kind = ?, weight_grams = ?,
                    equipment = ?, custom_equipment = ?, updated_at = ? WHERE id = ?
                """,
                (
                    datetime.fromisoformat(occurred_at)
                    .astimezone(self.settings.timezone)
                    .date()
                    .isoformat(),
                    occurred_at,
                    reps,
                    duration,
                    hold,
                    resistance,
                    weight,
                    equipment,
                    custom,
                    self._utc_now(),
                    set_id,
                ),
            )
            connection.commit()
            return self._serialize_set(
                connection.execute("SELECT * FROM exercise_sets WHERE id = ?", (set_id,)).fetchone()
            )

    def delete_set(self, set_id: int) -> None:
        with self.connect() as connection:
            connection.execute("BEGIN IMMEDIATE")
            row = connection.execute(
                "SELECT * FROM exercise_sets WHERE id = ?", (set_id,)
            ).fetchone()
            if row is None:
                raise DomainError("Set not found.")
            connection.execute("DELETE FROM exercise_sets WHERE id = ?", (set_id,))
            if row["workout_exercise_id"] is None and (
                connection.execute(
                    "SELECT 1 FROM exercise_sets WHERE workout_exercise_id IS NULL AND entry_date = ? AND exercise_id = ? LIMIT 1",
                    (row["entry_date"], row["exercise_id"]),
                ).fetchone()
                is None
            ):
                connection.execute(
                    "DELETE FROM day_exercises WHERE entry_date = ? AND exercise_id = ?",
                    (row["entry_date"], row["exercise_id"]),
                )
            connection.commit()

    def _rotation_ids(self, connection: sqlite3.Connection, rotation_id: int) -> list[int]:
        return [
            row["exercise_id"]
            for row in connection.execute(
                "SELECT exercise_id FROM rotation_members WHERE rotation_id = ? ORDER BY position",
                (rotation_id,),
            )
        ]

    def _set_rotation_order(
        self, connection: sqlite3.Connection, rotation_id: int, member_ids: list[int]
    ) -> None:
        rows = connection.execute(
            "SELECT member_id FROM rotation_members WHERE rotation_id = ? ORDER BY position",
            (rotation_id,),
        ).fetchall()
        if len(rows) != len(member_ids) or {row["member_id"] for row in rows} != set(member_ids):
            raise DomainError("Rotation member order is inconsistent.")
        # Move positions out of the unique range before applying the new order.
        connection.execute(
            "UPDATE rotation_members SET position = -position - 1 WHERE rotation_id = ?",
            (rotation_id,),
        )
        for position, member_id in enumerate(member_ids):
            connection.execute(
                "UPDATE rotation_members SET position = ? WHERE member_id = ?",
                (position, member_id),
            )

    def _rotation_row(self, connection: sqlite3.Connection, rotation_id: int) -> sqlite3.Row:
        row = connection.execute("SELECT * FROM rotations WHERE id = ?", (rotation_id,)).fetchone()
        if row is None:
            raise DomainError("Rotation not found.")
        return row

    def _remove_from_rotations(self, connection: sqlite3.Connection, exercise_id: int) -> None:
        rotations = connection.execute(
            "SELECT rotation_id FROM rotation_members WHERE exercise_id = ?", (exercise_id,)
        ).fetchall()
        for row in rotations:
            rotation_id = row["rotation_id"]
            connection.execute(
                "DELETE FROM rotation_members WHERE rotation_id = ? AND exercise_id = ?",
                (rotation_id, exercise_id),
            )
            remaining = connection.execute(
                "SELECT member_id FROM rotation_members WHERE rotation_id = ? ORDER BY position",
                (rotation_id,),
            ).fetchall()
            self._set_rotation_order(
                connection, rotation_id, [item["member_id"] for item in remaining]
            )

    def _enroll_today(
        self, connection: sqlite3.Connection, rotation_id: int, exercise_id: int, day: str
    ) -> None:
        sequence = connection.execute(
            "SELECT COALESCE(MAX(enroll_sequence), 0) + 1 FROM rotation_members "
            "WHERE rotation_id = ?",
            (rotation_id,),
        ).fetchone()[0]
        connection.execute(
            "INSERT INTO rotation_members(rotation_id, exercise_id, position, enrolled_date, "
            "enroll_sequence, auto_order) VALUES (?, ?, ?, ?, ?, 1)",
            (
                rotation_id,
                exercise_id,
                len(self._rotation_ids(connection, rotation_id)),
                day,
                sequence,
            ),
        )

    def _serialize_rotation(
        self, connection: sqlite3.Connection, row: sqlite3.Row, day_value: str | None = None
    ) -> dict:
        ids = list(dict.fromkeys(self._rotation_ids(connection, row["id"])))
        day = self._parse_day(day_value or self.today().isoformat())
        day_text = day.isoformat()
        last_done_dates = self._last_done_dates(connection, ids, day_text)
        members = []
        for position, exercise_id in enumerate(ids):
            exercise = connection.execute(
                "SELECT e.*, EXISTS(SELECT 1 FROM exercise_sets s WHERE s.exercise_id = e.id) "
                "AS has_history FROM exercises e WHERE e.id = ?",
                (exercise_id,),
            ).fetchone()
            last = last_done_dates.get(exercise_id)
            members.append(
                {
                    "exercise": self._serialize_exercise(exercise, connection),
                    "position": position,
                    "lastDoneDate": last,
                    "daysSinceLastDone": (day - date.fromisoformat(last)).days if last else None,
                    **(
                        {
                            "skippedUntil": connection.execute(
                                "SELECT CASE WHEN skipped_until > ? THEN skipped_until END FROM rotation_members "
                                "WHERE rotation_id = ? AND exercise_id = ?",
                                (day_text, row["id"], exercise_id),
                            ).fetchone()[0]
                        }
                        if day == self.today()
                        else {}
                    ),
                    "paused": bool(exercise["recommendation_paused_forever"])
                    or bool(
                        exercise["recommendation_paused_until"]
                        and date.fromisoformat(exercise["recommendation_paused_until"])
                        > self.today()
                    ),
                }
            )
        return {
            "id": row["id"],
            "name": row["name"],
            "active": bool(row["active"]),
            "archivedAt": row["archived_at"],
            "members": members,
        }

    @staticmethod
    def _rank_rotation_members(members: list[dict]) -> list[dict]:
        members.sort(
            key=lambda member: (
                member["lastDoneDate"] is not None,
                member["lastDoneDate"] or "",
                member["exercise"]["name"].casefold(),
            )
        )
        for position, member in enumerate(members):
            member["position"] = position
        return members

    def rotations(self, status: str = "active", day_value: str | None = None) -> list[dict]:
        if status not in {"active", "archived", "all"}:
            raise DomainError("Rotation status must be active, archived, or all.")
        with self.connect() as connection:
            day = self._parse_day(day_value or self.today().isoformat())
            archived_filter = (
                " WHERE archived_at IS NULL"
                if status == "active"
                else (" WHERE archived_at IS NOT NULL" if status == "archived" else "")
            )
            rows = connection.execute(
                f"SELECT id FROM rotations{archived_filter} ORDER BY id"
            ).fetchall()
            result = []
            for row in rows:
                rotation_id = row["id"]
                rotation = self._rotation_row(connection, rotation_id)
                item = self._serialize_rotation(connection, rotation, day.isoformat())
                item["members"] = self._rank_rotation_members(item["members"])
                result.append(item)
            return result

    def rotation_recommendations(self, days: int) -> list[dict]:
        if days < 1:
            raise DomainError("Lookback must be at least one day.")
        end = self.today()
        try:
            start = end - timedelta(days=days - 1)
        except OverflowError as exc:
            raise DomainError("Lookback is too large.") from exc
        with self.connect() as connection:
            rows = connection.execute(
                """
                SELECT de.exercise_id, de.entry_date
                FROM day_exercises de JOIN exercises e ON e.id = de.exercise_id
                WHERE de.entry_date BETWEEN ? AND ? AND e.archived_at IS NULL
                    AND EXISTS (
                        SELECT 1 FROM exercise_sets s WHERE s.entry_date = de.entry_date
                            AND s.exercise_id = de.exercise_id AND s.workout_exercise_id IS NULL
                    )
                ORDER BY de.entry_date, de.display_order
                """,
                (start.isoformat(), end.isoformat()),
            ).fetchall()
            result = []
            for row in rows:
                exercise = self._exercise_row(connection, row["exercise_id"])
                result.append(
                    {
                        "exercise": self._serialize_exercise(exercise, connection),
                        "date": row["entry_date"],
                    }
                )
            return result

    def create_rotation(self, name: str) -> dict:
        name = " ".join(name.split())
        if not name or len(name) > 100:
            raise DomainError("Rotation name must be 1–100 characters.")
        with self.connect() as connection:
            cursor = connection.execute("INSERT INTO rotations(name) VALUES (?)", (name,))
            connection.commit()
            return self._serialize_rotation(
                connection, self._rotation_row(connection, cursor.lastrowid)
            )

    def rename_rotation(self, rotation_id: int, name: str) -> dict:
        name = " ".join(name.split())
        if not name or len(name) > 100:
            raise DomainError("Rotation name must be 1–100 characters.")
        with self.connect() as connection:
            self._rotation_row(connection, rotation_id)
            connection.execute("UPDATE rotations SET name = ? WHERE id = ?", (name, rotation_id))
            connection.commit()
            return self._serialize_rotation(connection, self._rotation_row(connection, rotation_id))

    def delete_rotation(self, rotation_id: int) -> None:
        with self.connect() as connection:
            self._rotation_row(connection, rotation_id)
            connection.execute("DELETE FROM rotations WHERE id = ?", (rotation_id,))
            connection.commit()

    def archive_rotation(self, rotation_id: int, archived: bool = True) -> dict:
        with self.connect() as connection:
            row = self._rotation_row(connection, rotation_id)
            if archived:
                connection.execute(
                    "UPDATE rotations SET archived_at = ?, active = 0 WHERE id = ?",
                    (self._utc_now(), rotation_id),
                )
            else:
                connection.execute(
                    "UPDATE rotations SET archived_at = NULL WHERE id = ?", (rotation_id,)
                )
            connection.commit()
            return self._serialize_rotation(connection, self._rotation_row(connection, row["id"]))

    def set_rotation_members(self, rotation_id: int, exercise_ids: list[int]) -> dict:
        exercise_ids = list(dict.fromkeys(exercise_ids))
        with self.connect() as connection:
            connection.execute("BEGIN IMMEDIATE")
            self._rotation_row(connection, rotation_id)
            for exercise_id in exercise_ids:
                if self._exercise_row(connection, exercise_id)["archived_at"]:
                    raise DomainError("Archived exercises cannot join a rotation.")
            old = connection.execute(
                "SELECT exercise_id, position, member_id, enrolled_date, enroll_sequence, auto_order "
                "FROM rotation_members "
                "WHERE rotation_id = ? ORDER BY position",
                (rotation_id,),
            ).fetchall()
            unused = list(old)
            ordered_member_ids = []
            for position, exercise_id in enumerate(exercise_ids):
                existing = next(
                    (item for item in unused if item["exercise_id"] == exercise_id), None
                )
                if existing is not None:
                    unused.remove(existing)
                    ordered_member_ids.append(existing["member_id"])
                else:
                    cursor = connection.execute(
                        "INSERT INTO rotation_members(rotation_id, exercise_id, position) "
                        "VALUES (?, ?, ?)",
                        (rotation_id, exercise_id, -1_000_000_000 - position),
                    )
                    ordered_member_ids.append(cursor.lastrowid)
            removed_ids = [item["member_id"] for item in unused]
            if removed_ids:
                connection.executemany(
                    "DELETE FROM rotation_members WHERE member_id = ?",
                    [(member_id,) for member_id in removed_ids],
                )
            connection.execute(
                "UPDATE rotation_members SET position = -member_id WHERE rotation_id = ?",
                (rotation_id,),
            )
            for position, member_id in enumerate(ordered_member_ids):
                connection.execute(
                    "UPDATE rotation_members SET position = ? WHERE member_id = ?",
                    (position, member_id),
                )
            connection.execute(
                "UPDATE rotation_members SET auto_order = 0 WHERE rotation_id = ?", (rotation_id,)
            )
            connection.commit()
            return self._serialize_rotation(connection, self._rotation_row(connection, rotation_id))

    def activate_rotation(self, rotation_id: int) -> dict:
        with self.connect() as connection:
            connection.execute("BEGIN IMMEDIATE")
            self._rotation_row(connection, rotation_id)
            if not self._rotation_ids(connection, rotation_id):
                raise DomainError("Add exercises to this rotation first.")
            connection.execute("UPDATE rotations SET active = 0 WHERE active = 1")
            connection.execute("UPDATE rotations SET active = 1 WHERE id = ?", (rotation_id,))
            connection.commit()
            return self._serialize_rotation(connection, self._rotation_row(connection, rotation_id))

    def deactivate_rotation(self, rotation_id: int) -> dict:
        with self.connect() as connection:
            row = self._rotation_row(connection, rotation_id)
            if row["active"]:
                connection.execute("UPDATE rotations SET active = 0 WHERE id = ?", (rotation_id,))
                connection.commit()
            return self._serialize_rotation(connection, self._rotation_row(connection, rotation_id))

    def skip_rotation_member(
        self,
        rotation_id: int,
        exercise_id: int,
        day_value: str,
        days: int,
        workout_id: int | None = None,
    ) -> dict:
        day = self._parse_day(day_value)
        if day != self.today():
            raise DomainError("Exercises can only be skipped from today.")
        if days < 1:
            raise DomainError("Skip days must be a positive whole number.")
        with self.connect() as connection:
            connection.execute("BEGIN IMMEDIATE")
            if day != self.today():
                raise DomainError("Exercises can only be skipped from today.")
            try:
                skipped_until = (day + timedelta(days=days)).isoformat()
            except OverflowError as exc:
                raise DomainError("Skip duration is too large.") from exc
            rotation = self._rotation_row(connection, rotation_id)
            if not rotation["active"]:
                raise DomainError("This rotation is no longer active.")
            if workout_id is not None:
                workout = connection.execute(
                    "SELECT started_at, ended_at FROM workouts WHERE id = ?", (workout_id,)
                ).fetchone()
                if (
                    workout is None
                    or workout["ended_at"] is not None
                    or datetime.fromisoformat(workout["started_at"])
                    .astimezone(self.settings.timezone)
                    .date()
                    != day
                ):
                    raise DomainError("The selected workout is no longer active today.")
                present = {
                    row["exercise_id"]
                    for row in connection.execute(
                        "SELECT exercise_id FROM workout_exercises WHERE workout_id = ?",
                        (workout_id,),
                    )
                }
            else:
                present = set()
            present.update(
                row["exercise_id"]
                for row in connection.execute(
                    "SELECT exercise_id FROM day_exercises WHERE entry_date = ?", (day_value,)
                )
            )
            members = self._serialize_rotation(connection, rotation, day_value)["members"]
            members = self._rank_rotation_members(members)
            current_next = next(
                (
                    member
                    for member in members
                    if not member["paused"]
                    and member["exercise"]["id"] not in present
                    and not (member["skippedUntil"] and member["skippedUntil"] > day_value)
                ),
                None,
            )
            if current_next is None or current_next["exercise"]["id"] != exercise_id:
                raise WorkoutSetConflict("Up next changed. Refresh and confirm the new choice.")
            connection.execute(
                "UPDATE rotation_members SET skipped_until = ? WHERE rotation_id = ? AND exercise_id = ?",
                (skipped_until, rotation_id, exercise_id),
            )
            connection.commit()
            result = self._serialize_rotation(
                connection, self._rotation_row(connection, rotation_id), day_value
            )
            result["members"] = self._rank_rotation_members(result["members"])
            return result

    def create_backup(self, category: str) -> dict:
        """Take a consistent online snapshot; never copy a WAL database on disk."""
        if category not in {
            "daily",
            "weekly",
            "on-demand",
            "pre-restore",
            "pre-import",
            "pre-delete",
        }:
            raise DomainError("Invalid backup category.")
        with self._backup_lock:
            directory = self.settings.backup_directory
            directory.mkdir(parents=True, exist_ok=True)
            stamp = self.now_local().strftime("%Y%m%dT%H%M%S%z")
            path = directory / f"{category}-{stamp}.sqlite3"
            number = 1
            while path.exists():
                path = directory / f"{category}-{stamp}-{number}.sqlite3"
                number += 1
            try:
                # Deliberately fresh connections, not a request/transaction connection.
                source = sqlite3.connect(self.path, timeout=5)
                target = sqlite3.connect(path, timeout=5)
                try:
                    source.execute("PRAGMA foreign_keys = ON")
                    source.execute("PRAGMA busy_timeout = 5000")
                    target.execute("PRAGMA foreign_keys = ON")
                    target.execute("PRAGMA busy_timeout = 5000")
                    source.backup(target)
                    target.execute(
                        """
                        INSERT INTO backup_metadata(id, app_id, format_version, created_at, category)
                        VALUES (1, ?, ?, ?, ?)
                        ON CONFLICT(id) DO UPDATE SET app_id=excluded.app_id,
                            format_version=excluded.format_version,
                            created_at=excluded.created_at, category=excluded.category
                        """,
                        (
                            BACKUP_APP_ID,
                            BACKUP_FORMAT_VERSION,
                            self.now_local().isoformat(),
                            category,
                        ),
                    )
                    target.commit()
                    if target.execute("PRAGMA quick_check").fetchone()[0] != "ok":
                        raise DomainError("Backup integrity check failed.")
                finally:
                    target.close()
                    source.close()
            except Exception:
                path.unlink(missing_ok=True)
                raise
            if category in {"daily", "weekly"}:
                self._prune(category, self.backup_settings()[f"{category}Retention"])
            elif category.startswith("pre-"):
                self._prune_safety()
            return self._backup_info(path)

    def _prune(self, category: str, retention: int) -> None:
        files = sorted(
            self.settings.backup_directory.glob(f"{category}-*.sqlite3"),
            key=lambda item: item.stat().st_mtime_ns,
            reverse=True,
        )
        for path in files[retention:]:
            path.unlink()

    def _prune_safety(self) -> None:
        paths = sorted(
            (
                path
                for category in ("pre-restore", "pre-import", "pre-delete")
                for path in self.settings.backup_directory.glob(f"{category}-*.sqlite3")
            ),
            key=lambda item: item.stat().st_mtime_ns,
            reverse=True,
        )
        for path in paths[self.backup_settings()["safetyRetention"] :]:
            path.unlink()

    def _backup_info(self, path: Path) -> dict:
        stat = path.stat()
        with sqlite3.connect(f"{path.resolve().as_uri()}?mode=ro", uri=True) as connection:
            row = connection.execute(
                "SELECT category, created_at FROM backup_metadata WHERE id = 1"
            ).fetchone()
        category, created_at = (
            row if row else ("unknown", datetime.fromtimestamp(stat.st_mtime, UTC).isoformat())
        )
        return {
            "id": path.name,
            "category": category,
            "createdAt": created_at,
            "sizeBytes": stat.st_size,
            "isSafety": category.startswith("pre-"),
        }

    def list_backups(self) -> list[dict]:
        directory = self.settings.backup_directory
        if not directory.exists():
            return []
        return [
            self._backup_info(path)
            for path in sorted(
                directory.glob("*.sqlite3"), key=lambda item: item.stat().st_mtime_ns, reverse=True
            )
        ]

    def backup_path(self, backup_id: str) -> Path:
        if Path(backup_id).name != backup_id:
            raise DomainError("Invalid backup identifier.")
        path = (self.settings.backup_directory / backup_id).resolve()
        directory = self.settings.backup_directory.resolve()
        if path.parent != directory or not path.is_file():
            raise DomainError("Backup not found.")
        if not re.fullmatch(
            r"(?:daily|weekly|on-demand|pre-restore|pre-import|pre-delete)-\d{8}T\d{6}[+-]\d{4}(?:-\d+)?\.sqlite3",
            backup_id,
        ):
            raise DomainError("Invalid backup identifier.")
        self._validate_restore_source(path)
        return path

    def delete_backup(self, backup_id: str) -> None:
        with self._backup_lock:
            self.backup_path(backup_id).unlink()

    def _validate_restore_source(self, path: Path, *, marked: bool = True) -> None:
        try:
            source = sqlite3.connect(f"{path.resolve().as_uri()}?mode=ro", uri=True)
            source.row_factory = sqlite3.Row
            try:
                if source.execute("PRAGMA quick_check").fetchone()[0] != "ok":
                    raise DomainError("Backup integrity check failed.")
                if source.execute("PRAGMA foreign_key_check").fetchone() is not None:
                    raise DomainError("Backup foreign key check failed.")
                if marked:
                    metadata = source.execute(
                        "SELECT app_id, format_version FROM backup_metadata WHERE id = 1"
                    ).fetchone()
                    if metadata is None or metadata["app_id"] != BACKUP_APP_ID:
                        raise DomainError("Backup is not a Rostam database.")
                    if metadata["format_version"] != BACKUP_FORMAT_VERSION:
                        raise DomainError("Backup format is not supported.")
                elif (
                    source.execute(
                        "SELECT 1 FROM sqlite_master WHERE type='table' AND name='exercises'"
                    ).fetchone()
                    is None
                ):
                    raise DomainError("Import is not a compatible Rostam database.")
                newest = source.execute("SELECT MAX(version) FROM schema_migrations").fetchone()[0]
                if newest is not None and newest > SCHEMA_VERSION:
                    raise DomainError("Backup schema is newer than this Rostam version.")
            finally:
                source.close()
        except (sqlite3.Error, OSError) as exc:
            raise DomainError("Backup is not a valid SQLite database.") from exc

    def _copy_database(self, source_path: Path, destination: Path) -> None:
        source = sqlite3.connect(f"{source_path.resolve().as_uri()}?mode=ro", uri=True)
        target = sqlite3.connect(destination, timeout=5)
        try:
            source.backup(target)
        finally:
            target.close()
            source.close()

    def _verify_live_database(self) -> None:
        def constraints(db: sqlite3.Connection, name: str) -> tuple[set, set, set]:
            unique = set()
            for index in db.execute("SELECT * FROM pragma_index_list(?)", (name,)):
                if index["unique"]:
                    columns = tuple(
                        row["name"]
                        for row in db.execute(
                            "SELECT * FROM pragma_index_info(?) ORDER BY seqno",
                            (index["name"],),
                        )
                    )
                    sql = (
                        db.execute(
                            "SELECT sql FROM sqlite_master WHERE name = ?",
                            (index["name"],),
                        ).fetchone()[0]
                        or ""
                    )
                    predicate = re.split(r"\bWHERE\b", sql, flags=re.IGNORECASE)
                    unique.add(
                        (
                            columns,
                            predicate[-1].strip().casefold() if len(predicate) > 1 else "",
                        )
                    )
            foreign = {
                tuple(row[key] for key in ("table", "from", "to", "on_update", "on_delete"))
                for row in db.execute("SELECT * FROM pragma_foreign_key_list(?)", (name,))
            }
            sql = db.execute(
                "SELECT sql FROM sqlite_master WHERE type='table' AND name=?",
                (name,),
            ).fetchone()
            checks = set()
            definition = sql[0] or "" if sql else ""
            for match in re.finditer(r"\bCHECK\s*\(", definition, re.IGNORECASE):
                depth = 1
                for pos in range(match.end(), len(definition)):
                    depth += (definition[pos] == "(") - (definition[pos] == ")")
                    if depth == 0:
                        checks.add(re.sub(r"\s+", "", definition[match.end() : pos]).casefold())
                        break
            return unique, foreign, checks

        with self.connect() as connection:
            # Derive required columns from current migrations rather than a second schema list.
            with tempfile.TemporaryDirectory(prefix="rostam-schema-") as directory:
                reference = RostamDatabase(
                    Settings(
                        Path(directory) / "reference.sqlite3",
                        self.settings.timezone_name,
                        self.settings.timezone,
                    )
                )
                with reference.connect() as expected:
                    for table in expected.execute(
                        "SELECT name FROM sqlite_master WHERE type = 'table' "
                        "AND name NOT LIKE 'sqlite_%'"
                    ):
                        name = table["name"]
                        required = {
                            row["name"] for row in expected.execute(f'PRAGMA table_info("{name}")')
                        }
                        actual = {
                            row["name"]
                            for row in connection.execute(f'PRAGMA table_info("{name}")')
                        }
                        if not required <= actual:
                            raise DomainError(
                                f"Backup schema is missing required columns in {name}."
                            )

                        expected_unique, expected_foreign, expected_checks = constraints(
                            expected, name
                        )
                        actual_unique, actual_foreign, actual_checks = constraints(connection, name)
                        if (
                            not expected_unique <= actual_unique
                            or not expected_foreign <= actual_foreign
                            or not expected_checks <= actual_checks
                        ):
                            raise DomainError(
                                f"Backup schema is missing required constraints in {name}."
                            )
            if connection.execute("PRAGMA integrity_check").fetchone()[0] != "ok":
                raise DomainError("Restored database integrity check failed.")
            if connection.execute("PRAGMA foreign_key_check").fetchone() is not None:
                raise DomainError("Restored database foreign key check failed.")
            connection.execute(
                """
                UPDATE backup_metadata
                SET app_id = ?, format_version = ?, created_at = ?, category = 'live'
                WHERE id = 1
                """,
                (BACKUP_APP_ID, BACKUP_FORMAT_VERSION, self._utc_now()),
            )
            connection.commit()

    def restore_backup(self, backup_id: str, confirmation: str) -> dict:
        with self._backup_lock:
            source_path = self.backup_path(backup_id)
            return self.restore_path(source_path, confirmation, source=backup_id)

    def _stage_database(self, source_path: Path) -> Path:
        with tempfile.NamedTemporaryFile(
            prefix="rostam-stage-", suffix=".sqlite3", dir=self.path.parent, delete=False
        ) as temporary:
            staged = Path(temporary.name)
        try:
            self._copy_database(source_path, staged)
            return staged
        except (sqlite3.Error, OSError) as exc:
            staged.unlink(missing_ok=True)
            raise DomainError("Backup is not a valid SQLite database.") from exc

    def _replacement(
        self, source_path: Path, confirmation: str, *, source: str, marked: bool, category: str
    ) -> dict:
        if confirmation != "RESTORE":
            raise DomainError("Type RESTORE to replace the live database.")
        with self._backup_lock, self._database_lock:
            staged = self._stage_database(source_path)
            try:
                self._validate_restore_source(staged, marked=marked)
                current_settings = self.backup_settings()
                staged_db = RostamDatabase(
                    Settings(staged, self.settings.timezone_name, self.settings.timezone)
                )
                staged_db._verify_live_database()
                self._validate_restore_source(staged)
                safety_backup = self.create_backup(category)
                # Keep policy owned by the live server, never by historical data.
                staged_db.update_backup_settings(current_settings)
                with staged_db.connect(staged) as connection:
                    connection.execute(
                        "UPDATE workout_sync_generation SET generation = ?", (str(uuid.uuid4()),)
                    )
                    connection.execute("DELETE FROM workout_set_receipts")
                    connection.commit()
                os.replace(staged, self.path)
                for suffix in ("-wal", "-shm"):
                    Path(f"{self.path}{suffix}").unlink(missing_ok=True)
            finally:
                staged.unlink(missing_ok=True)
            return {"source": source, "safetyBackup": safety_backup}

    def restore_path(self, source_path: Path, confirmation: str, *, source: str) -> dict:
        return self._replacement(
            source_path, confirmation, source=source, marked=True, category="pre-restore"
        )

    def import_path(self, source_path: Path, confirmation: str, *, source: str) -> dict:
        if confirmation != "IMPORT":
            raise DomainError("Type IMPORT to replace the live database.")
        return self._replacement(
            source_path, "RESTORE", source=source, marked=False, category="pre-import"
        )

    def backup_settings(self) -> dict:
        with self.connect() as connection:
            row = connection.execute("SELECT * FROM backup_settings WHERE id = 1").fetchone()
        return {
            "dailyEnabled": bool(row["daily_enabled"]),
            "dailyTime": row["daily_time"],
            "dailyRetention": row["daily_retention"],
            "weeklyEnabled": bool(row["weekly_enabled"]),
            "weeklyWeekday": row["weekly_weekday"],
            "weeklyTime": row["weekly_time"],
            "weeklyRetention": row["weekly_retention"],
            "safetyRetention": row["safety_retention"],
        }

    def record_backup_failure(self, message: str) -> None:
        notification = {"message": message, "createdAt": self.now_local().isoformat()}
        try:
            with self.connect() as connection:
                last = connection.execute(
                    "SELECT message FROM system_notifications ORDER BY id DESC LIMIT 1"
                ).fetchone()
                if not last or last["message"] != message:
                    connection.execute(
                        "INSERT INTO system_notifications(message, created_at) VALUES (?, ?)",
                        (notification["message"], notification["createdAt"]),
                    )
                    connection.execute(
                        "DELETE FROM system_notifications WHERE id NOT IN "
                        "(SELECT id FROM system_notifications ORDER BY id DESC LIMIT 20)"
                    )
                    connection.commit()
        except (sqlite3.Error, OSError):
            if (
                not self._backup_notifications
                or self._backup_notifications[-1]["message"] != message
            ):
                self._backup_notifications.append(notification)
                self._backup_notifications = self._backup_notifications[-20:]

    def backup_notifications(self) -> list[dict[str, str]]:
        try:
            with self.connect() as connection:
                saved = [
                    {"message": row["message"], "createdAt": row["created_at"]}
                    for row in connection.execute(
                        "SELECT message, created_at FROM system_notifications ORDER BY id DESC LIMIT 20"
                    )
                ]
            return (self._backup_notifications[::-1] + saved)[:20]
        except (sqlite3.Error, OSError):
            return self._backup_notifications[::-1]

    def update_backup_settings(self, payload: dict) -> dict:
        required = set(self.backup_settings())
        if (
            set(payload) != required
            or any(
                not isinstance(payload[key], int) or not 1 <= payload[key] <= 365
                for key in ("dailyRetention", "weeklyRetention", "safetyRetention")
            )
            or not isinstance(payload["dailyEnabled"], bool)
            or not isinstance(payload["weeklyEnabled"], bool)
            or not isinstance(payload["weeklyWeekday"], int)
            or not 0 <= payload["weeklyWeekday"] <= 6
            or any(
                not isinstance(payload[key], str)
                or not re.fullmatch(r"(?:[01]\d|2[0-3]):[0-5]\d", payload[key])
                for key in ("dailyTime", "weeklyTime")
            )
        ):
            raise DomainError("Invalid backup schedule settings.")
        with self.connect() as connection:
            connection.execute(
                "UPDATE backup_settings SET daily_enabled=?, daily_time=?, daily_retention=?, weekly_enabled=?, weekly_weekday=?, weekly_time=?, weekly_retention=?, safety_retention=? WHERE id=1",
                (
                    payload["dailyEnabled"],
                    payload["dailyTime"],
                    payload["dailyRetention"],
                    payload["weeklyEnabled"],
                    payload["weeklyWeekday"],
                    payload["weeklyTime"],
                    payload["weeklyRetention"],
                    payload["safetyRetention"],
                ),
            )
            connection.commit()
        self._prune("daily", payload["dailyRetention"])
        self._prune("weekly", payload["weeklyRetention"])
        self._prune_safety()
        return self.backup_settings()

    def run_scheduled_backups(self) -> None:
        now = self.now_local()
        config = self.backup_settings()
        today = now.date()
        with self.connect() as connection:
            runs = {
                row["category"]: row["last_scheduled_date"]
                for row in connection.execute("SELECT * FROM backup_runs")
            }
        schedules = (
            ("daily", config["dailyEnabled"], today, config["dailyTime"]),
            ("weekly", config["weeklyEnabled"], today, config["weeklyTime"]),
        )
        for category, enabled, logical_date, scheduled_time in schedules:
            if (
                not enabled
                or now.strftime("%H:%M") < scheduled_time
                or (category == "weekly" and today.weekday() != config["weeklyWeekday"])
            ):
                continue
            if runs.get(category) == logical_date.isoformat():
                continue
            self.create_backup(category)
            with self.connect() as connection:
                connection.execute(
                    """
                    INSERT INTO backup_runs(category, last_scheduled_date) VALUES (?, ?)
                    ON CONFLICT(category) DO UPDATE SET last_scheduled_date=excluded.last_scheduled_date
                    """,
                    (category, logical_date.isoformat()),
                )
                connection.commit()
