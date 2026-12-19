"""
Demo management routes.

Covers:
  POST /demos/upload                          – upload and start async parse
  GET  /parse-status/{job_id}                 – SSE parse-progress stream
  GET  /demos                                 – list cached demos
  GET  /demos/{demo_id}                       – demo metadata
  DELETE /demos/{demo_id}                     – delete demo and all its data
  GET  /demos/{demo_id}/rounds
  GET  /demos/{demo_id}/players
  GET  /demos/{demo_id}/positions
  GET  /demos/{demo_id}/events
  GET  /demos/{demo_id}/grenades
  GET  /demos/{demo_id}/player-state-events
"""

from __future__ import annotations

import asyncio
import concurrent.futures
import json
import logging
import shutil
import time
import uuid
from collections.abc import AsyncIterator
from pathlib import Path

from fastapi import APIRouter, File, HTTPException, Query, UploadFile
from fastapi.responses import StreamingResponse

from db.database import (
    demo_exists,
    fetch_round_sides,
    file_hash,
    get_connection,
    store_demo,
)
from parser.demo_parser import UnsupportedDemoError

from ._shared import (
    _DEMO_STORE,
    _MAX_UPLOAD_BYTES,
    _UPLOAD_DIR,
    DecompressionError,
    _bg_tasks,
    _demo_file_path,
    _get_parse_lock,
    _load_job_demo_id,
    _mark_job_finished,
    _parse_jobs,
    _parse_locks,
    _parse_locks_mu,
    _persist_job_mapping,
    _public_job,
    _sanitize_nan,
    _sweep_finished_jobs,
    compression_kind,
    decompress_demo,
)

logger = logging.getLogger(__name__)
router = APIRouter()

# Shared executor for the CPU/IO-heavy demo parse. Bounded so concurrent
# uploads queue instead of each spawning its own pool (and blowing memory).
_PARSE_POOL = concurrent.futures.ThreadPoolExecutor(max_workers=2, thread_name_prefix="demo-parse")


# ---------------------------------------------------------------------------
# Upload & parse
# ---------------------------------------------------------------------------


# Accepted upload extensions.  Compressed demos (FACEIT ships .dem.zst now,
# older ones .dem.gz) are decompressed automatically after upload.
_ACCEPTED_SUFFIXES = (".dem", ".dem.zst", ".zst", ".dem.gz", ".gz")


def _clean_demo_name(filename: str) -> str:
    """Strip a compression suffix so the stored name ends in .dem."""
    lower = filename.lower()
    for suf in (".dem.zst", ".dem.gz", ".zst", ".gz"):
        if lower.endswith(suf):
            base = filename[: -len(suf)]
            return base if base.lower().endswith(".dem") else base + ".dem"
    return filename


@router.post("/demos/upload")
async def upload_demo(
    file: UploadFile = File(...),
    force: bool = False,
):
    """
    Accept a .dem file (or a compressed .dem.zst / .dem.gz), hash it, and start
    an async parse.  Compressed uploads are decompressed automatically.

    Returns a job_id the client polls via /parse-status/{job_id}.
    Pass ?force=true to bypass the cache and always re-parse.
    """
    name = (file.filename or "").lower()
    if not name.endswith(_ACCEPTED_SUFFIXES):
        raise HTTPException(400, "File must be a .dem demo (or a .dem.zst / .dem.gz archive)")

    _UPLOAD_DIR.mkdir(parents=True, exist_ok=True)
    tmp_path = _UPLOAD_DIR / f"{uuid.uuid4().hex}_{file.filename}"

    # Stream to disk in chunks rather than buffering the whole file in memory
    # (could be 500 MB) and enforce the size limit as bytes arrive so we fail
    # fast and never write a partial file beyond the cap.
    bytes_written = 0
    chunk_size = 1024 * 1024  # 1 MB
    try:
        with tmp_path.open("wb") as out:
            while True:
                chunk = await file.read(chunk_size)
                if not chunk:
                    break
                bytes_written += len(chunk)
                if bytes_written > _MAX_UPLOAD_BYTES:
                    raise HTTPException(
                        413,
                        f"File too large (> {_MAX_UPLOAD_BYTES // 1_000_000} MB). "
                        f"Raise the limit by setting MAX_UPLOAD_MB.",
                    )
                out.write(chunk)
    except HTTPException:
        tmp_path.unlink(missing_ok=True)
        raise
    except Exception:
        tmp_path.unlink(missing_ok=True)
        raise

    # Decompress gzip/zstd (by magic bytes) into a raw .dem before parsing.
    dem_path = tmp_path
    if compression_kind(tmp_path) is not None:
        dem_path = _UPLOAD_DIR / f"{uuid.uuid4().hex}.dem"
        loop = asyncio.get_event_loop()
        try:
            await loop.run_in_executor(None, decompress_demo, tmp_path, dem_path)
        except DecompressionError as exc:
            dem_path.unlink(missing_ok=True)
            tmp_path.unlink(missing_ok=True)
            raise HTTPException(400, str(exc))
        except Exception:
            dem_path.unlink(missing_ok=True)
            tmp_path.unlink(missing_ok=True)
            raise HTTPException(400, "Could not decompress the uploaded archive.")
        finally:
            tmp_path.unlink(missing_ok=True)

    return await start_parse_job(dem_path, _clean_demo_name(file.filename or ""), force=force)


