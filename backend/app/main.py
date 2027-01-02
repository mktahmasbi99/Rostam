from __future__ import annotations

import asyncio
import json
import re
import sqlite3
import tempfile
from contextlib import asynccontextmanager, suppress
from functools import lru_cache
from pathlib import Path
from typing import Annotated
from urllib.parse import urlsplit

from fastapi import FastAPI, File, Form, Query, Request, UploadFile
from fastapi.responses import FileResponse, JSONResponse, Response
from fastapi.staticfiles import StaticFiles
from starlette.exceptions import HTTPException
from starlette.middleware.gzip import GZipMiddleware

from .config import load_settings
from .database import (
    MAX_PHOTO_BYTES,
    MAX_PHOTO_UPLOAD_TOTAL_BYTES,
    MAX_PHOTOS_PER_DAY,
    DomainError,
    RostamDatabase,
    WorkoutSetConflict,
)
from .schemas import (
    ActivityCreate,
    ActivityDelete,
    ActivityFinish,
    ActivityNoteUpdate,
    ActivityStart,
    ActivityUpdate,
    BackupSettingsUpdate,
    BodyMeasurementWrite,
    DailyNoteUpdate,
    DeleteConfirmation,
    ExerciseCreate,
    ExerciseNoteUpdate,
    ExerciseUpdate,
    ProfileUpdate,
    RecommendationPauseUpdate,
    RestoreConfirmation,
    RotationActivation,
    RotationMembers,
    RotationName,
    RotationSkip,
    SetWrite,
    SupplementIntakeWrite,
    SupplementProduct,
    SupplementRatingWrite,
    SupplementResume,
    SupplementStockWrite,
    SupplementWrite,
    WorkoutDelete,
    WorkoutExerciseAdd,
    WorkoutOrder,
    WorkoutSetWrite,
    WorkoutUpdate,
    WorkoutWrite,
)

settings = load_settings()
database = RostamDatabase(settings)


async def backup_scheduler() -> None:
    while True:
        try:
            await asyncio.to_thread(database.run_scheduled_backups)
        except (DomainError, OSError, sqlite3.Error) as exc:
            # A failed scheduled backup must not terminate the web application.
            # The next scheduler pass will retry because the logical run date is
            # recorded only after a successful backup.
            database.record_backup_failure(f"Scheduled backup failed: {exc}")
        await asyncio.sleep(60)


@asynccontextmanager
async def lifespan(_: FastAPI):
    task = asyncio.create_task(backup_scheduler())
    try:
        yield
    finally:
        task.cancel()
        with suppress(asyncio.CancelledError):
            await task


app = FastAPI(title="Rostam API", version="2.3.0", lifespan=lifespan)
app.add_middleware(GZipMiddleware, minimum_size=1000, compresslevel=6)


@lru_cache(maxsize=4)
def load_hashed_assets(directory: Path) -> frozenset[str]:
    manifest_path = directory / ".vite" / "manifest.json"
    try:
        manifest = json.loads(manifest_path.read_text())
    except (OSError, json.JSONDecodeError):
        return frozenset()

    files = set()
    for entry in manifest.values():
        files.update(entry.get("assets", []))
        files.update(entry.get("css", []))
        if entry.get("file"):
            files.add(entry["file"])
    return frozenset(
        f"/{name}" for name in files if re.search(r"-[a-zA-Z0-9_-]{8,}\.", Path(name).name)
    )


class UploadBodyLimit:
    def __init__(self, app):
        self.app = app

    async def __call__(self, scope, receive, send):
        if scope["type"] != "http":
            return await self.app(scope, receive, send)
        headers = dict(scope["headers"])
        if not headers.get(b"content-type", b"").lower().startswith(b"multipart/form-data"):
            return await self.app(scope, receive, send)
        limit = 110 * 1024 * 1024
        try:
            length = int(headers.get(b"content-length", b"0"))
        except ValueError:
            length = limit + 1
        if length > limit:
            return await JSONResponse({"detail": "Upload is too large."}, status_code=413)(
                scope, receive, send
            )
        received = 0

        async def limited_receive():
            nonlocal received
            message = await receive()
            received += len(message.get("body", b""))
            if received > limit:
                raise HTTPException(413, "Upload is too large.")
            return message

        await self.app(scope, limited_receive, send)


