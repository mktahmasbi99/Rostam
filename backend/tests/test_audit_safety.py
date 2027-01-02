import sqlite3
from datetime import timedelta

import pytest

from app.database import SCHEMA_VERSION, DomainError, RostamDatabase
from app.schemas import ExerciseUpdate


def test_backup_access_rejects_unrelated_files(database):
    directory = database.settings.backup_directory
    directory.mkdir()
    unrelated = directory / "recovery-notes.txt"
    unrelated.write_text("keep")
    with pytest.raises(DomainError, match="Invalid backup identifier"):
        database.delete_backup(unrelated.name)
    assert unrelated.read_text() == "keep"


def test_restore_rejects_missing_unique_index(database):
    backup = database.create_backup("on-demand")
    path = database.backup_path(backup["id"])
    with sqlite3.connect(path) as connection:
        connection.execute("DROP INDEX idx_one_active_workout")
    with pytest.raises(DomainError, match="constraints"):
        database.restore_path(path, "RESTORE", source=path.name)


def test_startup_rejects_newer_schema_without_modifying_it(database):
    with database.connect() as connection:
        connection.execute(
            "INSERT INTO schema_migrations(version) VALUES (?)", (SCHEMA_VERSION + 1,)
        )
        connection.commit()
    with pytest.raises(DomainError, match="newer"):
        RostamDatabase(database.settings)


def test_partial_exercise_update_keeps_picture_and_muscles(database):
    with database.connect() as connection:
        row = connection.execute("SELECT id FROM exercises ORDER BY id LIMIT 1").fetchone()
    database.update_exercise(
        row["id"],
        ExerciseUpdate(
            baseName="Renamed", imageKey="squat", primaryMuscle="abs", secondaryMuscles=["back"]
        ),
    )
    result = database.update_exercise(row["id"], ExerciseUpdate(baseName="Renamed again"))
    assert (result["imageKey"], result["primaryMuscle"], result["secondaryMuscles"]) == (
        "squat",
        "abs",
        ["back"],
    )


def test_future_activity_is_rejected(database):
    activity = database.create_activity("Walking")
    future = (database.now_local() + timedelta(days=1)).isoformat()
    with pytest.raises(DomainError, match="future"):
        database.start_activity_entry(activity["id"], future)


def test_repeated_backup_failure_is_bounded(database):
    for _ in range(25):
        database.record_backup_failure("Disk unavailable")
    assert len(database.backup_notifications()) == 1
