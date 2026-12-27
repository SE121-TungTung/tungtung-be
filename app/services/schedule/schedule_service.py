# app/services/schedule.py
from sqlalchemy.orm import Session
from fastapi import HTTPException, BackgroundTasks
from typing import List, Tuple, Optional, Dict, Any, Union
from datetime import timedelta, date, time
from uuid import UUID
import logging

from app.schemas.schedule.schedule import (
    TimeSlot, ScheduleGenerateRequest, ScheduleProposal, 
    SessionProposal, ConflictInfo, SessionCreate, SessionUpdate, MakeupSessionCreate, SessionResponse,
    WeeklySchedule, WeeklySession, CalendarSession, CalendarScheduleResponse
)

from app.models.academic import Room
from app.models.session_attendance import ClassSession
from app.models.academic import Class, ClassEnrollment
from app.models.user import User

from app.repositories.user import user_repository
from app.repositories.room import room_repository
from app.repositories.class_session import class_repository
from app.repositories.class_session import class_session_repository
from app.repositories.schedule_apply import schedule_apply_repository
from app.core import config

from app.services.system.notification_service import notification_service
from app.services.schedule.models import minutes_to_time, times_overlap
from app.services.schedule.schedule_config_service import schedule_config_service
from app.schemas.system.notification import NotificationCreate
from app.models.notification import NotificationType, NotificationPriority

import math
import random
import json

from app.core.database import SessionLocal

DEFAULT_MAX_SLOT_PER_SESSION = config.settings.DEFAULT_MAX_SLOT_PER_SESSION

logger = logging.getLogger(__name__)

# System time slots configuration (Cần được quản lý tốt hơn, nhưng giữ tạm thời)
SYSTEM_TIME_SLOTS = [
    TimeSlot(slot_number=1, start_time=time(8, 0), end_time=time(9, 30)),
    TimeSlot(slot_number=2, start_time=time(9, 45), end_time=time(11, 15)),
    TimeSlot(slot_number=3, start_time=time(13, 0), end_time=time(14, 30)),
    TimeSlot(slot_number=4, start_time=time(14, 45), end_time=time(16, 15)),
    TimeSlot(slot_number=5, start_time=time(18, 0), end_time=time(19, 30)),
    TimeSlot(slot_number=6, start_time=time(19, 45), end_time=time(21, 15)),
]

DEFAULT_SLOTS_TO_TRY = []
DAYS = ['monday', 'tuesday', 'wednesday', 'thursday', 'friday', 'saturday', 'sunday']
MAX_SLOT_NUMBER = 6 # Dựa trên SYSTEM_TIME_SLOTS có 6 tiết

for day in DAYS:
    # 1. Khối 1 Tiết
    for start in range(1, MAX_SLOT_NUMBER + 1):
        DEFAULT_SLOTS_TO_TRY.append({'day': day, 'slots': [start]})

    # 2. Khối 2 Tiết liên tiếp
    for start in range(1, MAX_SLOT_NUMBER): # Dừng ở 5 để lấy [5, 6]
        DEFAULT_SLOTS_TO_TRY.append({'day': day, 'slots': [start, start + 1]})
        
    # 3. Khối 3 Tiết liên tiếp
    for start in range(1, MAX_SLOT_NUMBER - 1): # Dừng ở 4 để lấy [4, 5, 6]
        DEFAULT_SLOTS_TO_TRY.append({'day': day, 'slots': [start, start + 1, start + 2]})

