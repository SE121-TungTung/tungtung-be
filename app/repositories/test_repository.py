"""Repository layer for Test / Attempt queries and RBAC authorization checks."""

from __future__ import annotations

from typing import Any, Optional
from uuid import UUID

from sqlalchemy import and_, case, func, or_
from sqlalchemy.orm import Session

from app.core.exceptions import APIException
from app.core.search import build_multi_token_ilike_filter
from app.models.academic import Class, ClassEnrollment, EnrollmentStatus
from app.models.test import AttemptStatus, Test, TestAttempt, TestStatus, TestVisibility
from app.models.user import User, UserRole

STAFF_ROLES = (
    UserRole.TEACHER,
    UserRole.TA,
    UserRole.OFFICE_ADMIN,
    UserRole.CENTER_ADMIN,
    UserRole.SYSTEM_ADMIN,
)

ADMIN_ROLES = (
    UserRole.CENTER_ADMIN,
    UserRole.SYSTEM_ADMIN,
)


class TestRepository:
    """Data access and RBAC helpers for the IELTS / assessment module."""

    def get_managed_class_ids(self, db: Session, user_id: UUID) -> list[UUID]:
        return [
            row[0]
            for row in db.query(Class.id)
            .filter(
                Class.deleted_at.is_(None),
                or_(
                    Class.teacher_id == user_id,
                    Class.substitute_teacher_id == user_id,
                    Class.ta_id == user_id,
                ),
            )
            .all()
        ]

    def get_student_enrolled_class_ids(
        self,
        db: Session,
        student_id: UUID,
        *,
        active_only: bool = False,
    ) -> list[UUID]:
        query = db.query(ClassEnrollment.class_id).filter(
            ClassEnrollment.student_id == student_id,
            ClassEnrollment.deleted_at.is_(None),
        )
        if active_only:
            query = query.filter(ClassEnrollment.status == EnrollmentStatus.ACTIVE)
        else:
            query = query.filter(
                ClassEnrollment.status.in_(
                    [EnrollmentStatus.ACTIVE, EnrollmentStatus.COMPLETED]
                )
            )
        return [row[0] for row in query.all()]

    def assert_teacher_can_manage_test(
        self,
        db: Session,
        test: Test,
        current_user: Any,
    ) -> None:
        role = getattr(current_user, "role", None)
        if role in ADMIN_ROLES:
            return
        user_id = getattr(current_user, "id", None)
        if test.created_by == user_id:
            return
        if test.class_id is not None and user_id is not None:
            managed_ids = self.get_managed_class_ids(db, user_id)
            if test.class_id in managed_ids:
                return
        raise APIException(
            status_code=403,
            code="FORBIDDEN_TEST_ACCESS",
            message="Bạn không có quyền thao tác với bài thi này.",
        )

    def assert_teacher_can_view_test_admin(
        self,
        db: Session,
        test: Test,
        current_user: Any,
    ) -> None:
        role = getattr(current_user, "role", None)
        if test.visibility == TestVisibility.PERSONAL_PRACTICE:
            user_id = getattr(current_user, "id", None)
            if test.owner_student_id != user_id and role not in ADMIN_ROLES:
                raise APIException(
                    status_code=403,
                    code="FORBIDDEN_PERSONAL_PRACTICE",
                    message="Bạn không có quyền truy cập bài luyện tập cá nhân này.",
                )
            return
        if role in ADMIN_ROLES or role == UserRole.OFFICE_ADMIN:
            return
        # Practice / shared bank tests (class_id is None) are viewable by teaching staff
        if test.class_id is None:
            return
        self.assert_teacher_can_manage_test(db, test, current_user)

    def assert_teacher_can_access_attempt(
        self,
        db: Session,
        attempt: TestAttempt,
        current_user: Any,
    ) -> None:
        role = getattr(current_user, "role", None)
        if role in ADMIN_ROLES:
            return
        test = getattr(attempt, "test", None)
        if test is None:
            test = (
                db.query(Test)
                .filter(Test.id == attempt.test_id, Test.deleted_at.is_(None))
                .first()
            )
        if test is None:
            raise APIException(
                status_code=404,
                code="TEST_NOT_FOUND",
                message="Không tìm thấy bài thi của lượt làm bài này.",
            )
        self.assert_teacher_can_manage_test(db, test, current_user)

    def assert_student_can_access_test(
        self,
        db: Session,
        test: Test,
        current_user: Any,
        *,
        for_start: bool = False,
    ) -> None:
        role = getattr(current_user, "role", None)
        if test.visibility == TestVisibility.PERSONAL_PRACTICE:
            user_id = getattr(current_user, "id", None)
            if test.owner_student_id != user_id and role not in ADMIN_ROLES:
                raise APIException(
                    status_code=403,
                    code="FORBIDDEN_PERSONAL_PRACTICE",
                    message="Bạn không có quyền truy cập bài luyện tập cá nhân này.",
                )
            return
        if role in STAFF_ROLES:
            return

        if test.status != TestStatus.PUBLISHED:
            raise APIException(
                status_code=403,
                code="TEST_NOT_PUBLISHED",
                message="Bài thi chưa được xuất bản.",
            )

        if test.class_id is not None:
            user_id = getattr(current_user, "id", None)
            enrolled_ids = (
                self.get_student_enrolled_class_ids(
                    db, user_id, active_only=for_start
                )
                if user_id is not None
                else []
            )
            if test.class_id not in enrolled_ids:
                raise APIException(
                    status_code=403,
                    code="FORBIDDEN_CLASS_TEST",
                    message="Bạn chưa ghi danh vào lớp học của bài thi này.",
                )

    def get_grading_queue(
        self,
        db: Session,
        *,
        status: str = "all",
        class_id: Optional[UUID] = None,
        test_id: Optional[UUID] = None,
        search: Optional[str] = None,
        include_auto_graded: bool = False,
        sort_by: str = "submitted_at",
        sort_order: str = "asc",
        page: int = 1,
        limit: int = 20,
        scope_user_id: Optional[UUID] = None,
        managed_class_ids: Optional[list[UUID]] = None,
    ) -> dict[str, Any]:
        scope_query = (
            db.query(TestAttempt, Test, User, Class.name.label("class_name"))
            .join(Test, Test.id == TestAttempt.test_id)
            .join(User, User.id == TestAttempt.student_id)
            .outerjoin(Class, Class.id == Test.class_id)
            .filter(
                TestAttempt.deleted_at.is_(None),
                Test.deleted_at.is_(None),
                Test.class_id.isnot(None),
                TestAttempt.status.in_([AttemptStatus.SUBMITTED, AttemptStatus.GRADED]),
            )
        )

        if not include_auto_graded:
            scope_query = scope_query.filter(
                or_(
                    TestAttempt.status == AttemptStatus.SUBMITTED,
                    and_(
                        TestAttempt.status == AttemptStatus.GRADED,
                        TestAttempt.graded_by.isnot(None),
                    ),
                )
            )

        if scope_user_id is not None:
            if managed_class_ids:
                scope_query = scope_query.filter(
                    or_(
                        Test.created_by == scope_user_id,
                        Test.class_id.in_(managed_class_ids),
                    )
                )
            else:
                scope_query = scope_query.filter(Test.created_by == scope_user_id)

        class_rows = (
            scope_query.with_entities(Class.id, Class.name)
            .filter(Class.id.isnot(None))
            .distinct()
            .order_by(Class.name.asc())
            .all()
        )
        test_rows = (
            scope_query.with_entities(Test.id, Test.title, Test.class_id)
            .distinct()
            .order_by(Test.title.asc())
            .all()
        )
        filter_options = {
            "classes": [{"id": str(cid), "name": cname} for cid, cname in class_rows],
            "tests": [
                {
                    "id": str(tid),
                    "title": ttitle,
                    "class_id": str(tcid) if tcid else None,
                }
                for tid, ttitle, tcid in test_rows
            ],
        }

        base_query = scope_query
        if class_id:
            base_query = base_query.filter(Test.class_id == class_id)
        if test_id:
            base_query = base_query.filter(Test.id == test_id)
        if search and search.strip():
            search_filter = build_multi_token_ilike_filter(
                search,
                [Test.title, User.first_name, User.last_name, User.email],
            )
            if search_filter is not None:
                base_query = base_query.filter(search_filter)

        pending_count = base_query.filter(
            TestAttempt.status == AttemptStatus.SUBMITTED
        ).count()
        graded_count = base_query.filter(
            TestAttempt.status == AttemptStatus.GRADED
        ).count()
        total_all = pending_count + graded_count

        filtered_query = base_query
        if status == "submitted":
            filtered_query = filtered_query.filter(
                TestAttempt.status == AttemptStatus.SUBMITTED
            )
        elif status == "graded":
            filtered_query = filtered_query.filter(
                TestAttempt.status == AttemptStatus.GRADED
            )

        is_desc = sort_order.lower() == "desc"
        status_rank = case((TestAttempt.status == AttemptStatus.SUBMITTED, 0), else_=1)
        effective_score = func.coalesce(TestAttempt.band_score, TestAttempt.total_score)

        if sort_by == "score":
            order_clauses = [
                effective_score.desc().nullslast()
                if is_desc
                else effective_score.asc().nullslast(),
                TestAttempt.submitted_at.asc().nullslast(),
            ]
        elif sort_by == "student_name":
            order_clauses = [
                User.first_name.desc().nullslast()
                if is_desc
                else User.first_name.asc().nullslast(),
                User.last_name.desc().nullslast()
                if is_desc
                else User.last_name.asc().nullslast(),
            ]
        elif sort_by == "test_title":
            order_clauses = [
                Test.title.desc().nullslast()
                if is_desc
                else Test.title.asc().nullslast(),
                TestAttempt.submitted_at.asc().nullslast(),
            ]
        elif sort_by == "status":
            order_clauses = [
                status_rank.desc() if is_desc else status_rank.asc(),
                TestAttempt.submitted_at.asc().nullslast(),
            ]
        else:
            order_clauses = [
                TestAttempt.submitted_at.desc().nullslast()
                if is_desc
                else TestAttempt.submitted_at.asc().nullslast(),
            ]

        filtered_total = filtered_query.count()
        rows = (
            filtered_query.order_by(*order_clauses)
            .offset((page - 1) * limit)
            .limit(limit)
            .all()
        )

        items = []
        for att, test_obj, student, class_name in rows:
            score_val = (
                float(att.band_score)
                if att.band_score is not None
                else (float(att.total_score) if att.total_score is not None else None)
            )
            items.append(
                {
                    "attempt_id": str(att.id),
                    "test_id": str(test_obj.id),
                    "test_title": test_obj.title,
                    "class_id": str(test_obj.class_id) if test_obj.class_id else None,
                    "class_name": class_name,
                    "student_id": str(student.id),
                    "student_name": student.full_name,
                    "student_email": student.email,
                    "status": att.status.value
                    if hasattr(att.status, "value")
                    else str(att.status),
                    "grading_mode": (
                        "pending"
                        if att.status == AttemptStatus.SUBMITTED
                        else ("manual" if att.graded_by is not None else "auto")
                    ),
                    "score": score_val,
                    "started_at": att.started_at.isoformat() if att.started_at else None,
                    "submitted_at": att.submitted_at.isoformat()
                    if att.submitted_at
                    else None,
                    "graded_at": att.graded_at.isoformat()
                    if getattr(att, "graded_at", None)
                    else None,
                }
            )

        return {
            "summary": {
                "total": total_all,
                "pending_count": pending_count,
                "graded_count": graded_count,
            },
            "items": items,
            "total": filtered_total,
            "page": page,
            "limit": limit,
            "filter_options": filter_options,
        }


test_repository = TestRepository()