app.add_middleware(UploadBodyLimit)


@app.middleware("http")
async def protect_browser_writes(request: Request, call_next):
    if request.url.path.startswith("/api/") and request.method not in {"GET", "HEAD", "OPTIONS"}:
        origin = request.headers.get("origin")
        if request.headers.get("sec-fetch-site") == "cross-site":
            return JSONResponse({"detail": "Cross-site writes are forbidden."}, status_code=403)
        if origin:
            try:
                parsed = urlsplit(origin)
            except ValueError:
                return JSONResponse({"detail": "Invalid origin."}, status_code=403)
            # A trusted proxy may terminate HTTPS before forwarding to the app.
            if parsed.scheme not in {"http", "https"} or parsed.netloc != request.url.netloc:
                return JSONResponse(
                    {"detail": "Cross-origin writes are forbidden."}, status_code=403
                )
    return await call_next(request)


@app.middleware("http")
async def prevent_api_caching(request: Request, call_next):
    response = await call_next(request)
    cache_control = response_cache_control(
        request.url.path, response.status_code, load_hashed_assets(frontend_dist)
    )
    if cache_control:
        response.headers["Cache-Control"] = cache_control
    return response


def response_cache_control(
    path: str, status_code: int, immutable_assets: frozenset[str]
) -> str | None:
    if path.startswith("/api/"):
        return "no-store"
    if status_code < 400:
        return "public, max-age=31536000, immutable" if path in immutable_assets else "no-cache"
    return None


@app.exception_handler(DomainError)
async def domain_error_handler(_, exc: DomainError):
    return JSONResponse(
        status_code=409 if isinstance(exc, WorkoutSetConflict) else 400,
        content={"detail": str(exc)},
    )


@app.get("/api/health")
def health() -> dict[str, str]:
    return {"status": "ok"}


@app.get("/api/config")
def config() -> dict[str, str]:
    return {
        "today": database.today().isoformat(),
        "timezone": settings.timezone_name,
        "version": app.version,
        "ledgerGeneration": database.ledger_generation(),
    }


@app.get("/api/profile")
def get_profile() -> dict:
    return database.profile()


@app.put("/api/profile")
def update_profile(payload: ProfileUpdate) -> dict:
    return database.update_profile(payload)


@app.get("/api/body-measurements")
def list_body_measurements(
    before_date: Annotated[str | None, Query(alias="beforeDate")] = None,
    before_id: Annotated[int | None, Query(alias="beforeId")] = None,
    limit: int = 50,
) -> dict:
    return database.body_measurement_page(before_date, before_id, limit)


@app.get("/api/body-measurements/trends")
def body_measurement_trends() -> dict:
    return database.body_measurement_trends()


@app.post("/api/body-measurements", status_code=201)
def create_body_measurement(payload: BodyMeasurementWrite) -> dict:
    return database.create_body_measurement(payload)


@app.patch("/api/body-measurements/{measurement_id}")
def update_body_measurement(measurement_id: int, payload: BodyMeasurementWrite) -> dict:
    return database.update_body_measurement(measurement_id, payload)


@app.delete("/api/body-measurements/{measurement_id}", status_code=204)
def delete_body_measurement(measurement_id: int) -> None:
    database.delete_body_measurement(measurement_id)


@app.get("/api/days/{day}")
def get_day(day: str) -> dict:
    return database.day(day)


@app.put("/api/days/{day}/exercises/{exercise_id}", status_code=204)
def add_day_exercise(day: str, exercise_id: int) -> None:
    database.add_day_exercise(day, exercise_id)


@app.delete("/api/days/{day}/exercises/{exercise_id}", status_code=204)
def remove_day_exercise(day: str, exercise_id: int) -> None:
    database.remove_day_exercise(day, exercise_id)


@app.get("/api/supplements", response_model=list[SupplementProduct])
def list_supplements() -> list[dict]:
    return database.list_supplements()


