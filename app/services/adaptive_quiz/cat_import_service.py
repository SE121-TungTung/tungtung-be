"""Async CAT Question Bank import service (JSON / CSV / AI PDF-DOCX-Image extraction)."""

from __future__ import annotations

import csv
import io
import json
import logging
import os
import uuid
from typing import Any, Dict, List, Optional, Set, Tuple

from sqlalchemy.orm import Session

from app.core.exceptions import APIException
from app.core.redis import redis_manager
from app.models.test import DifficultyLevel, QuestionType
from app.models.user import User
from app.repositories.adaptive_quiz_repository import AdaptiveQuestionPoolRepository
from app.services.adaptive_quiz.cat_bank_service import (
    ALLOWED_CAT_QUESTION_TYPES,
    ALLOWED_CAT_SKILLS,
    CATBankService,
    HARD_ERROR_FLAGS,
    infer_initial_irt,
    normalize_cat_options,
    normalize_question_text,
    validate_cat_item_dict,
)

logger = logging.getLogger(__name__)

IMPORT_JOB_TTL_SECONDS = 1800
SUPPORTED_AI_EXTS = {".pdf", ".docx", ".txt", ".md", ".png", ".jpg", ".jpeg", ".webp"}
SUPPORTED_STRUCTURED_EXTS = {".json", ".csv"}
ALL_SUPPORTED_EXTS = SUPPORTED_AI_EXTS | SUPPORTED_STRUCTURED_EXTS

_LOCAL_CAT_IMPORT_JOBS: Dict[str, Dict[str, Any]] = {}


def _job_redis_key(job_id: str) -> str:
    return f"cat_import_job:{job_id}"


def _prune_local_jobs() -> None:
    if len(_LOCAL_CAT_IMPORT_JOBS) > 100:
        for old_key in list(_LOCAL_CAT_IMPORT_JOBS.keys())[: len(_LOCAL_CAT_IMPORT_JOBS) - 100]:
            _LOCAL_CAT_IMPORT_JOBS.pop(old_key, None)


async def _save_job(snapshot: Dict[str, Any]) -> None:
    job_id = str(snapshot["job_id"])
    _LOCAL_CAT_IMPORT_JOBS[job_id] = snapshot
    _prune_local_jobs()
    client = redis_manager.redis_client
    if client is not None:
        try:
            await client.setex(
                _job_redis_key(job_id),
                IMPORT_JOB_TTL_SECONDS,
                json.dumps(snapshot, ensure_ascii=False),
            )
        except Exception as exc:
            logger.warning("Failed to persist CAT import job %s to Redis: %s", job_id, exc)


async def get_cat_import_job(job_id: str) -> Optional[Dict[str, Any]]:
    client = redis_manager.redis_client
    if client is not None:
        try:
            raw = await client.get(_job_redis_key(job_id))
            if raw:
                return json.loads(raw)
        except Exception as exc:
            logger.warning("Failed to load CAT import job %s from Redis: %s", job_id, exc)
    return _LOCAL_CAT_IMPORT_JOBS.get(job_id)


def _safe_float(val: Any) -> Optional[float]:
    if val is None or str(val).strip() == "":
        return None
    try:
        return float(val)
    except (TypeError, ValueError):
        return None