async def start_parse_job(
    dem_path: Path, filename: str, *, force: bool = False, demo_id: str | None = None
) -> dict:
    """Hash a local ``.dem``, seed a parse job, honour the cache, and schedule
    the background parse when needed.

    The caller must have already written ``dem_path`` to disk (any source —
    an upload or a FACEIT download).  On a cache hit the file is removed here;
    otherwise ownership passes to the background ``_parse_task`` which deletes
    it when finished.  Returns ``{job_id, demo_id, cached}``.
    """
    _sweep_finished_jobs()

    # Hashing reads up to 8 MB of the file — keep it off the event loop.
    loop = asyncio.get_event_loop()
    # A re-parse passes the existing id: demos stored before file_hash changed
    # (commit 38d9769) have ids the current hash would never reproduce.
    if demo_id is None:
        demo_id = await loop.run_in_executor(None, file_hash, dem_path)
    job_id = str(uuid.uuid4())

    _parse_jobs[job_id] = {
        "status": "pending",
        "progress": 0.0,
        "message": "Queued",
        "demo_id": demo_id,
        "filename": filename,
    }

    # Cache check (skipped when force=True).
    # Re-parse when: (a) parser version changed, or (b) no winner-round data.
    if not force and await demo_exists(demo_id):
        from parser.demo_parser import PARSER_VERSION

        cache_valid = False
        cached_version = 0
        async with get_connection() as conn:
            cur = await conn.execute(
                """SELECT d.meta_json, COUNT(r.id) AS round_count
                   FROM demos d
                   LEFT JOIN rounds r
                          ON r.demo_id = d.id AND r.winner_team != ''
                   WHERE d.id = ?
                   GROUP BY d.id""",
                (demo_id,),
            )
            row = await cur.fetchone()
            if row:
                meta = json.loads(row["meta_json"] or "{}")
                cached_version = meta.get("parser_version", 0)
                cache_valid = cached_version == PARSER_VERSION and row["round_count"] > 0

        if cache_valid:
            _parse_jobs[job_id] = {
                "status": "complete",
                "progress": 1.0,
                "message": "Loaded from cache",
                "demo_id": demo_id,
                "filename": filename,
            }
            _mark_job_finished(_parse_jobs[job_id])
            dem_path.unlink(missing_ok=True)
            return {"job_id": job_id, "demo_id": demo_id, "cached": True}

        logger.info(
            "Re-parsing demo %s (cached v%d, current v%d)",
            demo_id,
            cached_version,
            PARSER_VERSION,
        )

    _persist_job_mapping(job_id, demo_id)

    file_size = dem_path.stat().st_size
    lock = await _get_parse_lock(demo_id)
    task = asyncio.create_task(_parse_task(job_id, demo_id, dem_path, filename, file_size, lock))
    # Hold a strong reference: bare create_task() results can be GC'd mid-run.
    _bg_tasks.add(task)
    task.add_done_callback(_bg_tasks.discard)

    return {"job_id": job_id, "demo_id": demo_id, "cached": False}