@app.post("/api/supplements", status_code=201, response_model=SupplementProduct)
def create_supplement(payload: SupplementWrite) -> dict:
    return database.save_supplement(payload)


@app.get("/api/supplements/{product_id}")
def supplement_history(product_id: int) -> dict:
    return database.supplement_history(product_id)


@app.put("/api/supplements/{product_id}", response_model=SupplementProduct)
def update_supplement(product_id: int, payload: SupplementWrite) -> dict:
    return database.save_supplement(payload, product_id)


@app.put("/api/supplements/{product_id}/photo", response_model=SupplementProduct)
async def upload_supplement_photo(product_id: int, file: UploadFile = File()):  # noqa: B008
    try:
        source = bytearray()
        while chunk := await file.read(1024 * 1024):
            if len(source) + len(chunk) > MAX_PHOTO_BYTES:
                raise DomainError("Each source photo must be 50 MiB or smaller.")
            source.extend(chunk)
        return await asyncio.to_thread(database.save_supplement_photo, product_id, bytes(source))
    finally:
        await file.close()


@app.get("/api/supplements/{product_id}/photo")
def get_supplement_photo(product_id: int, thumbnail: bool = False) -> Response:
    return Response(
        database.supplement_photo(product_id, thumbnail=thumbnail),
        media_type="image/jpeg",
        headers={"Cache-Control": "no-cache"},
    )


@app.delete("/api/supplements/{product_id}/photo", status_code=204)
def delete_supplement_photo(product_id: int) -> None:
    database.delete_supplement_photo(product_id)


@app.delete("/api/supplements/{product_id}", status_code=204)
def delete_supplement(product_id: int, payload: DeleteConfirmation) -> None:
    database.delete_supplement(product_id, payload.confirmation)


@app.put("/api/supplements/{product_id}/rating", status_code=204)
def rate_supplement(product_id: int, payload: SupplementRatingWrite) -> None:
    database.rate_supplement(product_id, payload.rating)


@app.post("/api/supplements/{product_id}/archive", status_code=204)
def archive_supplement(product_id: int) -> None:
    database.archive_supplement(product_id, True)


@app.post("/api/supplements/{product_id}/restore", status_code=204)
def restore_supplement(product_id: int, payload: SupplementResume | None = None) -> None:
    database.archive_supplement(product_id, False, payload.startDate if payload else None)


@app.put("/api/supplements/{product_id}/stock", status_code=204)
def reset_supplement_stock(product_id: int, payload: SupplementStockWrite) -> None:
    database.reset_supplement_stock(product_id, payload)


@app.post("/api/supplements/{product_id}/intakes", status_code=204)
def log_supplement_intake(product_id: int, payload: SupplementIntakeWrite) -> None:
    database.save_supplement_intake(product_id, payload)


@app.put("/api/supplements/{product_id}/intakes/{intake_id}", status_code=204)
def correct_supplement_intake(
    product_id: int, intake_id: int, payload: SupplementIntakeWrite
) -> None:
    database.save_supplement_intake(product_id, payload, intake_id)


@app.delete("/api/supplements/{product_id}/intakes/{intake_id}", status_code=204)
def delete_supplement_intake(product_id: int, intake_id: int) -> None:
    database.delete_supplement_intake(product_id, intake_id)


@app.put("/api/supplements/{product_id}/notes/{day}", status_code=204)
def write_supplement_note(product_id: int, day: str, payload: DailyNoteUpdate) -> None:
    database.save_supplement_note(product_id, day, payload.body)


@app.get("/api/activities")
def list_activities(status: str = "active") -> list[dict]:
    return database.list_activities(status)


@app.post("/api/activities", status_code=201)
def create_activity(payload: ActivityCreate) -> dict:
    return database.create_activity(payload.name)


@app.patch("/api/activities/{activity_id}")
def update_activity_definition(activity_id: int, payload: ActivityCreate) -> dict:
    return database.update_activity_definition(activity_id, payload.name)


@app.post("/api/activities/{activity_id}/archive")
def archive_activity(activity_id: int) -> dict:
    return database.archive_activity(activity_id)