def _build_preview_item(
    raw: Dict[str, Any],
    *,
    skill_hint: Optional[str],
    existing_keys: Set[Tuple[str, str]],
    seen_in_batch: Set[Tuple[str, str]],
    index: int,
) -> Dict[str, Any]:
    skill = str(raw.get("skill_area") or skill_hint or "reading").strip().lower()
    qtype = str(raw.get("question_type") or QuestionType.MULTIPLE_CHOICE.value).strip().lower()
    diff = str(raw.get("difficulty_level") or DifficultyLevel.MEDIUM.value).strip().lower()

    options_raw = raw.get("options")
    if options_raw is None and raw.get("options_json"):
        try:
            options_raw = json.loads(str(raw["options_json"]))
        except Exception:
            options_raw = []
    options = normalize_cat_options(options_raw, qtype)

    init_a, init_b, init_c = infer_initial_irt(diff, qtype)
    a_val = _safe_float(raw.get("irt_discrimination") if raw.get("irt_discrimination") is not None else raw.get("irt_a"))
    b_val = _safe_float(raw.get("irt_difficulty") if raw.get("irt_difficulty") is not None else raw.get("irt_b"))
    c_val = _safe_float(raw.get("irt_guessing") if raw.get("irt_guessing") is not None else raw.get("irt_c"))

    transcript = str(raw.get("transcript") or "").strip()
    passage_text = str(raw.get("passage_text") or "").strip()
    if skill == "listening" and not transcript and passage_text:
        transcript = passage_text
        passage_text = ""

    item: Dict[str, Any] = {
        "temp_id": str(raw.get("temp_id") or f"cat-imp-{index + 1}-{uuid.uuid4().hex[:6]}"),
        "title": str(raw.get("title") or f"CAT {skill.title()} #{index + 1}").strip(),
        "skill_area": skill,
        "question_type": qtype,
        "difficulty_level": diff,
        "question_text": str(raw.get("question_text") or "").strip(),
        "options": options,
        "correct_answer": str(raw.get("correct_answer") or "").strip(),
        "explanation": str(raw.get("explanation") or "").strip() or None,
        "passage_title": str(raw.get("passage_title") or "").strip() or None,
        "passage_text": passage_text or None,
        "transcript": transcript or None,
        "audio_url": str(raw.get("audio_url") or "").strip() or None,
        "grammar_tip": str(raw.get("grammar_tip") or "").strip() or None,
        "irt_discrimination": round(a_val if a_val is not None else init_a, 4),
        "irt_difficulty": round(b_val if b_val is not None else init_b, 4),
        "irt_guessing": round(c_val if c_val is not None else init_c, 4),
        "irt_calibrated": bool(raw.get("irt_calibrated", False)),
    }

    flags = validate_cat_item_dict(item)
    dedupe_key = (skill, normalize_question_text(item["question_text"]))
    if dedupe_key[1]:
        if dedupe_key in existing_keys:
            flags.append("DUPLICATE_IN_DB")
        elif dedupe_key in seen_in_batch:
            flags.append("DUPLICATE_IN_FILE")
        else:
            seen_in_batch.add(dedupe_key)

    has_blocking = any(f in HARD_ERROR_FLAGS for f in flags) or (
        "DUPLICATE_IN_DB" in flags or "DUPLICATE_IN_FILE" in flags
    )
    item["review_flags"] = flags
    item["selected"] = not has_blocking
    return item


def _summarize_preview(items: List[Dict[str, Any]]) -> Dict[str, int]:
    return {
        "total": len(items),
        "ready": sum(1 for i in items if i.get("selected")),
        "warnings": sum(1 for i in items if i.get("review_flags")),
        "duplicates": sum(
            1
            for i in items
            if "DUPLICATE_IN_DB" in i.get("review_flags", [])
            or "DUPLICATE_IN_FILE" in i.get("review_flags", [])
        ),
        "unsupported": sum(
            1
            for i in items
            if "UNSUPPORTED_FOR_CAT" in i.get("review_flags", [])
            or "INVALID_SKILL" in i.get("review_flags", [])
        ),
    }


def _parse_json_items(raw_bytes: bytes) -> List[Dict[str, Any]]:
    try:
        parsed = json.loads(raw_bytes.decode("utf-8-sig"))
    except Exception as exc:
        raise APIException(
            status_code=400,
            code="INVALID_JSON_FILE",
            message=f"Không thể đọc file JSON: {exc}",
        )
    if isinstance(parsed, list):
        return [x for x in parsed if isinstance(x, dict)]
    if isinstance(parsed, dict) and isinstance(parsed.get("items"), list):
        return [x for x in parsed["items"] if isinstance(x, dict)]
    raise APIException(
        status_code=400,
        code="INVALID_JSON_SCHEMA",
        message="File JSON phải là danh sách câu hỏi [...] hoặc object {'items': [...]}",
    )


def _parse_csv_items(raw_bytes: bytes) -> List[Dict[str, Any]]:
    try:
        text = raw_bytes.decode("utf-8-sig")
        reader = csv.DictReader(io.StringIO(text))
        return [dict(row) for row in reader]
    except Exception as exc:
        raise APIException(
            status_code=400,
            code="INVALID_CSV_FILE",
            message=f"Không thể đọc file CSV: {exc}",
        )