async def _parse_task(
    job_id: str,
    demo_id: str,
    tmp_path: Path,
    filename: str,
    file_size: int = 0,
    lock: asyncio.Lock | None = None,
) -> None:
    """Background task: parse demo and store results in the database."""

    def _progress(frac: float, msg: str) -> None:
        _parse_jobs[job_id]["progress"] = frac
        _parse_jobs[job_id]["message"] = msg
        _parse_jobs[job_id]["status"] = "running"

    async def _run() -> None:
        try:
            _progress(0.0, "Starting parse")

            loop = asyncio.get_event_loop()
            from parser.demo_parser import parse_demo

            parsed = await loop.run_in_executor(
                _PARSE_POOL,
                lambda: parse_demo(str(tmp_path), progress_callback=_progress),
            )

            _progress(0.95, "Storing to database")
            await store_demo(parsed, demo_id, filename, file_size=file_size)

            # Keep the demo file on disk for on-demand voice extraction.
            # The copy can be hundreds of MB — run it off the event loop.
            _DEMO_STORE.mkdir(parents=True, exist_ok=True)
            dest = _demo_file_path(demo_id)
            if not dest.exists():
                await loop.run_in_executor(None, shutil.copy2, tmp_path, dest)
                logger.info("Demo file stored at %s for voice extraction", dest)

            _parse_jobs[job_id] = {
                "status": "complete",
                "progress": 1.0,
                "message": "Done",
                "demo_id": demo_id,
                "filename": filename,
                "map_name": parsed.match_info.map_name,
            }
        except UnsupportedDemoError as exc:
            logger.warning("Parse produced no rounds for job %s: %s", job_id, exc)
            _parse_jobs[job_id] = {
                "status": "error",
                "progress": 0.0,
                "message": str(exc),
                "demo_id": demo_id,
                "filename": filename,
            }
        except MemoryError:
            logger.exception("Parse OOM for job %s", job_id)
            _parse_jobs[job_id] = {
                "status": "error",
                "progress": 0.0,
                "message": "Parse failed — demo file is too large (out of memory).",
                "demo_id": demo_id,
                "filename": filename,
            }
        except FileNotFoundError:
            logger.exception("Parse file not found for job %s", job_id)
            _parse_jobs[job_id] = {
                "status": "error",
                "progress": 0.0,
                "message": "Parse failed — demo file was not found on disk.",
                "demo_id": demo_id,
                "filename": filename,
            }
        except Exception as exc:
            logger.exception("Parse failed for job %s", job_id)
            exc_str = str(exc).lower()
            if any(w in exc_str for w in ("corrupt", "invalid", "truncat", "eof")):
                msg = "Parse failed — demo file appears to be corrupt or incomplete."
            elif "import" in exc_str or "module" in exc_str:
                msg = "Parse failed — a required server dependency is missing; check server logs."
            else:
                msg = "Parse failed — see server logs for details."
            _parse_jobs[job_id] = {
                "status": "error",
                "progress": 0.0,
                "message": msg,
                "demo_id": demo_id,
                "filename": filename,
            }
        finally:
            tmp_path.unlink(missing_ok=True)
            job = _parse_jobs.get(job_id)
            if job is not None and job.get("status") in ("complete", "error"):
                _mark_job_finished(job)

    if lock is not None:
        async with lock:
            await _run()
        async with _parse_locks_mu:
            _parse_locks.pop(demo_id, None)
    else:
        await _run()


# ---------------------------------------------------------------------------
# Parse status SSE stream
# ---------------------------------------------------------------------------