class ScheduleService:
    def __init__(self, class_repo, session_repo, room_repo, user_repo):
        # DI: Nhận các Repository instances
        self.class_repo = class_repo
        self.session_repo = session_repo
        self.room_repo = room_repo
        self.user_repo = user_repo

    # =========================================================================
    # CORE HELPERS
    # =========================================================================
    
    @staticmethod
    def _sessions_overlap(
        req_start: Optional[time],
        req_end: Optional[time],
        req_slots: Optional[List[int]],
        other_start: Optional[time],
        other_end: Optional[time],
        other_slots: Optional[List[int]],
        buffer_minutes: int = 0,
    ) -> bool:
        """Check [start_time, end_time) overlap (with optional buffer); fallback to slot set for legacy mocks."""
        if (
            isinstance(req_start, time)
            and isinstance(req_end, time)
            and isinstance(other_start, time)
            and isinstance(other_end, time)
        ):
            return times_overlap(
                req_start, req_end, other_start, other_end, buffer_minutes=buffer_minutes
            )
        return bool(set(req_slots or []) & set(other_slots or []))

    def _resolve_req_times(
        self,
        db: Optional[Session],
        time_slots: Optional[List[int]],
        start_time: Optional[time],
        end_time: Optional[time],
    ) -> Tuple[Optional[time], Optional[time]]:
        if isinstance(start_time, time) and isinstance(end_time, time):
            return start_time, end_time
        if time_slots:
            return self._get_time_range(time_slots, db=db)
        return None, None

    def _get_room_buffer(self, db: Session, room_id: UUID) -> int:
        room = self.room_repo.get(db, room_id) if self.room_repo else None
        raw = getattr(room, "changeover_buffer_minutes", 0) if room is not None else 0
        return raw if isinstance(raw, int) and not isinstance(raw, bool) else 0

    def _check_teacher_conflict(
        self,
        db: Session,
        teacher_id: UUID,
        session_date: date,
        time_slots: Optional[List[int]] = None,
        exclude_session_id: UUID = None,
        proposed_sessions: List[SessionProposal] = None,
        *,
        start_time: Optional[time] = None,
        end_time: Optional[time] = None,
    ) -> bool:
        """Kiểm tra teacher có bận vào khung giờ [start_time, end_time) này không."""
        req_start, req_end = self._resolve_req_times(db, time_slots, start_time, end_time)

        # 1. Check trong DB (Lịch đã lưu)
        query = db.query(ClassSession).filter(
            ClassSession.session_date == session_date,
            ClassSession.deleted_at.is_(None),
            ClassSession.status.in_(['scheduled', 'in_progress'])
        ).filter(
            ((ClassSession.teacher_id == teacher_id) & (ClassSession.substitute_teacher_id.is_(None))) |
            (ClassSession.substitute_teacher_id == teacher_id)
        )

        if exclude_session_id:
            query = query.filter(ClassSession.id != exclude_session_id)

        existing_sessions = query.all()

        for session in existing_sessions:
            if self._sessions_overlap(
                req_start, req_end, time_slots,
                getattr(session, "start_time", None),
                getattr(session, "end_time", None),
                session.time_slots,
                buffer_minutes=0,
            ):
                return True

        if proposed_sessions:
            for p in proposed_sessions:
                if p.teacher_id == teacher_id and p.session_date == session_date:
                    if self._sessions_overlap(
                        req_start, req_end, time_slots,
                        getattr(p, "start_time", None),
                        getattr(p, "end_time", None),
                        p.time_slots,
                        buffer_minutes=0,
                    ):
                        return True

        return False

    def _check_room_conflict(
        self,
        db: Session,
        room_id: UUID,
        session_date: date,
        time_slots: Optional[List[int]] = None,
        exclude_session_id: UUID = None,
        proposed_sessions: List[SessionProposal] = None,
        *,
        start_time: Optional[time] = None,
        end_time: Optional[time] = None,
        buffer_minutes: Optional[int] = None,
    ) -> bool:
        """Kiểm tra phòng có trống trong khung giờ [start_time, end_time) (có tính buffer đổi phòng)."""
        req_start, req_end = self._resolve_req_times(db, time_slots, start_time, end_time)
        buf = (
            max(0, int(buffer_minutes))
            if buffer_minutes is not None
            else self._get_room_buffer(db, room_id)
        )

        # 1. Check trong DB
        query = db.query(ClassSession).filter(
            ClassSession.room_id == room_id,
            ClassSession.session_date == session_date,
            ClassSession.deleted_at.is_(None),
            ClassSession.status.in_(['scheduled', 'in_progress'])
        )

        if exclude_session_id:
            query = query.filter(ClassSession.id != exclude_session_id)

        existing_sessions = query.all()

        for session in existing_sessions:
            if self._sessions_overlap(
                req_start, req_end, time_slots,
                getattr(session, "start_time", None),
                getattr(session, "end_time", None),
                session.time_slots,
                buffer_minutes=buf,
            ):
                return True

        # 2. Check trong RAM
        if proposed_sessions:
            for p in proposed_sessions:
                if p.room_id == room_id and p.session_date == session_date:
                    if self._sessions_overlap(
                        req_start, req_end, time_slots,
                        getattr(p, "start_time", None),
                        getattr(p, "end_time", None),
                        p.time_slots,
                        buffer_minutes=buf,
                    ):
                        return True

        return False

    def _find_available_room(
        self,
        db: Session,
        session_date: date,
        time_slots: Optional[List[int]],
        min_capacity: int,
        proposed_sessions: List[SessionProposal] = None,
        *,
        start_time: Optional[time] = None,
        end_time: Optional[time] = None,
    ) -> Optional[UUID]:
        """Tìm phòng trống phù hợp (ưu tiên phòng nhỏ nhất)."""

        rooms = db.query(Room).filter(
            Room.status == 'available',
            Room.deleted_at == None,
            Room.capacity >= min_capacity
        ).order_by(Room.capacity).all()

        for room in rooms:
            raw_buf = getattr(room, "changeover_buffer_minutes", 0)
            room_buf = raw_buf if isinstance(raw_buf, int) and not isinstance(raw_buf, bool) else 0
            if not self._check_room_conflict(
                db, room.id, session_date, time_slots,
                proposed_sessions=proposed_sessions,
                start_time=start_time,
                end_time=end_time,
                buffer_minutes=room_buf,
            ):
                return room.id

        return None

    def _get_time_range(self, time_slots: List[int], db: Optional[Session] = None) -> Tuple[time, time]:
        """Convert time_slots to (start_time, end_time) using dynamic center schedule config."""
        if not time_slots:
            raise ValueError("time_slots cannot be empty")

        slots = sorted(time_slots)
        slot_map = schedule_config_service.get_slot_map(db)
        for s in slots:
            if s not in slot_map:
                raise ValueError(f"Ca học không hợp lệ: {s}")

        return minutes_to_time(slot_map[slots[0]][0]), minutes_to_time(slot_map[slots[-1]][1])

    def _suggest_alternatives(
        self, db: Session, class_obj: Class, original_date: date, original_slots: List[int], max_slots: int = DEFAULT_MAX_SLOT_PER_SESSION
    ) -> List[Dict[str, Any]]:
        """AI đề xuất giải pháp thay thế (EX1) - dùng mẫu ca động."""
        suggestions = []
        teacher_id = class_obj.teacher_id
        active_slots = schedule_config_service.get_time_slots(db)
        slot_numbers = [s.slot_number for s in active_slots]

        # Suggest 1: Try different time slots same day
        for idx in range(len(slot_numbers)):
            alt_slots = slot_numbers[idx: idx + len(original_slots)]
            if len(alt_slots) != len(original_slots) or alt_slots == original_slots:
                continue

            if not self._check_teacher_conflict(db, teacher_id, original_date, alt_slots):
                room_id = self._find_available_room(db, original_date, alt_slots, class_obj.max_students)
                if room_id:
                    start_time, end_time = self._get_time_range(alt_slots, db=db)
                    suggestions.append({
                        "type": "time_shift",
                        "date": str(original_date),
                        "time_slots": alt_slots,
                        "start_time": str(start_time),
                        "end_time": str(end_time),
                        "room_id": str(room_id)
                    })
                    if len(suggestions) >= 2:
                        break

        # Suggest 2: Try next day
        next_day = original_date + timedelta(days=1)
        if not self._check_teacher_conflict(db, teacher_id, next_day, original_slots):
            room_id = self._find_available_room(db, next_day, original_slots, class_obj.max_students)
            if room_id:
                start_time, end_time = self._get_time_range(original_slots, db=db)
                suggestions.append({
                    "type": "date_shift",
                    "date": str(next_day),
                    "time_slots": original_slots,
                    "start_time": str(start_time),
                    "end_time": str(end_time),
                    "room_id": str(room_id)
                })

        return suggestions[:3]

    # =========================================================================
    # UC MF.3: AUTO-SCHEDULE (Main Feature)
    # =========================================================================
    
    def generate_schedule(
        self, 
        db: Session, 
        request: ScheduleGenerateRequest
    ) -> ScheduleProposal:
        """
        AI tự động tạo schedule proposal.
        Tính sessions cần thiết và xếp ngẫu nhiên nếu không có quy tắc cố định.
        """
        
        # B1: Get classes to schedule
        query = db.query(Class).filter(Class.status == 'active')
        if request.class_ids:
            query = query.filter(Class.id.in_(request.class_ids))
        
        classes = query.all()
        
        if not classes:
            raise HTTPException(400, "No active classes found to schedule")
        
        successful_sessions = []
        conflicts = []
        
        # Tính tổng số tuần và mục tiêu Sessions tổng thể
        duration_days = (request.end_date - request.start_date).days
        total_weeks = duration_days / 7.0 
        
        # Xác định giới hạn slot tối đa
        max_slots_limit = request.max_slots_per_session if request.max_slots_per_session else MAX_SLOT_NUMBER 
        
        # B2: Loop through classes
        for class_obj in classes:
            
            # --- TÍNH TOÁN MỤC TIÊU ---
            sessions_per_week = getattr(class_obj, 'sessions_per_week', 2) 
            target_session_count = math.ceil(sessions_per_week * total_weeks)
            sessions_created_for_class = 0
            
            # B3: Loop through date range
            current_date = request.start_date
            
            while current_date <= request.end_date:
                
                # Điều kiện dừng: Nếu đã tạo đủ số lượng sessions cần thiết
                if sessions_created_for_class >= target_session_count:
                    break 
                
                # 1. Chọn và kiểm tra quy tắc/slots khả dụng
                rule, rule_conflict = self._select_and_validate_rule(
                    class_obj=class_obj,
                    current_date=current_date,
                    max_slots_limit=max_slots_limit,
                    prefer_morning=request.prefer_morning
                )

                if rule_conflict:
                    conflicts.append(rule_conflict)
                    current_date += timedelta(days=1)
                    continue

                if rule:
                    # 2. Thực hiện xếp lịch và kiểm tra tất cả xung đột (DB + Request + MEMORY)
                    result = self._attempt_to_schedule_session(
                        db=db,
                        class_obj=class_obj,
                        current_date=current_date,
                        rule=rule,
                        sessions_created_for_class=sessions_created_for_class,
                        request_conflicts=request.class_conflict,
                        request_teacher_conflicts=request.teacher_conflict,
                        successful_sessions=successful_sessions # <--- FIX 6: Truyền list đã tạo để check chéo
                    )

                    # 3. Xử lý kết quả
                    if isinstance(result, SessionProposal):
                        successful_sessions.append(result)
                        sessions_created_for_class += 1
                    else:
                        conflicts.append(result) # result là ConflictInfo
                
                # Chuyển sang ngày tiếp theo (FIX BUG: Move outside if block to prevent infinite loop)
                current_date += timedelta(days=1)
            
            # --- B4: KIỂM TRA BẤT KHẢ THI ---
            if current_date > request.end_date and sessions_created_for_class < target_session_count:
                raise HTTPException(
                    status_code=409, 
                    detail=f"HARD EXCEPTION: Cannot fulfill target of {target_session_count} sessions for class {class_obj.name} within the given range due to resource conflicts."
                )
        
        # B5: Trả về Proposal
        total_attempts = len(successful_sessions) + len(conflicts)
        
        return ScheduleProposal(
            total_classes=len(classes),
            successful_sessions=len(successful_sessions),
            conflict_count=len(conflicts),
            sessions=successful_sessions,
            conflicts=conflicts,
            statistics={
                "success_rate": round(len(successful_sessions) / total_attempts * 100, 2) if total_attempts > 0 else 0
            }
        )
    
    # =========================================================================
    # UC MF.5: APPLY PROPOSAL & UC MF.3.1/3.3/3.4 (CRUD Logic)
    # =========================================================================
    
    def apply_proposal(self, db: Session, proposal: ScheduleProposal) -> Dict[str, Any]:
        """UC MF.5: Admin xác nhận và apply proposal"""
        created_sessions = []
        
        try:
            for session_proposal in proposal.sessions:
                # Không cần tính time range nếu đã có start_time, end_time trong proposal
                
                session_data = {
                    "class_id": session_proposal.class_id,
                    "teacher_id": session_proposal.teacher_id,
                    "room_id": session_proposal.room_id,
                    "session_date": session_proposal.session_date,
                    "start_time": session_proposal.start_time,
                    "end_time": session_proposal.end_time,
                    "time_slots": session_proposal.time_slots,
                    "topic": session_proposal.lesson_topic,
                    "status": "scheduled"
                }
                
                # Sử dụng Repo cơ bản (CRUDBase) để tạo Session
                session = self.session_repo.create(db, obj_in=session_data)
                created_sessions.append(session)
                
            db.commit()

            # Notification
            noti_db = SessionLocal()
            try:
                students_by_class = {}
                for session in created_sessions:
                    noti = NotificationCreate(
                        user_id=session.teacher_id,
                        title="Lịch dạy mới đã được xếp",
                        content=(
                            f"Bạn có buổi dạy lớp {session.session_class.name} "
                            f"vào {session.session_date} "
                            f"{session.start_time}-{session.end_time}"
                        ),
                        notification_type=NotificationType.SCHEDULE_CHANGE,
                        priority=NotificationPriority.NORMAL,
                        action_url="/teacher/schedule",
                    )

                    notification_service.send_notification_sync(
                        db=noti_db,
                        noti_info=noti
                    )
                
                    if session.class_id not in students_by_class:
                        students_by_class[session.class_id] = (
                            db.query(User)
                            .join(
                                ClassEnrollment,
                                ClassEnrollment.student_id == User.id
                            )
                            .filter(
                                ClassEnrollment.class_id == session.class_id,
                                User.deleted_at.is_(None),
                                ClassEnrollment.deleted_at.is_(None)
                            )
                            .all()
                        )

                    for student in students_by_class[session.class_id]:
                        noti = NotificationCreate(
                            user_id=student.id,  # ✅ FIX BUG
                            title="Lịch học mới",
                            content=(
                                f"Lớp {session.session_class.name} có buổi học "
                                f"vào {session.session_date} "
                                f"{session.start_time}-{session.end_time}"
                            ),
                            notification_type=NotificationType.SCHEDULE_CHANGE,
                            priority=NotificationPriority.NORMAL,
                            action_url="/student/class",
                        )

                        notification_service.send_notification_sync(
                            db=noti_db,
                            noti_info=noti
                        )
            finally:
                noti_db.close()
            
            return {
                "success": True,
                "created_count": len(created_sessions),
                "message": f"Đã tạo {len(created_sessions)} buổi học thành công"
            }
            
        except Exception as e:
            db.rollback()
            logger.error(f"Error applying schedule proposal: {e}")
            raise HTTPException(500, "Failed to apply schedule")
        
    def get_weekly_schedule(
        self, 
        db: Session, 
        start_date: date, 
        end_date: date, 
        class_id: Optional[UUID] = None, 
        user_id: Optional[UUID] = None
    ) -> WeeklySchedule:
        
        # 1. Bắt đầu truy vấn ClassSession (bao gồm cancelled/postponed để có thể xếp học bù)
        query = db.query(ClassSession).filter(
            ClassSession.session_date >= start_date,
            ClassSession.session_date <= end_date,
            ClassSession.status.in_(['scheduled', 'in_progress', 'completed', 'cancelled', 'postponed']),
            ClassSession.deleted_at.is_(None),
        )
        
        # 2. Lọc theo Lớp học
        if class_id:
            query = query.filter(ClassSession.class_id == class_id)
            
        # 3. Lọc theo Cá nhân (User ID)
        if user_id:
            # Lọc nếu user là giáo viên chính hoặc giáo viên dạy thế
            query = query.filter(
                (ClassSession.teacher_id == user_id) | (ClassSession.substitute_teacher_id == user_id)
            )
            # TODO: Thêm logic phức tạp để lọc nếu user là học viên
            # Ví dụ: Lọc qua bảng class_enrollments
        
        sessions = query.order_by(ClassSession.session_date.asc(), ClassSession.start_time.asc()).all()
        
        # 4. Định dạng sang Schema Output
        schedule_data = []
        for session in sessions:
            class_obj = self.class_repo.get(db, session.class_id)
            
            # Lấy giáo viên thực tế (dạy thế nếu có, ngược lại dùng GV chính)
            active_teacher_id = session.substitute_teacher_id if session.substitute_teacher_id else session.teacher_id
            teacher = self.user_repo.get(db, active_teacher_id)
            room = self.room_repo.get(db, session.room_id) if session.room_id else None

            status_val = session.status.value if hasattr(session.status, "value") else str(session.status)
            is_sub = bool(user_id and session.substitute_teacher_id == user_id)
            substituted_by_name = None
            if session.substitute_teacher_id and user_id and session.teacher_id == user_id:
                sub_teacher = self.user_repo.get(db, session.substitute_teacher_id)
                if sub_teacher:
                    substituted_by_name = f"{sub_teacher.first_name} {sub_teacher.last_name}".strip()
            
            schedule_data.append(WeeklySession(
                session_id=session.id,
                class_id=session.class_id,
                session_date=session.session_date,
                class_name=class_obj.name if class_obj else "N/A",
                teacher_name=f"{teacher.first_name} {teacher.last_name}".strip() if teacher else "N/A",
                room_name=room.name if room else "N/A",
                day_of_week=session.session_date.strftime('%A'),
                start_time=session.start_time,
                end_time=session.end_time,
                topic=session.topic,
                status=status_val,
                attendance_taken=bool(session.attendance_taken),
                qr_token=session.qr_token,
                qr_expires_at=session.qr_expires_at,
                actual_start_time=session.actual_start_time,
                actual_end_time=session.actual_end_time,
                is_substitute=is_sub,
                substituted_by_name=substituted_by_name,
                lesson_summary=getattr(session, "lesson_summary", None),
                homework_assigned=getattr(session, "homework_assigned", None),
                makeup_for_session_id=getattr(session, "makeup_for_session_id", None),
            ))
            
        return WeeklySchedule(schedule=schedule_data)

    def get_calendar_schedule(
        self,
        db: Session,
        start_date: date,
        end_date: date,
        class_id: Optional[UUID] = None,
        teacher_id: Optional[UUID] = None,
        room_id: Optional[UUID] = None,
        status: Optional[str] = None,
    ) -> CalendarScheduleResponse:
        """
        Lấy danh sách các buổi học cho FullCalendar:
        Hỗ trợ khoảng ngày linh hoạt (Tuần, Tháng), lọc theo giáo viên, phòng học, lớp học.
        """
        query = db.query(ClassSession).filter(
            ClassSession.session_date >= start_date,
            ClassSession.session_date <= end_date,
        )

        if status:
            query = query.filter(ClassSession.status == status)
        else:
            query = query.filter(
                ClassSession.status.in_(['scheduled', 'in_progress', 'completed', 'cancelled', 'postponed'])
            )

        if class_id:
            query = query.filter(ClassSession.class_id == class_id)

        if teacher_id:
            query = query.filter(
                (ClassSession.teacher_id == teacher_id) | (ClassSession.substitute_teacher_id == teacher_id)
            )

        if room_id:
            query = query.filter(ClassSession.room_id == room_id)

        sessions = query.order_by(ClassSession.session_date.asc(), ClassSession.start_time.asc()).all()

        calendar_sessions = []
        for session in sessions:
            class_obj = self.class_repo.get(db, session.class_id)
            active_teacher_id = session.substitute_teacher_id if session.substitute_teacher_id else session.teacher_id
            teacher = self.user_repo.get(db, active_teacher_id) if active_teacher_id else None
            room = self.room_repo.get(db, session.room_id) if session.room_id else None

            calendar_sessions.append(CalendarSession(
                session_id=session.id,
                session_date=session.session_date,
                start_time=session.start_time,
                end_time=session.end_time,
                time_slots=session.time_slots or [],
                class_id=session.class_id,
                class_name=class_obj.name if class_obj else "Lớp học",
                teacher_id=active_teacher_id or session.class_id,
                teacher_name=f"{teacher.first_name} {teacher.last_name}" if teacher else "Chưa gán",
                room_id=session.room_id,
                room_name=room.name if room else "Chưa gán phòng",
                topic=session.topic,
                status=session.status or "scheduled",
                lesson_summary=getattr(session, "lesson_summary", None),
                homework_assigned=getattr(session, "homework_assigned", None),
                makeup_for_session_id=getattr(session, "makeup_for_session_id", None),
            ))

        return CalendarScheduleResponse(
            sessions=calendar_sessions,
            total=len(calendar_sessions),
        )

    
    async def create_session_manual(
        self, 
        db: Session, 
        data: SessionCreate, 
        background_tasks: BackgroundTasks = None
    ) -> SessionResponse:
        """Tạo session thủ công với conflict check"""
        
        # 1. Validate Class
        class_obj = self.class_repo.get(db, data.class_id)
        if not class_obj: 
            raise HTTPException(404, "Class not found")
        
        # 2. Determine Teacher
        teacher_id = data.teacher_id or class_obj.teacher_id
        if not teacher_id:
            raise HTTPException(400, "Class has no teacher and no teacher_id provided")

        # Coordinate manual inserts with proposal apply transactions.
        schedule_apply_repository.lock_resources(db, [teacher_id], [])

        # 3. Resolve [start_time, end_time) & derived time_slots BEFORE conflict checks
        if data.start_time is not None and data.end_time is not None:
            start_time, end_time = data.start_time, data.end_time
            derived_slots = (
                sorted(set(data.time_slots))
                if data.time_slots
                else schedule_config_service.time_range_to_slots(start_time, end_time, db=db)
            )
        else:
            try:
                start_time, end_time = self._get_time_range(data.time_slots or [], db=db)
            except Exception as e:
                raise HTTPException(400, f"Invalid time slots: {str(e)}")
            derived_slots = sorted(set(data.time_slots or []))

        # 4. Check Teacher Conflict (interval overlap)
        if self._check_teacher_conflict(
            db, teacher_id, data.session_date, derived_slots,
            start_time=start_time, end_time=end_time,
        ):
            raise HTTPException(409, "Teacher has conflict at this time")

        # 5. Handle Room Logic (interval overlap + room buffer)
        room_id = data.room_id
        if not room_id:
            room_id = self._find_available_room(
                db, data.session_date, derived_slots, class_obj.max_students,
                start_time=start_time, end_time=end_time,
            )
            if not room_id:
                raise HTTPException(409, "No available room found")
        schedule_apply_repository.lock_resources(db, [], [room_id], [class_obj.id])
        capacity = schedule_apply_repository.get_capacity_map(
            db, [class_obj.id], [room_id]
        ).get((class_obj.id, room_id))
        if capacity is None or capacity[1] < capacity[0]:
            raise HTTPException(409, "Room capacity is insufficient for this class")
        if self._check_room_conflict(
            db, room_id, data.session_date, derived_slots,
            start_time=start_time, end_time=end_time,
        ):
            raise HTTPException(409, "Room is not available at this time")

        # 6. Prepare Data & Insert
        session_data = data.model_dump(exclude_unset=True)
        session_data.update({
            "teacher_id": teacher_id,
            "room_id": room_id,
            "time_slots": derived_slots,
            "start_time": start_time,
            "end_time": end_time,
            "status": "scheduled"
        })
        
        try:
            session = self.session_repo.create(db, obj_in=session_data)
            db.commit()
            db.refresh(session) # Refresh để lấy ID và các trường default
        except Exception as e:
            db.rollback()
            # Log lỗi thực tế ra console
            print(f"DB Error: {str(e)}")
            raise HTTPException(500, "Database error while creating session")

        # 7. Notification (Async & Background)
        # Lưu ý: Dùng class_obj.name thay vì session.session_class.name để tránh lỗi crash
        if background_tasks:
            background_tasks.add_task(
                self._send_session_notifications_bg,
                class_id=session.class_id,
                teacher_id=session.teacher_id,
                session_date=session.session_date,
                start_time=session.start_time,
                end_time=session.end_time,
                class_name=class_obj.name,
            )
        else:
            await self._send_session_notifications(db, session, class_obj.name)

        return self._to_response(db, session)

    async def _send_session_notifications_bg(
        self,
        class_id: UUID,
        teacher_id: UUID,
        session_date: date,
        start_time: time,
        end_time: time,
        class_name: str,
    ):
        from types import SimpleNamespace

        bg_db = SessionLocal()
        try:
            pseudo_session = SimpleNamespace(
                class_id=class_id,
                teacher_id=teacher_id,
                session_date=session_date,
                start_time=start_time,
                end_time=end_time,
            )
            await self._send_session_notifications(bg_db, pseudo_session, class_name)
        finally:
            bg_db.close()

    # Tách hàm gửi notification ra riêng cho gọn
    async def _send_session_notifications(self, db: Session, session, class_name: str):
        try:
            # 1. Notify Teacher
            await notification_service.send_notification(
                db,
                NotificationCreate(
                    user_id=session.teacher_id,
                    title="Buổi dạy mới được thêm",
                    content=(
                        f"Bạn có buổi dạy lớp {class_name} " # FIX: Dùng biến class_name truyền vào
                        f"vào {session.session_date} "
                        f"{session.start_time}-{session.end_time}"
                    ),
                    notification_type=NotificationType.SCHEDULE_CHANGE,
                    action_url="/teacher/schedule",
                )
            )

            # 2. Notify Students
            students = (
                db.query(User)
                .join(ClassEnrollment, ClassEnrollment.student_id == User.id)
                .filter(
                    ClassEnrollment.class_id == session.class_id,
                    User.deleted_at.is_(None),
                    ClassEnrollment.deleted_at.is_(None)
                )
                .all()
            )

            for student in students:
                noti = NotificationCreate(
                    user_id=student.id,
                    title="Lịch học mới",
                    content=(
                        f"Lớp {class_name} có buổi học "
                        f"vào {session.session_date} "
                        f"{session.start_time}-{session.end_time}"
                    ),
                    notification_type=NotificationType.SCHEDULE_CHANGE,
                    priority=NotificationPriority.NORMAL,
                    action_url="/student/class",
                )
                await notification_service.send_notification(db=db, noti_info=noti)
                
        except Exception as e:
            print(f"Error sending notifications: {e}")

    def update_session(
        self,
        db: Session,
        session_id: UUID,
        update_data: SessionUpdate
    ) -> SessionResponse:
        """Update session với conflict check"""
        from app.models.session_attendance import ClassSession
        
        session = self.session_repo.get(db, session_id)
        if not session:
            raise HTTPException(404, "Session not found")
        
        # Check conflicts if changing time/date/teacher/room
        time_changed = (
            update_data.time_slots is not None
            or update_data.start_time is not None
            or update_data.end_time is not None
        )
        new_start = session.start_time
        new_end = session.end_time
        new_slots = session.time_slots

        if update_data.start_time is not None and update_data.end_time is not None:
            new_start, new_end = update_data.start_time, update_data.end_time
            new_slots = (
                sorted(set(update_data.time_slots))
                if update_data.time_slots is not None
                else schedule_config_service.time_range_to_slots(new_start, new_end, db=db)
            )
        elif update_data.time_slots is not None:
            try:
                new_start, new_end = self._get_time_range(update_data.time_slots, db=db)
            except Exception as e:
                raise HTTPException(400, f"Invalid time slots: {str(e)}")
            new_slots = sorted(set(update_data.time_slots))

        if (
            update_data.session_date
            or time_changed
            or update_data.teacher_id
            or update_data.room_id
        ):
            new_date = update_data.session_date or session.session_date
            teacher_id = update_data.teacher_id or session.teacher_id
            room_id = update_data.room_id or session.room_id
            schedule_apply_repository.lock_resources(
                db,
                [teacher_id],
                [room_id] if room_id else [],
                [session.class_id],
            )
            if room_id:
                capacity = schedule_apply_repository.get_capacity_map(
                    db, [session.class_id], [room_id]
                ).get((session.class_id, room_id))
                if capacity is None or capacity[1] < capacity[0]:
                    raise HTTPException(409, "Room capacity is insufficient for this class")

            if self._check_teacher_conflict(
                db, teacher_id, new_date, new_slots, exclude_session_id=session_id,
                start_time=new_start, end_time=new_end,
            ):
                raise HTTPException(409, "Teacher conflict")

            if room_id:
                if self._check_room_conflict(
                    db, room_id, new_date, new_slots, exclude_session_id=session_id,
                    start_time=new_start, end_time=new_end,
                ):
                    raise HTTPException(409, "Room conflict")

        # Update
        update_dict = update_data.model_dump(exclude_unset=True)

        if time_changed:
            update_dict['start_time'] = new_start
            update_dict['end_time'] = new_end
            update_dict['time_slots'] = new_slots
        
        updated_session = self.session_repo.update(db, db_obj=session, obj_in=update_dict)
        db.commit()

        # TODO: Notify related users

        return self._to_response(db, updated_session)
    
    # =========================================================================
    # UC MF.3.4: DELETE SESSION
    # =========================================================================
    
    async def delete_session(
        self,
        db: Session,
        session_id: UUID
    ) -> Dict[str, Any]:
        """Soft delete session"""
        session = self.session_repo.get(db, session_id)
        if not session:
            raise HTTPException(404, "Session not found")
        
        # Soft delete
        self.session_repo.update(db, db_obj=session, obj_in={"status": "cancelled"})
        db.commit()
        
        # TODO: Trigger notification

        await notification_service.send_notification(
            db,
            NotificationCreate(
                user_id=session.teacher_id,
                title="Buổi dạy đã bị hủy",
                content=(
                    f"Buổi dạy lớp {session.session_class.name} "
                    f"ngày {session.session_date} đã bị hủy"
                ),
                notification_type=NotificationType.SCHEDULE_CHANGE,
                priority=NotificationPriority.URGENT,
            )
        )

        students_by_class = {}
        if session.class_id not in students_by_class:
            students_by_class[session.class_id] = (
                db.query(User)
                .join(
                    ClassEnrollment,
                    ClassEnrollment.student_id == User.id
                )
                .filter(
                    ClassEnrollment.class_id == session.class_id,
                    User.deleted_at.is_(None),
                    ClassEnrollment.deleted_at.is_(None)
                )
                .all()
            )

        for student in students_by_class[session.class_id]:
            noti = NotificationCreate(
                user_id=student.id,
                title="Lịch học đã bị hủy",
                content=(
                    f"Lớp {session.session_class.name} "
                    f"vào {session.session_date} "
                    f"{session.start_time}-{session.end_time} đã bị hủy"
                ),
                notification_type=NotificationType.SCHEDULE_CHANGE,
                priority=NotificationPriority.NORMAL,
                action_url="/student/class",
            )

            await notification_service.send_notification(
                db=db,
                noti_info=noti
            )
        
        return {"success": True, "message": "Session cancelled"}
    
    # =========================================================================
    # HELPER
    # =========================================================================
    
    def _to_response(self, db: Session, session) -> SessionResponse:
        """Convert DB model to response schema"""
        class_obj = self.class_repo.get(db, session.class_id)
        
        # Lấy giáo viên thực tế (dạy thế nếu có, ngược lại dùng GV chính)
        active_teacher_id = session.substitute_teacher_id if session.substitute_teacher_id else session.teacher_id
        teacher = self.user_repo.get(db, active_teacher_id)
        room = self.room_repo.get(db, session.room_id)
        
        return SessionResponse(
            id=session.id,
            class_id=session.class_id,
            class_name=class_obj.name,
            teacher_id=active_teacher_id,
            teacher_name=f"{teacher.first_name} {teacher.last_name}" if teacher else "N/A",
            room_id=session.room_id,
            room_name=room.name if room else "N/A",
            session_date=session.session_date,
            start_time=session.start_time,
            end_time=session.end_time,
            time_slots=session.time_slots or [],
            topic=session.topic,
            status=session.status,
            created_at=session.created_at
        )
    
    def _check_request_conflict(
        self,
        id_to_check: UUID,
        session_date: date,
        time_slots: List[int],
        conflict_map: Optional[Dict[str, Dict[str, List[int]]]]
    ) -> bool:
        """Kiểm tra xung đột với dữ liệu nhập vào (class_conflict/teacher_conflict)."""
        if not conflict_map:
            return False
        
        id_str = str(id_to_check)
        date_str = str(session_date)
        
        if id_str in conflict_map:
            date_conflicts = conflict_map[id_str]
            
            if date_str in date_conflicts:
                forbidden_slots = set(date_conflicts[date_str])
                
                if set(time_slots) & forbidden_slots:
                    return True
                    
        return False
        
    # NEW HELPER: Select and Validate Scheduling Rule
    def _select_and_validate_rule(
        self, 
        class_obj: Class, 
        current_date: date, 
        max_slots_limit: int, 
        prefer_morning: bool
    ) -> Tuple[Optional[Dict], Optional[ConflictInfo]]:
        """Selects a scheduling rule (fixed or random) and validates against max_slots_limit."""
        
        day_name = current_date.strftime('%A').lower()
        schedule = class_obj.preferred_slots

        if isinstance(schedule, str):
            try:
                schedule = json.loads(schedule)
            except json.JSONDecodeError:
                schedule = []

        # Hard validation
        if not isinstance(schedule, list):
            schedule = []

        # Ensure each rule is dict with required keys
        validated_rules = []
        for r in schedule:
            if isinstance(r, dict) and 'day' in r and 'slots' in r:
                if isinstance(r['slots'], list):
                    validated_rules.append(r)

        schedule = validated_rules
        
        is_rules_empty = not schedule or len(schedule) == 0
        rules_to_use = DEFAULT_SLOTS_TO_TRY if is_rules_empty else schedule
            
        rule = None
        conflict_info = None

        matching_rules = [r for r in rules_to_use if r.get('day') == day_name and r.get('slots')]
        if not matching_rules:
            return None, None # No rule for this day

        # Áp dụng max_slots_per_session check (Ràng buộc cứng)
        filtered_rules = [r for r in matching_rules if len(r['slots']) <= max_slots_limit]

        if not filtered_rules:
            # Conflict: Fixed rule violates max_slots. Chỉ báo cáo nếu là quy tắc cố định.
            if not is_rules_empty:
                conflict_info = ConflictInfo(
                    class_id=class_obj.id, class_name=class_obj.name, conflict_type="max_slot_violation",
                    session_date=current_date, time_slots=matching_rules[0]['slots'], 
                    reason=f"Fixed rule violates max_slots_per_session limit ({max_slots_limit})."
                )
            return None, conflict_info
            
        if is_rules_empty:
            # Logic xếp ngẫu nhiên (Ưu tiên mềm)
            if prefer_morning:
                morning_slots_numbers = {1, 2} 
                morning_rules = [r for r in filtered_rules if all(slot in morning_slots_numbers for slot in r['slots'])]
                
                rule = random.choice(morning_rules) if morning_rules else random.choice(filtered_rules)
            else:
                rule = random.choice(filtered_rules)
        else:
            # Dùng quy tắc cố định
            rule = filtered_rules[0]
            
        return rule, None
        
    # NEW HELPER: Attempt to schedule a single session with all checks
    def _attempt_to_schedule_session(
        self,
        db: Session,
        class_obj: Class,
        current_date: date,
        rule: Dict,
        sessions_created_for_class: int,
        request_conflicts: Optional[Dict[str, Dict[str, List[int]]]],
        request_teacher_conflicts: Optional[Dict[str, Dict[str, List[int]]]],
        successful_sessions: List[SessionProposal] = [] # <--- FIX 7: Nhận list đã tạo
    ) -> Union[SessionProposal, ConflictInfo]:
        """Checks all conflicts for a given rule and creates a SessionProposal if successful."""
        
        time_slots = rule['slots']
        teacher_id = class_obj.teacher_id

        # 0. Check Conflicts from Request (Hard Constraints)

        # Check class unavailable_slots (persistent hard constraint)
        unavail_slots = getattr(class_obj, 'unavailable_slots', []) or []
        day_name = current_date.strftime('%A').lower()
        for unavail_rule in unavail_slots:
            if isinstance(unavail_rule, dict) and unavail_rule.get('day') == day_name:
                if set(time_slots) & set(unavail_rule.get('slots', [])):
                    return ConflictInfo(
                        class_id=class_obj.id, class_name=class_obj.name,
                        conflict_type="class_unavailable",
                        session_date=current_date, time_slots=time_slots,
                        reason=f"Class is unavailable at {day_name} slots {unavail_rule.get('slots')}"
                    )
        
        # Check Class Conflict from request
        if self._check_request_conflict(class_obj.id, current_date, time_slots, request_conflicts):
            return ConflictInfo(
                class_id=class_obj.id, class_name=class_obj.name, conflict_type="request_class_conflict",
                session_date=current_date, time_slots=time_slots, 
                reason="Class is manually marked as unavailable at this time (user input)."
            )

        # Check Teacher Conflict
        if self._check_request_conflict(teacher_id, current_date, time_slots, request_teacher_conflicts):
            return ConflictInfo(
                class_id=class_obj.id, class_name=class_obj.name, conflict_type="request_teacher_conflict",
                session_date=current_date, time_slots=time_slots, 
                reason="Teacher is manually marked as unavailable at this time (user input)."
            )

        # 1. Check Teacher Conflict (from DB AND Proposed Sessions)
        if self._check_teacher_conflict(db, teacher_id, current_date, time_slots, proposed_sessions=successful_sessions):
            return ConflictInfo(
                class_id=class_obj.id, class_name=class_obj.name, conflict_type="teacher_busy",
                session_date=current_date, time_slots=time_slots, reason=f"Teacher {teacher_id} is busy (DB conflict or overlap with newly scheduled)."
            )

        # 2. Find Available Room (Hard Constraint - includes DB AND Proposed Sessions check)
        room_id = self._find_available_room(db, current_date, time_slots, class_obj.max_students, proposed_sessions=successful_sessions)
        
        if not room_id:
            return ConflictInfo(
                class_id=class_obj.id, class_name=class_obj.name, conflict_type="room_unavailable",
                session_date=current_date, time_slots=time_slots, reason="No available room found matching capacity or conflict."
            )

        # 3. SUCCESS: Create Session Proposal
        start_time, end_time = self._get_time_range(time_slots, db=db)
        teacher = self.user_repo.get(db, teacher_id)
        room = self.room_repo.get(db, room_id)
        
        return SessionProposal(
            class_id=class_obj.id, class_name=class_obj.name, teacher_id=teacher_id,
            teacher_name=f"{teacher.first_name} {teacher.last_name}", room_id=room_id,
            room_name=room.name, session_date=current_date, time_slots=time_slots,
            start_time=start_time, end_time=end_time,
            lesson_topic=f"Auto Lesson {sessions_created_for_class + 1} for {class_obj.name}"
        )
    


    def create_makeup_session(
        self,
        db: Session,
        original_session_id: UUID,
        data: MakeupSessionCreate,
        actor_id: Optional[UUID] = None,
    ) -> Dict[str, Any]:
        """Schedule a make-up ClassSession linked to a CANCELLED/POSTPONED session."""
        from app.models.academic import EnrollmentStatus
        from app.models.audit_log import AuditAction
        from app.models.session_attendance import SessionStatus
        from app.services.system.audit_log_service import audit_service

        orig = db.query(ClassSession).filter(ClassSession.id == original_session_id).first()
        if not orig:
            raise HTTPException(status_code=404, detail="Không tìm thấy buổi học gốc")

        if orig.status not in (SessionStatus.CANCELLED, SessionStatus.POSTPONED):
            raise HTTPException(
                status_code=400,
                detail="Chỉ có thể xếp lịch học bù cho buổi học đã hủy (CANCELLED) hoặc tạm hoãn (POSTPONED).",
            )

        if data.end_time <= data.start_time:
            raise HTTPException(status_code=400, detail="Giờ kết thúc phải sau giờ bắt đầu.")

        target_teacher_id = data.teacher_id or orig.teacher_id
        target_room_id = data.room_id or orig.room_id

        # Check teacher time-range overlap conflict (regular with no substitute OR assigned as substitute)
        from sqlalchemy import and_, or_

        teacher_conflict = (
            db.query(ClassSession)
            .filter(
                ClassSession.session_date == data.session_date,
                or_(
                    and_(
                        ClassSession.teacher_id == target_teacher_id,
                        ClassSession.substitute_teacher_id.is_(None),
                    ),
                    ClassSession.substitute_teacher_id == target_teacher_id,
                ),
                ClassSession.status.notin_([SessionStatus.CANCELLED, SessionStatus.POSTPONED]),
                ClassSession.deleted_at.is_(None),
                ClassSession.start_time < data.end_time,
                ClassSession.end_time > data.start_time,
            )
            .first()
        )
        if teacher_conflict:
            raise HTTPException(
                status_code=409,
                detail="Giáo viên đã có lịch dạy trùng khung giờ này.",
            )

        # Check room conflict & capacity
        if target_room_id:
            room = db.query(Room).filter(Room.id == target_room_id).first()
            if not room:
                raise HTTPException(status_code=404, detail="Không tìm thấy phòng học")

            raw_buf = getattr(room, "changeover_buffer_minutes", 0)
            room_buf = raw_buf if isinstance(raw_buf, int) and not isinstance(raw_buf, bool) else 0
            room_sessions = (
                db.query(ClassSession)
                .filter(
                    ClassSession.session_date == data.session_date,
                    ClassSession.room_id == target_room_id,
                    ClassSession.status.notin_([SessionStatus.CANCELLED, SessionStatus.POSTPONED]),
                    ClassSession.deleted_at.is_(None),
                )
                .all()
            )
            if any(
                times_overlap(
                    data.start_time, data.end_time,
                    s.start_time, s.end_time,
                    buffer_minutes=room_buf,
                )
                for s in room_sessions
            ):
                raise HTTPException(
                    status_code=409,
                    detail="Phòng học đã được sử dụng trong khung giờ này (hoặc vi phạm thời gian chuyển đổi phòng).",
                )

            enrolled_count = (
                db.query(ClassEnrollment)
                .filter(
                    ClassEnrollment.class_id == orig.class_id,
                    ClassEnrollment.status == EnrollmentStatus.ACTIVE,
                    ClassEnrollment.deleted_at.is_(None),
                )
                .count()
            )
            room_cap = getattr(room, "capacity", None)
            if isinstance(room_cap, int) and room_cap > 0 and enrolled_count > room_cap:
                raise HTTPException(
                    status_code=400,
                    detail=f"Sức chứa phòng ({room_cap}) không đủ cho sĩ số lớp ({enrolled_count}).",
                )

        makeup_topic = (data.topic or "").strip() or f"[Học bù] {orig.topic or ''}".strip()
        derived_slots = schedule_config_service.time_range_to_slots(
            data.start_time, data.end_time, db=db
        )
        new_session = ClassSession(
            class_id=orig.class_id,
            room_id=target_room_id,
            teacher_id=target_teacher_id,
            session_date=data.session_date,
            start_time=data.start_time,
            end_time=data.end_time,
            time_slots=derived_slots,
            topic=makeup_topic,
            status=SessionStatus.SCHEDULED,
            makeup_for_session_id=orig.id,
        )
        db.add(new_session)
        db.flush()

        audit_service.log(
            db=db,
            action=AuditAction.CREATE,
            table_name="class_sessions",
            record_id=new_session.id,
            user_id=actor_id,
            new_values={
                "event": "makeup_session",
                "makeup_for_session_id": str(orig.id),
                "session_date": str(data.session_date),
                "start_time": str(data.start_time),
                "end_time": str(data.end_time),
            },
        )
        db.commit()
        db.refresh(new_session)

        try:
            enrolls = (
                db.query(ClassEnrollment.student_id)
                .filter(
                    ClassEnrollment.class_id == orig.class_id,
                    ClassEnrollment.status == EnrollmentStatus.ACTIVE,
                    ClassEnrollment.deleted_at.is_(None),
                )
                .all()
            )
            for (stu_id,) in enrolls:
                notification_service.send_notification_sync(
                    db,
                    NotificationCreate(
                        user_id=stu_id,
                        title="Lịch học bù mới",
                        content=f"Buổi học {orig.session_date} được xếp học bù vào {data.session_date} ({data.start_time.strftime('%H:%M')} - {data.end_time.strftime('%H:%M')}).",
                        notification_type=NotificationType.SYSTEM_ALERT,
                        priority=NotificationPriority.HIGH,
                        action_url="/student/class",
                        channels=["in_app"],
                    ),
                )
        except Exception:
            pass

        return {
            "id": str(new_session.id),
            "class_id": str(new_session.class_id),
            "makeup_for_session_id": str(orig.id),
            "session_date": str(new_session.session_date),
            "start_time": str(new_session.start_time),
            "end_time": str(new_session.end_time),
            "room_id": str(new_session.room_id) if new_session.room_id else None,
            "teacher_id": str(new_session.teacher_id),
            "topic": new_session.topic,
            "status": new_session.status.value,
        }


schedule_service = ScheduleService(
    class_repo=class_repository,
    session_repo=class_session_repository,
    room_repo=room_repository,
    user_repo=user_repository
)
# END OF app/services/schedule.py