def flatten_ingestion_draft(draft: Dict[str, Any], skill_hint: Optional[str]) -> List[Dict[str, Any]]:
    """Flatten exam_ingestion_agent draft JSON (sections -> parts -> groups -> questions) into CAT items."""
    flattened: List[Dict[str, Any]] = []
    sections = draft.get("sections") or []
    for sec in sections:
        sec_skill = str(sec.get("skill_area") or skill_hint or "reading").strip().lower()
        for part in sec.get("parts") or []:
            passage = part.get("passage") or {}
            passage_title = passage.get("title") or part.get("name")
            passage_content = passage.get("content") or passage.get("text_content") or ""
            for grp in part.get("question_groups") or []:
                grp_qtype = str(grp.get("question_type") or "multiple_choice").strip().lower()
                grp_instr = grp.get("instructions") or ""
                for q in grp.get("questions") or []:
                    meta = q.get("ai_review_meta") or {}
                    correct = q.get("correct_answer") or meta.get("suggested_answer") or ""
                    qtype = str(q.get("question_type") or grp_qtype).strip().lower()
                    qnum = q.get("question_number") or (len(flattened) + 1)
                    flattened.append(
                        {
                            "title": f"{passage_title or sec_skill.title()} — Q{qnum}",
                            "skill_area": sec_skill,
                            "question_type": qtype,
                            "difficulty_level": q.get("difficulty_level") or "medium",
                            "question_text": q.get("question_text") or "",
                            "options": q.get("options") or [],
                            "correct_answer": correct,
                            "explanation": q.get("explanation") or meta.get("reasoning") or None,
                            "passage_title": passage_title,
                            "passage_text": passage_content if sec_skill == "reading" else None,
                            "transcript": passage_content if sec_skill == "listening" else None,
                            "instructions": grp_instr or None,
                            "irt_calibrated": False,
                        }
                    )
    return flattened