@router.get("/parse-status/{job_id}")
async def parse_status_stream(job_id: str):
    """
    Server-Sent Events stream that pushes parse progress to the client.

    If the job is not in memory (e.g. server restarted mid-parse), we fall
    back to the persistent job→demo map and then the database.  If the demo
    is already stored we report 'complete' so the frontend can proceed.
    """

    async def _event_generator() -> AsyncIterator[str]:
        # Allow up to 5 s for the job entry to appear after a restart.
        for _ in range(10):
            job = _parse_jobs.get(job_id)
            if job is not None:
                break
            await asyncio.sleep(0.5)

        if job is None:
            # Resolve ONLY via the persisted job→demo mapping. We must not guess
            # "the most recent demo" here: that could report a completely
            # unrelated demo as this job's result.
            demo_id_hint = _load_job_demo_id(job_id)
            row = None
            if demo_id_hint:
                async with get_connection() as conn:
                    cur = await conn.execute(
                        "SELECT id, filename, map_name FROM demos WHERE id = ?",
                        (demo_id_hint,),
                    )
                    row = await cur.fetchone()

            if row:
                synthetic = {
                    "status": "complete",
                    "progress": 1.0,
                    "message": "Loaded from cache (server restarted during parse)",
                    "demo_id": row["id"],
                    "filename": row["filename"],
                    "map_name": row["map_name"],
                }
                yield f"data: {json.dumps(_sanitize_nan(synthetic))}\n\n"
            else:
                err = json.dumps(
                    {
                        "status": "error",
                        "progress": 0,
                        "message": "Server restarted and job was lost. Please upload the demo again.",
                        "demo_id": "",
                        "filename": "",
                    }
                )
                yield f"data: {err}\n\n"
            return

        # Hard ceiling so a job wedged in a non-terminal state can't hold the
        # connection open forever.
        deadline = time.monotonic() + 2 * 3600
        while True:
            job = _parse_jobs.get(job_id, job)
            payload = _public_job(job) if job is not None else job
            yield f"data: {json.dumps(_sanitize_nan(payload))}\n\n"
            if job is None or job["status"] in ("complete", "error"):
                return
            if time.monotonic() > deadline:
                stalled = json.dumps(
                    {
                        "status": "error",
                        "progress": 0,
                        "message": "Parse timed out — please try again.",
                        "demo_id": job.get("demo_id", ""),
                        "filename": job.get("filename", ""),
                    }
                )
                yield f"data: {stalled}\n\n"
                return
            await asyncio.sleep(0.5)

    return StreamingResponse(
        _event_generator(),
        media_type="text/event-stream",
        headers={"Cache-Control": "no-cache", "X-Accel-Buffering": "no"},
    )


# ---------------------------------------------------------------------------
# Demo list / metadata / delete
# ---------------------------------------------------------------------------


def _with_version_info(row: dict) -> dict:
    """Add ``outdated`` (should be re-parsed: an older parser version made it,
    or it was stored with no rounds — a demo an outdated demoparser2 could not
    read) and ``reparsable`` (the original file is stored, so it can be
    re-parsed without uploading it again)."""
    from parser.demo_parser import PARSER_VERSION

    try:
        version = json.loads(row.pop("meta_json", None) or "{}").get("parser_version", 0)
    except (ValueError, AttributeError):
        version = 0
    has_rounds = bool(row.pop("round_count", 1))
    row["outdated"] = version != PARSER_VERSION or not has_rounds
    row["reparsable"] = _demo_file_path(row["id"]).exists()
    return row


@router.get("/demos")
async def list_demos():
    async with get_connection() as conn:
        cur = await conn.execute(
            "SELECT id, filename, map_name, tick_rate, total_ticks, parsed_at, file_size, "
            "meta_json, (SELECT COUNT(*) FROM rounds r WHERE r.demo_id = d.id) AS round_count "
            "FROM demos d"
        )
        rows = await cur.fetchall()
    return [_with_version_info(dict(r)) for r in rows]


@router.get("/demos/{demo_id}")
async def get_demo(demo_id: str):
    async with get_connection() as conn:
        cur = await conn.execute(
            "SELECT d.*, (SELECT COUNT(*) FROM rounds r WHERE r.demo_id = d.id) AS round_count "
            "FROM demos d WHERE d.id = ?",
            (demo_id,),
        )
        row = await cur.fetchone()
    if not row:
        raise HTTPException(404, "Demo not found")
    return _with_version_info(dict(row))