@app.post("/api/activities/{activity_id}/restore")
def restore_activity(activity_id: int) -> dict:
    return database.restore_activity(activity_id)


@app.delete("/api/activities/{activity_id}", status_code=204)
def delete_activity(activity_id: int, payload: ActivityDelete) -> None:
    database.delete_activity(activity_id, payload.confirmation)


@app.get("/api/activity-notes")
def activity_notes(
    before_started_at: Annotated[str | None, Query(alias="beforeStartedAt")] = None,
    before_id: Annotated[int | None, Query(alias="beforeId")] = None,
    activity_id: Annotated[int | None, Query(alias="activityId")] = None,
    limit: int = 30,
) -> dict:
    return database.activity_notes(before_started_at, before_id, limit, activity_id)


@app.get("/api/activity-note-groups")
def activity_note_groups() -> list[dict]:
    return database.activity_note_groups()


@app.get("/api/activity-reminder")
def activity_reminder() -> dict:
    return database.activity_reminder()


@app.post("/api/activities/{activity_id}/entries", status_code=201)
def start_activity_entry(activity_id: int, payload: ActivityStart) -> dict:
    return database.start_activity_entry(activity_id, payload.startedAt)


@app.patch("/api/activity-entries/{entry_id}")
def finish_activity_entry(entry_id: int, payload: ActivityFinish) -> dict:
    return database.finish_activity_entry(
        entry_id, payload.startedAt, payload.endedAt, payload.note, payload.durationSeconds
    )


@app.put("/api/activity-entries/{entry_id}")
def update_activity_entry(entry_id: int, payload: ActivityUpdate) -> dict:
    return database.update_activity_entry(
        entry_id, payload.startedAt, payload.endedAt, payload.note, payload.durationSeconds
    )


@app.put("/api/activity-entries/{entry_id}/note")
def update_activity_note(entry_id: int, payload: ActivityNoteUpdate) -> dict:
    return database.update_activity_note(entry_id, payload.note)


@app.delete("/api/activity-entries/{entry_id}", status_code=204)
def delete_activity_entry(entry_id: int) -> None:
    database.delete_activity_entry(entry_id)


@app.get("/api/calendar/{month}")
def get_calendar(month: str) -> dict:
    return database.calendar(month)


@app.get("/api/workouts")
def list_workouts(
    before_id: Annotated[int | None, Query(alias="beforeId")] = None, limit: int = 20
) -> dict:
    return database.list_workouts(before_id, limit)


@app.get("/api/workouts/active")
def active_workout() -> dict | None:
    return database.active_workout()


@app.post("/api/workouts", status_code=201)
def create_workout(payload: WorkoutWrite) -> dict:
    return database.create_workout(payload)


@app.get("/api/workouts/{workout_id}")
def get_workout(workout_id: int) -> dict:
    return database.workout(workout_id)


@app.patch("/api/workouts/{workout_id}")
def update_workout(workout_id: int, payload: WorkoutUpdate) -> dict:
    return database.update_workout(workout_id, payload)


@app.post("/api/workouts/{workout_id}/finish")
def finish_workout(workout_id: int, payload: WorkoutWrite) -> dict:
    return database.update_workout(workout_id, payload, finish=True)


@app.delete("/api/workouts/{workout_id}", status_code=204)
def delete_workout(workout_id: int, payload: WorkoutDelete) -> None:
    database.delete_workout(workout_id, payload.confirmation)


@app.post("/api/workouts/{workout_id}/exercises")
def add_workout_exercise(workout_id: int, payload: WorkoutExerciseAdd) -> dict:
    return database.add_workout_exercise(workout_id, payload.exerciseId)


@app.put("/api/workouts/{workout_id}/order")
def order_workout_exercises(workout_id: int, payload: WorkoutOrder) -> dict:
    return database.reorder_workout_exercises(workout_id, payload.exerciseEntryIds)


@app.delete("/api/workouts/{workout_id}/exercises/{entry_id}", status_code=204)
def remove_workout_exercise(workout_id: int, entry_id: int, payload: WorkoutDelete) -> None:
    database.remove_workout_exercise(workout_id, entry_id, payload.confirmation)