class CATImportService:
    def __init__(
        self,
        pool_repo: Optional[AdaptiveQuestionPoolRepository] = None,
        bank_service: Optional[CATBankService] = None,
    ):
        self.pool_repo = pool_repo or AdaptiveQuestionPoolRepository()
        self.bank_service = bank_service or CATBankService(pool_repo=self.pool_repo)

    async def create_and_process_structured(
        self,
        db: Session,
        *,
        owner_id: str,
        file_name: str,
        raw_bytes: bytes,
        skill_hint: Optional[str] = None,
    ) -> Dict[str, Any]:
        ext = os.path.splitext(file_name)[1].lower()
        raw_items = _parse_json_items(raw_bytes) if ext == ".json" else _parse_csv_items(raw_bytes)

        existing = self.pool_repo.find_existing_texts(db, list(ALLOWED_CAT_SKILLS))
        seen: Set[Tuple[str, str]] = set()
        preview_items = [
            _build_preview_item(
                r,
                skill_hint=skill_hint,
                existing_keys=existing,
                seen_in_batch=seen,
                index=idx,
            )
            for idx, r in enumerate(raw_items)
        ]
        snapshot: Dict[str, Any] = {
            "job_id": str(uuid.uuid4()),
            "owner_id": str(owner_id),
            "file_name": file_name,
            "mode": "structured",
            "status": "completed",
            "stage": "completed",
            "stage_label": "Đã phân tích file dữ liệu, sẵn sàng rà soát",
            "progress_percent": 100,
            "error": None,
            "items": preview_items,
            "summary": _summarize_preview(preview_items),
        }
        await _save_job(snapshot)
        return snapshot

    async def create_ai_job(
        self,
        *,
        owner_id: str,
        file_name: str,
        skill_hint: Optional[str] = None,
    ) -> Dict[str, Any]:
        ext = os.path.splitext(file_name)[1].lower()
        if ext not in ALL_SUPPORTED_EXTS:
            raise APIException(
                status_code=400,
                code="UNSUPPORTED_FILE_TYPE",
                message=f"Định dạng '{ext}' chưa được hỗ trợ. Chấp nhận: PDF, DOCX, TXT, MD, PNG, JPG, WEBP, JSON, CSV.",
            )
        snapshot: Dict[str, Any] = {
            "job_id": str(uuid.uuid4()),
            "owner_id": str(owner_id),
            "file_name": file_name,
            "mode": "ai",
            "skill_hint": skill_hint,
            "status": "queued",
            "stage": "queued",
            "stage_label": "Đang khởi tạo tiến trình trích xuất AI",
            "progress_percent": 5,
            "error": None,
            "items": [],
            "summary": {"total": 0, "ready": 0, "warnings": 0, "duplicates": 0, "unsupported": 0},
        }
        await _save_job(snapshot)
        return snapshot

    async def run_ai_job(
        self,
        *,
        job_id: str,
        raw_bytes: bytes,
        file_name: str,
        skill_hint: Optional[str] = None,
        existing_keys: Optional[Set[Tuple[str, str]]] = None,
    ) -> None:
        snapshot = await get_cat_import_job(job_id) or {"job_id": job_id, "file_name": file_name}

        async def _update(patch: Dict[str, Any]) -> None:
            snapshot.update(patch)
            await _save_job(snapshot)

        try:
            await _update(
                {
                    "status": "running",
                    "stage": "extracting",
                    "stage_label": "AI đang đọc tài liệu & tách câu hỏi",
                    "progress_percent": 25,
                }
            )
            from app.services.test import exam_ingestion_agent

            draft = await exam_ingestion_agent._run_ingestion_pipeline_bytes(
                raw_bytes=raw_bytes,
                file_name=file_name,
                skill_hint=skill_hint,
                auto_explanations=True,
                auto_suggest_answers=True,
                progress_cb=_update,
            )
            flat = flatten_ingestion_draft(draft, skill_hint=skill_hint)

            # Use passed existing_keys or open a short DB session safely
            dedupe_keys: Set[Tuple[str, str]]
            if existing_keys is not None:
                dedupe_keys = existing_keys
            else:
                from app.core.database import SessionLocal

                local_db = SessionLocal()
                try:
                    dedupe_keys = self.pool_repo.find_existing_texts(local_db, list(ALLOWED_CAT_SKILLS))
                finally:
                    local_db.close()

            seen: Set[Tuple[str, str]] = set()
            preview_items = [
                _build_preview_item(
                    r,
                    skill_hint=skill_hint,
                    existing_keys=dedupe_keys,
                    seen_in_batch=seen,
                    index=idx,
                )
                for idx, r in enumerate(flat)
            ]
            await _update(
                {
                    "status": "completed",
                    "stage": "completed",
                    "stage_label": "Hoàn tất trích xuất — vui lòng rà soát trước khi nhập",
                    "progress_percent": 100,
                    "error": None,
                    "items": preview_items,
                    "summary": _summarize_preview(preview_items),
                }
            )
        except APIException as exc:
            await _update(
                {
                    "status": "failed",
                    "stage": "failed",
                    "stage_label": "Trích xuất thất bại",
                    "error": exc.message,
                }
            )
        except Exception as exc:
            logger.exception("CAT AI import job %s failed", job_id)
            await _update(
                {
                    "status": "failed",
                    "stage": "failed",
                    "stage_label": "Trích xuất thất bại",
                    "error": f"Lỗi khi phân tích file: {exc}",
                }
            )

    def confirm_import(
        self,
        db: Session,
        current_user: User,
        items: List[Dict[str, Any]],
    ) -> Dict[str, Any]:
        existing = self.pool_repo.find_existing_texts(db, list(ALLOWED_CAT_SKILLS))
        created = 0
        skipped = 0
        errors: List[str] = []

        for idx, raw in enumerate(items):
            if raw.get("selected") is False:
                skipped += 1
                continue
            skill = str(raw.get("skill_area") or "").strip().lower()
            qtype = str(raw.get("question_type") or "").strip().lower()
            if skill not in ALLOWED_CAT_SKILLS or qtype not in ALLOWED_CAT_QUESTION_TYPES:
                skipped += 1
                errors.append(f"Dòng #{idx + 1}: kỹ năng hoặc dạng câu hỏi không hỗ trợ CAT ({skill}/{qtype})")
                continue
            dedupe_key = (skill, normalize_question_text(str(raw.get("question_text") or "")))
            if dedupe_key[1] and dedupe_key in existing:
                skipped += 1
                continue
            try:
                self.bank_service.create_question(db, current_user, raw)
                if dedupe_key[1]:
                    existing.add(dedupe_key)
                created += 1
            except APIException as exc:
                skipped += 1
                errors.append(f"Dòng #{idx + 1}: {exc.message}")

        return {"created": created, "skipped": skipped, "errors": errors[:20]}
