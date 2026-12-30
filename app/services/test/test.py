from sqlalchemy.orm import Session, joinedload, selectinload
from sqlalchemy import func, case, cast, distinct, or_
from sqlalchemy.dialects.postgresql import JSONB
from uuid import UUID, uuid4
from fastapi import HTTPException, UploadFile
from typing import Optional, List, Dict, Any, Tuple
from datetime import datetime, timezone, timedelta
import json
import logging
import math
import re
import time

logger = logging.getLogger(__name__)

from app.schemas.base_schema import PaginationResponse, PaginationMetadata
from app.schemas.test.test_create import (
    TestCreate,
    TestUpdate,
    TestSectionCreate,
    TeacherGenerateExplanationRequest,
)
from app.schemas.test.test_read import (
    TestDetailResponse,
    TeacherTestDetailResponse,
    TeacherTestListResponse,
    StudentTestListResponse,
    DetailedQuestionExplanationResponse,
    ParaphrasePairSchema,
)
from app.models.test import ContentPassage
from app.core.exceptions import APIException

from app.services.system.audit_log_service import audit_service
from app.models.audit_log import AuditAction
from app.services.infra.cloudinary import (
    upload_and_save_metadata,
    upload_many_and_save_metadata,
)
from app.services.infra.gemini_client import call_gemini_json

from app.models.test import (
    Test,
    TestSection,
    TestSectionPart,
    QuestionGroup,
    QuestionBank,
    TestQuestion,
    TestStatus,
    TestAttempt,
    AttemptStatus,
    DifficultyLevel,
    SkillArea,
    TestVisibility,
    ContentScope,
    ContentStatus,
)
from app.models.file_upload import UploadType, AccessLevel


ALLOWED_TEST_LIST_SORTS = {
    "created_at",
    "updated_at",
    "title",
    "status",
    "total_attempts",
    "pending",
    "avg_score",
    "last_attempt_at",
}


def normalize_test_list_sort(sort_by: Optional[str], sort_order: Optional[str]) -> Tuple[str, bool]:
    key = (sort_by or "created_at").strip().lower()
    if key not in ALLOWED_TEST_LIST_SORTS:
        key = "created_at"
    is_desc = (sort_order or "desc").strip().lower() != "asc"
    return key, is_desc


def compute_pass_rate(graded_count: int, passed_count: int) -> Optional[float]:
    if not graded_count or graded_count <= 0:
        return None
    return round((passed_count / graded_count) * 100.0, 1)


def compute_can_manage(
    created_by: Optional[UUID],
    class_id: Optional[UUID],
    viewer_id: Optional[UUID],
    managed_class_ids: Optional[List[UUID]],
    is_staff_limited: bool,
) -> bool:
    if not is_staff_limited:
        return True
    if viewer_id is not None and created_by == viewer_id:
        return True
    if class_id is not None and managed_class_ids and class_id in managed_class_ids:
        return True
    return False


def _extract_unique_skills(sections: List[Any]) -> List[str]:
    seen = set()
    ordered: List[str] = []
    for sec in sorted(sections, key=lambda s: getattr(s, "order_number", 0) or 0):
        raw = getattr(sec, "skill_area", None)
        if not raw:
            continue
        val = raw.value if hasattr(raw, "value") else str(raw)
        if val not in seen:
            seen.add(val)
            ordered.append(val)
    return ordered


def _apply_test_scope(query, scope_user_id: Optional[UUID], managed_class_ids: Optional[List[UUID]]):
    if not scope_user_id:
        return query
    if managed_class_ids:
        return query.filter(
            or_(
                Test.created_by == scope_user_id,
                Test.class_id.in_(managed_class_ids),
            )
        )
    return query.filter(Test.created_by == scope_user_id)


OBJECTIVE_EXPLANATION_TYPES = {
    "multiple_choice",
    "true_false_not_given",
    "yes_no_not_given",
    "matching_headings",
    "matching_information",
    "matching_features",
    "sentence_completion",
    "summary_completion",
    "note_completion",
    "diagram_labeling",
    "short_answer",
    "fill_in_blank",
}


