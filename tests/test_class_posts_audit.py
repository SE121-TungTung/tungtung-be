from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, patch
from uuid import uuid4

import pytest
from fastapi import BackgroundTasks

from app.core.exceptions import APIException
from app.models.academic import EnrollmentStatus
from app.models.user import UserRole
from app.routers.class_post_comments import _check_class_access as check_comment_access
from app.routers.class_posts import _check_class_access as check_post_access
from app.services.class_post import class_post_comment_service, class_post_service


def _make_class_with_enrollments(teacher_id=None, enrollments=None):
    return SimpleNamespace(
        id=uuid4(),
        teacher_id=teacher_id or uuid4(),
        substitute_teacher_id=None,
        ta_id=None,
        enrollments=enrollments or [],
    )


def test_dropped_or_deleted_student_cannot_access_posts_or_comments():
    dropped_student_id = uuid4()
    deleted_student_id = uuid4()
    active_student_id = uuid4()

    class_obj = _make_class_with_enrollments(
        enrollments=[
            SimpleNamespace(
                student_id=dropped_student_id,
                status=EnrollmentStatus.DROPPED,
                deleted_at=None,
            ),
            SimpleNamespace(
                student_id=deleted_student_id,
                status=EnrollmentStatus.ACTIVE,
                deleted_at="2026-11-28T00:00:00Z",
            ),
            SimpleNamespace(
                student_id=active_student_id,
                status=EnrollmentStatus.ACTIVE,
                deleted_at=None,
            ),
        ]
    )

    dropped_user = SimpleNamespace(id=dropped_student_id, role=UserRole.STUDENT)
    deleted_user = SimpleNamespace(id=deleted_student_id, role=UserRole.STUDENT)
    active_user = SimpleNamespace(id=active_student_id, role=UserRole.STUDENT)

    for user in (dropped_user, deleted_user):
        with pytest.raises(APIException) as exc1:
            check_post_access(user, class_obj)
        assert exc1.value.status_code == 403

        with pytest.raises(APIException) as exc2:
            check_comment_access(user, class_obj)
        assert exc2.value.status_code == 403

        assert class_post_comment_service._is_class_member(user, class_obj) is False

    check_post_access(active_user, class_obj)
    check_comment_access(active_user, class_obj)
    assert class_post_comment_service._is_class_member(active_user, class_obj) is True


@pytest.mark.asyncio
async def test_locked_comments_blocks_student_but_allows_class_teacher():
    teacher_id = uuid4()
    student_id = uuid4()
    class_obj = _make_class_with_enrollments(
        teacher_id=teacher_id,
        enrollments=[
            SimpleNamespace(
                student_id=student_id,
                status=EnrollmentStatus.ACTIVE,
                deleted_at=None,
            )
        ],
    )
    post = SimpleNamespace(
        id=uuid4(),
        author_id=teacher_id,
        is_comment_locked=True,
    )

    student = SimpleNamespace(id=student_id, role=UserRole.STUDENT, full_name="Hoc Vien")
    teacher = SimpleNamespace(id=teacher_id, role=UserRole.TEACHER, full_name="Giao Vien")

    db = MagicMock()
    bg = BackgroundTasks()

    with pytest.raises(APIException) as exc:
        await class_post_comment_service.create_comment(
            db=db,
            post=post,
            class_obj=class_obj,
            current_user=student,
            content="Em co cau hoi",
            parent_comment_id=None,
            background_tasks=bg,
        )
    assert exc.value.status_code == 400
    assert exc.value.code == "COMMENT_LOCKED"

    # Teacher still allowed to post an explanation when comments are locked
    res = await class_post_comment_service.create_comment(
        db=db,
        post=post,
        class_obj=class_obj,
        current_user=teacher,
        content="Thong bao chot tu giao vien",
        parent_comment_id=None,
        background_tasks=bg,
    )
    assert res.content == "Thong bao chot tu giao vien"
    db.add.assert_called_once()
    db.commit.assert_called_once()


@pytest.mark.asyncio
async def test_update_post_checks_file_limit_before_uploading_to_cloudinary():
    author_id = uuid4()
    post = SimpleNamespace(
        id=uuid4(),
        author_id=author_id,
        title="Old",
        content="Old",
        material_category=None,
        is_comment_locked=False,
        is_edited=False,
        attachments=[{"file_name": f"f{i}.pdf"} for i in range(4)],
    )
    author = SimpleNamespace(id=author_id, role=UserRole.TEACHER)
    new_files = [
        SimpleNamespace(filename="new1.pdf"),
        SimpleNamespace(filename="new2.pdf"),
    ]
    db = MagicMock()

    with patch.object(
        class_post_service,
        "_validate_and_upload_files",
        new_callable=AsyncMock,
    ) as mock_upload:
        with pytest.raises(APIException) as exc:
            await class_post_service.update_post(
                db=db,
                post=post,
                current_user=author,
                new_files=new_files,
            )

    assert exc.value.status_code == 400
    assert exc.value.code == "UPLOAD_TOO_MANY_FILES"
    mock_upload.assert_not_called()