@app.post("/api/workouts/{workout_id}/exercises/{entry_id}/sets", status_code=201)
def add_workout_set(workout_id: int, entry_id: int, payload: WorkoutSetWrite) -> dict:
    return database.add_workout_set(workout_id, entry_id, payload)


@app.get("/api/exercises/{exercise_id}/history")
def get_exercise_history(
    exercise_id: int,
    before_date: Annotated[str | None, Query(alias="beforeDate")] = None,
    limit: int = 10,
) -> dict:
    return database.exercise_history(exercise_id, before_date, limit)


@app.get("/api/exercises")
def list_exercises(
    status: str = "active",
    query: str = "",
    measurement_type: Annotated[str | None, Query(alias="measurementType")] = None,
) -> list[dict]:
    return database.list_exercises(status, query, measurement_type)


@app.get("/api/exercise-recommendations")
def exercise_recommendations(
    day: str,
    query: str = "",
    measurement_type: Annotated[str | None, Query(alias="measurementType")] = None,
    muscle_group: Annotated[str | None, Query(alias="muscleGroup")] = None,
    muscle_role: Annotated[str, Query(alias="muscleRole")] = "any",
    include_paused: Annotated[bool, Query(alias="includePaused")] = False,
    sort: str = "recommended",
) -> dict:
    return database.exercise_recommendations(
        day, query, measurement_type, muscle_group, muscle_role, include_paused, sort
    )


@app.get("/api/rotation-recommendations")
def rotation_recommendations(days: Annotated[int, Query(ge=1)] = 7) -> list[dict]:
    return database.rotation_recommendations(days)


@app.post("/api/exercises", status_code=201)
def create_exercise(payload: ExerciseCreate) -> dict:
    return database.create_exercise(payload)


@app.get("/api/exercises/{exercise_id}")
def get_exercise(exercise_id: int) -> dict:
    return database.exercise(exercise_id)


@app.patch("/api/exercises/{exercise_id}")
def update_exercise(exercise_id: int, payload: ExerciseUpdate) -> dict:
    return database.update_exercise(exercise_id, payload)


@app.put("/api/exercises/{exercise_id}/recommendation-pause")
def update_recommendation_pause(exercise_id: int, payload: RecommendationPauseUpdate) -> dict:
    return database.update_recommendation_pause(exercise_id, payload.period)


@app.put("/api/exercises/{exercise_id}/note")
def update_exercise_note(exercise_id: int, payload: ExerciseNoteUpdate) -> dict:
    return database.update_exercise_note(exercise_id, payload.body)


@app.put("/api/days/{day}/note")
def update_daily_note(day: str, payload: DailyNoteUpdate) -> dict:
    return database.update_daily_note(day, payload.body)


@app.delete("/api/days/{day}/note", status_code=204)
def delete_daily_note(day: str) -> None:
    database.delete_daily_note(day)


@app.get("/api/notes")
def list_daily_notes(
    before_date: Annotated[str | None, Query(alias="beforeDate")] = None, limit: int = 30
) -> dict:
    return database.list_daily_notes(before_date, limit)


@app.post("/api/days/{day}/photos", status_code=201)
async def upload_daily_photos(day: str, files: list[UploadFile] = File()):  # noqa: B008
    if not files:
        raise DomainError("Choose at least one photo.")
    if len(files) > MAX_PHOTOS_PER_DAY:
        raise DomainError(f"Choose no more than {MAX_PHOTOS_PER_DAY} photos per upload.")
    try:
        uploads: list[bytes] = []
        total = 0
        for file in files:
            source = bytearray()
            while chunk := await file.read(1024 * 1024):
                total += len(chunk)
                if len(source) + len(chunk) > MAX_PHOTO_BYTES:
                    raise DomainError("Each source photo must be 50 MiB or smaller.")
                if total > MAX_PHOTO_UPLOAD_TOTAL_BYTES:
                    raise DomainError("Photos in one upload must total 100 MiB or less.")
                source.extend(chunk)
            uploads.append(bytes(source))
        return await asyncio.to_thread(database.add_daily_photos, day, uploads)
    finally:
        for file in files:
            await file.close()


