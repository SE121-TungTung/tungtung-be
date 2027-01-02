"""
GA Schedule Service
====================
Service integration layer: loads data from DB → converts to GA input →
runs the GA engine → saves results back to DB.

Follows the project's singleton service pattern (db passed per-method).
"""
import hashlib
import json
import logging
import math
import threading
import time as _time
from datetime import date, time, datetime, timezone
from typing import Any, Callable, Dict, List, Optional, Tuple
from uuid import UUID

from fastapi import HTTPException
from sqlalchemy.orm import Session

from app.models.academic import Class, ClassEnrollment, Room
from app.models.ga_schedule import GARun, GARunStatus, GAScheduleProposal, TeacherUnavailability
from app.models.session_attendance import ClassSession
from app.models.user import User

from app.schemas.schedule.ga_schedule import (
    GAApplyResponse,
    GAConflictInfo,
    GARunDetailResponse,
    GARunResponse,
    GARunsSummaryResponse,
    GAScheduleRequest,
    GASessionProposal,
    PreflightIssue,
    ProposalPatchRequest,
    ProposalPatchResponse,
    ScheduleOverlapInfo,
    SchedulePreflightRequest,
    SchedulePreflightResponse,
    TeacherUnavailabilityCreate,
    TeacherUnavailabilityResponse,
)
from app.schemas.base_schema import PaginationMetadata, PaginationResponse
from app.repositories.schedule_apply import schedule_apply_repository

from app.services.schedule.genetic_algorithm import (
    GAClassInput,
    GAConfig,
    GAConstraintInput,
    GARoomInput,
    TimeSlotConfig,
    evaluate_fitness,
    individual_to_session_dicts,
    run_ga,
    _build_lookups,
)

from app.services.schedule.cp_sat_solver import run_cp_sat
from app.services.schedule.hybrid_solver import run_hybrid, run_hybrid_seq, run_hybrid_sel
from app.services.schedule.models import (
    DAY_NAME_TO_INDEX,
    SCHEDULABLE_CLASS_STATUSES,
    SessionAssignment,
    UnavailabilityWindow,
    minutes_to_time,
    parse_unavailability_windows,
    time_to_minutes,
    times_overlap,
)
from app.services.schedule.schedule_config_service import schedule_config_service
from app.services.schedule.evaluator import (
    evaluate_room_metrics,
    evaluate_soft_objective,
    validate_hard_constraints,
    validate_hc9_input_data,
    validate_hc9_input_data_detailed,
)
from app.services.schedule.ga_csop import _build_date_list, _session_requirements
from app.services.schedule.cp_sat_solver import CPSATScheduleSolver

from app.models.audit_log import AuditAction
from app.services.system.audit_log_service import audit_service
from app.services.system.notification_service import notification_service
from app.schemas.system.notification import NotificationCreate
from app.models.notification import NotificationType, NotificationPriority

from app.core.database import SessionLocal
from app.core.metrics import record_schedule_solve_ms

logger = logging.getLogger(__name__)

# System time slots — keep aligned with schedule_service and the frontend.
SYSTEM_TIME_SLOTS = [
    TimeSlotConfig(1, time(8, 0), time(9, 30)),
    TimeSlotConfig(2, time(9, 45), time(11, 15)),
    TimeSlotConfig(3, time(13, 0), time(14, 30)),
    TimeSlotConfig(4, time(14, 45), time(16, 15)),
    TimeSlotConfig(5, time(18, 0), time(19, 30)),
    TimeSlotConfig(6, time(19, 45), time(21, 15)),
]