@router.post("/demos/{demo_id}/reparse")
async def reparse_demo(demo_id: str):
    """Re-parse a cached demo from its stored original file (no re-upload).

    Used to bring demos parsed by an older parser version up to date. Returns
    a parse job like /demos/upload; watch it via /parse-status/{job_id}.
    """
    async with get_connection() as conn:
        cur = await conn.execute("SELECT filename FROM demos WHERE id = ?", (demo_id,))
        row = await cur.fetchone()
    if not row:
        raise HTTPException(404, "Demo not found")
    stored = _demo_file_path(demo_id)
    if not stored.exists():
        raise HTTPException(
            409, "The original demo file is not stored on the server — upload it again."
        )
    # The parse task deletes its input when done, so parse a temporary copy.
    _UPLOAD_DIR.mkdir(parents=True, exist_ok=True)
    tmp_path = _UPLOAD_DIR / f"{uuid.uuid4().hex}_reparse.dem"
    loop = asyncio.get_event_loop()
    await loop.run_in_executor(None, shutil.copy2, stored, tmp_path)
    return await start_parse_job(tmp_path, row["filename"], force=True, demo_id=demo_id)


@router.delete("/demos/{demo_id}")
async def delete_demo(demo_id: str):
    """Delete a demo and all its associated data from the database."""
    async with get_connection() as conn:
        cur = await conn.execute("SELECT id FROM demos WHERE id = ?", (demo_id,))
        if not await cur.fetchone():
            raise HTTPException(404, "Demo not found")

        try:
            await conn.execute("BEGIN")
            for table in (
                "player_positions",
                "events",
                "rounds",
                "players",
                "grenades",
                "player_state_events",
                "team_demo_refs",
            ):
                await conn.execute(f"DELETE FROM {table} WHERE demo_id = ?", (demo_id,))
            await conn.execute("DELETE FROM demos WHERE id = ?", (demo_id,))
            await conn.commit()
        except Exception:
            await conn.rollback()
            raise

    return {"deleted": demo_id}


# ---------------------------------------------------------------------------
# Rounds
# ---------------------------------------------------------------------------


@router.get("/demos/{demo_id}/rounds")
async def get_rounds(demo_id: str):
    async with get_connection() as conn:
        cur = await conn.execute(
            "SELECT * FROM rounds WHERE demo_id = ? ORDER BY round_number",
            (demo_id,),
        )
        rows = await cur.fetchall()
    return [dict(r) for r in rows]


# ---------------------------------------------------------------------------
# Players
# ---------------------------------------------------------------------------


@router.get("/demos/{demo_id}/players")
async def get_players(demo_id: str):
    async with get_connection() as conn:
        cur = await conn.execute("SELECT * FROM players WHERE demo_id = ?", (demo_id,))
        rows = await cur.fetchall()
    # player_id is a SteamID64, which exceeds JS Number.MAX_SAFE_INTEGER — the
    # numeric field can round in the browser. Ship an exact string alongside so
    # clients can key lookups (e.g. against /round-sides) precisely.
    out = []
    for r in rows:
        d = dict(r)
        d["player_id_str"] = str(d["player_id"])
        out.append(d)
    return out


@router.get("/demos/{demo_id}/round-sides")
async def get_round_sides(demo_id: str):
    """Authoritative CT/T side of each player in each round.

    Derived from the actual per-tick ``team_num`` (3 = CT, 2 = T), so it is
    correct through halftime *and* every overtime swap — unlike inferring the
    side from the round number.  Shape: ``{round_number: {player_id: "CT"|"T"}}``
    with player_id as a string to preserve SteamID64 precision.
    """
    async with get_connection() as conn:
        sides = await fetch_round_sides(conn, demo_id)
    # Stringify keys for JSON (SteamID64 precision + object keys must be strings).
    return {
        str(rn): {str(pid): side for pid, side in players.items()} for rn, players in sides.items()
    }


# ---------------------------------------------------------------------------
# Positions
# ---------------------------------------------------------------------------