@app.get("/api/days/{day}/photos")
def list_daily_photos(day: str) -> list[dict]:
    return database.list_daily_photos(day)


@app.get("/api/photos")
def list_photos(
    before_date: Annotated[str | None, Query(alias="beforeDate")] = None, limit: int = 20
) -> dict:
    return database.list_photos(before_date, limit)


@app.get("/api/photos/{photo_id}")
def get_photo(photo_id: int) -> Response:
    return Response(database.photo_data(photo_id, thumbnail=False), media_type="image/jpeg")


@app.get("/api/photos/{photo_id}/thumbnail")
def get_photo_thumbnail(photo_id: int) -> Response:
    return Response(database.photo_data(photo_id, thumbnail=True), media_type="image/jpeg")


@app.post("/api/exercise-images", status_code=201)
async def upload_exercise_image(file: UploadFile = File()):  # noqa: B008
    try:
        source = bytearray()
        while chunk := await file.read(1024 * 1024):
            if len(source) + len(chunk) > MAX_PHOTO_BYTES:
                raise DomainError("Exercise pictures must be 50 MiB or smaller.")
            source.extend(chunk)
        image_key = await asyncio.to_thread(database.store_exercise_image, bytes(source))
        return {"imageKey": image_key}
    finally:
        await file.close()


@app.get("/api/exercise-images/{image_key}")
def get_exercise_image(image_key: str) -> Response:
    if not image_key.startswith("custom:"):
        raise DomainError("Exercise picture not found.")
    return Response(database.exercise_image_data(image_key), media_type="image/jpeg")


@app.delete("/api/photos/{photo_id}", status_code=204)
def delete_daily_photo(photo_id: int) -> None:
    database.delete_daily_photo(photo_id)


@app.post("/api/exercises/{exercise_id}/archive")
def archive_exercise(exercise_id: int) -> dict:
    return database.archive_exercise(exercise_id)


@app.post("/api/exercises/{exercise_id}/restore")
def restore_exercise(exercise_id: int) -> dict:
    return database.restore_exercise(exercise_id)


@app.delete("/api/exercises/{exercise_id}", status_code=204)
def delete_exercise(exercise_id: int, payload: DeleteConfirmation) -> None:
    database.delete_exercise(exercise_id, payload.confirmation)


@app.get("/api/exercises/{exercise_id}/prefill")
def get_prefill(exercise_id: int, day: str, time: str | None = None) -> dict:
    return database.prefill(exercise_id, day, time)


@app.get("/api/rotations")
def list_rotations(
    status: str = Query("active", pattern="^(active|archived|all)$"), day: str | None = None
) -> list[dict]:
    return database.rotations(status, day)


@app.post("/api/rotations", status_code=201)
def create_rotation(payload: RotationName) -> dict:
    return database.create_rotation(payload.name)


@app.patch("/api/rotations/{rotation_id}")
def rename_rotation(rotation_id: int, payload: RotationName) -> dict:
    return database.rename_rotation(rotation_id, payload.name)


@app.delete("/api/rotations/{rotation_id}", status_code=204)
def delete_rotation(rotation_id: int) -> None:
    database.delete_rotation(rotation_id)


@app.post("/api/rotations/{rotation_id}/archive")
def archive_rotation(rotation_id: int) -> dict:
    return database.archive_rotation(rotation_id)


@app.post("/api/rotations/{rotation_id}/restore")
def restore_rotation(rotation_id: int) -> dict:
    return database.archive_rotation(rotation_id, archived=False)


@app.put("/api/rotations/{rotation_id}/members")
def set_rotation_members(rotation_id: int, payload: RotationMembers) -> dict:
    return database.set_rotation_members(rotation_id, payload.exerciseIds)


@app.post("/api/rotations/{rotation_id}/members/{exercise_id}/skip")
def skip_rotation_member(rotation_id: int, exercise_id: int, payload: RotationSkip) -> dict:
    return database.skip_rotation_member(
        rotation_id, exercise_id, payload.day, payload.days, payload.workoutId
    )