class TestService:
    async def _upload_test_files(
        self,
        db: Session,
        files: Optional[List[UploadFile]],
        user_id: UUID,
    ) -> Dict[str, str]:
        uploaded_map: Dict[str, str] = {}
        if not files:
            return uploaded_map

        upload_items: List[Tuple[UploadFile, str]] = []
        for file in files:
            u_type = UploadType.AUDIO.value
            if file.filename and (
                "image" in file.filename.lower()
                or any(ext in file.filename.lower() for ext in [".jpg", ".png", ".jpeg", ".webp"])
            ):
                u_type = UploadType.IMAGE.value
            upload_items.append((file, u_type))

        records = await upload_many_and_save_metadata(
            db=db,
            items=upload_items,
            user_id=user_id,
            folder="test_material",
            access_level_value=AccessLevel.PUBLIC.value,
        )
        for (file, _), file_meta in zip(upload_items, records):
            if not file_meta or not file_meta.file_path:
                raise HTTPException(
                    status_code=500,
                    detail=f"Upload failed for file {file.filename}",
                )
            uploaded_map[file.filename] = file_meta.file_path

        return uploaded_map

    @staticmethod
    def _resolve_file_url(url: Optional[str], uploaded_map: Dict[str, str]) -> Optional[str]:
        if not url:
            return None
        prefix = "file:"
        if url.startswith(prefix):
            filename = url[len(prefix):]
            return uploaded_map.get(filename)
        return url

    def _populate_test_hierarchy(
        self,
        db: Session,
        test: Test,
        sections_data: List[TestSectionCreate],
        user_id: UUID,
        uploaded_map: Dict[str, str],
        previous_question_ids: Optional[set] = None,
        previous_passage_ids: Optional[set] = None,
    ) -> None:
        global_order = 1
        seen_question_ids: set = set()
        prev_q_ids = previous_question_ids or set()
        prev_p_ids = previous_passage_ids or set()

        for sec in sections_data:
            section = TestSection(
                id=uuid4(),
                test_id=test.id,
                structure_section_id=sec.structure_section_id,
                name=sec.name,
                skill_area=sec.skill_area,
                order_number=sec.order_number,
                instructions=sec.instructions,
                time_limit_minutes=sec.time_limit_minutes,
            )
            db.add(section)

            for part in sec.parts:
                passage_id = part.passage_id
                if passage_id:
                    existing_passage = (
                        db.query(ContentPassage)
                        .filter(
                            ContentPassage.id == passage_id,
                            ContentPassage.deleted_at.is_(None),
                            ContentPassage.status == ContentStatus.ACTIVE,
                        )
                        .first()
                    )
                    if not existing_passage:
                        raise HTTPException(status_code=400, detail=f"Passage {passage_id} not found")
                    if passage_id not in prev_p_ids:
                        db.query(ContentPassage).filter(ContentPassage.id == passage_id).update(
                            {ContentPassage.usage_count: func.coalesce(ContentPassage.usage_count, 0) + 1},
                            synchronize_session=False,
                        )
                elif part.passage:
                    new_passage = ContentPassage(
                        id=uuid4(),
                        title=part.passage.title,
                        content_type=part.passage.content_type,
                        text_content=part.passage.text_content,
                        audio_url=self._resolve_file_url(part.passage.audio_url, uploaded_map),
                        image_url=self._resolve_file_url(part.passage.image_url, uploaded_map),
                        topic=part.passage.topic,
                        difficulty_level=part.passage.difficulty_level,
                        word_count=part.passage.word_count,
                        duration_seconds=part.passage.duration_seconds,
                        created_by=user_id,
                    )
                    db.add(new_passage)
                    passage_id = new_passage.id

                part_obj = TestSectionPart(
                    id=uuid4(),
                    test_section_id=section.id,
                    structure_part_id=part.structure_part_id,
                    name=part.name,
                    order_number=part.order_number,
                    passage_id=passage_id,
                    min_questions=part.min_questions,
                    max_questions=part.max_questions,
                    audio_url=self._resolve_file_url(part.audio_url, uploaded_map),
                    image_url=self._resolve_file_url(part.image_url, uploaded_map),
                    instructions=part.instructions,
                )
                db.add(part_obj)

                for group_data in part.question_groups:
                    group = QuestionGroup(
                        id=uuid4(),
                        part_id=part_obj.id,
                        name=group_data.name,
                        order_number=group_data.order_number,
                        question_type=group_data.question_type,
                        instructions=group_data.instructions,
                        image_url=self._resolve_file_url(group_data.image_url, uploaded_map),
                    )
                    db.add(group)

                    group_order = 1
                    for q in group_data.questions:
                        if q.id:
                            if q.id in seen_question_ids:
                                raise APIException(
                                    status_code=400,
                                    code="DUPLICATE_QUESTION_IN_TEST",
                                    message="Một câu hỏi không thể xuất hiện hai lần trong cùng một đề thi.",
                                )
                            question = (
                                db.query(QuestionBank)
                                .filter(
                                    QuestionBank.id == q.id,
                                    QuestionBank.deleted_at.is_(None),
                                )
                                .first()
                            )
                            if not question:
                                raise HTTPException(
                                    status_code=400,
                                    detail=f"Question {q.id} not found",
                                )
                            if question.content_scope == ContentScope.CAT_ONLY:
                                raise APIException(
                                    status_code=400,
                                    code="CAT_QUESTION_NOT_ALLOWED",
                                    message="Không thể thêm câu hỏi CAT thích ứng độc lập vào đề thi IELTS.",
                                )
                            if q.reuse_bank_question:
                                if question.status != ContentStatus.ACTIVE:
                                    raise APIException(
                                        status_code=400,
                                        code="QUESTION_NOT_ACTIVE",
                                        message="Câu hỏi trong kho hiện không hoạt động.",
                                    )
                                if question.id not in prev_q_ids:
                                    db.query(QuestionBank).filter(QuestionBank.id == question.id).update(
                                        {QuestionBank.usage_count: func.coalesce(QuestionBank.usage_count, 0) + 1},
                                        synchronize_session=False,
                                    )
                            elif question.id not in prev_q_ids:
                                raise APIException(
                                    status_code=400,
                                    code="CANNOT_MUTATE_BANK_QUESTION",
                                    message="Không thể ghi đè câu hỏi có sẵn từ kho. Hãy đặt reuse_bank_question=true để tái sử dụng.",
                                )
                            else:
                                question.title = q.title
                                question.question_text = q.question_text
                                question.question_type = q.question_type
                                question.skill_area = q.skill_area
                                question.difficulty_level = q.difficulty_level
                                question.options = q.options
                                question.correct_answer = q.correct_answer
                                question.explanation = q.explanation
                                question.rubric = q.rubric
                                question.points = q.points
                                question.tags = q.tags
                                question.extra_metadata = q.extra_metadata
                                if q.audio_url is not None:
                                    question.audio_url = self._resolve_file_url(q.audio_url, uploaded_map)
                                if q.image_url is not None:
                                    question.image_url = self._resolve_file_url(q.image_url, uploaded_map)
                                question.updated_by = user_id
                            seen_question_ids.add(question.id)
                        else:
                            question = QuestionBank(
                                id=uuid4(),
                                title=q.title,
                                question_text=q.question_text,
                                question_type=q.question_type,
                                skill_area=q.skill_area,
                                difficulty_level=q.difficulty_level,
                                options=q.options,
                                correct_answer=q.correct_answer,
                                explanation=q.explanation,
                                rubric=q.rubric,
                                audio_url=self._resolve_file_url(q.audio_url, uploaded_map),
                                image_url=self._resolve_file_url(q.image_url, uploaded_map),
                                points=q.points,
                                tags=q.tags,
                                extra_metadata=q.extra_metadata,
                                created_by=user_id,
                            )
                            db.add(question)

                        db.add(
                            TestQuestion(
                                test_id=test.id,
                                group_id=group.id,
                                question_id=question.id,
                                order_number=global_order,
                                group_order_number=group_order,
                                points=q.points,
                                required=True,
                            )
                        )
                        global_order += 1
                        group_order += 1

        db.flush()

    # ============================================================
    # CREATE TEST
    # ============================================================
    async def create_test(
        self,
        db: Session,
        data: TestCreate,
        created_by: UUID,
        files: Optional[List[UploadFile]] = None
    ):
        try:
            t0 = time.perf_counter()
            uploaded_map = await self._upload_test_files(db, files, created_by)
            t1 = time.perf_counter()

            total_points = sum(
                q.points for sec in data.sections 
                for part in sec.parts 
                for group in part.question_groups 
                for q in group.questions
            )

            test = Test(
                title=data.title,
                description=data.description,
                instructions=data.instructions,
                time_limit_minutes=data.time_limit_minutes,
                passing_score=data.passing_score or 60,
                max_attempts=data.max_attempts or 1,
                randomize_questions=data.randomize_questions or False,
                show_results_immediately=data.show_results_immediately or False,
                start_time=data.start_time,
                end_time=data.end_time,
                ai_grading_enabled=data.ai_grading_enabled or False,
                class_id=data.class_id,
                course_id=data.course_id,
                test_type=data.test_type,
                exam_type_id=data.exam_type_id,
                structure_id=data.structure_id,
                total_points=total_points,
                created_by=created_by,
                status=data.status,
                visibility=TestVisibility.CLASS if data.class_id else TestVisibility.PUBLIC,
                difficulty_level=data.difficulty_level,
                difficulty_override=bool(data.difficulty_override and data.difficulty_level),
                target_band_min=data.target_band_min,
                target_band_max=data.target_band_max,
            )

            db.add(test)
            db.flush()

            self._populate_test_hierarchy(
                db=db,
                test=test,
                sections_data=data.sections,
                user_id=created_by,
                uploaded_map=uploaded_map,
            )

            if not test.difficulty_override:
                from app.services.test.difficulty_calibrator import calibrate_test
                diff_lvl, bmin, bmax = calibrate_test(test, db)
                test.difficulty_level = diff_lvl
                test.target_band_min = bmin
                test.target_band_max = bmax

            audit_service.log(
                db=db,
                user_id=created_by,
                action=AuditAction.CREATE,
                table_name="tests",
                record_id=test.id,
                new_values={
                    "title": test.title,
                    "description": test.description,
                    "class_id": str(test.class_id)
                }
            )

            db.commit()
            db.refresh(test)
            t2 = time.perf_counter()
            logger.info(
                "create_test(%s): upload=%.2fs db=%.2fs files=%d",
                test.id,
                t1 - t0,
                t2 - t1,
                len(files or []),
            )

            return test
        except HTTPException as httpex:
            db.rollback()
            raise httpex
        except Exception as e:
            db.rollback()
            raise HTTPException(500, detail=str(e))

    async def update_test(
        self,
        db: Session,
        test_id: UUID,
        payload: TestUpdate,
        user_id: UUID,
        files: Optional[List[UploadFile]] = None
    ):
        t0 = time.perf_counter()
        uploaded_map = await self._upload_test_files(db, files, user_id)
        t1 = time.perf_counter()
        test = self.get_test_by_id(db, test_id)

        sections_payload = payload.sections
        update_data = payload.model_dump(exclude_unset=True, exclude={"sections"})

        # Chặn chuyển sang Published bằng route update (chỉ chặn khi test hiện chưa Published)
        if update_data.get("status") == TestStatus.PUBLISHED and test.status != TestStatus.PUBLISHED:
            raise HTTPException(
                400,
                "To publish a test, please use the 'Publish' endpoint."
            )

        # Check khi Un-publish (về Draft)
        if (
            test.status == TestStatus.PUBLISHED
            and update_data.get("status") == TestStatus.DRAFT
        ):
            has_attempt = db.query(TestAttempt).filter(TestAttempt.test_id == test.id).first()
            if has_attempt:
                raise HTTPException(400, "Cannot unpublish (set to Draft) a test that already has student attempts.")

        for field, value in update_data.items():
            if field in ("audio_url", "image_url"):
                value = self._resolve_file_url(value, uploaded_map)
            setattr(test, field, value)

        if sections_payload is not None:
            has_attempt = (
                db.query(TestAttempt.id)
                .filter(
                    TestAttempt.test_id == test.id,
                    TestAttempt.deleted_at.is_(None),
                )
                .first()
            )
            if has_attempt is not None:
                existing_qids = {tq.question_id for tq in (test.questions or [])}
                incoming_qids = {
                    q.id
                    for sec in sections_payload
                    for part in sec.parts
                    for group in part.question_groups
                    for q in group.questions
                    if q.id is not None
                }
                if existing_qids - incoming_qids:
                    raise APIException(
                        status_code=400,
                        code="CANNOT_DELETE_ATTEMPTED_QUESTIONS",
                        message="Không thể xóa câu hỏi hoặc phần thi khi bài thi đã có lượt làm bài. Bạn chỉ có thể sửa nội dung câu hiện có hoặc thêm câu mới.",
                    )

            test.total_points = sum(
                q.points
                for sec in sections_payload
                for part in sec.parts
                for group in part.question_groups
                for q in group.questions
            )
            prev_q_ids = {tq.question_id for tq in (test.questions or [])}
            prev_p_ids = {
                p.passage_id
                for sec in (test.sections or [])
                for p in (sec.parts or [])
                if p.passage_id is not None
            }
            db.query(TestQuestion).filter(TestQuestion.test_id == test.id).delete(
                synchronize_session=False
            )
            for existing_sec in list(test.sections or []):
                db.delete(existing_sec)
            db.flush()
            self._populate_test_hierarchy(
                db=db,
                test=test,
                sections_data=sections_payload,
                user_id=user_id,
                uploaded_map=uploaded_map,
                previous_question_ids=prev_q_ids,
                previous_passage_ids=prev_p_ids,
            )
            if not test.difficulty_override:
                from app.services.test.difficulty_calibrator import calibrate_test
                diff_lvl, bmin, bmax = calibrate_test(test, db)
                test.difficulty_level = diff_lvl
                test.target_band_min = bmin
                test.target_band_max = bmax

        test.updated_by = user_id

        audit_values = payload.model_dump(exclude_unset=True, exclude={"sections"}, mode="json")
        if sections_payload is not None:
            audit_values["sections_updated"] = len(sections_payload)

        audit_service.log(
            db=db,
            user_id=user_id,
            action=AuditAction.UPDATE,
            table_name="tests",
            record_id=test.id,
            new_values=audit_values,
        )

        db.commit()
        db.refresh(test)
        return test

    @staticmethod
    def _detect_paragraph_location(
        passage_content: Optional[str],
        quote: Optional[str],
    ) -> Optional[str]:
        if not passage_content or not quote:
            return None
        needle = re.sub(r"\s+", " ", quote.strip()).lower()
        if len(needle) < 4:
            return None

        has_double = bool(re.search(r"\r?\n\s*\r?\n", passage_content))
        parts = re.split(r"\r?\n\s*\r?\n" if has_double else r"\r?\n", passage_content)
        paragraphs = [p.strip() for p in parts if p.strip()]
        for idx, para in enumerate(paragraphs):
            para_norm = re.sub(r"\s+", " ", para).lower()
            if needle in para_norm:
                prefix_match = re.match(r"^([A-Z])(?:\s*[.)\]:-]|\s{2,})", para)
                if prefix_match:
                    return f"Đoạn {prefix_match.group(1)}"
                return f"Đoạn {idx + 1}"
        return None

    @staticmethod
    def _extract_best_fallback_quote(
        passage_content: Optional[str],
        question_text: str,
        correct_answer: Optional[str],
    ) -> Optional[str]:
        if not passage_content or not passage_content.strip():
            return None
        query_tokens = {
            t
            for t in re.findall(r"[a-z]{4,}", f"{question_text} {correct_answer or ''}".lower())
        }
        if not query_tokens:
            return None
        best_sentence = None
        best_score = 0
        for raw_sent in re.split(r"(?<=[.!?])\s+|\r?\n+", passage_content):
            sent = raw_sent.strip()
            if len(sent) < 20:
                continue
            sent_tokens = set(re.findall(r"[a-z]{4,}", sent.lower()))
            score = len(query_tokens & sent_tokens)
            if score > best_score:
                best_score = score
                best_sentence = sent
        return best_sentence if best_score >= 1 else None

    async def generate_question_explanation(
        self,
        data: TeacherGenerateExplanationRequest,
    ) -> DetailedQuestionExplanationResponse:
        """Sinh gợi ý giải thích chi tiết & dẫn chứng bài đọc cho giáo viên trong màn Tạo/Sửa đề thi."""
        q_text = (data.question_text or "").strip()
        passage_title = (data.passage_title or "").strip()
        passage_content = (data.passage_content or "").strip()[:9000]
        correct_answer = (data.correct_answer or "").strip()
        teacher_quote = (data.evidence_quote or "").strip()
        teacher_location = (data.evidence_location or "").strip()
        teacher_note = (data.explanation or "").strip()

        options_lines: list[str] = []
        if isinstance(data.options, list):
            for idx, opt in enumerate(data.options):
                if isinstance(opt, dict):
                    key = opt.get("key") or opt.get("id") or chr(65 + idx)
                    text = opt.get("text") or opt.get("content") or opt.get("value") or ""
                    options_lines.append(f"- {key}: {text}")
        elif isinstance(data.options, dict):
            options_lines = [f"- {k}: {v}" for k, v in data.options.items()]
        options_block = "\n".join(options_lines)

        evidence_instruction = (
            f'- Giáo viên đã chỉ định dẫn chứng liên quan: "{teacher_quote}". '
            "Hãy sử dụng nguyên văn đoạn này làm `evidence_quote` (hoặc tinh chỉnh gọn từ chính bài đọc nếu quá dài), dịch nghĩa và phân tích bám sát đoạn đó.\n"
            if teacher_quote
            else ""
        )

        prompt = (
            "Bạn là chuyên gia biên soạn đáp án chi tiết đề thi IELTS 8.5 bằng tiếng Việt.\n"
            f"- Kỹ năng: {data.skill_area or 'reading'}\n"
            f"- Dạng câu hỏi: {data.question_type}\n"
            f"- Câu hỏi: {q_text}\n"
            + (f"- Các lựa chọn:\n{options_block}\n" if options_block else "")
            + f"- Đáp án đúng: {correct_answer or '(chưa nhập)'}\n"
            + (f"- Ghi chú hiện tại của giáo viên: {teacher_note}\n" if teacher_note else "")
            + evidence_instruction
            + (
                f"- Nội dung bài đọc / Transcript ({passage_title or 'Passage'}):\n\"\"\"\n{passage_content}\n\"\"\"\n"
                if passage_content
                else "- Nội dung bài đọc / Transcript: (không có)\n"
            )
            + "\nYêu cầu TRẢ VỀ DUY NHẤT JSON THUẦN (không markdown code block) với các trường:\n"
            "{\n"
            '  "summary": "1 câu tóm tắt ngắn gọn bằng tiếng Việt",\n'
            '  "evidence_quote": "Trích NGUYÊN VĂN 1-2 câu tiếng Anh từ bài đọc/transcript chứng minh đáp án đúng (copy nguyên văn từng chữ; null nếu không có văn bản)",\n'
            '  "evidence_location": "Vị trí đoạn trong bài, ví dụ: Đoạn 2 (null nếu không có văn bản)",\n'
            '  "evidence_translation": "Bản dịch tiếng Việt tự nhiên cho evidence_quote (null nếu không có)",\n'
            '  "paraphrase_pairs": [{"in_question": "cụm trong câu hỏi/đáp án", "in_passage": "cụm tương ứng trong bài", "note": "ghi chú ngắn"}],\n'
            '  "why_correct": "Giải thích chi tiết, rõ ràng bằng tiếng Việt vì sao đáp án đúng dựa trên dẫn chứng",\n'
            '  "why_wrong": "Chỉ ra bẫy từ vựng hoặc phương án gây nhiễu thường gặp ở câu này bằng tiếng Việt",\n'
            '  "exam_tip": "1 mẹo làm bài ngắn gọn bằng tiếng Việt"\n'
            "}"
        )

        raw: Optional[dict[str, Any]] = None
        try:
            parsed = await call_gemini_json(prompt, temperature=0.2, timeout=15.0, max_models=2)
            if isinstance(parsed, dict):
                raw = parsed
        except APIException:
            raw = None
        except Exception as e:
            logger.warning("Teacher AI explanation generation error: %s", e)
            raw = None

        if raw and (raw.get("why_correct") or raw.get("summary")):
            quote = teacher_quote or (raw.get("evidence_quote") if isinstance(raw.get("evidence_quote"), str) else None)
            location = (
                teacher_location
                or (raw.get("evidence_location") if isinstance(raw.get("evidence_location"), str) else None)
                or self._detect_paragraph_location(passage_content, quote)
            )
            pairs: list[ParaphrasePairSchema] = []
            raw_pairs = raw.get("paraphrase_pairs")
            if isinstance(raw_pairs, list):
                for item in raw_pairs[:5]:
                    if isinstance(item, dict) and item.get("in_question") and item.get("in_passage"):
                        pairs.append(
                            ParaphrasePairSchema(
                                in_question=str(item["in_question"]).strip(),
                                in_passage=str(item["in_passage"]).strip(),
                                note=str(item["note"]).strip() if isinstance(item.get("note"), str) and item.get("note").strip() else None,
                            )
                        )
            return DetailedQuestionExplanationResponse(
                summary=str(raw.get("summary") or f"Đáp án đúng: {correct_answer or 'Xem giải thích'}").strip(),
                evidence_quote=quote or None,
                evidence_location=location or None,
                evidence_translation=str(raw["evidence_translation"]).strip() if isinstance(raw.get("evidence_translation"), str) and raw.get("evidence_translation").strip() else None,
                paraphrase_pairs=pairs,
                why_correct=str(raw.get("why_correct") or teacher_note or f"Đáp án đúng là {correct_answer}.").strip(),
                why_wrong=str(raw["why_wrong"]).strip() if isinstance(raw.get("why_wrong"), str) and raw.get("why_wrong").strip() else None,
                exam_tip=str(raw["exam_tip"]).strip() if isinstance(raw.get("exam_tip"), str) and raw.get("exam_tip").strip() else None,
                cached=False,
            )

        fallback_quote = teacher_quote or self._extract_best_fallback_quote(
            passage_content=passage_content,
            question_text=q_text,
            correct_answer=correct_answer,
        )
        fallback_location = teacher_location or self._detect_paragraph_location(passage_content, fallback_quote)
        fallback_why = (
            teacher_note
            or (
                f'Đáp án đúng là "{correct_answer}". Đối chiếu thông tin tại {fallback_location or "đoạn dẫn chứng"}: "{fallback_quote}".'
                if fallback_quote and correct_answer
                else f'Đáp án chính xác của câu hỏi này là "{correct_answer}".'
                if correct_answer
                else "Chú ý đối chiếu từ khóa chính trong câu hỏi với bài đọc/transcript."
            )
        )
        return DetailedQuestionExplanationResponse(
            summary=f"Đáp án đúng: {correct_answer}" if correct_answer else "Gợi ý giải thích từ dẫn chứng bài đọc",
            evidence_quote=fallback_quote,
            evidence_location=fallback_location,
            evidence_translation=None,
            paraphrase_pairs=[],
            why_correct=fallback_why,
            why_wrong=None,
            exam_tip="Gạch chân từ khóa đặc biệt (tên riêng, số liệu, từ phủ định) rồi rà theo paraphrase trong đoạn văn.",
            cached=False,
        )

    @staticmethod
    def _has_saved_structured_explanation(qb: Optional[QuestionBank]) -> bool:
        if qb is None or not isinstance(qb.extra_metadata, dict):
            return False
        candidate = qb.extra_metadata.get("structured_explanation")
        if not isinstance(candidate, dict):
            return False
        return bool(str(candidate.get("why_correct") or "").strip())

    def _build_fallback_explanation_dict(
        self,
        *,
        question_text: str,
        correct_answer: str,
        passage_content: Optional[str],
        teacher_note: str = "",
        teacher_quote: str = "",
        teacher_location: str = "",
    ) -> dict[str, Any]:
        quote = teacher_quote or self._extract_best_fallback_quote(
            passage_content=passage_content,
            question_text=question_text,
            correct_answer=correct_answer,
        )
        location = teacher_location or self._detect_paragraph_location(passage_content, quote)
        why = (
            teacher_note
            or (
                f'Đáp án đúng là "{correct_answer}". Đối chiếu thông tin tại {location or "đoạn dẫn chứng"}: "{quote}".'
                if quote and correct_answer
                else f'Đáp án chính xác của câu hỏi này là "{correct_answer}".'
                if correct_answer
                else "Chú ý đối chiếu từ khóa chính trong câu hỏi với bài đọc/transcript."
            )
        )
        return {
            "summary": f"Đáp án đúng: {correct_answer}" if correct_answer else "Gợi ý giải thích từ dẫn chứng bài đọc",
            "evidence_quote": quote or None,
            "evidence_location": location or None,
            "evidence_translation": None,
            "paraphrase_pairs": [],
            "why_correct": why,
            "why_wrong": None,
            "exam_tip": "Gạch chân từ khóa đặc biệt (tên riêng, số liệu, từ phủ định) rồi rà theo paraphrase trong đoạn văn.",
        }

    async def generate_part_explanations_batch(
        self,
        *,
        skill_area: str,
        passage_title: Optional[str],
        passage_content: Optional[str],
        questions: list[dict[str, Any]],
    ) -> dict[str, dict[str, Any]]:
        """Sinh đồng loạt giải thích chi tiết & dẫn chứng nguyên văn cho 1 nhóm câu hỏi cùng Part/Bài đọc."""
        results: dict[str, dict[str, Any]] = {}
        if not questions:
            return results

        trimmed_passage = (passage_content or "").strip()[:12000]
        prompt_items: list[dict[str, Any]] = []
        for q in questions:
            opts_clean: list[str] = []
            raw_opts = q.get("options")
            if isinstance(raw_opts, list):
                for idx, opt in enumerate(raw_opts):
                    if isinstance(opt, dict):
                        k = opt.get("key") or opt.get("id") or chr(65 + idx)
                        t = opt.get("text") or opt.get("content") or opt.get("value") or ""
                        opts_clean.append(f"{k}: {t}")
                    elif isinstance(opt, str):
                        opts_clean.append(opt)
            prompt_items.append(
                {
                    "question_id": str(q["question_id"]),
                    "number": q.get("order_number"),
                    "question_type": q.get("question_type"),
                    "question_text": q.get("question_text") or "",
                    "options": opts_clean,
                    "correct_answer": q.get("correct_answer") or "",
                    "teacher_note": q.get("teacher_note") or "",
                }
            )

        prompt = (
            "Bạn là chuyên gia biên soạn đáp án chi tiết đề thi IELTS 8.5 bằng tiếng Việt.\n"
            f"- Kỹ năng: {skill_area}\n"
            + (
                f"- Nội dung bài đọc / Transcript ({passage_title or 'Passage'}):\n\"\"\"\n{trimmed_passage}\n\"\"\"\n"
                if trimmed_passage
                else "- Nội dung bài đọc / Transcript: (không có)\n"
            )
            + f"- Danh sách câu hỏi (JSON):\n{json.dumps(prompt_items, ensure_ascii=False)}\n\n"
            "Yêu cầu TRẢ VỀ DUY NHẤT JSON THUẦN (không markdown code block) dạng dictionary với key là đúng chuỗi `question_id` của từng câu. "
            "Mỗi value có cấu trúc:\n"
            "{\n"
            '  "summary": "1 câu tóm tắt ngắn gọn bằng tiếng Việt",\n'
            '  "evidence_quote": "Trích NGUYÊN VĂN 1-2 câu tiếng Anh từ bài đọc/transcript chứng minh đáp án đúng (copy đúng từng ký tự; null nếu không có văn bản)",\n'
            '  "evidence_location": "Vị trí đoạn, ví dụ: Đoạn 2 hoặc Phát ngôn 3 (null nếu không có)",\n'
            '  "evidence_translation": "Dịch nghĩa tiếng Việt tự nhiên cho evidence_quote",\n'
            '  "paraphrase_pairs": [{"in_question": "cụm câu hỏi", "in_passage": "cụm trong bài", "note": "giải thích ngắn"}],\n'
            '  "why_correct": "Phân tích rõ ràng bằng tiếng Việt vì sao đáp án đúng (nếu dạng sơ đồ/bản đồ, chỉ rõ hướng đi trong transcript)",\n'
            '  "why_wrong": "Chỉ ra phương án nhiễu / bẫy thường gặp trong bài nghe/đọc",\n'
            '  "exam_tip": "1 mẹo làm bài ngắn gọn bằng tiếng Việt"\n'
            "}"
        )

        raw_map: Optional[dict[str, Any]] = None
        try:
            parsed = await call_gemini_json(
                prompt,
                temperature=0.2,
                timeout=35.0,
                max_models=2,
                thinking_budget=0,
            )
            if isinstance(parsed, dict):
                raw_map = parsed
        except APIException as e:
            logger.warning("Batch explanation AI unavailable (%s): falling back to deterministic extraction.", e.code)
        except Exception as e:
            logger.warning("Batch explanation unexpected error: %s", e)

        for q in questions:
            qid = str(q["question_id"])
            entry = raw_map.get(qid) if isinstance(raw_map, dict) else None
            correct_ans = str(q.get("correct_answer") or "").strip()
            q_text = str(q.get("question_text") or "").strip()
            t_note = str(q.get("teacher_note") or "").strip()

            if isinstance(entry, dict) and (entry.get("why_correct") or entry.get("summary")):
                quote = (
                    entry.get("evidence_quote").strip()
                    if isinstance(entry.get("evidence_quote"), str) and entry.get("evidence_quote").strip()
                    else None
                )
                location = (
                    entry.get("evidence_location").strip()
                    if isinstance(entry.get("evidence_location"), str) and entry.get("evidence_location").strip()
                    else self._detect_paragraph_location(passage_content, quote)
                )
                pairs: list[dict[str, Any]] = []
                raw_pairs = entry.get("paraphrase_pairs")
                if isinstance(raw_pairs, list):
                    for item in raw_pairs[:4]:
                        if isinstance(item, dict) and item.get("in_question") and item.get("in_passage"):
                            pairs.append(
                                {
                                    "in_question": str(item["in_question"]).strip(),
                                    "in_passage": str(item["in_passage"]).strip(),
                                    "note": str(item["note"]).strip()
                                    if isinstance(item.get("note"), str) and item.get("note").strip()
                                    else None,
                                }
                            )
                results[qid] = {
                    "summary": str(entry.get("summary") or f"Đáp án đúng: {correct_ans}").strip(),
                    "evidence_quote": quote,
                    "evidence_location": location,
                    "evidence_translation": (
                        str(entry["evidence_translation"]).strip()
                        if isinstance(entry.get("evidence_translation"), str) and entry.get("evidence_translation").strip()
                        else None
                    ),
                    "paraphrase_pairs": pairs,
                    "why_correct": str(entry.get("why_correct") or t_note or f"Đáp án đúng là {correct_ans}.").strip(),
                    "why_wrong": (
                        str(entry["why_wrong"]).strip()
                        if isinstance(entry.get("why_wrong"), str) and entry.get("why_wrong").strip()
                        else None
                    ),
                    "exam_tip": (
                        str(entry["exam_tip"]).strip()
                        if isinstance(entry.get("exam_tip"), str) and entry.get("exam_tip").strip()
                        else None
                    ),
                }
            else:
                results[qid] = self._build_fallback_explanation_dict(
                    question_text=q_text,
                    correct_answer=correct_ans,
                    passage_content=passage_content,
                    teacher_note=t_note,
                )

        return results

    async def pregenerate_missing_explanations_for_test(
        self,
        test_id: UUID,
        force: bool = False,
    ) -> int:
        """
        Tự động sinh & lưu `extra_metadata["structured_explanation"]` cho tất cả câu hỏi
        Reading/Listening chưa có giải thích chi tiết (chạy nền sau khi Tạo/Sửa đề hoặc backfill DB).
        """
        from app.core.database import SessionLocal

        db = SessionLocal()
        updated_count = 0
        try:
            test = (
                db.query(Test)
                .filter(Test.id == test_id, Test.deleted_at.is_(None))
                .first()
            )
            if not test:
                return 0

            ordered_sections = sorted(test.sections or [], key=lambda s: s.order_number or 0)
            for sec in ordered_sections:
                sec_skill = sec.skill_area.value if hasattr(sec.skill_area, "value") else str(sec.skill_area or "")
                ordered_parts = sorted(sec.parts or [], key=lambda p: p.order_number or 0)
                for part in ordered_parts:
                    passage_title = part.passage.title if part.passage else part.name
                    passage_content = part.passage.text_content if part.passage else None

                    pending_items: list[tuple[QuestionBank, dict[str, Any]]] = []
                    ordered_groups = sorted(part.question_groups or [], key=lambda g: g.order_number or 0)
                    for grp in ordered_groups:
                        ordered_tqs = sorted(grp.test_questions or [], key=lambda tq: tq.order_number or 0)
                        for tq in ordered_tqs:
                            qb = tq.question
                            if not qb:
                                continue
                            q_type = (
                                qb.question_type.value
                                if hasattr(qb.question_type, "value")
                                else str(qb.question_type or "")
                            ).lower()
                            if q_type not in OBJECTIVE_EXPLANATION_TYPES:
                                continue
                            if not force and self._has_saved_structured_explanation(qb):
                                continue

                            q_skill = (
                                qb.skill_area.value
                                if qb.skill_area and hasattr(qb.skill_area, "value")
                                else str(qb.skill_area or sec_skill or "reading")
                            )
                            pending_items.append(
                                (
                                    qb,
                                    {
                                        "question_id": str(qb.id),
                                        "order_number": tq.order_number,
                                        "question_type": q_type,
                                        "skill_area": q_skill,
                                        "question_text": qb.question_text,
                                        "options": qb.options,
                                        "correct_answer": qb.correct_answer,
                                        "teacher_note": qb.explanation or "",
                                    },
                                )
                            )

                    if not pending_items:
                        continue

                    batch_size = 8
                    for offset in range(0, len(pending_items), batch_size):
                        chunk = pending_items[offset : offset + batch_size]
                        payload_list = [item[1] for item in chunk]
                        resolved_skill = sec_skill or payload_list[0].get("skill_area") or "reading"
                        expl_map = await self.generate_part_explanations_batch(
                            skill_area=resolved_skill,
                            passage_title=passage_title,
                            passage_content=passage_content,
                            questions=payload_list,
                        )
                        for qb, q_meta in chunk:
                            expl_dict = expl_map.get(str(qb.id))
                            if not expl_dict:
                                continue
                            # Tạo bản sao mới để SQLAlchemy luôn nhận biết thay đổi trên cột JSONB và giữ nguyên group_template
                            next_meta: Dict[str, Any] = (
                                dict(qb.extra_metadata)
                                if isinstance(qb.extra_metadata, dict)
                                else {}
                            )
                            next_meta["structured_explanation"] = expl_dict
                            qb.extra_metadata = next_meta
                            if not (qb.explanation or "").strip() and expl_dict.get("why_correct"):
                                qb.explanation = expl_dict["why_correct"]
                            updated_count += 1
                        db.commit()

            return updated_count
        except Exception as e:
            db.rollback()
            logger.error("Failed to pregenerate explanations for test %s: %s", test_id, e)
            return updated_count
        finally:
            db.close()

    def publish_test(self, db: Session, test_id: UUID, user_id: UUID):
        """
        Chuyên dùng để Public test.
        Tại đây sẽ validate kỹ càng trước khi cho phép Public.
        """
        test = self.get_test_by_id(db, test_id) # Hàm này nên join sẵn questions/sections

        if test.status == TestStatus.PUBLISHED:
            raise HTTPException(400, "Test is already published")

        # --- VALIDATION LOGIC ---
        # 1. Check câu hỏi
        if not test.questions: 
            # Lưu ý: test.test_questions là relation 1-N
            raise HTTPException(400, "Cannot publish a test with no questions")

        # 2. Check tổng điểm (Ví dụ phải >= 1)
        total_points = sum(tq.points for tq in test.questions)
        if total_points <= 0:
             raise HTTPException(400, "Total points of the test must be greater than 0")
        
        # 3. Check thời gian
        if not test.time_limit_minutes or test.time_limit_minutes <= 0:
            raise HTTPException(400, "Test duration must be set")

        # --- ACTION ---
        old_status = test.status
        test.status = TestStatus.PUBLISHED
        test.updated_by = user_id

        audit_service.log(
            db=db,
            user_id=user_id,
            action=AuditAction.UPDATE,
            table_name="tests",
            record_id=test.id,
            new_values={"status": "PUBLISHED", "old_status": str(old_status)}
        )

        db.commit()
        db.refresh(test)
        return test
    
    def delete_test(self, db: Session, test_id: UUID, user_id: UUID):
        test = db.query(Test).filter(
            Test.id == test_id,
            Test.deleted_at.is_(None)
        ).first()

        if not test:
            raise HTTPException(404, "Test not found")

        test.deleted_at = datetime.utcnow()
        test.updated_by = user_id

        db.commit()

    # ============================================================
    # READ TEST
    # ============================================================
    def get_test_for_student(self, db: Session, test_id: UUID):
        test = self._load_test_structure(db, test_id, for_student=True)
        return TestDetailResponse.model_validate(self.build_test_response(test))

    def get_public_test_for_guest(self, db: Session, test_id: UUID):
        now = datetime.now(timezone.utc)
        test = (
            db.query(Test)
            .filter(
                Test.id == test_id,
                Test.deleted_at.is_(None),
                Test.status == TestStatus.PUBLISHED,
                Test.class_id.is_(None),
                Test.visibility == TestVisibility.PUBLIC,
                (Test.start_time.is_(None)) | (Test.start_time <= now),
                (Test.end_time.is_(None)) | (Test.end_time >= now),
            )
            .first()
        )
        if not test:
            raise APIException(
                status_code=404,
                code="TEST_NOT_FOUND",
                message="Đề thi công khai không tồn tại hoặc chưa được phát hành.",
            )
        return self.get_test_for_student(db, test_id)

    def get_test_for_teacher(self, db: Session, test_id: UUID):
        test = self._load_test_structure(db, test_id, for_student=False)
        return TeacherTestDetailResponse.model_validate(self.build_test_response(test))

    # ============================================================
    # LIST TESTS
    # ============================================================

    def list_tests(
        self,
        db: Session,
        skip: int = 0,
        limit: int = 20,
        class_id: Optional[UUID] = None,
        status: Optional[str] = None,
        skill: Optional[str] = None,
        difficulty: Optional[DifficultyLevel] = None,
        search: Optional[str] = None,
        test_type: Optional[str] = None,
        kind: Optional[str] = None,
        scope_user_id: Optional[UUID] = None,
        managed_class_ids: Optional[List[UUID]] = None,
        sort_by: str = "created_at",
        sort_order: str = "desc",
        viewer_id: Optional[UUID] = None,
        viewer_is_staff_limited: bool = False,
        viewer_managed_class_ids: Optional[List[UUID]] = None,
    ):
        try:
            # 1. BASE QUERY
            base_query = db.query(Test).filter(
                Test.deleted_at.is_(None),
                Test.visibility != TestVisibility.PERSONAL_PRACTICE,
            )
            base_query = _apply_test_scope(base_query, scope_user_id, managed_class_ids)

            if class_id:
                base_query = base_query.filter(Test.class_id == class_id)
            if status:
                base_query = base_query.filter(Test.status == status)
            if difficulty is not None:
                base_query = base_query.filter(Test.difficulty_level == difficulty)
            if test_type:
                base_query = base_query.filter(Test.test_type == test_type)
            if kind == "class":
                base_query = base_query.filter(Test.class_id.isnot(None))
            elif kind == "practice":
                base_query = base_query.filter(Test.class_id.is_(None))
            if search and search.strip():
                base_query = base_query.filter(Test.title.ilike(f"%{search.strip()}%"))
            if skill:
                base_query = base_query.filter(
                    Test.id.in_(
                        db.query(TestSection.test_id)
                        .filter(TestSection.skill_area == skill)
                    )
                )

            # 2. TOTAL COUNT
            total = base_query.count()

            # Tính toán phân trang
            page = (skip // limit) + 1 if limit > 0 else 1
            total_pages = math.ceil(total / limit) if limit > 0 else 1

            meta = PaginationMetadata(
                page=page,
                limit=limit,
                total=total,
                total_pages=total_pages,
            )

            if total == 0:
                return PaginationResponse(data=[], meta=meta)

            # 3. ATTEMPT AGGREGATE SUBQUERY (for sorting + stats)
            attempt_agg = (
                db.query(
                    TestAttempt.test_id.label("agg_test_id"),
                    func.count(TestAttempt.id).label("total_attempts"),
                    func.sum(
                        case((TestAttempt.status == AttemptStatus.SUBMITTED, 1), else_=0)
                    ).label("pending_attempts"),
                    func.sum(
                        case((TestAttempt.status == AttemptStatus.GRADED, 1), else_=0)
                    ).label("graded_attempts"),
                    func.sum(
                        case((TestAttempt.status == AttemptStatus.IN_PROGRESS, 1), else_=0)
                    ).label("in_progress_attempts"),
                    func.count(distinct(TestAttempt.student_id)).label("unique_students"),
                    func.avg(
                        case(
                            (TestAttempt.status == AttemptStatus.GRADED, TestAttempt.percentage_score),
                            else_=None,
                        )
                    ).label("avg_percentage"),
                    func.sum(
                        case(
                            (
                                (TestAttempt.status == AttemptStatus.GRADED)
                                & (TestAttempt.passed.is_(True)),
                                1,
                            ),
                            else_=0,
                        )
                    ).label("passed_attempts"),
                    func.max(
                        func.coalesce(TestAttempt.submitted_at, TestAttempt.started_at)
                    ).label("last_attempt_at"),
                )
                .filter(TestAttempt.deleted_at.is_(None))
                .group_by(TestAttempt.test_id)
                .subquery()
            )

            sort_key, is_desc = normalize_test_list_sort(sort_by, sort_order)
            sort_columns = {
                "created_at": Test.created_at,
                "updated_at": Test.updated_at,
                "title": Test.title,
                "status": Test.status,
                "total_attempts": func.coalesce(attempt_agg.c.total_attempts, 0),
                "pending": func.coalesce(attempt_agg.c.pending_attempts, 0),
                "avg_score": attempt_agg.c.avg_percentage,
                "last_attempt_at": attempt_agg.c.last_attempt_at,
            }
            sort_col = sort_columns[sort_key]
            order_expr = (
                sort_col.desc().nullslast() if is_desc else sort_col.asc().nullslast()
            )

            # 4. FETCH ORDERED PAGE OF TEST IDS + AGG STATS
            id_rows = (
                base_query.with_entities(
                    Test.id,
                    func.coalesce(attempt_agg.c.total_attempts, 0).label("total_attempts"),
                    func.coalesce(attempt_agg.c.pending_attempts, 0).label("pending_attempts"),
                    func.coalesce(attempt_agg.c.graded_attempts, 0).label("graded_attempts"),
                    func.coalesce(attempt_agg.c.in_progress_attempts, 0).label("in_progress_attempts"),
                    func.coalesce(attempt_agg.c.unique_students, 0).label("unique_students"),
                    attempt_agg.c.avg_percentage.label("avg_percentage"),
                    func.coalesce(attempt_agg.c.passed_attempts, 0).label("passed_attempts"),
                    attempt_agg.c.last_attempt_at.label("last_attempt_at"),
                )
                .outerjoin(attempt_agg, attempt_agg.c.agg_test_id == Test.id)
                .order_by(order_expr, Test.created_at.desc())
                .offset(skip)
                .limit(limit)
                .all()
            )

            if not id_rows:
                return PaginationResponse(data=[], meta=meta)

            ordered_ids = [r[0] for r in id_rows]
            stats_map = {
                r[0]: {
                    "total": int(r.total_attempts or 0),
                    "pending": int(r.pending_attempts or 0),
                    "graded": int(r.graded_attempts or 0),
                    "in_progress": int(r.in_progress_attempts or 0),
                    "unique_students": int(r.unique_students or 0),
                    "avg_percentage": (
                        round(float(r.avg_percentage), 1)
                        if r.avg_percentage is not None
                        else None
                    ),
                    "passed": int(r.passed_attempts or 0),
                    "last_attempt_at": r.last_attempt_at,
                }
                for r in id_rows
            }

            tests = (
                db.query(Test)
                .options(
                    joinedload(Test.sections),
                    joinedload(Test.questions),
                )
                .filter(Test.id.in_(ordered_ids))
                .all()
            )
            test_by_id = {t.id: t for t in tests}

            # Batch lookup class names & creator names (avoid N+1)
            from app.models.academic import Class
            from app.models.user import User

            class_ids = {t.class_id for t in tests if t.class_id}
            class_name_map: Dict[UUID, str] = {}
            if class_ids:
                class_name_map = {
                    cid: cname
                    for cid, cname in db.query(Class.id, Class.name)
                    .filter(Class.id.in_(class_ids))
                    .all()
                }

            creator_ids = {t.created_by for t in tests if t.created_by}
            creator_name_map: Dict[UUID, str] = {}
            if creator_ids:
                for uid, first_name, last_name, email in (
                    db.query(User.id, User.first_name, User.last_name, User.email)
                    .filter(User.id.in_(creator_ids))
                    .all()
                ):
                    full = f"{first_name or ''} {last_name or ''}".strip()
                    creator_name_map[uid] = full or (email.split("@")[0] if email else "")

            # 5. BUILD RESPONSE (preserving ordered_ids order)
            results = []
            for tid in ordered_ids:
                test = test_by_id.get(tid)
                if not test:
                    continue
                skills = _extract_unique_skills(test.sections)
                skill_area = (
                    test.sections[0].skill_area
                    if test.sections
                    else SkillArea.READING
                )
                st = stats_map[tid]
                results.append(
                    TeacherTestListResponse(
                        id=test.id,
                        title=test.title,
                        description=test.description,
                        skill=skill_area,
                        skills=skills,
                        difficulty=test.difficulty_level or DifficultyLevel.MEDIUM,
                        target_band_min=float(test.target_band_min) if test.target_band_min is not None else None,
                        target_band_max=float(test.target_band_max) if test.target_band_max is not None else None,
                        test_type=(
                            test.test_type.value
                            if hasattr(test.test_type, "value")
                            else test.test_type
                        ),
                        duration_minutes=test.time_limit_minutes or 0,
                        total_questions=len(test.questions),
                        total_points=float(test.total_points or 0),
                        created_at=test.created_at,
                        updated_at=test.updated_at,
                        start_time=test.start_time,
                        end_time=test.end_time,
                        status=(
                            test.status.value
                            if hasattr(test.status, "value")
                            else test.status
                        ),
                        class_id=test.class_id,
                        class_name=class_name_map.get(test.class_id) if test.class_id else None,
                        created_by_id=test.created_by,
                        created_by_name=creator_name_map.get(test.created_by) if test.created_by else None,
                        pending_attempts_count=st["pending"],
                        total_attempts_count=st["total"],
                        graded_attempts_count=st["graded"],
                        in_progress_attempts_count=st["in_progress"],
                        unique_students_count=st["unique_students"],
                        avg_percentage=st["avg_percentage"],
                        pass_rate=compute_pass_rate(st["graded"], st["passed"]),
                        last_attempt_at=st["last_attempt_at"],
                        can_manage=compute_can_manage(
                            created_by=test.created_by,
                            class_id=test.class_id,
                            viewer_id=viewer_id,
                            managed_class_ids=viewer_managed_class_ids,
                            is_staff_limited=viewer_is_staff_limited,
                        ),
                    )
                )

            return PaginationResponse(data=results, meta=meta)

        except Exception as e:
            logger.exception("Error listing tests for teacher/admin: %s", e)
            raise APIException(status_code=500, code="LIST_TESTS_ERROR", message=None)

    def get_manage_overview(
        self,
        db: Session,
        scope_user_id: Optional[UUID] = None,
        managed_class_ids: Optional[List[UUID]] = None,
    ) -> Dict[str, Any]:
        """Dashboard KPI tổng hợp cho trang quản lý đề thi của Giáo viên/TA/Admin."""
        now = datetime.now(timezone.utc)
        seven_days_ago = now - timedelta(days=7)
        three_days_later = now + timedelta(days=3)

        scoped_tests = db.query(Test).filter(
            Test.deleted_at.is_(None),
            Test.visibility != TestVisibility.PERSONAL_PRACTICE,
        )
        scoped_tests = _apply_test_scope(scoped_tests, scope_user_id, managed_class_ids)

        status_rows = (
            scoped_tests.with_entities(Test.status, func.count(Test.id))
            .group_by(Test.status)
            .all()
        )
        status_counts: Dict[str, int] = {}
        for st_val, cnt in status_rows:
            key = st_val.value if hasattr(st_val, "value") else str(st_val)
            status_counts[key] = int(cnt or 0)

        total_tests = sum(status_counts.values())
        class_tests = scoped_tests.filter(Test.class_id.isnot(None)).count()
        practice_tests = max(0, total_tests - class_tests)

        scoped_test_ids_subq = scoped_tests.with_entities(Test.id).subquery()

        attempt_base = db.query(TestAttempt).filter(
            TestAttempt.deleted_at.is_(None),
            TestAttempt.test_id.in_(db.query(scoped_test_ids_subq.c.id)),
        )

        agg_row = attempt_base.with_entities(
            func.count(TestAttempt.id).label("total"),
            func.sum(
                case((TestAttempt.started_at >= seven_days_ago, 1), else_=0)
            ).label("last_7_days"),
            func.sum(
                case((TestAttempt.status == AttemptStatus.SUBMITTED, 1), else_=0)
            ).label("pending_grading"),
            func.sum(
                case((TestAttempt.status == AttemptStatus.GRADED, 1), else_=0)
            ).label("graded"),
            func.sum(
                case((TestAttempt.status == AttemptStatus.IN_PROGRESS, 1), else_=0)
            ).label("in_progress"),
            func.count(distinct(TestAttempt.student_id)).label("unique_students"),
            func.avg(
                case(
                    (TestAttempt.status == AttemptStatus.GRADED, TestAttempt.percentage_score),
                    else_=None,
                )
            ).label("avg_percentage"),
            func.sum(
                case(
                    (
                        (TestAttempt.status == AttemptStatus.GRADED)
                        & (TestAttempt.passed.is_(True)),
                        1,
                    ),
                    else_=0,
                )
            ).label("passed"),
        ).first()

        graded_cnt = int((agg_row.graded if agg_row else 0) or 0)
        passed_cnt = int((agg_row.passed if agg_row else 0) or 0)
        avg_pct = (
            round(float(agg_row.avg_percentage), 1)
            if agg_row and agg_row.avg_percentage is not None
            else None
        )

        top_rows = (
            scoped_tests.with_entities(
                Test.id,
                Test.title,
                func.count(TestAttempt.id).label("total_attempts"),
            )
            .join(
                TestAttempt,
                (TestAttempt.test_id == Test.id) & (TestAttempt.deleted_at.is_(None)),
            )
            .group_by(Test.id, Test.title)
            .order_by(func.count(TestAttempt.id).desc(), Test.created_at.desc())
            .limit(5)
            .all()
        )

        drafts_older_than_7_days = scoped_tests.filter(
            Test.status == TestStatus.DRAFT,
            Test.created_at < seven_days_ago,
        ).count()

        tests_with_attempts_subq = (
            attempt_base.with_entities(TestAttempt.test_id).distinct().subquery()
        )
        published_without_attempts = scoped_tests.filter(
            Test.status.in_([TestStatus.PUBLISHED, TestStatus.ACTIVE]),
            ~Test.id.in_(db.query(tests_with_attempts_subq.c.test_id)),
        ).count()

        closing_within_3_days = scoped_tests.filter(
            Test.status.in_([TestStatus.PUBLISHED, TestStatus.ACTIVE]),
            Test.end_time.isnot(None),
            Test.end_time >= now,
            Test.end_time <= three_days_later,
        ).count()

        return {
            "tests": {
                "total": total_tests,
                "draft": status_counts.get("draft", 0),
                "published": status_counts.get("published", 0),
                "active": status_counts.get("active", 0),
                "closed": status_counts.get("closed", 0),
                "archived": status_counts.get("archived", 0),
                "class_tests": class_tests,
                "practice_tests": practice_tests,
            },
            "attempts": {
                "total": int((agg_row.total if agg_row else 0) or 0),
                "last_7_days": int((agg_row.last_7_days if agg_row else 0) or 0),
                "pending_grading": int((agg_row.pending_grading if agg_row else 0) or 0),
                "graded": graded_cnt,
                "in_progress": int((agg_row.in_progress if agg_row else 0) or 0),
                "unique_students": int((agg_row.unique_students if agg_row else 0) or 0),
                "avg_percentage": avg_pct,
                "pass_rate": compute_pass_rate(graded_cnt, passed_cnt),
            },
            "top_tests": [
                {
                    "id": str(tid),
                    "title": title,
                    "total_attempts": int(cnt or 0),
                }
                for tid, title, cnt in top_rows
            ],
            "needs_attention": {
                "drafts_older_than_7_days": drafts_older_than_7_days,
                "published_without_attempts": published_without_attempts,
                "closing_within_3_days": closing_within_3_days,
            },
        }


    def list_tests_for_student(
        self,
        db: Session,
        student_id: UUID,
        class_id: Optional[UUID] = None,
        skill: Optional[SkillArea] = None,
        difficulty: Optional[DifficultyLevel] = None,
        tags: Optional[Dict[str, str]] = None,  # e.g. {"task_type": "writing_task_1", "chart_type": "bar_chart"}
        skip: int = 0,
        limit: int = 20,
        user_role: Optional[Any] = None,
    ):
        try:
            now = datetime.now(timezone.utc)
            from app.repositories.test_repository import STAFF_ROLES, test_repository

            # ============================================================
            # 1. BASE QUERY
            # ============================================================
            base_query = (
                db.query(Test)
                .filter(
                    Test.deleted_at.is_(None),
                    Test.status == TestStatus.PUBLISHED,
                    Test.visibility != TestVisibility.PERSONAL_PRACTICE,
                    (Test.start_time.is_(None)) | (Test.start_time <= now),
                    (Test.end_time.is_(None)) | (Test.end_time >= now),
                )
            )
            if difficulty is not None:
                base_query = base_query.filter(Test.difficulty_level == difficulty)

            is_staff = user_role in STAFF_ROLES if user_role is not None else False
            if not is_staff:
                enrolled_ids = test_repository.get_student_enrolled_class_ids(
                    db, student_id, active_only=False
                )
                if class_id is not None:
                    if class_id not in enrolled_ids:
                        page = (skip // limit) + 1 if limit > 0 else 1
                        return PaginationResponse(
                            data=[],
                            meta=PaginationMetadata(
                                page=page, limit=limit, total=0, total_pages=0
                            ),
                        )
                    base_query = base_query.filter(Test.class_id == class_id)
                elif enrolled_ids:
                    base_query = base_query.filter(
                        or_(Test.class_id.is_(None), Test.class_id.in_(enrolled_ids))
                    )
                else:
                    base_query = base_query.filter(Test.class_id.is_(None))
            elif class_id:
                base_query = base_query.filter(Test.class_id == class_id)

            if skill:
                base_query = base_query.filter(
                    Test.id.in_(
                        db.query(TestSection.test_id)
                        .filter(TestSection.skill_area == skill)
                    )
                )

            # Tags filter — JSONB containment trên QuestionBank.tags
            # Đi qua chain: Test → TestQuestion → QuestionBank
            if tags:
                for tag_key, tag_value in tags.items():
                    if tag_value:  # bỏ qua nếu value rỗng
                        containment = {tag_key: tag_value}
                        base_query = base_query.filter(
                            Test.id.in_(
                                db.query(TestQuestion.test_id)
                                .join(QuestionBank, QuestionBank.id == TestQuestion.question_id)
                                .filter(
                                    cast(QuestionBank.tags, JSONB).contains(containment)
                                )
                            )
                        )

            # ============================================================
            # 2. TOTAL & METADATA
            # ============================================================
            total = base_query.count()
            
            # Tính toán phân trang
            page = (skip // limit) + 1 if limit > 0 else 1
            total_pages = math.ceil(total / limit) if limit > 0 else 1

            # Khởi tạo Metadata chuẩn
            meta = PaginationMetadata(
                page=page,
                limit=limit,
                total=total,
                total_pages=total_pages
            )

            # ============================================================
            # 3. DATA QUERY
            # ============================================================
            tests = (
                base_query
                .options(
                    joinedload(Test.sections),
                    joinedload(Test.questions)
                )
                .order_by(
                    Test.start_time.desc().nullslast(),
                    Test.created_at.desc()
                )
                .offset(skip)
                .limit(limit)
                .all()
            )

            if not tests:
                return PaginationResponse(data=[], meta=meta)

            test_ids = [t.id for t in tests]

            # ============================================================
            # 4. BATCH ATTEMPTS PER STUDENT
            # ============================================================
            attempt_rows = (
                db.query(
                    TestAttempt.test_id,
                    func.count(TestAttempt.id).label("attempts_count"),
                    func.max(TestAttempt.attempt_number).label("max_attempt")
                )
                .filter(
                    TestAttempt.test_id.in_(test_ids),
                    TestAttempt.student_id == student_id
                )
                .group_by(TestAttempt.test_id)
                .all()
            )

            attempts_map = {
                r.test_id: {
                    "count": r.attempts_count,
                    "max_attempt": r.max_attempt or 0
                }
                for r in attempt_rows
            }

            # ============================================================
            # 5. BUILD RESPONSE
            # ============================================================
            results = [] # FIX LỖI: Trả về list rỗng, không phải [TestDetailResponse]

            for test in tests:
                skill_area = (
                    test.sections[0].skill_area
                    if test.sections
                    else SkillArea.READING
                )

                attempt_info = attempts_map.get(
                    test.id,
                    {"count": 0, "max_attempt": 0}
                )

                max_attempts = test.max_attempts or 1
                can_attempt = attempt_info["count"] < max_attempts

                results.append(StudentTestListResponse(
                    id=test.id,
                    title=test.title,
                    description=test.description,
                    skill=skill_area,
                    difficulty=test.difficulty_level or DifficultyLevel.MEDIUM,
                    target_band_min=float(test.target_band_min) if test.target_band_min is not None else None,
                    target_band_max=float(test.target_band_max) if test.target_band_max is not None else None,
                    test_type=test.test_type.value if hasattr(test.test_type, 'value') else test.test_type,
                    duration_minutes=test.time_limit_minutes or 0,
                    total_questions=len(test.questions),
                    created_at=test.created_at,
                    status=test.status.value if hasattr(test.status, 'value') else test.status,
                    
                    total_points=float(test.total_points or 0),
                    passing_score=float(test.passing_score or 0),
                    attempts_count=attempt_info["count"],
                    max_attempts=max_attempts,
                    can_attempt=can_attempt
                ))

            return PaginationResponse(
                data=results,
                meta=meta
            )

        except Exception as e:
            raise APIException(status_code=500, code="LIST_TESTS_ERROR", message=None)

    def list_tests_for_guest(
        self,
        db: Session,
        skill: Optional[SkillArea] = None,
        difficulty: Optional[DifficultyLevel] = None,
        skip: int = 0,
        limit: int = 20
    ):
        try:
            now = datetime.now(timezone.utc)
            base_query = (
                db.query(Test)
                .filter(
                    Test.deleted_at.is_(None),
                    Test.status == TestStatus.PUBLISHED,
                    Test.class_id.is_(None),
                    Test.visibility == TestVisibility.PUBLIC,
                    (Test.start_time.is_(None)) | (Test.start_time <= now),
                    (Test.end_time.is_(None)) | (Test.end_time >= now),
                )
            )
            if difficulty is not None:
                base_query = base_query.filter(Test.difficulty_level == difficulty)

            if skill:
                base_query = base_query.filter(
                    Test.id.in_(
                        db.query(TestSection.test_id)
                        .filter(TestSection.skill_area == skill)
                    )
                )

            total = base_query.count()
            page = (skip // limit) + 1 if limit > 0 else 1
            total_pages = math.ceil(total / limit) if limit > 0 else 1

            meta = PaginationMetadata(
                page=page,
                limit=limit,
                total=total,
                total_pages=total_pages
            )

            tests = (
                base_query
                .options(
                    joinedload(Test.sections),
                    joinedload(Test.questions)
                )
                .order_by(
                    Test.start_time.desc().nullslast(),
                    Test.created_at.desc()
                )
                .offset(skip)
                .limit(limit)
                .all()
            )

            if not tests:
                return PaginationResponse(data=[], meta=meta)

            results = []
            for test in tests:
                skill_area = (
                    test.sections[0].skill_area
                    if test.sections
                    else SkillArea.READING
                )
                results.append(StudentTestListResponse(
                    id=test.id,
                    title=test.title,
                    description=test.description,
                    skill=skill_area,
                    difficulty=test.difficulty_level or DifficultyLevel.MEDIUM,
                    target_band_min=float(test.target_band_min) if test.target_band_min is not None else None,
                    target_band_max=float(test.target_band_max) if test.target_band_max is not None else None,
                    test_type=test.test_type.value if hasattr(test.test_type, 'value') else test.test_type,
                    duration_minutes=test.time_limit_minutes or 0,
                    total_questions=len(test.questions),
                    created_at=test.created_at,
                    status=test.status.value if hasattr(test.status, 'value') else test.status,
                    total_points=float(test.total_points or 0),
                    passing_score=float(test.passing_score or 0),
                    attempts_count=0,
                    max_attempts=test.max_attempts or 1,
                    can_attempt=True
                ))

            return PaginationResponse(
                data=results,
                meta=meta
            )
        except Exception as e:
            raise APIException(status_code=500, code="LIST_TESTS_ERROR", message=None)


    def get_test_summary(self, db: Session, test_id: UUID):
        """
        Get test summary with statistics
        """
        
        test = db.query(Test).filter(
            Test.id == test_id,
            Test.deleted_at.is_(None)
        ).first()
        
        if not test:
            raise HTTPException(404, "Test not found")
        
        # Count questions
        total_questions = (
            db.query(TestQuestion)
            .filter(TestQuestion.test_id == test_id)
            .count()
        )
        
        # Count attempts
        total_attempts = (
            db.query(TestAttempt)
            .filter(TestAttempt.test_id == test_id)
            .count()
        )
        
        # Count completed attempts
        completed_attempts = (
            db.query(TestAttempt)
            .filter(
                TestAttempt.test_id == test_id,
                TestAttempt.status.in_([AttemptStatus.GRADED, AttemptStatus.SUBMITTED])
            )
            .count()
        )
        
        # Calculate average score
        avg_score = (
            db.query(func.avg(TestAttempt.total_score))
            .filter(
                TestAttempt.test_id == test_id,
                TestAttempt.status == AttemptStatus.GRADED
            )
            .scalar()
        )
        
        # Calculate pass rate
        passed_count = (
            db.query(TestAttempt)
            .filter(
                TestAttempt.test_id == test_id,
                TestAttempt.passed == True
            )
            .count()
        )
        
        pass_rate = (
            round((passed_count / completed_attempts) * 100, 2)
            if completed_attempts > 0
            else 0
        )
        
        return {
            "id": test.id,
            "title": test.title,
            "description": test.description,
            "test_type": test.test_type.value if test.test_type else None,
            "status": test.status.value,
            "total_questions": total_questions,
            "total_points": float(test.total_points or 0),
            "time_limit_minutes": test.time_limit_minutes,
            "total_attempts": total_attempts,
            "completed_attempts": completed_attempts,
            "average_score": round(float(avg_score or 0), 2),
            "pass_rate": pass_rate,
            "created_at": test.created_at,
            "start_time": test.start_time,
            "end_time": test.end_time,
        }
    
    # ============================================================
    # LOAD STRUCTURE
    # ============================================================
    def _load_test_structure(self, db: Session, test_id: UUID, for_student: bool):
        """
        Load test structure với eager loading đầy đủ
        """
        query = (
            db.query(Test)
            .options(
                selectinload(Test.sections)
                .selectinload(TestSection.parts)
                .selectinload(TestSectionPart.passage),
                selectinload(Test.sections)
                .selectinload(TestSection.parts)
                .selectinload(TestSectionPart.question_groups)
                .selectinload(QuestionGroup.test_questions)
                .selectinload(TestQuestion.question),
            )
            .filter(Test.id == test_id, Test.deleted_at.is_(None))
        )

        if for_student:
            query = query.filter(Test.status == TestStatus.PUBLISHED)

        test = query.first()
        if not test:
            raise HTTPException(404, "Test not found")

        return test

    @staticmethod
    def _normalize_placeholder_numbers(text: str, order_numbers: List[int]) -> str:
        """Remap {{N}} placeholders to actual group order_numbers when extracted into a subset test."""
        if not text or not order_numbers:
            return text
        pattern = re.compile(r"\{\{\s*(\d+)\s*\}\}")
        matches = [int(m.group(1)) for m in pattern.finditer(text)]
        if not matches:
            return text
        distinct_nums = sorted(set(matches))
        if len(distinct_nums) != len(order_numbers):
            return text
        if set(distinct_nums) == set(order_numbers):
            return text
        mapping = {old: new for old, new in zip(distinct_nums, order_numbers)}
        return pattern.sub(lambda m: f"{{{{{mapping[int(m.group(1))]}}}}}", text)

    # ============================================================
    # BUILD RESPONSE
    # ============================================================
    def build_test_response(self, test: Test):

        sections = []

        for section in test.sections:
            parts = []

            for part in section.parts:
                groups = []

                for group in part.question_groups:
                    questions = []
                    group_metadata: Dict[str, Any] = {}

                    # ================= OPTIONAL SORT =================
                    sorted_questions = sorted(
                        group.test_questions,
                        key=lambda tq: tq.group_order_number
                    )

                    for tq in sorted_questions:
                        qb = tq.question
                        extra_meta = qb.extra_metadata if isinstance(qb.extra_metadata, dict) else None
                        if extra_meta:
                            raw_group_meta = extra_meta.get("group_metadata")
                            if isinstance(raw_group_meta, dict):
                                group_metadata.update(dict(raw_group_meta))
                            raw_template = extra_meta.get("group_template")
                            if isinstance(raw_template, str) and raw_template.strip():
                                group_metadata["template"] = raw_template

                        questions.append({
                            "id": qb.id,
                            "title": qb.title,
                            "question_text": qb.question_text,
                            "question_type": qb.question_type.value,
                            "difficulty_level": qb.difficulty_level.value if qb.difficulty_level else None,
                            "skill_area": qb.skill_area.value if qb.skill_area else None,
                            "options": qb.options,
                            "image_url": qb.image_url,
                            "audio_url": qb.audio_url,
                            "tags": qb.tags,

                            "points": float(tq.points or 0),
                            "order_number": tq.order_number,
                            "group_order_number": tq.group_order_number,  # ✅ FIX
                            "status": qb.status.value if hasattr(qb.status, 'value') else str(qb.status),
                            "visible_metadata": (
                                {
                                    k: v
                                    for k, v in extra_meta.items()
                                    if k not in {
                                        "structured_explanation",
                                        "group_template",
                                        "group_metadata",
                                        "sample_answer",
                                        "ai_review_meta",
                                    }
                                }
                                if extra_meta is not None
                                else qb.extra_metadata
                            ),

                            "correct_answer": qb.correct_answer,
                            "rubric": qb.rubric,
                            "explanation": qb.explanation if hasattr(qb, 'explanation') else None,
                            "internal_metadata": qb.extra_metadata,
                        })

                    order_numbers = [
                        int(q["order_number"])
                        for q in questions
                        if isinstance(q.get("order_number"), int)
                    ]
                    if isinstance(group_metadata.get("template"), str):
                        group_metadata["template"] = self._normalize_placeholder_numbers(
                            group_metadata["template"], order_numbers
                        )

                    group_instructions = group.instructions
                    if (
                        isinstance(group_instructions, str)
                        and "|" in group_instructions
                        and "{{" in group_instructions
                    ):
                        group_instructions = self._normalize_placeholder_numbers(
                            group_instructions, order_numbers
                        )

                    group_qtype = (
                        group.question_type.value
                        if hasattr(group.question_type, "value")
                        else str(group.question_type or "")
                    )
                    if group_qtype == "summary_completion" and order_numbers:
                        for q_item in questions:
                            q_text = q_item.get("question_text")
                            if isinstance(q_text, str) and "{{" in q_text:
                                q_item["question_text"] = (
                                    self._normalize_placeholder_numbers(
                                        q_text, order_numbers
                                    )
                                )

                    groups.append({
                        "id": group.id,
                        "name": group.name,
                        "order_number": group.order_number,
                        "question_type": group.question_type.value if hasattr(group.question_type, "value") else group.question_type,
                        "instructions": group_instructions,
                        "image_url": group.image_url,
                        "metadata": group_metadata or None,
                        "questions": questions
                    })

                # ================= FIX PASSAGE =================
                passage_data = None
                if part.passage:
                    passage_data = {
                        "id": part.passage.id,
                        "title": part.passage.title,
                        "text_content": part.passage.text_content,
                        "audio_url": part.passage.audio_url,
                        "image_url": part.passage.image_url,
                        "duration_seconds": part.passage.duration_seconds,
                        "difficulty_level": part.passage.difficulty_level.value if part.passage.difficulty_level else None,
                        "target_band_min": float(part.passage.target_band_min) if part.passage.target_band_min is not None else None,
                        "target_band_max": float(part.passage.target_band_max) if part.passage.target_band_max is not None else None,
                        "tags": part.passage.tags if isinstance(part.passage.tags, dict) else None,
                    }

                part_qtypes = []
                part_q_count = 0
                for g_item in groups:
                    gt = g_item["question_type"]
                    if gt not in part_qtypes:
                        part_qtypes.append(gt)
                    part_q_count += len(g_item["questions"])

                parts.append({
                    "id": part.id,
                    "name": part.name,
                    "order_number": part.order_number,
                    "passage": passage_data,  # ✅ FIX
                    "min_questions": part.min_questions,
                    "max_questions": part.max_questions,
                    "image_url": part.image_url,
                    "audio_url": part.audio_url,
                    "instructions": part.instructions,
                    "structure_part_id": part.structure_part_id,
                    "question_types": part_qtypes,
                    "question_count": part_q_count,
                    "difficulty_level": part.passage.difficulty_level.value if (part.passage and part.passage.difficulty_level) else (test.difficulty_level.value if test.difficulty_level else None),
                    "target_band_min": float(part.passage.target_band_min) if (part.passage and part.passage.target_band_min is not None) else (float(test.target_band_min) if test.target_band_min is not None else None),
                    "target_band_max": float(part.passage.target_band_max) if (part.passage and part.passage.target_band_max is not None) else (float(test.target_band_max) if test.target_band_max is not None else None),
                    "question_groups": groups
                })

            sections.append({
                "id": section.id,
                "name": section.name,
                "order_number": section.order_number,
                "skill_area": section.skill_area.value if section.skill_area else None,
                "time_limit_minutes": section.time_limit_minutes,
                "instructions": section.instructions,
                "structure_section_id": section.structure_section_id,
                "parts": parts
            })

        return {
            "id": test.id,
            "title": test.title,
            "description": test.description,
            "instructions": test.instructions,
            "test_type": test.test_type.value if test.test_type else "standard",
            "time_limit_minutes": test.time_limit_minutes,
            "total_points": float(test.total_points or 0),
            "passing_score": float(test.passing_score or 0),
            "max_attempts": test.max_attempts or 1,
            "randomize_questions": test.randomize_questions or False,
            "show_results_immediately": test.show_results_immediately or False,
            "start_time": test.start_time,
            "end_time": test.end_time,
            "status": test.status.value if hasattr(test.status, 'value') else str(test.status),
            "ai_grading_enabled": test.ai_grading_enabled or False,
            "visibility": test.visibility.value if hasattr(test.visibility, "value") else (test.visibility or "public"),
            "difficulty_level": test.difficulty_level.value if test.difficulty_level else None,
            "difficulty_override": bool(test.difficulty_override),
            "target_band_min": float(test.target_band_min) if test.target_band_min is not None else None,
            "target_band_max": float(test.target_band_max) if test.target_band_max is not None else None,
            "created_by": test.created_by,
            "created_at": test.created_at,
            "updated_at": test.updated_at,
            "class_id": test.class_id,
            "course_id": test.course_id,
            "exam_type_id": test.exam_type_id,
            "structure_id": test.structure_id,
            "sections": sections
        }

    def get_test_by_id(self, db: Session, test_id: UUID) -> Test:
        """
        Lấy thông tin Test và preload các thông tin quan trọng 
        để phục vụ validation (questions, sections).
        """
        test = (
            db.query(Test)
            # Quan trọng: Load sẵn test_questions để tính tổng điểm ở hàm publish_test
            .options(
                selectinload(Test.questions),
                selectinload(Test.sections),
            )
            .filter(
                Test.id == test_id,
                Test.deleted_at.is_(None)
            )
            .first()
        )

        if not test:
            raise HTTPException(status_code=404, detail="Test not found")

        return test

    def update_test_difficulty(
        self,
        db: Session,
        test_id: UUID,
        difficulty_level: DifficultyLevel,
        target_band_min: Optional[float],
        target_band_max: Optional[float],
        difficulty_override: bool,
        updated_by: UUID,
    ) -> Test:
        from app.services.test.difficulty_calibrator import BAND_MAP

        test = self.get_test_by_id(db, test_id)
        if target_band_min is not None and target_band_max is not None and target_band_min > target_band_max:
            raise APIException(
                status_code=400,
                code="INVALID_BAND_RANGE",
                message="target_band_min không được lớn hơn target_band_max.",
            )
        default_min, default_max = BAND_MAP[difficulty_level]
        test.difficulty_level = difficulty_level
        test.difficulty_override = difficulty_override
        test.target_band_min = target_band_min if target_band_min is not None else default_min
        test.target_band_max = target_band_max if target_band_max is not None else default_max
        test.updated_by = updated_by
        db.commit()
        db.refresh(test)
        return test

test_service = TestService()