class GAScheduleService:
    """
    Orchestrates GA schedule generation:
      1. Load data from DB
      2. Convert to GA engine inputs
      3. Run GA
      4. Save results to DB
      5. Apply proposals to ClassSession
    """

    MIN_HARD_TIMEOUT_SECONDS = 180.0
    TIMEOUT_BUFFER_SECONDS = 120.0
    PENDING_STALE_SECONDS = 600.0
    STARTUP_PICKUP_MAX_AGE_MINUTES = 30
    MAX_RECOVERY_ATTEMPTS = 2

    def __init__(self) -> None:
        self._active_runs_lock = threading.Lock()
        self._active_threads: Dict[UUID, threading.Thread] = {}
        self._shutdown_event = threading.Event()

    @staticmethod
    def _ensure_utc(dt: Optional[datetime]) -> Optional[datetime]:
        if dt is None:
            return None
        if dt.tzinfo is None:
            return dt.replace(tzinfo=timezone.utc)
        return dt.astimezone(timezone.utc)

    def _compute_hard_timeout(self, ga_run: GARun) -> float:
        cfg = ga_run.config if isinstance(ga_run.config, dict) else {}
        try:
            time_limit = float(cfg.get("time_limit_seconds") or 60.0)
        except (TypeError, ValueError):
            time_limit = 60.0
        return max(self.MIN_HARD_TIMEOUT_SECONDS, time_limit + self.TIMEOUT_BUFFER_SECONDS)

    def _reconstruct_request_from_run(self, ga_run: GARun) -> GAScheduleRequest:
        cfg = dict(ga_run.config or {})
        penalties = cfg.get("penalties") if isinstance(cfg.get("penalties"), dict) else {}
        raw_class_ids = ga_run.class_ids or None
        class_ids = [UUID(str(c)) for c in raw_class_ids] if raw_class_ids else None

        alg = cfg.get("algorithm_type") or ga_run.algorithm or "CP_SAT"
        if alg not in ("GA", "CP_SAT", "HYBRID", "HYBRID_SEQ", "HYBRID_SEL"):
            alg = "CP_SAT"

        kwargs: Dict[str, Any] = {
            "start_date": ga_run.start_date,
            "end_date": ga_run.end_date,
            "class_ids": class_ids,
            "algorithm_type": alg,
            "scheduling_mode": cfg.get("scheduling_mode", "fixed_slot"),
        }
        for field in (
            "time_limit_seconds",
            "population_size",
            "generations",
            "crossover_rate",
            "mutation_rate",
            "w_consec",
            "w_compact",
            "w_pref",
            "w_cap",
            "w_stab",
            "w_load",
            "solver_seed",
            "num_search_workers",
            "hint_direction",
            "enable_repair",
            "enable_adaptive_mutation",
        ):
            if field in cfg and cfg[field] is not None:
                kwargs[field] = cfg[field]

        penalty_map = {
            "consecutive_limit": "penalty_consecutive_limit",
            "paired_classes": "penalty_paired_classes",
            "time_preference": "penalty_time_preference",
            "room_utilization": "penalty_room_utilization",
            "preserve_existing": "penalty_preserve_existing",
        }
        for src_key, dst_key in penalty_map.items():
            if src_key in penalties and penalties[src_key] is not None:
                kwargs[dst_key] = penalties[src_key]

        if cfg.get("class_preferences"):
            kwargs["class_preferences"] = cfg["class_preferences"]
        if cfg.get("class_unavailabilities"):
            kwargs["class_unavailabilities"] = cfg["class_unavailabilities"]

        return GAScheduleRequest(**kwargs)

    def _run_tracked_background(self, run_id: UUID, request: GAScheduleRequest) -> None:
        try:
            self.execute_ga_background(run_id, request)
        finally:
            with self._active_runs_lock:
                self._active_threads.pop(run_id, None)

    def submit_local_run(self, run_id: UUID, request: GAScheduleRequest) -> threading.Thread:
        """Spawn a tracked daemon=False worker thread for a schedule optimization run."""
        thread = threading.Thread(
            target=self._run_tracked_background,
            args=(run_id, request),
            name=f"ga-run-{str(run_id)[:8]}",
            daemon=False,
        )
        with self._active_runs_lock:
            self._active_threads[run_id] = thread
        thread.start()
        return thread

    def reap_timed_out_runs(self, db: Session) -> Dict[str, int]:
        """Mark runs stuck past hard timeout or abandoned in pending as failed."""
        now = datetime.now(timezone.utc)
        with self._active_runs_lock:
            active_ids = set(self._active_threads.keys())

        stuck_runs = (
            db.query(GARun)
            .filter(
                GARun.deleted_at.is_(None),
                GARun.status.in_([GARunStatus.RUNNING, GARunStatus.PENDING]),
            )
            .all()
        )
        timed_out_running = 0
        timed_out_pending = 0
        for run in stuck_runs:
            status_val = run.status if isinstance(run.status, GARunStatus) else GARunStatus(run.status)
            if status_val == GARunStatus.RUNNING:
                ref_time = self._ensure_utc(run.started_at or run.created_at)
                if ref_time is None:
                    continue
                hard_timeout = self._compute_hard_timeout(run)
                if (now - ref_time).total_seconds() > hard_timeout:
                    run.status = GARunStatus.FAILED
                    run.solver_status = "TIMEOUT"
                    run.completed_at = now
                    run.error_message = (
                        f"Tác vụ vượt quá thời gian xử lý tối đa ({int(hard_timeout)}s) "
                        "và đã tự động dừng."
                    )
                    timed_out_running += 1
            elif status_val == GARunStatus.PENDING and run.id not in active_ids:
                ref_time = self._ensure_utc(run.created_at)
                if ref_time is None:
                    continue
                if (now - ref_time).total_seconds() > self.PENDING_STALE_SECONDS:
                    run.status = GARunStatus.FAILED
                    run.solver_status = "TIMEOUT"
                    run.completed_at = now
                    run.error_message = (
                        "Tác vụ chờ quá 10 phút không có worker nhận xử lý "
                        "và đã tự động đóng."
                    )
                    timed_out_pending += 1

        if timed_out_running or timed_out_pending:
            db.commit()
            logger.warning(
                f"Watchdog reaped timed-out runs: running={timed_out_running}, "
                f"pending={timed_out_pending}"
            )
        return {
            "timed_out_running": timed_out_running,
            "timed_out_pending": timed_out_pending,
        }

    def recover_interrupted_runs(
        self,
        db: Session,
        dispatch_fn: Optional[Callable[[UUID, GAScheduleRequest], Any]] = None,
    ) -> Dict[str, int]:
        """
        Startup recovery hook:
        - Clear shutdown flag.
        - Re-queue recent interrupted runs (<= 30m, attempts < 2) and dispatch AFTER commit.
        - Mark stale/exceeded runs as FAILED with clear reason.
        """
        self._shutdown_event.clear()
        now = datetime.now(timezone.utc)
        candidates = (
            db.query(GARun)
            .filter(
                GARun.deleted_at.is_(None),
                GARun.status.in_([GARunStatus.RUNNING, GARunStatus.PENDING]),
            )
            .all()
        )
        to_dispatch: List[Tuple[UUID, GAScheduleRequest]] = []
        marked_failed = 0

        for run in candidates:
            status_val = run.status if isinstance(run.status, GARunStatus) else GARunStatus(run.status)
            was_running = status_val == GARunStatus.RUNNING
            ref_time = self._ensure_utc(run.started_at or run.created_at)
            age_seconds = (now - ref_time).total_seconds() if ref_time else float("inf")
            cfg = dict(run.config or {})
            attempts = int(cfg.get("_recovery_attempts", 0) or 0)

            if (
                dispatch_fn is not None
                and age_seconds <= self.STARTUP_PICKUP_MAX_AGE_MINUTES * 60
                and attempts < self.MAX_RECOVERY_ATTEMPTS
            ):
                # Clean any partial proposals before re-running
                db.query(GAScheduleProposal).filter(
                    GAScheduleProposal.ga_run_id == run.id
                ).delete(synchronize_session=False)
                run.status = GARunStatus.PENDING
                run.started_at = None
                run.error_message = None
                cfg["_recovery_attempts"] = attempts + 1
                run.config = cfg
                to_dispatch.append((run.id, self._reconstruct_request_from_run(run)))
            else:
                run.status = GARunStatus.FAILED
                run.solver_status = "INTERRUPTED" if was_running else "TIMEOUT"
                run.completed_at = now
                run.error_message = (
                    "Tác vụ bị gián đoạn do máy chủ khởi động lại hoặc vượt quá thời gian xử lý tối đa."
                    if was_running
                    else "Tác vụ chờ xử lý đã quá hạn và được tự động đóng khi khởi động máy chủ."
                )
                marked_failed += 1

        if to_dispatch or marked_failed:
            db.commit()

        for rid, req in to_dispatch:
            try:
                dispatch_fn(rid, req)
            except Exception as exc:
                logger.exception(f"Failed to re-dispatch recovered run {rid}: {exc}")

        logger.info(
            f"Startup recovery complete: picked_up={len(to_dispatch)}, "
            f"marked_failed={marked_failed}"
        )
        return {"picked_up": len(to_dispatch), "marked_failed": marked_failed}

    def shutdown_active_runs(self, grace_seconds: float = 10.0) -> Dict[str, int]:
        """Gracefully wait for active solver threads on shutdown; re-queue unfinished ones."""
        self._shutdown_event.set()
        with self._active_runs_lock:
            snapshot = list(self._active_threads.items())

        if not snapshot:
            return {"joined": 0, "requeued": 0}

        deadline = _time.monotonic() + max(0.0, grace_seconds)
        joined = 0
        still_alive: List[UUID] = []

        for rid, thread in snapshot:
            remaining = max(0.0, deadline - _time.monotonic())
            thread.join(timeout=remaining)
            if thread.is_alive():
                still_alive.append(rid)
            else:
                joined += 1

        requeued = 0
        if still_alive:
            now_iso = datetime.now(timezone.utc).isoformat()
            db = SessionLocal()
            try:
                runs = (
                    db.query(GARun)
                    .filter(
                        GARun.id.in_(still_alive),
                        GARun.deleted_at.is_(None),
                        GARun.status == GARunStatus.RUNNING,
                    )
                    .all()
                )
                for run in runs:
                    run.status = GARunStatus.PENDING
                    run.started_at = None
                    cfg = dict(run.config or {})
                    cfg["_interrupted_on_shutdown"] = now_iso
                    run.config = cfg
                    requeued += 1
                if requeued:
                    db.commit()
            except Exception as exc:
                logger.exception(f"Error re-queuing active runs on shutdown: {exc}")
                db.rollback()
            finally:
                db.close()

        logger.info(
            f"Graceful shutdown complete: joined={joined}, requeued={requeued}"
        )
        return {"joined": joined, "requeued": requeued}

    # ================================================================
    # RUN GA
    # ================================================================


    @staticmethod
    def _parse_room_unavailability_windows(raw_slots: Any) -> List[UnavailabilityWindow]:
        """Convert Room.unavailable_slots JSONB rules into CSOP UnavailabilityWindow objects."""
        return parse_unavailability_windows(raw_slots)

    @staticmethod
    def _extract_solver_telemetry(
        csop_res: Any,
    ) -> Tuple[Dict[str, float], List[Dict[str, Any]], Dict[str, Any]]:
        """Extract room utilization metrics, convergence trace, and diagnostics from SolverResult."""
        room_metrics = {
            "a_room": round(float(getattr(csop_res, "a_room", 0.0) or 0.0), 6),
            "u_room": round(float(getattr(csop_res, "u_room", 0.0) or 0.0), 6),
            "f_room": round(float(getattr(csop_res, "f_room", 0.0) or 0.0), 6),
        }
        trace = list(getattr(csop_res, "trace", None) or [])
        telemetry: Dict[str, Any] = {
            "ga_stop_reason": getattr(csop_res, "ga_stop_reason", None),
            "hint_used": getattr(csop_res, "hint_used", None),
            "unused_time_s": round(float(getattr(csop_res, "unused_time_s", 0.0) or 0.0), 6),
            "rho_free_mean": getattr(csop_res, "rho_free_mean", None),
            "rho_free_min": getattr(csop_res, "rho_free_min", None),
            "rho_free_max": getattr(csop_res, "rho_free_max", None),
            "model_build_s": getattr(csop_res, "model_build_s", None),
            "n_bool_vars": getattr(csop_res, "n_bool_vars", None),
            "n_intervals": getattr(csop_res, "n_intervals", None),
            "z_ga_init": getattr(csop_res, "z_ga_init", None),
            "z_cpsat": getattr(csop_res, "z_cpsat", None),
            "ortools_version": getattr(csop_res, "ortools_version", None),
            "num_search_workers": getattr(csop_res, "num_search_workers", None),
            "population_updated_by_cpsat": bool(getattr(csop_res, "population_updated_by_cpsat", False)),
            "callback_eval_s": getattr(csop_res, "callback_eval_s", None),
            "sel_calls": list(getattr(csop_res, "sel_calls", None) or []),
            "hard_violation_details": list(getattr(csop_res, "hard_violation_details", None) or []),
        }
        return room_metrics, trace, telemetry

    @staticmethod
    def _build_input_snapshot(
        db: Session,
        start_date: date,
        end_date: date,
        class_ids: Optional[List[UUID]] = None,
    ) -> Tuple[Dict[str, Any], str]:
        """Build deterministic input snapshot & SHA-256 version hash for STALE_INPUT detection."""
        q_cls = db.query(Class).filter(
            Class.deleted_at.is_(None),
            Class.status.in_(SCHEDULABLE_CLASS_STATUSES),
        )
        if class_ids:
            q_cls = q_cls.filter(Class.id.in_(class_ids))
        cls_rows = q_cls.order_by(Class.id).all()
        room_rows = db.query(Room).filter(Room.deleted_at.is_(None)).order_by(Room.id).all()
        unavail_rows = db.query(TeacherUnavailability).filter(TeacherUnavailability.deleted_at.is_(None)).all()

        unavail_sig_items = sorted(
            (
                str(u.teacher_id),
                bool(u.is_recurring),
                u.day_of_week,
                str(u.unavailable_date) if u.unavailable_date else "",
                tuple(sorted(u.time_slots or [])),
                str(getattr(u, "start_time", None) or ""),
                str(getattr(u, "end_time", None) or ""),
            )
            for u in unavail_rows
        )
        unavail_digest = hashlib.sha256(
            json.dumps(unavail_sig_items, sort_keys=True).encode("utf-8")
        ).hexdigest()

        center_cfg = schedule_config_service.get_config(db)
        snapshot = {
            "start_date": start_date.isoformat(),
            "end_date": end_date.isoformat(),
            "schedule_config_version": center_cfg.version,
            "classes": [
                {
                    "id": str(c.id),
                    "teacher_id": str(c.teacher_id),
                    "current_students": c.current_students,
                    "sessions_per_week": c.sessions_per_week,
                    "session_duration_minutes": (
                        c.session_duration_minutes
                        if isinstance(getattr(c, "session_duration_minutes", None), int)
                        and not isinstance(getattr(c, "session_duration_minutes", None), bool)
                        else (
                            c.course.session_duration_minutes
                            if getattr(c, "course", None) is not None
                            and isinstance(getattr(c.course, "session_duration_minutes", None), int)
                            else 90
                        )
                    ),
                    "weekly_pattern": getattr(c, "weekly_pattern", None),
                }
                for c in cls_rows
            ],
            "rooms": [
                {
                    "id": str(r.id),
                    "capacity": r.capacity,
                    "status": r.status.value if hasattr(r.status, "value") else str(r.status),
                    "changeover_buffer_minutes": getattr(r, "changeover_buffer_minutes", 0),
                    "unavailable_slots": getattr(r, "unavailable_slots", None) or [],
                }
                for r in room_rows
            ],
            "unavailability_count": len(unavail_rows),
            "unavailability_digest": unavail_digest,
        }
        digest = hashlib.sha256(json.dumps(snapshot, sort_keys=True).encode("utf-8")).hexdigest()
        return snapshot, digest

    @staticmethod
    def _diff_snapshots(old_snap: Dict[str, Any], new_snap: Dict[str, Any]) -> Dict[str, Any]:
        diff: Dict[str, Any] = {}
        old_cls = {c["id"]: c for c in old_snap.get("classes", [])}
        new_cls = {c["id"]: c for c in new_snap.get("classes", [])}
        changed_classes = [cid for cid in set(old_cls) | set(new_cls) if old_cls.get(cid) != new_cls.get(cid)]
        if changed_classes:
            diff["changed_classes"] = changed_classes

        old_rooms = {r["id"]: r for r in old_snap.get("rooms", [])}
        new_rooms = {r["id"]: r for r in new_snap.get("rooms", [])}
        changed_rooms = [rid for rid in set(old_rooms) | set(new_rooms) if old_rooms.get(rid) != new_rooms.get(rid)]
        if changed_rooms:
            diff["changed_rooms"] = changed_rooms

        if (
            old_snap.get("unavailability_count") != new_snap.get("unavailability_count")
            or (
                old_snap.get("unavailability_digest") is not None
                and new_snap.get("unavailability_digest") is not None
                and old_snap.get("unavailability_digest") != new_snap.get("unavailability_digest")
            )
        ):
            diff["teacher_unavailability_changed"] = True
        if old_snap.get("schedule_config_version") != new_snap.get("schedule_config_version"):
            diff["schedule_config_changed"] = True
        return diff

    def run_ga_schedule(
        self,
        db: Session,
        request: GAScheduleRequest,
    ) -> GARunResponse:
        """
        Create a GA run record, execute the GA, and persist results.

        This method is designed to be called from a BackgroundTask,
        so it manages its own DB session lifecycle for the GA execution part.
        The initial GARun record is created on the caller's session.
        """
        # 1. Create GARun record (status=pending)
        center_cfg = schedule_config_service.get_config(db)
        config_dict = {
            "algorithm_type": request.algorithm_type,
            "scheduling_mode": request.scheduling_mode,
            "schedule_config": center_cfg.model_dump(),
            "time_limit_seconds": request.time_limit_seconds,
            "population_size": request.population_size,
            "generations": request.generations,
            "crossover_rate": request.crossover_rate,
            "mutation_rate": request.mutation_rate,
            "elitism_count": 5,
            "tournament_size": 5,
            "w_consec": request.w_consec,
            "w_compact": request.w_compact,
            "w_pref": request.w_pref,
            "w_cap": request.w_cap,
            "w_stab": request.w_stab,
            "w_load": request.w_load,
            "solver_seed": request.solver_seed,
            "num_search_workers": request.num_search_workers,
            "hint_direction": request.hint_direction,
            "enable_repair": request.enable_repair,
            "enable_adaptive_mutation": request.enable_adaptive_mutation,
            "penalties": {
                "consecutive_limit": request.penalty_consecutive_limit,
                "paired_classes": request.penalty_paired_classes,
                "time_preference": request.penalty_time_preference,
                "room_utilization": request.penalty_room_utilization,
                "preserve_existing": request.penalty_preserve_existing,
            },
            "class_preferences": (
                [p.model_dump(mode="json") for p in request.class_preferences]
                if request.class_preferences
                else None
            ),
            "class_unavailabilities": (
                [u.model_dump(mode="json") for u in request.class_unavailabilities]
                if request.class_unavailabilities
                else None
            ),
        }

        try:
            snap, snap_hash = self._build_input_snapshot(
                db, request.start_date, request.end_date, request.class_ids
            )
        except Exception:
            snap, snap_hash = None, None

        ga_run = GARun(
            status=GARunStatus.PENDING,
            start_date=request.start_date,
            end_date=request.end_date,
            class_ids=[str(c) for c in request.class_ids] if request.class_ids else None,
            config=config_dict,
            algorithm=request.algorithm_type,
            input_snapshot=snap,
            input_version=snap_hash,
        )
        db.add(ga_run)
        db.commit()
        db.refresh(ga_run)

        run_id = ga_run.id

        return GARunResponse(
            run_id=run_id,
            status=ga_run.status.value,
            algorithm_type=request.algorithm_type,
            start_date=ga_run.start_date,
            end_date=ga_run.end_date,
            created_at=ga_run.created_at,
        )

    def execute_ga_background(
        self,
        run_id: UUID,
        request: GAScheduleRequest,
    ) -> None:
        """
        Background task: actually runs the GA engine.
        Uses its own DB session to avoid conflicts with the request session.
        """
        bg_db = SessionLocal()
        try:
            ga_run = bg_db.query(GARun).filter(GARun.id == run_id).first()
            if not ga_run:
                logger.error(f"GA run {run_id} not found for background execution")
                return

            if ga_run.deleted_at is not None:
                logger.info(f"GA run {run_id} was deleted before execution; skipping")
                return

            cur_status = ga_run.status if isinstance(ga_run.status, GARunStatus) else GARunStatus(ga_run.status)
            if cur_status in (GARunStatus.COMPLETED, GARunStatus.APPLIED, GARunStatus.FAILED):
                logger.info(f"GA run {run_id} already in terminal state {cur_status.value}; skipping")
                return

            # Mark as running
            ga_run.status = GARunStatus.RUNNING
            ga_run.started_at = datetime.now(timezone.utc)
            bg_db.commit()

            alg = getattr(request, "algorithm_type", "CP_SAT")
            solve_started = _time.perf_counter()
            try:
                # Load unified 5D CSOP inputs
                csop_classes, csop_rooms, csop_teachers, op_hours, sched_config = self._load_csop_inputs(
                    bg_db, request
                )
                if not csop_classes:
                    raise ValueError("No active classes found to schedule")

                date_range = (request.start_date, request.end_date)
                alg = getattr(request, "algorithm_type", "CP_SAT")
                solve_started = _time.perf_counter()

                if alg == "CP_SAT":
                    from app.services.schedule.cp_sat_solver import CPSATScheduleSolver
                    csop_res = CPSATScheduleSolver.from_csop(
                        csop_classes, csop_rooms, csop_teachers, op_hours, sched_config, date_range
                    ).solve_csop(max_time_in_seconds=sched_config.time_limit_seconds)
                elif alg in ("HYBRID", "HYBRID_SEQ"):
                    csop_res = run_hybrid_seq(
                        csop_classes, csop_rooms, csop_teachers, op_hours, sched_config, date_range
                    )
                elif alg == "HYBRID_SEL":
                    csop_res = run_hybrid_sel(
                        csop_classes, csop_rooms, csop_teachers, op_hours, sched_config, date_range
                    )
                else:
                    from app.services.schedule.ga_csop import run_ga_csop
                    csop_res = run_ga_csop(
                        csop_classes, csop_rooms, csop_teachers, op_hours, sched_config, date_range
                    )

                room_metrics, conv_trace, solver_telemetry = self._extract_solver_telemetry(csop_res)

                # Handle non-feasible / unknown outcomes without publishing proposals
                if csop_res.solver_status == "NO_FEASIBLE":
                    ga_run.status = GARunStatus.NO_FEASIBLE
                    ga_run.solver_status = "NO_FEASIBLE"
                    ga_run.hard_violations = csop_res.hard_violations
                    ga_run.soft_score = round(csop_res.objective_z, 4)
                    ga_run.best_fitness = -csop_res.objective_z
                    ga_run.generations_run = csop_res.generations_run
                    ga_run.penalty_breakdown = csop_res.penalty_breakdown.to_dict()
                    ga_run.room_metrics = room_metrics
                    ga_run.convergence_trace = conv_trace
                    ga_run.solver_telemetry = solver_telemetry
                    ga_run.runtime_total = csop_res.runtime_total
                    ga_run.runtime_ga = csop_res.runtime_ga
                    ga_run.runtime_cpsat = csop_res.runtime_cpsat
                    ga_run.time_to_first_feasible = csop_res.time_to_first_feasible
                    ga_run.cpsat_call_count = csop_res.cpsat_call_count
                    details = list(getattr(csop_res, "hard_violation_details", None) or [])
                    sample_reasons = [
                        str(d.get("reason", "")).strip()
                        for d in details[:2]
                        if isinstance(d, dict) and d.get("reason")
                    ]
                    sample_suffix = (
                        f" — ví dụ: {'; '.join(sample_reasons)}"
                        if sample_reasons
                        else ""
                    )
                    ga_run.error_message = (
                        f"Chưa tìm được lịch không xung đột trong {sched_config.time_limit_seconds:.0f}s "
                        f"({csop_res.hard_violations} xung đột còn lại{sample_suffix}). "
                        "Thử gỡ bớt khung giờ tránh, chuyển sang bộ giải CP-SAT hoặc chế độ Ca cố định."
                    )
                    ga_run.completed_at = datetime.now(timezone.utc)
                    bg_db.commit()
                    record_schedule_solve_ms(alg, (_time.perf_counter() - solve_started) * 1000.0, status="no_feasible")
                    logger.warning(f"GA run {run_id} ended with NO_FEASIBLE")
                    return

                if csop_res.solver_status in ("INFEASIBLE", "UNKNOWN") or not csop_res.assignments:
                    ga_run.status = GARunStatus.FAILED
                    ga_run.solver_status = csop_res.solver_status
                    ga_run.room_metrics = room_metrics
                    ga_run.convergence_trace = conv_trace
                    ga_run.solver_telemetry = solver_telemetry
                    ga_run.runtime_total = csop_res.runtime_total
                    ga_run.runtime_ga = csop_res.runtime_ga
                    ga_run.runtime_cpsat = csop_res.runtime_cpsat
                    ga_run.cpsat_call_count = csop_res.cpsat_call_count
                    ga_run.error_message = (
                        "Không tìm được lịch hợp lệ không vi phạm ràng buộc cứng với dữ liệu đầu vào hiện tại. "
                        "Hãy kiểm tra sức chứa phòng, lịch bận hoặc khung giờ tránh."
                        if csop_res.solver_status == "INFEASIBLE"
                        else f"Bộ giải chưa tìm được nghiệm hợp lệ trước giới hạn thời gian (status={csop_res.solver_status})."
                    )
                    ga_run.completed_at = datetime.now(timezone.utc)
                    bg_db.commit()
                    record_schedule_solve_ms(alg, (_time.perf_counter() - solve_started) * 1000.0, status="failed")
                    logger.warning(f"Run {run_id} ended with {csop_res.solver_status}")
                    return

                # Persist feasible/optimal proposals (guard against deletion/reaping during solve)
                bg_db.refresh(ga_run)
                if ga_run.deleted_at is not None:
                    logger.info(f"GA run {run_id} deleted while solving; discarding proposals")
                    return
                latest_status = ga_run.status if isinstance(ga_run.status, GARunStatus) else GARunStatus(ga_run.status)
                if latest_status in (GARunStatus.COMPLETED, GARunStatus.APPLIED, GARunStatus.FAILED):
                    logger.info(f"GA run {run_id} changed to {latest_status.value} while solving; skipping write")
                    return

                from app.schemas.schedule.schedule_config import ScheduleOperatingConfig as _SOC
                raw_snap_cfg = (ga_run.config or {}).get("schedule_config")
                if isinstance(raw_snap_cfg, dict):
                    try:
                        center_cfg = _SOC.model_validate(raw_snap_cfg)
                    except Exception:
                        center_cfg = schedule_config_service.get_config(bg_db)
                else:
                    center_cfg = schedule_config_service.get_config(bg_db)
                for a in csop_res.assignments:
                    derived_slots = (
                        list(a.time_slots)
                        if a.time_slots
                        else schedule_config_service.time_range_to_slots(
                            a.start_time, a.end_time, config=center_cfg
                        )
                    )
                    proposal = GAScheduleProposal(
                        ga_run_id=run_id,
                        class_id=a.class_id,
                        teacher_id=a.teacher_id,
                        room_id=a.room_id,
                        session_date=a.session_date,
                        time_slots=derived_slots,
                        start_time=a.start_time,
                        end_time=a.end_time,
                        lesson_topic=a.lesson_topic,
                        is_conflict=False,
                        conflict_details=None,
                    )
                    bg_db.add(proposal)

                # Update GARun with unified metrics
                ga_run.status = GARunStatus.COMPLETED
                ga_run.solver_status = csop_res.solver_status
                ga_run.best_fitness = -csop_res.objective_z
                ga_run.hard_violations = csop_res.hard_violations
                ga_run.soft_score = round(csop_res.objective_z, 4)
                ga_run.generations_run = csop_res.generations_run
                ga_run.penalty_breakdown = csop_res.penalty_breakdown.to_dict()
                ga_run.room_metrics = room_metrics
                ga_run.convergence_trace = conv_trace
                ga_run.solver_telemetry = solver_telemetry
                ga_run.runtime_total = csop_res.runtime_total
                ga_run.runtime_ga = csop_res.runtime_ga
                ga_run.runtime_cpsat = csop_res.runtime_cpsat
                ga_run.time_to_first_feasible = csop_res.time_to_first_feasible
                ga_run.optimality_gap = csop_res.optimality_gap
                ga_run.cpsat_call_count = csop_res.cpsat_call_count
                ga_run.completed_at = datetime.now(timezone.utc)
                ga_run.result_summary = {
                    "total_sessions": len(csop_res.assignments),
                    "conflict_count": 0,
                    "statistics": {
                        "success_rate": 100.0 if csop_res.hard_violations == 0 else 0.0,
                        "classes_scheduled": len({a.class_id for a in csop_res.assignments}),
                        "teachers_scheduled": len({a.teacher_id for a in csop_res.assignments}),
                        "rooms_used": len({a.room_id for a in csop_res.assignments}),
                        **room_metrics,
                    },
                }

                cfg = dict(ga_run.config or {})
                cfg["runtime"] = csop_res.runtime_total
                cfg["algorithm_type"] = alg
                ga_run.config = cfg
                bg_db.commit()
                record_schedule_solve_ms(alg, (_time.perf_counter() - solve_started) * 1000.0, status="completed")

                logger.info(
                    f"Run {run_id} ({alg}) completed: status={csop_res.solver_status}, "
                    f"sessions={len(csop_res.assignments)}, Z_core={csop_res.objective_z_core:.4f}"
                )

            except Exception as e:
                record_schedule_solve_ms(alg, (_time.perf_counter() - solve_started) * 1000.0, status="error")
                logger.exception(f"GA run {run_id} failed: {e}")
                bg_db.rollback()
                refreshed = bg_db.query(GARun).filter(GARun.id == run_id).first()
                if refreshed and refreshed.deleted_at is None:
                    if self._shutdown_event.is_set():
                        refreshed.status = GARunStatus.PENDING
                        refreshed.started_at = None
                        cfg = dict(refreshed.config or {})
                        cfg["_interrupted_on_shutdown"] = datetime.now(timezone.utc).isoformat()
                        refreshed.config = cfg
                    else:
                        refreshed.status = GARunStatus.FAILED
                        refreshed.error_message = str(e)
                        refreshed.completed_at = datetime.now(timezone.utc)
                    bg_db.commit()

        except Exception as e:
            logger.exception(f"GA background task critical error: {e}")
        finally:
            bg_db.close()

    # ================================================================
    # OVERLAP DETECTION HELPERS
    # ================================================================

    @staticmethod
    def _class_scope_overlaps(
        scope_a: Optional[List[str]],
        scope_b: Optional[List[str]],
    ) -> bool:
        """Return True if two class scopes intersect (None/empty means all classes)."""
        if not scope_a or not scope_b:
            return True
        return bool({str(x) for x in scope_a} & {str(x) for x in scope_b})

    def _compute_run_overlap_conflict(
        self,
        run: GARun,
        applied_runs: List[GARun],
        sessions_in_window: List[ClassSession],
        class_names_by_id: Dict[UUID, str],
        proposal_class_ids_by_run: Optional[Dict[UUID, List[str]]] = None,
    ) -> Optional[ScheduleOverlapInfo]:
        """Determine whether a completed run with 0 hard violations overlaps an applied run or existing sessions."""
        status_str = run.status.value if isinstance(run.status, GARunStatus) else str(run.status)
        if status_str != GARunStatus.COMPLETED.value or (run.hard_violations or 0) > 0:
            return None

        r_start = getattr(run, "start_date", None)
        r_end = getattr(run, "end_date", None)
        if not r_start or not r_end:
            return None

        raw_class_ids = getattr(run, "class_ids", None)
        if raw_class_ids:
            run_scope: Optional[List[str]] = [str(c) for c in raw_class_ids]
        elif proposal_class_ids_by_run and run.id in proposal_class_ids_by_run:
            run_scope = proposal_class_ids_by_run[run.id]
        else:
            run_scope = None
        run_scope_set = set(run_scope) if run_scope else None

        conflicting_run_id: Optional[UUID] = None
        for applied in applied_runs:
            if applied.id == run.id:
                continue
            a_start = getattr(applied, "start_date", None)
            a_end = getattr(applied, "end_date", None)
            if not a_start or not a_end:
                continue
            if a_start <= r_end and a_end >= r_start:
                a_scope = [str(c) for c in applied.class_ids] if getattr(applied, "class_ids", None) else None
                if self._class_scope_overlaps(run_scope, a_scope):
                    conflicting_run_id = applied.id
                    break

        matching_sessions: List[ClassSession] = []
        conflicting_class_id_set: set[UUID] = set()
        for sess in sessions_in_window:
            if sess.session_date < r_start or sess.session_date > r_end:
                continue
            if run_scope_set is not None and str(sess.class_id) not in run_scope_set:
                continue
            matching_sessions.append(sess)
            if sess.class_id:
                conflicting_class_id_set.add(sess.class_id)

        if conflicting_run_id is None and not matching_sessions:
            return None

        conflicting_names = sorted(
            {
                class_names_by_id.get(cid, f"Lớp #{str(cid)[-6:]}")
                for cid in conflicting_class_id_set
            }
        )
        session_count = len(matching_sessions)

        if conflicting_run_id is not None and session_count > 0:
            reason = (
                f"Đã có lịch được áp dụng (lần chạy #{str(conflicting_run_id)[-6:]}) "
                f"và {session_count} buổi học tồn tại trong kỳ {r_start.strftime('%d/%m')}–{r_end.strftime('%d/%m/%Y')}."
            )
        elif conflicting_run_id is not None:
            reason = (
                f"Trùng khoảng thời gian với lần chạy đã áp dụng #{str(conflicting_run_id)[-6:]} "
                f"({r_start.strftime('%d/%m')}–{r_end.strftime('%d/%m/%Y')})."
            )
        else:
            names_preview = ", ".join(conflicting_names[:3])
            more_suffix = f" (+{len(conflicting_names) - 3} lớp)" if len(conflicting_names) > 3 else ""
            reason = (
                f"Đã có {session_count} buổi học trong kỳ {r_start.strftime('%d/%m')}–{r_end.strftime('%d/%m/%Y')}"
                + (f" ({names_preview}{more_suffix})." if names_preview else ".")
            )

        return ScheduleOverlapInfo(
            has_overlap=True,
            reason=reason,
            conflicting_run_id=conflicting_run_id,
            existing_session_count=session_count,
            conflicting_classes=conflicting_names[:10],
        )

    def _build_overlap_map_for_runs(
        self,
        db: Session,
        runs: List[GARun],
    ) -> Dict[UUID, Optional[ScheduleOverlapInfo]]:
        """Batch-compute overlap conflicts for a list of GARuns without N+1 queries."""
        candidates = [
            r
            for r in runs
            if (r.status.value if isinstance(r.status, GARunStatus) else str(r.status))
            == GARunStatus.COMPLETED.value
            and (r.hard_violations or 0) == 0
            and getattr(r, "start_date", None)
            and getattr(r, "end_date", None)
        ]
        if not candidates:
            return {}

        min_start = min(r.start_date for r in candidates)
        max_end = max(r.end_date for r in candidates)

        applied_runs = (
            db.query(GARun)
            .filter(
                GARun.deleted_at.is_(None),
                GARun.status == GARunStatus.APPLIED,
                GARun.start_date <= max_end,
                GARun.end_date >= min_start,
            )
            .all()
        )

        sessions_in_window = (
            db.query(ClassSession)
            .filter(
                ClassSession.deleted_at.is_(None),
                ClassSession.status != "cancelled",
                ClassSession.session_date >= min_start,
                ClassSession.session_date <= max_end,
            )
            .all()
        )

        # For runs without explicit class_ids, infer scope from their proposals in a single query
        runs_needing_scope = [r.id for r in candidates if not getattr(r, "class_ids", None)]
        proposal_class_ids_by_run: Dict[UUID, List[str]] = {}
        if runs_needing_scope:
            prop_rows = (
                db.query(GAScheduleProposal.ga_run_id, GAScheduleProposal.class_id)
                .filter(
                    GAScheduleProposal.ga_run_id.in_(runs_needing_scope),
                    GAScheduleProposal.deleted_at.is_(None),
                )
                .distinct()
                .all()
            )
            tmp: Dict[UUID, set[str]] = {}
            for rid, cid in prop_rows:
                if cid is not None:
                    tmp.setdefault(rid, set()).add(str(cid))
            for rid, cid_set in tmp.items():
                proposal_class_ids_by_run[rid] = sorted(cid_set)

        class_ids = {s.class_id for s in sessions_in_window if s.class_id}
        class_names_by_id: Dict[UUID, str] = {}
        if class_ids:
            class_rows = db.query(Class.id, Class.name).filter(Class.id.in_(class_ids)).all()
            class_names_by_id = {row[0]: row[1] for row in class_rows}

        result: Dict[UUID, Optional[ScheduleOverlapInfo]] = {}
        for r in candidates:
            result[r.id] = self._compute_run_overlap_conflict(
                r,
                applied_runs,
                sessions_in_window,
                class_names_by_id,
                proposal_class_ids_by_run=proposal_class_ids_by_run,
            )
        return result

    # ================================================================
    # QUERY RESULTS
    # ================================================================

    def get_run_result(self, db: Session, run_id: UUID) -> GARunDetailResponse:
        """Get detailed result of a GA run including all proposals."""
        ga_run = db.query(GARun).filter(GARun.id == run_id, GARun.deleted_at.is_(None)).first()
        if not ga_run:
            raise HTTPException(404, "GA run not found")

        # Load proposals (exclude soft-deleted)
        proposals = (
            db.query(GAScheduleProposal)
            .filter(
                GAScheduleProposal.ga_run_id == run_id,
                GAScheduleProposal.deleted_at.is_(None),
            )
            .all()
        )

        # Bulk-load related classes, teachers, rooms (max 3 queries instead of 3*N)
        class_ids = {p.class_id for p in proposals if p.class_id}
        teacher_ids = {p.teacher_id for p in proposals if p.teacher_id}
        room_ids = {p.room_id for p in proposals if p.room_id}

        classes_by_id = (
            {c.id: c for c in db.query(Class).filter(Class.id.in_(class_ids)).all()}
            if class_ids else {}
        )
        teachers_by_id = (
            {u.id: u for u in db.query(User).filter(User.id.in_(teacher_ids)).all()}
            if teacher_ids else {}
        )
        rooms_by_id = (
            {r.id: r for r in db.query(Room).filter(Room.id.in_(room_ids)).all()}
            if room_ids else {}
        )

        # Build session proposals with names
        sessions = []
        conflicts = []
        for p in proposals:
            cls = classes_by_id.get(p.class_id)
            teacher = teachers_by_id.get(p.teacher_id)
            room = rooms_by_id.get(p.room_id) if p.room_id else None

            session_item = GASessionProposal(
                id=p.id,
                class_id=p.class_id,
                class_name=cls.name if cls else "Unknown",
                teacher_id=p.teacher_id,
                teacher_name=f"{teacher.first_name} {teacher.last_name}" if teacher else "Unknown",
                room_id=p.room_id,
                room_name=room.name if room else None,
                session_date=p.session_date,
                time_slots=p.time_slots,
                start_time=p.start_time,
                end_time=p.end_time,
                lesson_topic=p.lesson_topic,
                is_conflict=p.is_conflict,
                conflict_details=p.conflict_details,
            )
            sessions.append(session_item)

            if p.is_conflict and p.conflict_details:
                conflicts.append(GAConflictInfo(
                    conflict_type=p.conflict_details.get("type", "unknown"),
                    entity_id=p.conflict_details.get("teacher_id") or p.conflict_details.get("room_id"),
                    entity_name=None,
                    session_date=p.session_date,
                    time_slots=p.time_slots,
                    reason=p.conflict_details.get("reason", ""),
                ))

        summary = ga_run.result_summary or {}

        status_str = ga_run.status.value if isinstance(ga_run.status, GARunStatus) else ga_run.status
        review_status = None
        if status_str == "completed":
            review_status = "CLEAN" if (ga_run.hard_violations or 0) == 0 else "HAS_CONFLICT"

        # Extract algorithm_type from config JSONB
        algorithm_type = None
        if ga_run.config:
            algorithm_type = ga_run.config.get("algorithm_type")

        overlap_conflict: Optional[ScheduleOverlapInfo] = None
        if status_str == GARunStatus.COMPLETED.value and (ga_run.hard_violations or 0) == 0:
            try:
                overlap_conflict = self._build_overlap_map_for_runs(db, [ga_run]).get(ga_run.id)
            except Exception as ov_err:
                logger.warning(f"Overlap check skipped for run {run_id}: {ov_err}")

        return GARunDetailResponse(
            run_id=ga_run.id,
            status=status_str,
            review_status=review_status,
            algorithm_type=algorithm_type,
            class_ids=[UUID(str(c)) for c in ga_run.class_ids] if ga_run.class_ids else None,
            best_fitness=ga_run.best_fitness,
            hard_violations=ga_run.hard_violations,
            soft_score=ga_run.soft_score,
            total_sessions=summary.get("total_sessions", len(sessions)),
            conflict_count=summary.get("conflict_count", len(conflicts)),
            generations_run=ga_run.generations_run,
            start_date=ga_run.start_date,
            end_date=ga_run.end_date,
            started_at=ga_run.started_at,
            completed_at=ga_run.completed_at,
            created_at=ga_run.created_at,
            error_message=ga_run.error_message,
            solver_status=ga_run.solver_status if isinstance(getattr(ga_run, "solver_status", None), str) else None,
            penalty_breakdown=ga_run.penalty_breakdown if isinstance(getattr(ga_run, "penalty_breakdown", None), dict) else None,
            room_metrics=ga_run.room_metrics if isinstance(getattr(ga_run, "room_metrics", None), dict) else None,
            convergence_trace=ga_run.convergence_trace if isinstance(getattr(ga_run, "convergence_trace", None), list) else None,
            solver_telemetry=ga_run.solver_telemetry if isinstance(getattr(ga_run, "solver_telemetry", None), dict) else None,
            runtime_ga=ga_run.runtime_ga if isinstance(getattr(ga_run, "runtime_ga", None), (int, float)) else None,
            runtime_cpsat=ga_run.runtime_cpsat if isinstance(getattr(ga_run, "runtime_cpsat", None), (int, float)) else None,
            time_to_first_feasible=ga_run.time_to_first_feasible if isinstance(getattr(ga_run, "time_to_first_feasible", None), (int, float)) else None,
            optimality_gap=ga_run.optimality_gap if isinstance(getattr(ga_run, "optimality_gap", None), (int, float)) else None,
            cpsat_call_count=ga_run.cpsat_call_count if isinstance(getattr(ga_run, "cpsat_call_count", None), int) else None,
            runtime=(
                ga_run.config.get("runtime")
                if ga_run.config and ga_run.config.get("runtime") is not None
                else (
                    (ga_run.completed_at - ga_run.started_at).total_seconds()
                    if ga_run.started_at and ga_run.completed_at
                    else None
                )
            ),
            sessions=sessions,
            conflicts=conflicts,
            statistics=summary.get("statistics", {}),
            config=ga_run.config or {},
            overlap_conflict=overlap_conflict,
        )

    def _serialize_run_summary(
        self,
        r: GARun,
        overlap_conflict: Optional[ScheduleOverlapInfo] = None,
    ) -> GARunResponse:
        summary = r.result_summary or {}
        status_str = r.status.value if isinstance(r.status, GARunStatus) else r.status
        review_status = None
        if status_str == "completed":
            review_status = "CLEAN" if (r.hard_violations or 0) == 0 else "HAS_CONFLICT"

        algorithm_type = None
        if r.config:
            algorithm_type = r.config.get("algorithm_type")

        runtime_val = (
            r.runtime_total
            if isinstance(getattr(r, "runtime_total", None), (int, float))
            else (r.config.get("runtime") if r.config else None)
        )

        return GARunResponse(
            run_id=r.id,
            status=status_str,
            review_status=review_status,
            algorithm_type=algorithm_type,
            best_fitness=r.best_fitness,
            hard_violations=r.hard_violations,
            soft_score=r.soft_score,
            total_sessions=summary.get("total_sessions"),
            conflict_count=summary.get("conflict_count"),
            generations_run=r.generations_run,
            start_date=r.start_date,
            end_date=r.end_date,
            started_at=r.started_at,
            completed_at=r.completed_at,
            created_at=r.created_at,
            error_message=r.error_message,
            runtime=runtime_val,
            solver_status=r.solver_status if isinstance(getattr(r, "solver_status", None), str) else None,
            penalty_breakdown=r.penalty_breakdown if isinstance(getattr(r, "penalty_breakdown", None), dict) else None,
            room_metrics=r.room_metrics if isinstance(getattr(r, "room_metrics", None), dict) else None,
            runtime_ga=r.runtime_ga if isinstance(getattr(r, "runtime_ga", None), (int, float)) else None,
            runtime_cpsat=r.runtime_cpsat if isinstance(getattr(r, "runtime_cpsat", None), (int, float)) else None,
            time_to_first_feasible=r.time_to_first_feasible if isinstance(getattr(r, "time_to_first_feasible", None), (int, float)) else None,
            optimality_gap=r.optimality_gap if isinstance(getattr(r, "optimality_gap", None), (int, float)) else None,
            cpsat_call_count=r.cpsat_call_count if isinstance(getattr(r, "cpsat_call_count", None), int) else None,
            overlap_conflict=overlap_conflict,
        )

    def get_run_history(
        self,
        db: Session,
        page: int = 1,
        limit: int = 20,
        status_filter: Optional[str] = None,
    ) -> PaginationResponse[GARunResponse]:
        """Get paginated list of GA runs with overlap detection and optional status filtering."""
        query = db.query(GARun).filter(GARun.deleted_at.is_(None))

        if status_filter == "running":
            runs = (
                query.filter(GARun.status.in_([GARunStatus.PENDING, GARunStatus.RUNNING]))
                .order_by(GARun.created_at.desc())
                .all()
            )
            total = len(runs)
            page_runs = runs[(page - 1) * limit : page * limit]
            overlap_map: Dict[UUID, Optional[ScheduleOverlapInfo]] = {}
        elif status_filter == "applied":
            runs = (
                query.filter(GARun.status == GARunStatus.APPLIED)
                .order_by(GARun.created_at.desc())
                .all()
            )
            total = len(runs)
            page_runs = runs[(page - 1) * limit : page * limit]
            overlap_map = {}
        elif status_filter == "failed":
            runs = (
                query.filter(
                    (GARun.status.in_([GARunStatus.FAILED, GARunStatus.NO_FEASIBLE]))
                    | (
                        (GARun.status == GARunStatus.COMPLETED)
                        & (GARun.hard_violations > 0)
                    )
                )
                .order_by(GARun.created_at.desc())
                .all()
            )
            total = len(runs)
            page_runs = runs[(page - 1) * limit : page * limit]
            overlap_map = {}
        elif status_filter in ("ready", "superseded"):
            completed_clean = (
                query.filter(
                    GARun.status == GARunStatus.COMPLETED,
                    (GARun.hard_violations.is_(None)) | (GARun.hard_violations == 0),
                )
                .order_by(GARun.created_at.desc())
                .all()
            )
            all_overlap_map = self._build_overlap_map_for_runs(db, completed_clean)
            if status_filter == "superseded":
                filtered = [r for r in completed_clean if all_overlap_map.get(r.id) is not None]
            else:
                filtered = [r for r in completed_clean if all_overlap_map.get(r.id) is None]
            total = len(filtered)
            page_runs = filtered[(page - 1) * limit : page * limit]
            overlap_map = all_overlap_map
        else:
            total = query.count()
            page_runs = (
                query.order_by(GARun.created_at.desc())
                .offset((page - 1) * limit)
                .limit(limit)
                .all()
            )
            overlap_map = self._build_overlap_map_for_runs(db, page_runs)

        items = [self._serialize_run_summary(r, overlap_map.get(r.id)) for r in page_runs]

        return PaginationResponse(
            data=items,
            meta=PaginationMetadata(
                page=page,
                limit=limit,
                total=total,
                total_pages=math.ceil(total / limit) if limit > 0 else 0,
            ),
        )

    def get_runs_summary(self, db: Session) -> GARunsSummaryResponse:
        """Compute aggregate counts across all non-deleted schedule runs."""
        all_runs = db.query(GARun).filter(GARun.deleted_at.is_(None)).all()
        overlap_map = self._build_overlap_map_for_runs(db, all_runs)

        running = 0
        ready = 0
        applied = 0
        failed = 0
        superseded = 0

        for r in all_runs:
            status_str = r.status.value if isinstance(r.status, GARunStatus) else str(r.status)
            if status_str in (GARunStatus.PENDING.value, GARunStatus.RUNNING.value):
                running += 1
            elif status_str == GARunStatus.APPLIED.value:
                applied += 1
            elif status_str in (GARunStatus.FAILED.value, GARunStatus.NO_FEASIBLE.value):
                failed += 1
            elif (r.hard_violations or 0) > 0:
                failed += 1
            elif overlap_map.get(r.id) is not None:
                superseded += 1
            else:
                ready += 1

        return GARunsSummaryResponse(
            total=len(all_runs),
            running=running,
            ready=ready,
            applied=applied,
            failed=failed,
            superseded=superseded,
        )

    # ================================================================
    # APPLY PROPOSAL
    # ================================================================

    def apply_ga_proposal(
        self,
        db: Session,
        run_id: UUID,
        background_tasks: Optional[Any] = None,
        actor_id: Optional[UUID] = None,
    ) -> GAApplyResponse:
        """
        Admin confirms: apply GA proposal into real ClassSession records.

        Steps:
            1. Load proposals from ga_schedule_proposals
            2. Re-check for conflicts in real-time
            3. Create ClassSession records
            4. Send notifications
            5. Update ga_runs status → applied
        """
        ga_run = schedule_apply_repository.get_run_for_update(db, run_id)
        if not ga_run:
            raise HTTPException(404, "GA run not found")

        if isinstance(ga_run.status, GARunStatus):
            status_val = ga_run.status
        else:
            status_val = GARunStatus(ga_run.status)

        if status_val != GARunStatus.COMPLETED:
            raise HTTPException(
                400,
                f"GA run phải ở trạng thái 'completed' để apply. Trạng thái hiện tại: {status_val.value}"
            )

        if (ga_run.hard_violations or 0) > 0:
            db.rollback()
            raise HTTPException(409, "Không thể áp dụng run còn vi phạm ràng buộc cứng.")

        # STALE_INPUT detect-and-diff (Section VI)
        if getattr(ga_run, "input_version", None) and getattr(ga_run, "input_snapshot", None):
            try:
                cur_snap, cur_hash = self._build_input_snapshot(
                    db, ga_run.start_date, ga_run.end_date,
                    [UUID(str(c)) for c in ga_run.class_ids] if ga_run.class_ids else None,
                )
                if cur_hash != ga_run.input_version:
                    diff = self._diff_snapshots(ga_run.input_snapshot, cur_snap)
                    if diff:
                        db.rollback()
                        raise HTTPException(
                            status_code=409,
                            detail={
                                "code": "STALE_INPUT",
                                "message": "Dữ liệu đầu vào (lớp/giáo viên/phòng/lịch bận) đã thay đổi sau khi xếp lịch. Vui lòng chạy lại.",
                                "diff": diff,
                            },
                        )
            except HTTPException:
                raise
            except Exception as snap_err:
                logger.warning(f"Snapshot check skipped: {snap_err}")

        # Load proposals
        proposals = schedule_apply_repository.get_proposals(db, run_id)

        if not proposals:
            raise HTTPException(400, "No proposals found for this GA run")

        expected_sessions = (ga_run.result_summary or {}).get("total_sessions")
        if expected_sessions is not None and len(proposals) != expected_sessions:
            db.rollback()
            raise HTTPException(
                409,
                "Đề xuất không đủ số buổi dự kiến; hãy chạy lại bộ xếp lịch trước khi áp dụng.",
            )

        # Check for hard conflicts
        conflict_proposals = [p for p in proposals if p.is_conflict]
        if conflict_proposals:
            raise HTTPException(
                409,
                f"Không thể apply: còn {len(conflict_proposals)} sessions có xung đột cứng. "
                f"Vui lòng chạy lại GA hoặc xóa các sessions có conflict."
            )

        # Validate against current sessions and conflicts inside this proposal.
        teacher_ids = sorted({p.teacher_id for p in proposals}, key=str)
        room_ids = sorted({p.room_id for p in proposals if p.room_id}, key=str)
        class_ids = sorted({p.class_id for p in proposals}, key=str)
        schedule_apply_repository.lock_resources(db, teacher_ids, room_ids, class_ids)

        # Class-level overlap guard: block applying a run if any target class already has
        # non-cancelled sessions in the run's scheduling window (prevents doubling weekly sessions).
        run_start = getattr(ga_run, "start_date", None)
        run_end = getattr(ga_run, "end_date", None)
        if run_start and run_end:
            overlapping_class_sessions = schedule_apply_repository.get_sessions_for_classes_in_range(
                db, class_ids, run_start, run_end
            )
            if overlapping_class_sessions:
                class_names = schedule_apply_repository.get_class_names(db, class_ids)
                conflict_cids = sorted({s.class_id for s in overlapping_class_sessions if s.class_id}, key=str)
                names_preview = ", ".join(
                    class_names.get(cid, f"#{str(cid)[-6:]}") for cid in conflict_cids[:5]
                )
                more_suffix = f" (+{len(conflict_cids) - 5} lớp)" if len(conflict_cids) > 5 else ""
                db.rollback()
                raise HTTPException(
                    409,
                    f"Không thể áp dụng: các lớp đã có buổi học trong kỳ {run_start.strftime('%d/%m/%Y')} – {run_end.strftime('%d/%m/%Y')} "
                    f"({names_preview}{more_suffix}). Vui lòng chọn khoảng thời gian không trùng lặp hoặc xử lý buổi cũ trước.",
                )

        capacity_map = schedule_apply_repository.get_capacity_map(db, class_ids, room_ids)
        raw_buffers = schedule_apply_repository.get_room_buffers(db, room_ids)
        room_buffers = raw_buffers if isinstance(raw_buffers, dict) else {}

        def _pair_overlaps(a: Any, b: Any, buf: int = 0) -> bool:
            a_st, a_et = getattr(a, "start_time", None), getattr(a, "end_time", None)
            b_st, b_et = getattr(b, "start_time", None), getattr(b, "end_time", None)
            if (
                isinstance(a_st, time)
                and isinstance(a_et, time)
                and isinstance(b_st, time)
                and isinstance(b_et, time)
            ):
                return times_overlap(a_st, a_et, b_st, b_et, buffer_minutes=buf)
            return bool(set(a.time_slots or []) & set(b.time_slots or []))

        date_proposals: Dict[date, List[Any]] = {}
        for proposal in proposals:
            date_proposals.setdefault(proposal.session_date, []).append(proposal)

        existing_by_date: Dict[date, List[ClassSession]] = {}
        existing_sessions = schedule_apply_repository.get_sessions_for_dates(
            db, list(date_proposals)
        )
        for existing in existing_sessions:
            existing_by_date.setdefault(existing.session_date, []).append(existing)

        for proposal in proposals:
            if proposal.room_id is None:
                db.rollback()
                raise HTTPException(409, "Đề xuất còn buổi chưa được gán phòng học.")
            capacity = capacity_map.get((proposal.class_id, proposal.room_id))
            if capacity is None:
                db.rollback()
                raise HTTPException(409, "Không tìm thấy lớp hoặc phòng trong đề xuất.")
            required_capacity, room_capacity = capacity
            if room_capacity < required_capacity:
                db.rollback()
                raise HTTPException(409, "Sức chứa phòng không còn đủ cho sĩ số hiện tại.")

            room_buf = room_buffers.get(proposal.room_id, 0)
            for other in date_proposals[proposal.session_date]:
                if other.id == proposal.id:
                    continue
                if proposal.teacher_id == other.teacher_id and _pair_overlaps(proposal, other, buf=0):
                    db.rollback()
                    raise HTTPException(409, "Đề xuất có buổi trùng giáo viên hoặc phòng học.")
                if (
                    proposal.room_id is not None
                    and proposal.room_id == other.room_id
                    and _pair_overlaps(proposal, other, buf=room_buf)
                ):
                    db.rollback()
                    raise HTTPException(409, "Đề xuất có buổi trùng giáo viên hoặc phòng học.")

            for existing in existing_by_date.get(proposal.session_date, []):
                existing_status = getattr(existing.status, "value", existing.status)
                if existing_status == "cancelled":
                    continue
                existing_sub = getattr(existing, "substitute_teacher_id", None)
                existing_teacher_match = (
                    (existing.teacher_id == proposal.teacher_id and existing_sub is None)
                    or (existing_sub == proposal.teacher_id)
                )
                if (existing.class_id == proposal.class_id or existing_teacher_match) and _pair_overlaps(
                    proposal, existing, buf=0
                ):
                    db.rollback()
                    raise HTTPException(
                        409,
                        "Lịch hiện tại đã thay đổi và xung đột với đề xuất. Hãy chạy lại bộ xếp lịch.",
                    )
                if (
                    proposal.room_id is not None
                    and existing.room_id == proposal.room_id
                    and _pair_overlaps(proposal, existing, buf=room_buf)
                ):
                    db.rollback()
                    raise HTTPException(
                        409,
                        "Lịch hiện tại đã thay đổi và xung đột với đề xuất. Hãy chạy lại bộ xếp lịch.",
                    )

        # Create all rows atomically; never silently skip part of a proposal.
        created_sessions = []
        try:
            for p in proposals:
                session = ClassSession(
                    class_id=p.class_id,
                    teacher_id=p.teacher_id,
                    room_id=p.room_id,
                    session_date=p.session_date,
                    start_time=p.start_time,
                    end_time=p.end_time,
                    time_slots=p.time_slots,
                    topic=p.lesson_topic,
                    status="scheduled",
                )
                db.add(session)
                created_sessions.append(session)

            # Update GA run status
            ga_run.status = GARunStatus.APPLIED

            # Update classes.preferred_slots with the new weekly pattern
            self._update_class_preferred_slots(db, proposals)

            # Build plain notification payloads before commit (single bulk Class lookup via repo)
            classes_for_noti = schedule_apply_repository.get_class_names(db, class_ids)
            noti_payloads = [
                {
                    "class_id": s.class_id,
                    "class_name": classes_for_noti.get(s.class_id, "Unknown"),
                    "teacher_id": s.teacher_id,
                    "session_date": s.session_date,
                    "start_time": s.start_time,
                    "end_time": s.end_time,
                }
                for s in created_sessions
            ]

            audit_service.log(
                db=db,
                action=AuditAction.CREATE,
                table_name="ga_runs",
                record_id=run_id,
                user_id=actor_id,
                new_values={
                    "status": "applied",
                    "created_sessions": len(created_sessions),
                    "class_count": len(class_ids),
                },
            )

            db.flush()
            db.commit()

            # Send notifications asynchronously when FastAPI BackgroundTasks is available
            if background_tasks is not None:
                background_tasks.add_task(self._send_apply_notifications, noti_payloads)
            else:
                self._send_apply_notifications(noti_payloads)

            return GAApplyResponse(
                success=True,
                created_count=len(created_sessions),
                skipped_count=0,
                message=f"Đã tạo đủ {len(created_sessions)} buổi học từ đề xuất lịch.",
                applied_run_id=run_id,
            )

        except HTTPException:
            db.rollback()
            raise
        except Exception as e:
            db.rollback()
            logger.error(f"Error applying GA proposal: {e}")
            raise HTTPException(500, f"Failed to apply GA proposal: {str(e)}")

    def _send_apply_notifications(self, created_sessions: list) -> None:
        """Send notifications to teachers and students after applying GA proposal."""
        noti_db = SessionLocal()
        try:
            students_cache: Dict[UUID, list] = {}
            class_name_cache: Dict[UUID, str] = {}

            for session in created_sessions:
                if isinstance(session, dict):
                    class_id = session["class_id"]
                    class_name = session.get("class_name")
                    teacher_id = session["teacher_id"]
                    session_date = session["session_date"]
                    start_time = session["start_time"]
                    end_time = session["end_time"]
                else:
                    class_id = session.class_id
                    class_name = None
                    teacher_id = session.teacher_id
                    session_date = session.session_date
                    start_time = session.start_time
                    end_time = session.end_time

                if not class_name:
                    if class_id not in class_name_cache:
                        cls = noti_db.query(Class).filter(Class.id == class_id).first()
                        class_name_cache[class_id] = cls.name if cls else "Unknown"
                    class_name = class_name_cache[class_id]

                teacher_noti = NotificationCreate(
                    user_id=teacher_id,
                    title="Lịch dạy mới đã được xếp (GA)",
                    content=(
                        f"Bạn có buổi dạy lớp {class_name} "
                        f"vào {session_date} "
                        f"{start_time}-{end_time}"
                    ),
                    notification_type=NotificationType.SCHEDULE_CHANGE,
                    priority=NotificationPriority.NORMAL,
                    action_url="/teacher/schedule",
                )
                notification_service.send_notification_sync(db=noti_db, noti_info=teacher_noti)

                # Notify students
                if class_id not in students_cache:
                    students_cache[class_id] = (
                        noti_db.query(User)
                        .join(ClassEnrollment, ClassEnrollment.student_id == User.id)
                        .filter(
                            ClassEnrollment.class_id == class_id,
                            User.deleted_at.is_(None),
                            ClassEnrollment.deleted_at.is_(None),
                        )
                        .all()
                    )

                for student in students_cache[class_id]:
                    student_noti = NotificationCreate(
                        user_id=student.id,
                        title="Lịch học mới (GA)",
                        content=(
                            f"Lớp {class_name} có buổi học "
                            f"vào {session_date} "
                            f"{start_time}-{end_time}"
                        ),
                        notification_type=NotificationType.SCHEDULE_CHANGE,
                        priority=NotificationPriority.NORMAL,
                        action_url="/student/class",
                    )
                    notification_service.send_notification_sync(db=noti_db, noti_info=student_noti)

        except Exception as e:
            logger.error(f"Error sending GA apply notifications: {e}")
        finally:
            noti_db.close()

    # ================================================================
    # DELETE RUN
    # ================================================================

    def delete_run(self, db: Session, run_id: UUID) -> Dict[str, Any]:
        """Soft delete a GA run and its proposals."""
        ga_run = db.query(GARun).filter(GARun.id == run_id, GARun.deleted_at.is_(None)).first()
        if not ga_run:
            raise HTTPException(404, "GA run not found")

        if isinstance(ga_run.status, GARunStatus):
            status_val = ga_run.status
        else:
            status_val = GARunStatus(ga_run.status)

        if status_val == GARunStatus.APPLIED:
            raise HTTPException(400, "Không thể xóa GA run đã được apply")

        # Soft delete the run (cascade will handle proposals via relationship)
        ga_run.deleted_at = datetime.now(timezone.utc)

        # Also soft-delete proposals
        proposals = db.query(GAScheduleProposal).filter(
            GAScheduleProposal.ga_run_id == run_id
        ).all()
        for p in proposals:
            p.deleted_at = datetime.now(timezone.utc)

        db.commit()

        return {"success": True, "message": f"Đã xóa GA run {run_id}"}

    # ================================================================
    # PRE-FLIGHT VALIDATION & MANUAL PROPOSAL PATCH
    # ================================================================

    def preflight_schedule(
        self,
        db: Session,
        request: SchedulePreflightRequest,
    ) -> SchedulePreflightResponse:
        """Validate CSOP HC9 quotas, room capacity, and probe CP-SAT model size before launch."""
        temp_req = GAScheduleRequest(
            start_date=request.start_date,
            end_date=request.end_date,
            class_ids=request.class_ids,
            scheduling_mode=request.scheduling_mode,
            class_unavailabilities=request.class_unavailabilities,
        )
        csop_classes, csop_rooms, csop_teachers, op_hours, sched_config = (
            self._load_csop_inputs(db, temp_req)
        )
        date_range = (request.start_date, request.end_date)
        all_dates = _build_date_list(date_range)

        classes_by_id = {c.class_id: c for c in csop_classes}
        teachers_by_id = {t.teacher_id: t for t in csop_teachers}

        reqs = _session_requirements(classes_by_id, all_dates) if csop_classes else []
        total_sessions_by_class: Dict[UUID, int] = {}
        for cid, _ in reqs:
            total_sessions_by_class[cid] = total_sessions_by_class.get(cid, 0) + 1

        hc9_errors: List[str] = []
        weak_quota_ids: List[UUID] = []
        warnings: List[str] = []
        issues: List[PreflightIssue] = []

        if not csop_classes:
            msg = "Không tìm thấy lớp học nào khả dụng để xếp lịch."
            warnings.append(msg)
            issues.append(PreflightIssue(severity="warning", code="NO_CLASSES", message=msg))
        if not csop_rooms:
            msg = "Không có phòng học khả dụng (status=available)."
            warnings.append(msg)
            issues.append(PreflightIssue(severity="warning", code="NO_ROOMS", message=msg))

        # Check existing non-cancelled sessions overlap in [start_date, end_date]
        if csop_classes and hasattr(db, "query"):
            cls_ids = [c.class_id for c in csop_classes]
            existing_rows = (
                db.query(ClassSession)
                .filter(
                    ClassSession.class_id.in_(cls_ids),
                    ClassSession.session_date >= request.start_date,
                    ClassSession.session_date <= request.end_date,
                    ClassSession.deleted_at.is_(None),
                    ClassSession.status != "cancelled",
                )
                .order_by(ClassSession.session_date)
                .all()
            )
            if existing_rows:
                sessions_by_cls: Dict[UUID, List[ClassSession]] = {}
                for row in existing_rows:
                    sessions_by_cls.setdefault(row.class_id, []).append(row)
                for c in csop_classes:
                    cls_sessions = sessions_by_cls.get(c.class_id)
                    if not cls_sessions:
                        continue
                    sample_dates = sorted({s.session_date for s in cls_sessions})[:3]
                    dates_text = ", ".join(d.strftime("%d/%m") for d in sample_dates)
                    extra = " ..." if len({s.session_date for s in cls_sessions}) > 3 else ""
                    msg = (
                        f"Lớp {c.class_name} đã có {len(cls_sessions)} buổi học trong kỳ "
                        f"({dates_text}{extra}). Không thể xếp đè để tránh trùng/dồn buổi."
                    )
                    hc9_errors.append(msg)
                    issues.append(
                        PreflightIssue(
                            severity="error",
                            code="EXISTING_SESSIONS_OVERLAP",
                            message=msg,
                            class_id=c.class_id,
                            class_name=c.class_name,
                            action_type="view_schedule",
                        )
                    )

        if csop_classes and csop_rooms:
            max_cap = max(r.capacity for r in csop_rooms)
            for c in csop_classes:
                if c.current_students > max_cap:
                    msg = (
                        f"Lớp {c.class_name} có {c.current_students} HV vượt sức chứa phòng lớn nhất ({max_cap})."
                    )
                    hc9_errors.append(msg)
                    issues.append(
                        PreflightIssue(
                            severity="error",
                            code="ROOM_CAPACITY",
                            message=msg,
                            class_id=c.class_id,
                            class_name=c.class_name,
                            action_type="edit_class",
                        )
                    )

        if csop_classes:
            from app.services.schedule.ga_csop import (
                _eligible_dates_for_class,
                _generate_candidate_starts,
                _is_class_slot_blocked,
            )

            slot_durations = sorted({e - s for s, e in op_hours.fixed_slots.values()})
            slot_dur_label = ", ".join(str(d) for d in slot_durations) if slot_durations else "chưa cấu hình"

            for c in csop_classes:
                needed = total_sessions_by_class.get(c.class_id, 0)
                if needed <= 0:
                    continue

                if op_hours.scheduling_mode == "fixed_slot":
                    if c.session_duration_minutes not in slot_durations:
                        msg = (
                            f"Lớp {c.class_name} có thời lượng {c.session_duration_minutes} phút, "
                            f"không khớp với ca mẫu hiện tại ({slot_dur_label} phút). "
                            "Hãy chuyển sang chế độ Linh hoạt hoặc cập nhật mẫu ca học / thời lượng lớp."
                        )
                        hc9_errors.append(msg)
                        issues.append(
                            PreflightIssue(
                                severity="error",
                                code="DURATION_MISMATCH",
                                message=msg,
                                class_id=c.class_id,
                                class_name=c.class_name,
                                action_type="switch_flexible",
                            )
                        )
                        continue
                else:
                    cand_starts = _generate_candidate_starts(c, op_hours)
                    if not cand_starts:
                        msg = (
                            f"Lớp {c.class_name} có thời lượng {c.session_duration_minutes} phút "
                            "không vừa với khung giờ mở cửa hoặc bị chắn bởi khoảng nghỉ."
                        )
                        hc9_errors.append(msg)
                        issues.append(
                            PreflightIssue(
                                severity="error",
                                code="OPERATING_HOURS",
                                message=msg,
                                class_id=c.class_id,
                                class_name=c.class_name,
                                action_type="edit_class",
                            )
                        )
                        continue
                    if c.session_duration_minutes % op_hours.grid_step_minutes != 0:
                        msg = (
                            f"Lớp {c.class_name} có thời lượng {c.session_duration_minutes} phút "
                            f"chưa chia hết cho bước lưới {op_hours.grid_step_minutes} phút; "
                            "có thể chuyển bước lưới sang 15 phút để tối ưu khoảng trống."
                        )
                        warnings.append(msg)
                        issues.append(
                            PreflightIssue(
                                severity="warning",
                                code="GRID_STEP_WARNING",
                                message=msg,
                                class_id=c.class_id,
                                class_name=c.class_name,
                                action_type="schedule_config",
                            )
                        )

                elig_dates = _eligible_dates_for_class(c, all_dates)
                cand_starts = _generate_candidate_starts(c, op_hours)
                date_starts = [
                    (d, st)
                    for d in elig_dates
                    for st in cand_starts
                    if not _is_class_slot_blocked(c, d, st[0], st[1], st[2], op_hours)
                ]
                feasible_days = len({d for d, _ in date_starts})
                if feasible_days < needed:
                    msg = (
                        f"Lớp {c.class_name} cần {needed} buổi trong kỳ nhưng chỉ còn {feasible_days} "
                        "ngày có khung giờ khả dụng (do trùng lịch bận/khung giờ tránh). "
                        "Hãy gỡ bớt khung giờ tránh hoặc mở rộng khoảng ngày."
                    )
                    hc9_errors.append(msg)
                    issues.append(
                        PreflightIssue(
                            severity="error",
                            code="FEASIBLE_DAYS",
                            message=msg,
                            class_id=c.class_id,
                            class_name=c.class_name,
                            action_type="edit_class",
                        )
                    )

            detailed_quota_errs, weak_quota_ids = validate_hc9_input_data_detailed(
                classes_by_id, teachers_by_id, total_sessions_by_class
            )
            for q_cid, q_cname, q_msg in detailed_quota_errs:
                hc9_errors.append(q_msg)
                issues.append(
                    PreflightIssue(
                        severity="error",
                        code="HC9_QUOTA",
                        message=q_msg,
                        class_id=q_cid,
                        class_name=q_cname,
                        action_type="edit_class",
                    )
                )
            for wid in weak_quota_ids:
                cls_obj = classes_by_id.get(wid)
                label = cls_obj.class_name if cls_obj else str(wid)
                q = (cls_obj.teacher_quota if cls_obj else None) or {}
                n_min = int((q.get("native") or {}).get("min", 0))
                l_min = int((q.get("local") or {}).get("min", 0))
                if n_min == 0 and l_min > 0:
                    msg = (
                        f"Lớp {label} chưa đặt số buổi tối thiểu với giáo viên nước ngoài "
                        "— hệ thống có thể xếp toàn bộ bằng giáo viên Việt Nam."
                    )
                elif l_min == 0 and n_min > 0:
                    msg = (
                        f"Lớp {label} chưa đặt số buổi tối thiểu với giáo viên Việt Nam "
                        "— hệ thống có thể xếp toàn bộ bằng giáo viên nước ngoài."
                    )
                else:
                    msg = (
                        f"Lớp {label} chưa đặt số buổi tối thiểu giữa giáo viên Việt Nam "
                        "và giáo viên nước ngoài."
                    )
                warnings.append(msg)
                issues.append(
                    PreflightIssue(
                        severity="warning",
                        code="HC9_WEAK_QUOTA",
                        message=msg,
                        class_id=wid,
                        class_name=label,
                        action_type="edit_class",
                    )
                )

        model_size: Dict[str, Any] = {}
        if csop_classes and csop_rooms:
            try:
                model_size = CPSATScheduleSolver.from_csop(
                    csop_classes,
                    csop_rooms,
                    csop_teachers,
                    op_hours,
                    sched_config,
                    date_range,
                ).probe_model_size()
            except Exception as probe_err:
                logger.warning(f"probe_model_size skipped during preflight: {probe_err}")
                warnings.append(f"Không thể ước lượng kích thước mô hình CP-SAT: {probe_err}")

        valid = bool(csop_classes) and bool(csop_rooms) and len(hc9_errors) == 0
        return SchedulePreflightResponse(
            valid=valid,
            hc9_errors=hc9_errors,
            weak_quota_class_ids=weak_quota_ids,
            class_count=len(csop_classes),
            room_count=len(csop_rooms),
            teacher_count=len(csop_teachers),
            total_sessions=len(reqs),
            model_size=model_size,
            warnings=warnings,
            issues=issues,
        )

    def patch_proposal(
        self,
        db: Session,
        run_id: UUID,
        proposal_id: UUID,
        patch_data: ProposalPatchRequest,
    ) -> ProposalPatchResponse:
        """Manually adjust one proposal session inside a completed run and re-validate HC1-HC9."""
        ga_run = (
            db.query(GARun)
            .filter(GARun.id == run_id, GARun.deleted_at.is_(None))
            .first()
        )
        if not ga_run:
            raise HTTPException(404, "GA run not found")

        status_val = ga_run.status if isinstance(ga_run.status, GARunStatus) else GARunStatus(ga_run.status)
        if status_val != GARunStatus.COMPLETED:
            raise HTTPException(
                409,
                f"Chỉ có thể chỉnh sửa đề xuất khi run ở trạng thái 'completed'. Trạng thái hiện tại: {status_val.value}",
            )

        proposal = (
            db.query(GAScheduleProposal)
            .filter(
                GAScheduleProposal.id == proposal_id,
                GAScheduleProposal.ga_run_id == run_id,
                GAScheduleProposal.deleted_at.is_(None),
            )
            .first()
        )
        if not proposal:
            raise HTTPException(404, "Proposal session not found")

        if patch_data.room_id is not None and patch_data.room_id != proposal.room_id:
            room_exists = (
                db.query(Room)
                .filter(Room.id == patch_data.room_id, Room.deleted_at.is_(None))
                .first()
            )
            if not room_exists:
                raise HTTPException(404, "Room not found")
            proposal.room_id = patch_data.room_id

        if patch_data.teacher_id is not None and patch_data.teacher_id != proposal.teacher_id:
            teacher_exists = (
                db.query(User)
                .filter(User.id == patch_data.teacher_id, User.deleted_at.is_(None))
                .first()
            )
            if not teacher_exists:
                raise HTTPException(404, "Teacher not found")
            proposal.teacher_id = patch_data.teacher_id

        if patch_data.session_date is not None:
            proposal.session_date = patch_data.session_date

        center_cfg = schedule_config_service.get_config(db)
        slot_map = schedule_config_service.get_slot_map(db)
        if patch_data.time_slots is not None:
            valid_label = ", ".join(str(k) for k in sorted(slot_map))
            if not patch_data.time_slots or any(s not in slot_map for s in patch_data.time_slots):
                raise HTTPException(
                    400,
                    f"time_slots phải gồm các ca hợp lệ ({valid_label})",
                )
            ordered_slots = sorted(set(patch_data.time_slots))
            proposal.time_slots = ordered_slots
            if patch_data.start_time is None and patch_data.end_time is None:
                proposal.start_time = minutes_to_time(slot_map[ordered_slots[0]][0])
                proposal.end_time = minutes_to_time(slot_map[ordered_slots[-1]][1])

        if patch_data.start_time is not None:
            proposal.start_time = patch_data.start_time
        if patch_data.end_time is not None:
            proposal.end_time = patch_data.end_time

        if proposal.start_time >= proposal.end_time:
            raise HTTPException(400, "start_time phải nhỏ hơn end_time")

        if (
            (patch_data.start_time is not None or patch_data.end_time is not None)
            and patch_data.time_slots is None
        ):
            proposal.time_slots = schedule_config_service.time_range_to_slots(
                proposal.start_time, proposal.end_time, config=center_cfg
            )

        db.flush()

        # Reload all active proposals for full HC1-HC9 + soft + room metrics recomputation
        all_proposals = (
            db.query(GAScheduleProposal)
            .filter(
                GAScheduleProposal.ga_run_id == run_id,
                GAScheduleProposal.deleted_at.is_(None),
            )
            .order_by(GAScheduleProposal.session_date, GAScheduleProposal.start_time)
            .all()
        )

        cfg_raw = dict(ga_run.config or {})
        temp_req = GAScheduleRequest(
            start_date=ga_run.start_date,
            end_date=ga_run.end_date,
            class_ids=[UUID(str(c)) for c in ga_run.class_ids] if ga_run.class_ids else None,
            scheduling_mode=cfg_raw.get("scheduling_mode", "fixed_slot"),
            w_consec=cfg_raw.get("w_consec"),
            w_compact=cfg_raw.get("w_compact"),
            w_pref=cfg_raw.get("w_pref"),
            w_cap=cfg_raw.get("w_cap"),
            w_stab=float(cfg_raw.get("w_stab") or 0.0),
            w_load=float(cfg_raw.get("w_load") or 0.0),
            class_preferences=cfg_raw.get("class_preferences") or None,
            class_unavailabilities=cfg_raw.get("class_unavailabilities") or None,
        )
        csop_classes, csop_rooms, csop_teachers, op_hours, sched_config = (
            self._load_csop_inputs(db, temp_req)
        )
        classes_by_id = {c.class_id: c for c in csop_classes}
        rooms_by_id = {r.room_id: r for r in csop_rooms}
        teachers_by_id = {t.teacher_id: t for t in csop_teachers}
        date_range = (ga_run.start_date, ga_run.end_date)

        session_idx_counter: Dict[UUID, int] = {}
        assignments: List[SessionAssignment] = []
        for p in all_proposals:
            s_idx = session_idx_counter.get(p.class_id, 0)
            session_idx_counter[p.class_id] = s_idx + 1
            assignments.append(
                SessionAssignment(
                    class_id=p.class_id,
                    session_index=s_idx,
                    teacher_id=p.teacher_id,
                    session_date=p.session_date,
                    start_minute=time_to_minutes(p.start_time),
                    end_minute=time_to_minutes(p.end_time),
                    room_id=p.room_id,
                    time_slots=list(p.time_slots or []),
                    lesson_topic=p.lesson_topic,
                )
            )

        hard_count, violations = validate_hard_constraints(
            assignments, teachers_by_id, rooms_by_id, classes_by_id, op_hours, date_range
        )
        bd = evaluate_soft_objective(
            assignments, teachers_by_id, rooms_by_id, classes_by_id, sched_config, op_hours
        )
        rm_raw = evaluate_room_metrics(
            assignments, rooms_by_id, classes_by_id, op_hours, date_range
        )
        room_metrics = {
            "a_room": round(float(rm_raw.get("A_room", 0.0)), 6),
            "u_room": round(float(rm_raw.get("U_room", 0.0)), 6),
            "f_room": round(float(rm_raw.get("F_room", 0.0)), 6),
        }

        # Reset conflict flags then mark proposals referenced by violations
        for p in all_proposals:
            p.is_conflict = False
            p.conflict_details = None

        for v in violations:
            v_cid = v.get("class_id")
            v_rid = v.get("room_id")
            v_tid = v.get("teacher_id")
            v_date = v.get("session_date")
            reason = v.get("message") or v.get("reason") or v.get("constraint", "Hard constraint violation")
            for p in all_proposals:
                match_date = (v_date is None) or (str(p.session_date) == str(v_date))
                match_entity = (
                    (v_cid and str(p.class_id) == str(v_cid))
                    or (v_rid and p.room_id and str(p.room_id) == str(v_rid))
                    or (v_tid and str(p.teacher_id) == str(v_tid))
                )
                if match_date and match_entity and not p.is_conflict:
                    p.is_conflict = True
                    p.conflict_details = {
                        "type": str(v.get("constraint", "hard_violation")).lower(),
                        "reason": str(reason),
                    }

        conflict_count = sum(1 for p in all_proposals if p.is_conflict)
        ga_run.hard_violations = hard_count
        ga_run.soft_score = round(bd.z_total, 4)
        ga_run.best_fitness = -bd.z_total
        ga_run.penalty_breakdown = bd.to_dict()
        ga_run.room_metrics = room_metrics
        summary = dict(ga_run.result_summary or {})
        summary["conflict_count"] = conflict_count
        ga_run.result_summary = summary

        telemetry = dict(ga_run.solver_telemetry or {})
        telemetry["hard_violation_details"] = violations
        ga_run.solver_telemetry = telemetry

        db.commit()
        db.refresh(proposal)

        cls_row = db.query(Class).filter(Class.id == proposal.class_id).first()
        teacher_row = db.query(User).filter(User.id == proposal.teacher_id).first()
        room_row = db.query(Room).filter(Room.id == proposal.room_id).first() if proposal.room_id else None

        proposal_resp = GASessionProposal(
            id=proposal.id,
            class_id=proposal.class_id,
            class_name=cls_row.name if cls_row else "Unknown",
            teacher_id=proposal.teacher_id,
            teacher_name=f"{teacher_row.first_name} {teacher_row.last_name}" if teacher_row else "Unknown",
            room_id=proposal.room_id,
            room_name=room_row.name if room_row else None,
            session_date=proposal.session_date,
            time_slots=proposal.time_slots,
            start_time=proposal.start_time,
            end_time=proposal.end_time,
            lesson_topic=proposal.lesson_topic,
            is_conflict=proposal.is_conflict,
            conflict_details=proposal.conflict_details,
        )

        return ProposalPatchResponse(
            proposal=proposal_resp,
            hard_violations=hard_count,
            soft_score=ga_run.soft_score,
            penalty_breakdown=ga_run.penalty_breakdown,
            room_metrics=room_metrics,
            conflict_count=conflict_count,
        )

    # ================================================================
    # TEACHER UNAVAILABILITY CRUD
    # ================================================================

    def create_teacher_unavailability(
        self, db: Session, data: TeacherUnavailabilityCreate,
    ) -> TeacherUnavailabilityResponse:
        """Create a teacher unavailability record."""
        # Validate teacher exists
        teacher = db.query(User).filter(User.id == data.teacher_id, User.deleted_at.is_(None)).first()
        if not teacher:
            raise HTTPException(404, "Teacher not found")

        record = TeacherUnavailability(
            teacher_id=data.teacher_id,
            unavailable_date=data.unavailable_date,
            time_slots=data.time_slots,
            start_time=data.start_time,
            end_time=data.end_time,
            reason=data.reason,
            is_recurring=data.is_recurring,
            day_of_week=data.day_of_week,
        )
        db.add(record)
        db.commit()
        db.refresh(record)

        return TeacherUnavailabilityResponse.model_validate(record)

    def get_teacher_unavailability(
        self, db: Session,
        teacher_id: Optional[UUID] = None,
        page: int = 1,
        limit: int = 50,
    ) -> PaginationResponse[TeacherUnavailabilityResponse]:
        """Get teacher unavailability records with optional filter."""
        query = db.query(TeacherUnavailability).filter(
            TeacherUnavailability.deleted_at.is_(None)
        )

        if teacher_id:
            query = query.filter(TeacherUnavailability.teacher_id == teacher_id)

        total = query.count()
        records = (
            query
            .order_by(TeacherUnavailability.created_at.desc())
            .offset((page - 1) * limit)
            .limit(limit)
            .all()
        )

        items = [TeacherUnavailabilityResponse.model_validate(r) for r in records]

        return PaginationResponse(
            data=items,
            meta=PaginationMetadata(
                page=page,
                limit=limit,
                total=total,
                total_pages=math.ceil(total / limit) if limit > 0 else 0,
            ),
        )

    def delete_teacher_unavailability(
        self, db: Session, record_id: UUID, owner_id: Optional[UUID] = None
    ) -> Dict[str, Any]:
        """Soft delete a teacher unavailability record."""
        record = db.query(TeacherUnavailability).filter(
            TeacherUnavailability.id == record_id,
            TeacherUnavailability.deleted_at.is_(None),
        ).first()
        if not record:
            raise HTTPException(404, "Teacher unavailability record not found")

        if owner_id is not None and record.teacher_id != owner_id:
            raise HTTPException(403, "Not enough permissions")

        record.deleted_at = datetime.now(timezone.utc)
        db.commit()

        return {"success": True, "message": "Đã xóa lịch bận"}

    # ================================================================
    # PRIVATE: Load data from DB → GA engine input
    # ================================================================

    def _load_csop_inputs(
        self, db: Session, request: GAScheduleRequest,
    ):
        """
        Load DB entities into 5D CSOP dataclasses (HC1-HC9, teacher attributes,
        room buffers/equipment, course durations/quotas, weekly patterns).
        """
        from app.models.academic import Course
        from app.services.schedule.models import (
            ClassInput, OperatingHoursConfig, RoomInput, ScheduleConfig,
            TeacherInput, UnavailabilityWindow, time_to_minutes,
        )

        # 1. Load schedulable classes
        query = db.query(Class).filter(
            Class.status.in_(SCHEDULABLE_CLASS_STATUSES),
            Class.deleted_at.is_(None),
        )
        if request.class_ids:
            query = query.filter(Class.id.in_(request.class_ids))
        classes_db = query.all()

        # Preferences & additional unavailabilities from request
        pref_map: Dict[UUID, str] = {}
        if getattr(request, "class_preferences", None):
            for cp in request.class_preferences:
                pref_map[cp.class_id] = cp.preferred_time_period

        center_cfg = schedule_config_service.get_config(db)

        additional_unavail: Dict[UUID, List[Dict]] = {}
        if getattr(request, "class_unavailabilities", None):
            for cu in request.class_unavailabilities:
                cid = cu.class_id if hasattr(cu, "class_id") else cu.get("class_id")
                day = cu.day if hasattr(cu, "day") else cu.get("day")
                slots = cu.slots if hasattr(cu, "slots") else cu.get("slots")
                cu_start = cu.start_time if hasattr(cu, "start_time") else cu.get("start_time")
                cu_end = cu.end_time if hasattr(cu, "end_time") else cu.get("end_time")
                if not cid or not day:
                    continue
                rule: Dict[str, Any] = {"day": day.lower()}
                if slots:
                    rule["slots"] = list(slots)
                if cu_start is not None and cu_end is not None:
                    rule["start_time"] = cu_start.strftime("%H:%M") if isinstance(cu_start, time) else str(cu_start)
                    rule["end_time"] = cu_end.strftime("%H:%M") if isinstance(cu_end, time) else str(cu_end)
                additional_unavail.setdefault(cid, []).append(rule)

        course_ids = {c.course_id for c in classes_db if c.course_id}
        courses_by_id = {
            co.id: co
            for co in (db.query(Course).filter(Course.id.in_(course_ids)).all() if course_ids else [])
        }

        csop_classes: List[ClassInput] = []
        teacher_ids_needed: set = set()
        for c in classes_db:
            co = courses_by_id.get(c.course_id)
            pref_slots = c.preferred_slots or []
            unavail_slots = list(c.unavailable_slots or [])
            if isinstance(pref_slots, str):
                try:
                    pref_slots = json.loads(pref_slots)
                except Exception:
                    pref_slots = []
            if isinstance(unavail_slots, str):
                try:
                    unavail_slots = json.loads(unavail_slots)
                except Exception:
                    unavail_slots = []
            if c.id in additional_unavail:
                unavail_slots.extend(additional_unavail[c.id])

            preferred = pref_map.get(c.id)
            if not preferred and pref_slots:
                preferred = self._infer_preferred_period(pref_slots, center_cfg=center_cfg)

            elig_teachers = list(getattr(c, "eligible_teacher_ids", None) or [])
            if not elig_teachers and c.teacher_id:
                elig_teachers = [c.teacher_id]
            for tid in elig_teachers:
                teacher_ids_needed.add(tid)

            raw_cls_dur = getattr(c, "session_duration_minutes", None)
            cls_dur = raw_cls_dur if isinstance(raw_cls_dur, int) and not isinstance(raw_cls_dur, bool) else None
            raw_course_dur = getattr(co, "session_duration_minutes", None) if co else None
            course_dur = (
                raw_course_dur
                if isinstance(raw_course_dur, int) and not isinstance(raw_course_dur, bool)
                else None
            )
            dur_min = cls_dur or course_dur or 90

            shared_groups = [c.shared_student_group_id] if getattr(c, "shared_student_group_id", None) else []

            csop_classes.append(ClassInput(
                class_id=c.id,
                class_name=c.name,
                eligible_teacher_ids=elig_teachers,
                default_teacher_id=c.teacher_id,
                preferred_room_id=c.room_id,
                current_students=c.current_students,
                max_students=c.max_students,
                sessions_per_week=c.sessions_per_week or 2,
                session_duration_minutes=dur_min,
                weekly_pattern=getattr(c, "weekly_pattern", None),
                enforce_same_start_time=bool(getattr(c, "enforce_same_start_time", False)),
                required_room_type=getattr(co, "required_room_type", None) if co else None,
                required_equipment=list(getattr(co, "required_equipment", None) or []) if co else [],
                teacher_quota=dict(getattr(co, "teacher_quota", None) or {}) if co else {},
                shared_student_group_ids=shared_groups,
                preferred_time_period=preferred,
                preferred_slots=pref_slots if isinstance(pref_slots, list) else [],
                unavailable_slots=unavail_slots if isinstance(unavail_slots, list) else [],
            ))

        # 2. Load rooms
        rooms_db = db.query(Room).filter(Room.status == "available", Room.deleted_at.is_(None)).all()
        csop_rooms = [
            RoomInput(
                room_id=r.id,
                name=r.name,
                capacity=r.capacity,
                room_type=r.room_type.value if hasattr(r.room_type, "value") else str(r.room_type),
                equipment=list(r.equipment or []),
                changeover_buffer_minutes=int(getattr(r, "changeover_buffer_minutes", 0) or 0),
                status=r.status.value if hasattr(r.status, "value") else str(r.status),
                unavailability_windows=self._parse_room_unavailability_windows(
                    getattr(r, "unavailable_slots", None)
                ),
            )
            for r in rooms_db
        ]

        # 3. Load teachers + unavailability
        unavail_records = db.query(TeacherUnavailability).filter(TeacherUnavailability.deleted_at.is_(None)).all()
        unavail_by_t: Dict[UUID, List[UnavailabilityWindow]] = {}
        for rec in unavail_records:
            teacher_ids_needed.add(rec.teacher_id)
            rec_start = getattr(rec, "start_time", None)
            rec_end = getattr(rec, "end_time", None)
            start_min = time_to_minutes(rec_start) if isinstance(rec_start, time) else None
            end_min = time_to_minutes(rec_end) if isinstance(rec_end, time) else None
            win = UnavailabilityWindow(
                specific_date=None if rec.is_recurring else rec.unavailable_date,
                day_of_week=rec.day_of_week if rec.is_recurring else None,
                start_minute=start_min,
                end_minute=end_min,
                blocked_slots=rec.time_slots or None,
                reason=rec.reason,
            )
            unavail_by_t.setdefault(rec.teacher_id, []).append(win)

        teachers_db = (
            db.query(User).filter(User.id.in_(teacher_ids_needed), User.deleted_at.is_(None)).all()
            if teacher_ids_needed else []
        )
        csop_teachers: List[TeacherInput] = []
        for t in teachers_db:
            prof = dict(getattr(t, "scheduling_profile", None) or {})
            csop_teachers.append(TeacherInput(
                teacher_id=t.id,
                name=f"{t.first_name} {t.last_name}",
                teacher_type=getattr(t, "teacher_type", None) or "local",
                contract_type=getattr(t, "contract_type", None) or "full_time",
                max_daily_minutes=int(prof.get("max_daily_minutes", 360)),
                max_weekly_minutes=int(prof.get("max_weekly_minutes", 1500)),
                min_weekly_minutes=int(prof.get("min_weekly_minutes", 0)),
                qualified_course_types=list(prof.get("qualified_course_types", [])),
                qualified_levels=list(prof.get("qualified_levels", [])),
                preferred_time_period=prof.get("preferred_time_period"),
                unavailability_windows=unavail_by_t.get(t.id, []),
            ))

        fixed_slots = {
            s.slot_number: (
                int(s.start_time.split(":")[0]) * 60 + int(s.start_time.split(":")[1]),
                int(s.end_time.split(":")[0]) * 60 + int(s.end_time.split(":")[1]),
            )
            for s in center_cfg.slot_template
        }
        open_h, open_m = (int(x) for x in center_cfg.open_time.split(":"))
        close_h, close_m = (int(x) for x in center_cfg.close_time.split(":"))
        break_wins = [
            (
                int(bw.start.split(":")[0]) * 60 + int(bw.start.split(":")[1]),
                int(bw.end.split(":")[0]) * 60 + int(bw.end.split(":")[1]),
            )
            for bw in center_cfg.break_windows
        ]
        period_ranges = {
            p.key: (
                int(p.start.split(":")[0]) * 60 + int(p.start.split(":")[1]),
                int(p.end.split(":")[0]) * 60 + int(p.end.split(":")[1]),
            )
            for p in center_cfg.periods
        }
        op_hours = OperatingHoursConfig(
            open_minute=open_h * 60 + open_m,
            close_minute=close_h * 60 + close_m,
            break_windows=break_wins,
            grid_step_minutes=center_cfg.grid_step_minutes,
            scheduling_mode=getattr(request, "scheduling_mode", "fixed_slot"),
            fixed_slots=fixed_slots,
            period_ranges=period_ranges,
        )

        fields_set = getattr(request, "model_fields_set", set()) or set()
        w_consec = (
            request.w_consec
            if request.w_consec is not None
            else (
                request.penalty_consecutive_limit
                if "penalty_consecutive_limit" in fields_set
                else 10.0
            )
        )
        w_compact = request.w_compact if request.w_compact is not None else 8.0
        w_pref = (
            request.w_pref
            if request.w_pref is not None
            else (
                request.penalty_time_preference
                if "penalty_time_preference" in fields_set
                else 5.0
            )
        )
        w_cap = (
            request.w_cap
            if request.w_cap is not None
            else (
                request.penalty_room_utilization
                if "penalty_room_utilization" in fields_set
                else 3.0
            )
        )

        if getattr(request, "paired_class_ids", None):
            logger.warning(
                "paired_class_ids received (%d pairs) but CSOP solver optimizes Z_core "
                "(P_consec/P_compact/P_pref/P_cap) and does not currently enforce paired_class_ids.",
                len(request.paired_class_ids),
            )

        baseline_assignments: List[Dict[str, Any]] = []
        w_stab = float(getattr(request, "w_stab", 0.0) or 0.0)
        if w_stab > 0:
            q_base = db.query(ClassSession).filter(
                ClassSession.session_date >= request.start_date,
                ClassSession.session_date <= request.end_date,
                ClassSession.deleted_at.is_(None),
                ClassSession.status != "cancelled",
            )
            target_class_ids = [c.class_id for c in csop_classes]
            if target_class_ids:
                q_base = q_base.filter(ClassSession.class_id.in_(target_class_ids))
            for s in q_base.all():
                baseline_assignments.append(
                    {
                        "class_id": str(s.class_id),
                        "session_date": s.session_date.isoformat(),
                        "start_minute": time_to_minutes(s.start_time) if s.start_time else 0,
                        "room_id": str(s.room_id) if s.room_id else "",
                    }
                )

        sched_config = ScheduleConfig(
            population_size=request.population_size,
            generations=request.generations,
            crossover_rate=request.crossover_rate,
            mutation_rate=request.mutation_rate,
            w_consec=w_consec,
            w_compact=w_compact,
            w_pref=w_pref,
            w_cap=w_cap,
            w_stab=w_stab,
            w_load=float(getattr(request, "w_load", 0.0) or 0.0),
            time_limit_seconds=getattr(request, "time_limit_seconds", 30.0),
            solver_seed=getattr(request, "solver_seed", None),
            num_search_workers=int(getattr(request, "num_search_workers", 4) or 4),
            hint_direction=getattr(request, "hint_direction", "cpsat_to_population") or "cpsat_to_population",
            enable_repair=bool(getattr(request, "enable_repair", True)),
            enable_adaptive_mutation=bool(getattr(request, "enable_adaptive_mutation", True)),
            baseline_assignments=baseline_assignments,
        )
        return csop_classes, csop_rooms, csop_teachers, op_hours, sched_config

    def _load_ga_inputs(
        self, db: Session, request: GAScheduleRequest,
    ) -> Tuple[List[GAClassInput], List[GARoomInput], GAConstraintInput]:
        """
        Load all necessary data from DB and convert to GA dataclasses.
        """
        # --- 1. Load classes ---
        query = db.query(Class).filter(
            Class.status == "active",
            Class.deleted_at.is_(None),
        )
        if request.class_ids:
            query = query.filter(Class.id.in_(request.class_ids))

        classes_db = query.all()

        classes_input = []

        # Build preference map from request
        pref_map: Dict[UUID, str] = {}
        if hasattr(request, 'class_preferences') and request.class_preferences:
            for cp in request.class_preferences:
                pref_map[cp.class_id] = cp.preferred_time_period

        # Build additional class unavailabilities map from request
        additional_unavail: Dict[UUID, List[Dict]] = {}
        if hasattr(request, 'class_unavailabilities') and request.class_unavailabilities:
            for cu in request.class_unavailabilities:
                cid = cu.class_id if hasattr(cu, 'class_id') else cu.get('class_id')
                day = cu.day if hasattr(cu, 'day') else cu.get('day')
                slots = cu.slots if hasattr(cu, 'slots') else cu.get('slots')
                if cid and day and slots:
                    additional_unavail.setdefault(cid, []).append({
                        "day": day.lower(),
                        "slots": slots
                    })

        for c in classes_db:
            pref_slots = c.preferred_slots or []
            unavail_slots = c.unavailable_slots or []

            if isinstance(pref_slots, str):
                import json
                try:
                    pref_slots = json.loads(pref_slots)
                except Exception:
                    pref_slots = []
            if isinstance(unavail_slots, str):
                import json
                try:
                    unavail_slots = json.loads(unavail_slots)
                except Exception:
                    unavail_slots = []

            # Merge additional unavailabilities from request
            if c.id in additional_unavail:
                unavail_slots.extend(additional_unavail[c.id])

            # preferred_time_period: 1) request param → 2) infer from preferred_slots → 3) None
            preferred = pref_map.get(c.id)
            if not preferred and pref_slots:
                preferred = self._infer_preferred_period(pref_slots)

            classes_input.append(GAClassInput(
                class_id=c.id,
                class_name=c.name,
                teacher_id=c.teacher_id,
                room_id=c.room_id,
                max_students=c.max_students,
                current_students=c.current_students,
                sessions_per_week=c.sessions_per_week or 2,
                preferred_slots=pref_slots if isinstance(pref_slots, list) else [],
                unavailable_slots=unavail_slots if isinstance(unavail_slots, list) else [],
                preferred_time_period=preferred,
            ))

        # --- 2. Load rooms ---
        rooms_db = db.query(Room).filter(
            Room.status == "available",
            Room.deleted_at.is_(None),
        ).all()

        rooms_input = [
            GARoomInput(room_id=r.id, name=r.name, capacity=r.capacity)
            for r in rooms_db
        ]

        # --- 3. Load constraints ---

        # Teacher unavailability
        teacher_unavail: Dict[UUID, List[Tuple[date, List[int]]]] = {}
        unavail_records = db.query(TeacherUnavailability).filter(
            TeacherUnavailability.deleted_at.is_(None)
        ).all()

        for rec in unavail_records:
            tid = rec.teacher_id
            if tid not in teacher_unavail:
                teacher_unavail[tid] = []

            if rec.is_recurring and rec.day_of_week is not None:
                # Expand recurring to actual dates in the range
                from datetime import timedelta
                d = request.start_date
                while d <= request.end_date:
                    if d.weekday() == rec.day_of_week:
                        teacher_unavail[tid].append((d, rec.time_slots or []))
                    d += timedelta(days=1)
            elif rec.unavailable_date:
                if request.start_date <= rec.unavailable_date <= request.end_date:
                    teacher_unavail[tid].append(
                        (rec.unavailable_date, rec.time_slots or [])
                    )

        # Paired classes from request
        paired: List[Tuple[UUID, UUID]] = []
        if request.paired_class_ids:
            for pair in request.paired_class_ids:
                if len(pair) == 2:
                    paired.append((pair[0], pair[1]))

        # Existing sessions (for preserve-existing soft constraint)
        existing_sessions_db = db.query(ClassSession).filter(
            ClassSession.session_date >= request.start_date,
            ClassSession.session_date <= request.end_date,
            ClassSession.status.in_(["scheduled", "in_progress"]),
            ClassSession.deleted_at.is_(None),
        ).all()

        existing_sessions = [
            {
                "class_id": s.class_id,
                "session_date": s.session_date,
                "time_slots": s.time_slots or [],
                "room_id": s.room_id,
            }
            for s in existing_sessions_db
        ]

        constraints = GAConstraintInput(
            teacher_unavailability=teacher_unavail,
            class_fixed_times={},  # No longer used — preferred_slots is soft
            paired_classes=paired,
            exam_dates={},  # No exam_dates feature yet
            existing_sessions=existing_sessions,
        )

        return classes_input, rooms_input, constraints

    @staticmethod
    def _infer_preferred_period(preferred_slots: list, center_cfg: Any = None):
        """Suy ra buổi chủ đạo từ preferred_slots JSONB (theo slot_template động nếu có)."""
        from app.services.schedule.genetic_algorithm import TIME_PERIODS
        all_slots = []
        for rule in preferred_slots:
            if isinstance(rule, dict):
                all_slots.extend(rule.get("slots", []))
        if not all_slots:
            return None
        slot_set = set(all_slots)
        if center_cfg is not None and getattr(center_cfg, "slot_template", None):
            dynamic_periods: Dict[str, set] = {}
            for s in center_cfg.slot_template:
                dynamic_periods.setdefault(s.period, set()).add(s.slot_number)
            for period_name, period_slots in dynamic_periods.items():
                if slot_set.issubset(period_slots):
                    return period_name
            return None
        for period_name, period_slots in TIME_PERIODS.items():
            if slot_set.issubset(period_slots):
                return period_name
        return None

    def _update_class_preferred_slots(self, db, proposals) -> None:
        """Update classes.preferred_slots with the new weekly pattern from GA results."""
        from collections import defaultdict
        from app.services.schedule.genetic_algorithm import DAYS

        class_patterns: Dict[UUID, Dict[str, set]] = defaultdict(lambda: defaultdict(set))
        for p in proposals:
            day_name = DAYS[p.session_date.weekday()]
            for slot in (p.time_slots or []):
                class_patterns[p.class_id][day_name].add(slot)

        for class_id, day_slots in class_patterns.items():
            new_preferred = [
                {"day": day, "slots": sorted(slots)}
                for day, slots in sorted(day_slots.items(), key=lambda x: DAYS.index(x[0]))
            ]
            cls = db.query(Class).filter(Class.id == class_id).first()
            if cls:
                cls.preferred_slots = new_preferred


# Singleton instance
ga_schedule_service = GAScheduleService()
