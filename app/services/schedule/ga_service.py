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
from datetime import date, time, datetime, timezone
from typing import Any, Dict, List, Optional, Tuple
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
    GAScheduleRequest,
    GASessionProposal,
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

from app.services.system.notification_service import notification_service
from app.schemas.system.notification import NotificationCreate
from app.models.notification import NotificationType, NotificationPriority

from app.core.database import SessionLocal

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

    # ================================================================
    # RUN GA
    # ================================================================


    @staticmethod
    def _build_input_snapshot(
        db: Session,
        start_date: date,
        end_date: date,
        class_ids: Optional[List[UUID]] = None,
    ) -> Tuple[Dict[str, Any], str]:
        """Build deterministic input snapshot & SHA-256 version hash for STALE_INPUT detection."""
        q_cls = db.query(Class).filter(Class.deleted_at.is_(None), Class.status.in_(["scheduled", "active", "open", "ongoing"]))
        if class_ids:
            q_cls = q_cls.filter(Class.id.in_(class_ids))
        cls_rows = q_cls.order_by(Class.id).all()
        room_rows = db.query(Room).filter(Room.deleted_at.is_(None)).order_by(Room.id).all()
        unavail_rows = db.query(TeacherUnavailability).filter(TeacherUnavailability.deleted_at.is_(None)).all()

        snapshot = {
            "start_date": start_date.isoformat(),
            "end_date": end_date.isoformat(),
            "classes": [
                {
                    "id": str(c.id),
                    "teacher_id": str(c.teacher_id),
                    "current_students": c.current_students,
                    "sessions_per_week": c.sessions_per_week,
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
                }
                for r in room_rows
            ],
            "unavailability_count": len(unavail_rows),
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

        if old_snap.get("unavailability_count") != new_snap.get("unavailability_count"):
            diff["teacher_unavailability_changed"] = True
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
        config_dict = {
            "algorithm_type": request.algorithm_type,
            "population_size": request.population_size,
            "generations": request.generations,
            "crossover_rate": request.crossover_rate,
            "mutation_rate": request.mutation_rate,
            "elitism_count": 5,
            "tournament_size": 5,
            "penalties": {
                "consecutive_limit": request.penalty_consecutive_limit,
                "paired_classes": request.penalty_paired_classes,
                "time_preference": request.penalty_time_preference,
                "room_utilization": request.penalty_room_utilization,
                "preserve_existing": request.penalty_preserve_existing,
            },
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

            # Mark as running
            ga_run.status = GARunStatus.RUNNING
            ga_run.started_at = datetime.now(timezone.utc)
            bg_db.commit()

            try:
                # Load unified 5D CSOP inputs
                csop_classes, csop_rooms, csop_teachers, op_hours, sched_config = self._load_csop_inputs(
                    bg_db, request
                )
                if not csop_classes:
                    raise ValueError("No active classes found to schedule")

                date_range = (request.start_date, request.end_date)
                alg = getattr(request, "algorithm_type", "CP_SAT")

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

                # Handle non-feasible / unknown outcomes without publishing proposals
                if csop_res.solver_status == "NO_FEASIBLE":
                    ga_run.status = GARunStatus.NO_FEASIBLE
                    ga_run.solver_status = "NO_FEASIBLE"
                    ga_run.hard_violations = csop_res.hard_violations
                    ga_run.soft_score = round(csop_res.objective_z, 4)
                    ga_run.best_fitness = -csop_res.objective_z
                    ga_run.generations_run = csop_res.generations_run
                    ga_run.penalty_breakdown = csop_res.penalty_breakdown.to_dict()
                    ga_run.runtime_total = csop_res.runtime_total
                    ga_run.runtime_ga = csop_res.runtime_ga
                    ga_run.runtime_cpsat = csop_res.runtime_cpsat
                    ga_run.time_to_first_feasible = csop_res.time_to_first_feasible
                    ga_run.cpsat_call_count = csop_res.cpsat_call_count
                    ga_run.error_message = f"GA không tìm được nghiệm khả thi trong {sched_config.time_limit_seconds}s ({csop_res.hard_violations} vi phạm cứng)."
                    ga_run.completed_at = datetime.now(timezone.utc)
                    bg_db.commit()
                    logger.warning(f"GA run {run_id} ended with NO_FEASIBLE")
                    return

                if csop_res.solver_status in ("INFEASIBLE", "UNKNOWN") or not csop_res.assignments:
                    ga_run.status = GARunStatus.FAILED
                    ga_run.solver_status = csop_res.solver_status
                    ga_run.runtime_total = csop_res.runtime_total
                    ga_run.runtime_ga = csop_res.runtime_ga
                    ga_run.runtime_cpsat = csop_res.runtime_cpsat
                    ga_run.cpsat_call_count = csop_res.cpsat_call_count
                    ga_run.error_message = (
                        "Dữ liệu đầu vào xung đột: không tồn tại lịch thỏa toàn bộ HC1-HC9."
                        if csop_res.solver_status == "INFEASIBLE"
                        else f"Bộ giải chưa tìm được nghiệm hợp lệ trước giới hạn thời gian (status={csop_res.solver_status})."
                    )
                    ga_run.completed_at = datetime.now(timezone.utc)
                    bg_db.commit()
                    logger.warning(f"Run {run_id} ended with {csop_res.solver_status}")
                    return

                # Persist feasible/optimal proposals
                for a in csop_res.assignments:
                    proposal = GAScheduleProposal(
                        ga_run_id=run_id,
                        class_id=a.class_id,
                        teacher_id=a.teacher_id,
                        room_id=a.room_id,
                        session_date=a.session_date,
                        time_slots=a.time_slots if a.time_slots else [1],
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
                    },
                }

                cfg = dict(ga_run.config or {})
                cfg["runtime"] = csop_res.runtime_total
                cfg["algorithm_type"] = alg
                ga_run.config = cfg
                bg_db.commit()

                logger.info(
                    f"Run {run_id} ({alg}) completed: status={csop_res.solver_status}, "
                    f"sessions={len(csop_res.assignments)}, Z_core={csop_res.objective_z_core:.4f}"
                )

            except Exception as e:
                logger.exception(f"GA run {run_id} failed: {e}")
                ga_run.status = GARunStatus.FAILED
                ga_run.error_message = str(e)
                ga_run.completed_at = datetime.now(timezone.utc)
                bg_db.commit()

        except Exception as e:
            logger.exception(f"GA background task critical error: {e}")
        finally:
            bg_db.close()

    # ================================================================
    # QUERY RESULTS
    # ================================================================

    def get_run_result(self, db: Session, run_id: UUID) -> GARunDetailResponse:
        """Get detailed result of a GA run including all proposals."""
        ga_run = db.query(GARun).filter(GARun.id == run_id, GARun.deleted_at.is_(None)).first()
        if not ga_run:
            raise HTTPException(404, "GA run not found")

        # Load proposals with relationships
        proposals = (
            db.query(GAScheduleProposal)
            .filter(GAScheduleProposal.ga_run_id == run_id)
            .all()
        )

        # Build session proposals with names
        sessions = []
        conflicts = []
        for p in proposals:
            # Get names via relationships
            cls = db.query(Class).filter(Class.id == p.class_id).first()
            teacher = db.query(User).filter(User.id == p.teacher_id).first()
            room = db.query(Room).filter(Room.id == p.room_id).first() if p.room_id else None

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

        return GARunDetailResponse(
            run_id=ga_run.id,
            status=status_str,
            review_status=review_status,
            algorithm_type=algorithm_type,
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
        )

    def get_run_history(
        self, db: Session, page: int = 1, limit: int = 20,
    ) -> PaginationResponse[GARunResponse]:
        """Get paginated list of GA runs."""
        query = db.query(GARun).filter(GARun.deleted_at.is_(None))
        total = query.count()

        runs = (
            query
            .order_by(GARun.created_at.desc())
            .offset((page - 1) * limit)
            .limit(limit)
            .all()
        )

        items = []
        for r in runs:
            summary = r.result_summary or {}
            status_str = r.status.value if isinstance(r.status, GARunStatus) else r.status
            review_status = None
            if status_str == "completed":
                review_status = "CLEAN" if (r.hard_violations or 0) == 0 else "HAS_CONFLICT"

            # Extract algorithm_type from config JSONB
            algorithm_type = None
            if r.config:
                algorithm_type = r.config.get("algorithm_type")

            items.append(GARunResponse(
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
                runtime=r.config.get("runtime") if r.config else None,
            ))

        return PaginationResponse(
            data=items,
            meta=PaginationMetadata(
                page=page,
                limit=limit,
                total=total,
                total_pages=math.ceil(total / limit) if limit > 0 else 0,
            ),
        )

    # ================================================================
    # APPLY PROPOSAL
    # ================================================================

    def apply_ga_proposal(self, db: Session, run_id: UUID) -> GAApplyResponse:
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
        capacity_map = schedule_apply_repository.get_capacity_map(db, class_ids, room_ids)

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

            proposal_slots = set(proposal.time_slots or [])
            for other in date_proposals[proposal.session_date]:
                if other.id == proposal.id or not proposal_slots.intersection(other.time_slots or []):
                    continue
                if proposal.teacher_id == other.teacher_id or (
                    proposal.room_id is not None and proposal.room_id == other.room_id
                ):
                    db.rollback()
                    raise HTTPException(409, "Đề xuất có buổi trùng giáo viên hoặc phòng học.")

            for existing in existing_by_date.get(proposal.session_date, []):
                existing_status = getattr(existing.status, "value", existing.status)
                if existing_status == "cancelled" or not proposal_slots.intersection(existing.time_slots or []):
                    continue
                if existing.class_id == proposal.class_id or existing.teacher_id == proposal.teacher_id or (
                    proposal.room_id is not None and existing.room_id == proposal.room_id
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

            db.flush()
            db.commit()

            # Send notifications in a separate session to avoid blocking
            self._send_apply_notifications(created_sessions)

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

            for session in created_sessions:
                # Notify teacher
                cls = noti_db.query(Class).filter(Class.id == session.class_id).first()
                class_name = cls.name if cls else "Unknown"

                teacher_noti = NotificationCreate(
                    user_id=session.teacher_id,
                    title="Lịch dạy mới đã được xếp (GA)",
                    content=(
                        f"Bạn có buổi dạy lớp {class_name} "
                        f"vào {session.session_date} "
                        f"{session.start_time}-{session.end_time}"
                    ),
                    notification_type=NotificationType.SCHEDULE_CHANGE,
                    priority=NotificationPriority.NORMAL,
                    action_url="",
                )
                notification_service.send_notification_sync(db=noti_db, noti_info=teacher_noti)

                # Notify students
                if session.class_id not in students_cache:
                    students_cache[session.class_id] = (
                        noti_db.query(User)
                        .join(ClassEnrollment, ClassEnrollment.student_id == User.id)
                        .filter(
                            ClassEnrollment.class_id == session.class_id,
                            User.deleted_at.is_(None),
                            ClassEnrollment.deleted_at.is_(None),
                        )
                        .all()
                    )

                for student in students_cache[session.class_id]:
                    student_noti = NotificationCreate(
                        user_id=student.id,
                        title="Lịch học mới (GA)",
                        content=(
                            f"Lớp {class_name} có buổi học "
                            f"vào {session.session_date} "
                            f"{session.start_time}-{session.end_time}"
                        ),
                        notification_type=NotificationType.SCHEDULE_CHANGE,
                        priority=NotificationPriority.NORMAL,
                        action_url="",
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

        # 1. Load active classes
        query = db.query(Class).filter(
            Class.status == "active",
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

        additional_unavail: Dict[UUID, List[Dict]] = {}
        if getattr(request, "class_unavailabilities", None):
            for cu in request.class_unavailabilities:
                cid = cu.class_id if hasattr(cu, "class_id") else cu.get("class_id")
                day = cu.day if hasattr(cu, "day") else cu.get("day")
                slots = cu.slots if hasattr(cu, "slots") else cu.get("slots")
                if cid and day and slots:
                    additional_unavail.setdefault(cid, []).append({"day": day.lower(), "slots": slots})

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
                preferred = self._infer_preferred_period(pref_slots)

            elig_teachers = list(getattr(c, "eligible_teacher_ids", None) or [])
            if not elig_teachers and c.teacher_id:
                elig_teachers = [c.teacher_id]
            for tid in elig_teachers:
                teacher_ids_needed.add(tid)

            dur_min = getattr(co, "session_duration_minutes", None) or 90
            sched_mode = getattr(request, "scheduling_mode", "fixed_slot")
            if sched_mode == "fixed_slot":
                dur_min = 90  # Fixed slots are 90m blocks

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
            )
            for r in rooms_db
        ]

        # 3. Load teachers + unavailability
        unavail_records = db.query(TeacherUnavailability).filter(TeacherUnavailability.deleted_at.is_(None)).all()
        unavail_by_t: Dict[UUID, List[UnavailabilityWindow]] = {}
        for rec in unavail_records:
            teacher_ids_needed.add(rec.teacher_id)
            win = UnavailabilityWindow(
                specific_date=None if rec.is_recurring else rec.unavailable_date,
                day_of_week=rec.day_of_week if rec.is_recurring else None,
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
            ts.slot_number: (time_to_minutes(ts.start_time), time_to_minutes(ts.end_time))
            for ts in SYSTEM_TIME_SLOTS
        }
        op_hours = OperatingHoursConfig(
            open_minute=min((s[0] for s in fixed_slots.values()), default=8 * 60),
            close_minute=max((s[1] for s in fixed_slots.values()), default=21 * 60 + 30),
            break_windows=[] if getattr(request, "scheduling_mode", "fixed_slot") == "fixed_slot" else [(11 * 60 + 30, 13 * 60 + 30)],
            scheduling_mode=getattr(request, "scheduling_mode", "fixed_slot"),
            fixed_slots=fixed_slots,
        )

        sched_config = ScheduleConfig(
            population_size=request.population_size,
            generations=request.generations,
            crossover_rate=request.crossover_rate,
            mutation_rate=request.mutation_rate,
            time_limit_seconds=getattr(request, "time_limit_seconds", 30.0),
            w_stab=getattr(request, "w_stab", 0.0),
            w_load=getattr(request, "w_load", 0.0),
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
    def _infer_preferred_period(preferred_slots: list):
        """Suy ra buổi chủ đạo từ preferred_slots JSONB."""
        from app.services.schedule.genetic_algorithm import TIME_PERIODS
        all_slots = []
        for rule in preferred_slots:
            if isinstance(rule, dict):
                all_slots.extend(rule.get("slots", []))
        if not all_slots:
            return None
        slot_set = set(all_slots)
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