@app.post("/api/rotations/{rotation_id}/activate")
def activate_rotation(rotation_id: int, payload: RotationActivation) -> dict:
    return database.activate_rotation(rotation_id)


@app.post("/api/rotations/{rotation_id}/deactivate")
def deactivate_rotation(rotation_id: int) -> dict:
    return database.deactivate_rotation(rotation_id)


@app.post("/api/days/{day}/exercises/{exercise_id}/sets", status_code=201)
def add_set(day: str, exercise_id: int, payload: SetWrite) -> dict:
    return database.add_set(exercise_id, day, payload)


@app.patch("/api/sets/{set_id}")
def update_set(set_id: int, payload: SetWrite) -> dict:
    return database.update_set(set_id, payload)


@app.delete("/api/sets/{set_id}", status_code=204)
def delete_set(set_id: int) -> None:
    database.delete_set(set_id)


@app.get("/api/backups")
def list_backups() -> list[dict]:
    return database.list_backups()


@app.post("/api/backups/on-demand", status_code=201)
def create_on_demand_backup() -> dict:
    return database.create_backup("on-demand")


@app.post("/api/backups/{backup_id}/restore")
def restore_backup(backup_id: str, payload: RestoreConfirmation) -> dict:
    return database.restore_backup(backup_id, payload.confirmation)


@app.post("/api/backups/restore-upload")
async def restore_uploaded_backup(
    confirmation: str = Form(),
    file: UploadFile = File(),  # noqa: B008
) -> dict:
    try:
        database.settings.database_path.parent.mkdir(parents=True, exist_ok=True)
        with tempfile.NamedTemporaryFile(
            prefix="restore-upload-",
            suffix=".sqlite3",
            dir=database.settings.database_path.parent,
        ) as temporary:
            path = Path(temporary.name)
            size = 0
            while chunk := await file.read(1024 * 1024):
                size += len(chunk)
                if size > 100 * 1024 * 1024:
                    raise DomainError("Backup uploads are limited to 100 MiB.")
                temporary.write(chunk)
            temporary.flush()
            if size == 0:
                raise DomainError("Choose a SQLite backup file to restore.")
            return await asyncio.to_thread(
                database.restore_path, path, confirmation, source=file.filename or "uploaded backup"
            )
    finally:
        await file.close()


@app.get("/api/backups/settings")
def get_backup_settings() -> dict:
    return database.backup_settings()


@app.put("/api/backups/settings")
def update_backup_settings(payload: BackupSettingsUpdate) -> dict:
    return database.update_backup_settings(payload.model_dump())


@app.get("/api/backups/notifications")
def get_backup_notifications() -> list[dict[str, str]]:
    return database.backup_notifications()


@app.post("/api/backups/import-legacy")
async def import_legacy_database(
    confirmation: str = Form(),
    file: UploadFile = File(),  # noqa: B008
) -> dict:
    try:
        with tempfile.NamedTemporaryFile(
            prefix="legacy-import-", suffix=".sqlite3", dir=database.path.parent
        ) as temporary:
            path = Path(temporary.name)
            size = 0
            while chunk := await file.read(1024 * 1024):
                size += len(chunk)
                if size > 100 * 1024 * 1024:
                    raise DomainError("Import uploads are limited to 100 MiB.")
                temporary.write(chunk)
            temporary.flush()
            if size == 0:
                raise DomainError("Choose a legacy SQLite file to import.")
            return await asyncio.to_thread(
                database.import_path, path, confirmation, source=file.filename or "legacy database"
            )
    finally:
        await file.close()


@app.get("/api/backups/{backup_id}/download")
def download_backup(backup_id: str) -> FileResponse:
    path = database.backup_path(backup_id)
    return FileResponse(path, filename=path.name, media_type="application/x-sqlite3")


@app.delete("/api/backups/{backup_id}", status_code=204)
def delete_backup(backup_id: str) -> None:
    database.delete_backup(backup_id)


frontend_dist = Path(__file__).resolve().parents[2] / "frontend" / "dist"
if frontend_dist.exists():
    app.mount("/", StaticFiles(directory=frontend_dist, html=True), name="frontend")