@router.get("/demos/{demo_id}/positions")
async def get_positions(
    demo_id: str,
    round_number: int | None = Query(None),
    player_ids: str | None = Query(None),  # comma-separated SteamID64s
    tick_min: int | None = Query(None),
    tick_max: int | None = Query(None),
):
    """
    Return player positions filtered by round, player, and/or tick range.

    A full-demo dump (no round and no tick bounds) can exceed 500k rows in a
    single JSON response, so at least one scoping filter is required.
    """
    if round_number is None and tick_min is None and tick_max is None:
        raise HTTPException(400, "Provide round_number or a tick range (tick_min/tick_max).")

    clauses: list[str] = ["demo_id = ?"]
    params: list = [demo_id]

    if round_number is not None:
        clauses.append("round_number = ?")
        params.append(round_number)

    if player_ids:
        ids = [int(x.strip()) for x in player_ids.split(",") if x.strip().isdigit()]
        if ids:
            placeholders = ",".join("?" * len(ids))
            clauses.append(f"player_id IN ({placeholders})")
            params.extend(ids)

    if tick_min is not None:
        clauses.append("tick >= ?")
        params.append(tick_min)

    if tick_max is not None:
        clauses.append("tick <= ?")
        params.append(tick_max)

    where = " AND ".join(clauses)
    async with get_connection() as conn:
        cur = await conn.execute(
            f"SELECT tick, round_number, player_id, x, y, z, team_num, is_alive, yaw "
            f"FROM player_positions WHERE {where} ORDER BY tick, player_id",
            params,
        )
        rows = await cur.fetchall()
    return [dict(r) for r in rows]


# ---------------------------------------------------------------------------
# Events
# ---------------------------------------------------------------------------


@router.get("/demos/{demo_id}/events")
async def get_events(
    demo_id: str,
    round_number: int | None = Query(None),
    event_type: str | None = Query(None),
):
    clauses: list[str] = ["demo_id = ?"]
    params: list = [demo_id]

    if round_number is not None:
        clauses.append("round_number = ?")
        params.append(round_number)

    if event_type:
        clauses.append("event_type = ?")
        params.append(event_type)

    where = " AND ".join(clauses)
    async with get_connection() as conn:
        cur = await conn.execute(
            f"SELECT * FROM events WHERE {where} ORDER BY tick",
            params,
        )
        rows = await cur.fetchall()
    return [dict(r) for r in rows]


# ---------------------------------------------------------------------------
# Grenades
# ---------------------------------------------------------------------------


@router.get("/demos/{demo_id}/grenades")
async def get_grenades(
    demo_id: str,
    round_number: int | None = Query(None),
):
    """Return grenade events for a demo, optionally filtered by round."""
    clauses: list[str] = ["demo_id = ?"]
    params: list = [demo_id]

    if round_number is not None:
        clauses.append("round_number = ?")
        params.append(round_number)

    where = " AND ".join(clauses)
    async with get_connection() as conn:
        cur = await conn.execute(
            f"SELECT * FROM grenades WHERE {where} ORDER BY throw_tick",
            params,
        )
        rows = await cur.fetchall()

    result = []
    for r in rows:
        d = dict(r)
        raw_traj = d.get("trajectory")
        if raw_traj:
            try:
                d["trajectory"] = json.loads(raw_traj)
            except Exception as exc:
                logger.warning(
                    "Failed to parse trajectory JSON for grenade id=%s: %s",
                    d.get("id"),
                    exc,
                )
                d["trajectory"] = None
        else:
            d["trajectory"] = None
        result.append(d)
    return result


# ---------------------------------------------------------------------------
# Player state events
# ---------------------------------------------------------------------------


@router.get("/demos/{demo_id}/player-state-events")
async def get_player_state_events(
    demo_id: str,
    round_number: int | None = Query(None),
    player_ids: str | None = Query(None),  # comma-separated SteamID64s
):
    """Return player state events (HP, armor, weapon equip) for a demo."""
    clauses: list[str] = ["demo_id = ?"]
    params: list = [demo_id]

    if round_number is not None:
        clauses.append("round_number = ?")
        params.append(round_number)

    if player_ids:
        ids = [int(x.strip()) for x in player_ids.split(",") if x.strip().isdigit()]
        if ids:
            placeholders = ",".join("?" * len(ids))
            clauses.append(f"player_id IN ({placeholders})")
            params.extend(ids)

    where = " AND ".join(clauses)
    async with get_connection() as conn:
        cur = await conn.execute(
            f"SELECT * FROM player_state_events WHERE {where} ORDER BY tick",
            params,
        )
        rows = await cur.fetchall()
    return [dict(r) for r in rows]
