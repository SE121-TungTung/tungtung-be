"""
Router: Flashcard
Prefix: /api/v1

Endpoints:
  /flashcard-decks                      GET  list, POST create
  /flashcard-decks/{id}                 GET  detail, PUT update, DELETE soft-delete
  /flashcard-decks/{id}/cards           GET  list cards, POST create card
  /flashcard-decks/{id}/cards/{cid}     PUT  update card, DELETE soft-delete card
  /flashcards/due                       GET  due cards for today
  /flashcards/reviews                   POST submit rating
  /flashcards/stats                     GET  personal stats
  /flashcards/import-from-vocabulary    POST import từ user_vocabulary
"""
from uuid import UUID
from math import ceil
from typing import Optional

from fastapi import APIRouter, Depends, HTTPException, Query
from sqlalchemy.orm import Session

from app.core.route import ResponseWrapperRoute
from app.core.database import get_db
from app.core.rate_limit import (
    flashcard_ai_generate_limiter,
    flashcard_ai_insight_limiter,
    flashcard_ai_quiz_limiter,
    flashcard_review_guest_limiter,
)
from app.dependencies import (
    get_current_active_user,
    require_any_role,
    get_current_teacher_ta_or_admin,
)
from app.models.user import UserRole
from app.models.flashcard import TopicTag, DeckLevel, Flashcard, FlashcardReview
from app.schemas.base_schema import ApiResponse, PaginationResponse, PaginationMetadata
from app.schemas.flashcard.flashcard import (
    FlashcardDeckCreate, FlashcardDeckUpdate, FlashcardDeckResponse,
    FlashcardCreate, FlashcardUpdate, FlashcardResponse, FlashcardWithReviewResponse,
    ReviewSubmitRequest, ReviewResponse,
    FlashcardStatsResponse, DailyActivity,
    ImportFromVocabularyRequest,
    AIGenerateRequest, AIGenerateResponse, AICardSuggestion,
    BulkCardCreateRequest, BulkCardCreateResponse, DeckHideRequest,
    AIStudyQuizRequest, AIStudyQuizResponse, AIStudyQuizItem,
    AICardInsightResponse, StudyActivityCompleteRequest,
    QuickCheckPrepareRequest, QuickCheckPrepareResponse,
    QuickCheckCompleteRequest, QuickCheckCompleteResponse,
    ImplicitReviewRequest, FromMistakeRequest, FromMistakeResponse,
)
from app.services.flashcard.fsrs_inference import (
    ExposureSignal,
    QuickCheckOutcome,
    format_student_memory_summary,
)
from app.services.flashcard.flashcard_service import (
    flashcard_deck_service,
    flashcard_card_service,
    flashcard_review_service,
    flashcard_stats_service,
)
from app.services.flashcard.flashcard_ai_service import flashcard_ai_service
from app.repositories.flashcard import (
    flashcard_deck_repo,
    flashcard_card_repo,
    flashcard_review_repo,
)
from app.repositories.self_study import daily_goal_repo

# ---- RBAC helpers ----
_require_content_manager = require_any_role(
    UserRole.TEACHER, UserRole.TA, UserRole.CENTER_ADMIN, UserRole.SYSTEM_ADMIN
)
_require_student = require_any_role(
    UserRole.STUDENT, UserRole.GUEST_STUDENT
)

router = APIRouter(
    tags=["Flashcard"],
    route_class=ResponseWrapperRoute,
)


# ============================================================
# /flashcard-decks  (5 endpoints)
# ============================================================

@router.get(
    "/flashcard-decks",
    response_model=PaginationResponse[FlashcardDeckResponse],
    summary="Danh sách flashcard decks",
)
async def list_decks(
    topic_tag: Optional[str] = Query(None, description="Filter theo topic: ielts, toeic, general, business, academic, other"),
    level: Optional[str] = Query(None, description="Filter theo level: beginner, intermediate, advanced, expert"),
    is_public: Optional[bool] = Query(None, description="true=chỉ public, false=chỉ private"),
    page: int = Query(1, ge=1),
    limit: int = Query(20, ge=1, le=100),
    current_user=Depends(get_current_active_user),
    db: Session = Depends(get_db),
):
    """
    **Lấy danh sách Flashcard Decks.**

    - Trả về tất cả deck public + deck do user hiện tại tạo.
    - Hỗ trợ filter theo `topic_tag`, `level`, `is_public`.
    - Kèm theo `due_today_count` cho mỗi deck.
    """
    # Parse enum filters
    topic_enum = None
    if topic_tag:
        try:
            topic_enum = TopicTag(topic_tag)
        except ValueError:
            topic_enum = None

    level_enum = None
    if level:
        try:
            level_enum = DeckLevel(level)
        except ValueError:
            level_enum = None

    decks, total = await flashcard_deck_service.get_list(
        db, user_id=current_user.id,
        topic_tag=topic_enum, level=level_enum,
        is_public=is_public, page=page, limit=limit,
    )

    items = []
    for deck in decks:
        resp = FlashcardDeckResponse.model_validate(deck)
        actual_count = flashcard_card_repo.count_by_deck(db, deck.id)
        resp.card_count = actual_count if actual_count > 0 else (deck.card_count or 0)
        resp.due_today_count = flashcard_review_repo.get_due_count_for_deck(
            db, user_id=current_user.id, deck_id=deck.id
        )
        items.append(resp)

    total_pages = ceil(total / limit) if total else 0
    return PaginationResponse(
        data=items,
        meta=PaginationMetadata(page=page, limit=limit, total=total, total_pages=total_pages),
    )


@router.post(
    "/flashcard-decks",
    response_model=ApiResponse[FlashcardDeckResponse],
    status_code=201,
    summary="Tạo flashcard deck mới",
)
async def create_deck(
    payload: FlashcardDeckCreate,
    current_user=Depends(get_current_active_user),
    db: Session = Depends(get_db),
):
    """
    **Tạo deck thẻ học mới.**

    - Tất cả người dùng đăng nhập đều có thể tạo deck cho riêng mình hoặc public.
    """
    deck = await flashcard_deck_service.create_deck(
        db,
        user_id=current_user.id,
        payload=payload,
        user_role=current_user.role,
    )
    return ApiResponse(data=FlashcardDeckResponse.model_validate(deck), message="Deck created successfully.")


@router.get(
    "/flashcard-decks/{deck_id}",
    response_model=ApiResponse[FlashcardDeckResponse],
    summary="Chi tiết một flashcard deck",
)
async def get_deck_detail(
    deck_id: UUID,
    current_user=Depends(get_current_active_user),
    db: Session = Depends(get_db),
):
    """**Lấy chi tiết một Flashcard Deck theo ID.**"""
    deck = await flashcard_deck_service.get_detail(db, deck_id)
    resp = FlashcardDeckResponse.model_validate(deck)
    resp.due_today_count = flashcard_review_repo.get_due_count_for_deck(
        db, user_id=current_user.id, deck_id=deck.id
    )
    return ApiResponse(data=resp)


@router.put(
    "/flashcard-decks/{deck_id}",
    response_model=ApiResponse[FlashcardDeckResponse],
    summary="Cập nhật flashcard deck",
)
async def update_deck(
    deck_id: UUID,
    payload: FlashcardDeckUpdate,
    current_user=Depends(get_current_active_user),
    db: Session = Depends(get_db),
):
    """
    **Cập nhật thông tin Flashcard Deck.**

    - Chỉ người tạo deck mới được sửa.
    """
    deck = await flashcard_deck_service.update_deck(
        db,
        deck_id=deck_id,
        user_id=current_user.id,
        payload=payload,
        user_role=current_user.role.value if hasattr(current_user.role, 'value') else str(current_user.role),
    )
    return ApiResponse(data=FlashcardDeckResponse.model_validate(deck), message="Deck updated successfully.")


@router.delete(
    "/flashcard-decks/{deck_id}",
    response_model=ApiResponse[None],
    summary="Xóa mềm flashcard deck",
)
async def delete_deck(
    deck_id: UUID,
    current_user=Depends(get_current_active_user),
    db: Session = Depends(get_db),
):
    """
    **Xóa mềm (soft delete) một Flashcard Deck.**

    - Chỉ người tạo deck mới được xóa.
    - Deck không bị xóa vĩnh viễn, chỉ đánh dấu `deleted_at`.
    """
    await flashcard_deck_service.soft_delete_deck(
        db,
        deck_id=deck_id,
        user_id=current_user.id,
        user_role=current_user.role.value if hasattr(current_user.role, 'value') else str(current_user.role),
    )
    return ApiResponse(data=None, message="Deck deleted successfully.")


@router.post(
    "/flashcard-decks/{deck_id}/hide",
    response_model=ApiResponse[FlashcardDeckResponse],
    summary="Ẩn (unpublish) deck public - kiểm duyệt",
)
async def hide_deck(
    deck_id: UUID,
    payload: DeckHideRequest,
    current_user=Depends(_require_content_manager),
    db: Session = Depends(get_db),
):
    """
    **Kiểm duyệt: ẩn deck đã publish.**

    - Chỉ Teacher/TA/Admin; chỉ áp dụng cho deck đã publish.
    - Deck chưa publish của người khác không được phép can thiệp.
    """
    deck = await flashcard_deck_service.hide_deck(
        db,
        deck_id=deck_id,
        user_id=current_user.id,
        user_role=current_user.role.value if hasattr(current_user.role, 'value') else str(current_user.role),
        reason=payload.reason.strip(),
    )
    return ApiResponse(data=FlashcardDeckResponse.model_validate(deck), message="Deck hidden successfully.")


# ============================================================
# /flashcard-decks/{id}/cards  (4 endpoints)
# ============================================================

def _can_view_deck(deck, current_user) -> bool:
    role_val = current_user.role.value if hasattr(current_user.role, "value") else str(current_user.role)
    return bool(
        deck.is_public
        or deck.created_by == current_user.id
        or role_val in ("teacher", "ta", "center_admin", "system_admin")
    )


@router.get(
    "/flashcard-decks/{deck_id}/cards",
    response_model=PaginationResponse[FlashcardWithReviewResponse],
    summary="Danh sách thẻ trong một deck (kèm trạng thái ôn & sao)",
)
async def list_cards(
    deck_id: UUID,
    page: int = Query(1, ge=1),
    limit: int = Query(50, ge=1, le=200),
    current_user=Depends(get_current_active_user),
    db: Session = Depends(get_db),
):
    """**Lấy danh sách tất cả thẻ (Flashcard) trong một deck kèm trạng thái FSRS/gắn sao của user.**"""
    deck = await flashcard_deck_service.get_detail(db, deck_id)
    if not _can_view_deck(deck, current_user):
        raise HTTPException(status_code=403, detail="Bạn không có quyền truy cập bộ thẻ riêng tư này.")

    cards, total = await flashcard_card_service.get_cards(db, deck_id=deck_id, page=page, limit=limit)
    card_ids = [c.id for c in cards]
    review_map = {}
    if card_ids:
        reviews = (
            db.query(FlashcardReview)
            .filter(
                FlashcardReview.user_id == current_user.id,
                FlashcardReview.card_id.in_(card_ids),
                FlashcardReview.deleted_at.is_(None),
            )
            .all()
        )
        review_map = {r.card_id: r for r in reviews}

    items = []
    for c in cards:
        resp = FlashcardWithReviewResponse.model_validate(c)
        rev = review_map.get(c.id)
        if rev:
            resp.review_state = rev.state.value if hasattr(rev.state, "value") else rev.state
            resp.due_date = rev.due_date
            resp.stability = rev.stability
            resp.difficulty = rev.difficulty
            resp.is_starred = bool(rev.is_starred)
        else:
            resp.review_state = "new"
            resp.is_starred = False
        items.append(resp)

    total_pages = ceil(total / limit) if total else 0
    return PaginationResponse(
        data=items,
        meta=PaginationMetadata(page=page, limit=limit, total=total, total_pages=total_pages),
    )


@router.post(
    "/flashcard-decks/{deck_id}/ai/study-quiz",
    response_model=ApiResponse[AIStudyQuizResponse],
    summary="Tạo bộ câu hỏi trắc nghiệm AI/Smart Quiz từ thẻ trong deck",
)
async def ai_study_quiz(
    deck_id: UUID,
    payload: AIStudyQuizRequest,
    current_user=Depends(get_current_active_user),
    db: Session = Depends(get_db),
):
    """**Sinh bộ câu hỏi trắc nghiệm 4 đáp án cho học viên (ưu tiên AI, có fallback tức thì).**"""
    deck = await flashcard_deck_service.get_detail(db, deck_id)
    if not _can_view_deck(deck, current_user):
        raise HTTPException(status_code=403, detail="Bạn không có quyền truy cập bộ thẻ này.")

    cards, _ = await flashcard_card_service.get_cards(db, deck_id=deck_id, page=1, limit=200)
    if payload.card_ids:
        target_ids = set(payload.card_ids)
        filtered = [c for c in cards if c.id in target_ids]
        if filtered:
            cards = filtered

    if payload.use_ai:
        await flashcard_ai_quiz_limiter.check_and_consume(current_user.id, current_user.role)

    try:
        source, raw_questions = await flashcard_ai_service.generate_study_quiz(
            cards=cards,
            question_count=payload.question_count,
            prefer_ai=payload.use_ai,
        )
    except Exception:
        if payload.use_ai:
            await flashcard_ai_quiz_limiter.rollback(current_user.id)
        raise
    return ApiResponse(
        data=AIStudyQuizResponse(
            source=source,
            questions=[AIStudyQuizItem(**q) for q in raw_questions],
        )
    )


@router.post(
    "/flashcards/{card_id}/ai-insight",
    response_model=ApiResponse[AICardInsightResponse],
    summary="AI gợi ý mẹo nhớ, từ đồng nghĩa và collocations cho 1 thẻ",
)
async def ai_card_insight(
    card_id: UUID,
    current_user=Depends(get_current_active_user),
    db: Session = Depends(get_db),
):
    """**Sinh mẹo ghi nhớ tiếng Việt, từ đồng nghĩa & collocations cho một thẻ.**"""
    card = flashcard_card_repo.get_by_id(db, card_id)
    if not card:
        raise HTTPException(status_code=404, detail="Không tìm thấy thẻ.")
    deck = await flashcard_deck_service.get_detail(db, card.deck_id)
    if not _can_view_deck(deck, current_user):
        raise HTTPException(status_code=403, detail="Bạn không có quyền xem thẻ này.")

    await flashcard_ai_insight_limiter.check_and_consume(current_user.id, current_user.role)
    try:
        insight = await flashcard_ai_service.generate_card_insight(card=card)
    except Exception:
        await flashcard_ai_insight_limiter.rollback(current_user.id)
        raise
    return ApiResponse(data=AICardInsightResponse(**insight))


@router.post(
    "/flashcards/study-activity",
    response_model=ApiResponse[dict],
    summary="Ghi nhận hoàn thành lượt luyện tập Flashcard (Quiz/Write/Match/Blitz)",
)
async def record_study_activity(
    payload: StudyActivityCompleteRequest,
    current_user=Depends(get_current_active_user),
    db: Session = Depends(get_db),
):
    """**Cập nhật mục tiêu ngày & chuỗi học tập toàn hệ thống khi hoàn thành mode Quiz/Write/Match/Blitz.**"""
    increments = max(1, min(payload.cards_practiced, 10))
    for _ in range(increments):
        daily_goal_repo.increment_flashcards(db, current_user.id)

    try:
        from app.models.streak import StreakActivityType
        from app.services.streak import streak_service
        streak_service.record_activity(
            db=db,
            user_id=current_user.id,
            activity_type=StreakActivityType.FLASHCARD,
            xp=5,
        )
    except Exception:
        pass

    return ApiResponse(
        data={
            "mode": payload.mode,
            "cards_practiced": payload.cards_practiced,
            "score_pct": payload.score_pct,
        },
        message="Đã ghi nhận tiến độ luyện tập.",
    )


@router.post(
    "/flashcard-decks/{deck_id}/cards",
    response_model=ApiResponse[FlashcardResponse],
    status_code=201,
    summary="Thêm thẻ mới vào deck",
)
async def create_card(
    deck_id: UUID,
    payload: FlashcardCreate,
    current_user=Depends(get_current_active_user),
    db: Session = Depends(get_db),
):
    """
    **Tạo thẻ từ vựng mới trong một deck.**

    - Trả về 409 nếu từ đã tồn tại trong deck này.
    """
    card = await flashcard_card_service.create_card(
        db,
        deck_id=deck_id,
        user_id=current_user.id,
        payload=payload,
        user_role=current_user.role.value if hasattr(current_user.role, 'value') else str(current_user.role),
    )
    return ApiResponse(data=FlashcardResponse.model_validate(card), message="Card created successfully.")


@router.post(
    "/flashcard-decks/{deck_id}/ai/generate",
    response_model=ApiResponse[AIGenerateResponse],
    summary="AI gợi ý thẻ (trích từ vựng / sinh nghĩa & ví dụ)",
)
async def ai_generate_cards(
    deck_id: UUID,
    payload: AIGenerateRequest,
    current_user=Depends(get_current_active_user),
    db: Session = Depends(get_db),
):
    """
    **AI gợi ý nội dung thẻ — không ghi DB.**

    - `mode=extract`: trích từ vựng đáng học từ một đoạn văn.
    - `mode=enrich`: sinh IPA, loại từ, nghĩa Việt/Anh, câu ví dụ cho danh sách từ.
    - Chỉ chủ sở hữu deck mới được dùng. Lưu thẻ qua `/cards/bulk`.
    """
    await flashcard_ai_generate_limiter.check_and_consume(current_user.id, current_user.role)
    try:
        suggestions = await flashcard_card_service.ai_suggest(
            db, deck_id=deck_id, user_id=current_user.id, payload=payload
        )
    except Exception:
        await flashcard_ai_generate_limiter.rollback(current_user.id)
        raise
    return ApiResponse(
        data=AIGenerateResponse(suggestions=[AICardSuggestion(**s) for s in suggestions])
    )


@router.post(
    "/flashcard-decks/{deck_id}/cards/bulk",
    response_model=ApiResponse[BulkCardCreateResponse],
    status_code=201,
    summary="Thêm nhiều thẻ vào deck",
)
async def bulk_create_cards(
    deck_id: UUID,
    payload: BulkCardCreateRequest,
    current_user=Depends(get_current_active_user),
    db: Session = Depends(get_db),
):
    """**Thêm tối đa 50 thẻ một lượt; từ trùng sẽ được bỏ qua.**"""
    created, skipped = await flashcard_card_service.bulk_create_cards(
        db, deck_id=deck_id, user_id=current_user.id, cards=payload.cards
    )
    return ApiResponse(data=BulkCardCreateResponse(created=created, skipped=skipped))


@router.put(
    "/flashcard-decks/{deck_id}/cards/{card_id}",
    response_model=ApiResponse[FlashcardResponse],
    summary="Cập nhật thẻ trong deck",
)
async def update_card(
    deck_id: UUID,
    card_id: UUID,
    payload: FlashcardUpdate,
    current_user=Depends(get_current_active_user),
    db: Session = Depends(get_db),
):
    """**Cập nhật nội dung một thẻ flashcard (dành cho chủ sở hữu deck hoặc giáo viên/admin).**"""
    card = await flashcard_card_service.update_card(
        db,
        deck_id=deck_id,
        card_id=card_id,
        user_id=current_user.id,
        payload=payload,
        user_role=current_user.role.value if hasattr(current_user.role, 'value') else str(current_user.role),
    )
    return ApiResponse(data=FlashcardResponse.model_validate(card), message="Card updated successfully.")


@router.delete(
    "/flashcard-decks/{deck_id}/cards/{card_id}",
    response_model=ApiResponse[None],
    summary="Xóa mềm thẻ khỏi deck",
)
async def delete_card(
    deck_id: UUID,
    card_id: UUID,
    current_user=Depends(get_current_active_user),
    db: Session = Depends(get_db),
):
    """**Xóa mềm (soft delete) một thẻ flashcard (dành cho chủ sở hữu deck hoặc giáo viên/admin).**"""
    await flashcard_card_service.soft_delete_card(
        db,
        deck_id=deck_id,
        card_id=card_id,
        user_id=current_user.id,
        user_role=current_user.role.value if hasattr(current_user.role, 'value') else str(current_user.role),
    )
    return ApiResponse(data=None, message="Card deleted successfully.")


# ============================================================
# /flashcards  (3 endpoints + 1 import)
# ============================================================

@router.get(
    "/flashcards/due",
    response_model=ApiResponse[list],
    summary="Lấy thẻ cần ôn hôm nay",
)
async def get_due_cards(
    deck_id: Optional[UUID] = Query(None, description="Filter thẻ theo deck cụ thể"),
    limit: int = Query(20, ge=1, le=50, description="Số thẻ tối đa trả về"),
    current_user=Depends(_require_student),
    db: Session = Depends(get_db),
):
    """
    **Lấy danh sách thẻ cần ôn hôm nay.**

    - Trả về thẻ có `due_date <= now()` HOẶC thẻ mới chưa từng học (`state = new`).
    - Ưu tiên thẻ đã đến hạn trước, sau đó mới thêm thẻ mới.
    - Tối đa `limit` thẻ (mặc định 20).
    """
    cards_data = await flashcard_review_service.get_due_cards(
        db, user_id=current_user.id, deck_id=deck_id, limit=limit
    )

    result = []
    for item in cards_data:
        card = item["card"]
        review = item["review"]
        card_resp = FlashcardWithReviewResponse.model_validate(card)
        if review:
            card_resp.review_state = review.state.value if hasattr(review.state, "value") else review.state
            card_resp.due_date = review.due_date
            card_resp.stability = review.stability
            card_resp.difficulty = review.difficulty
            card_resp.is_starred = review.is_starred
            card_resp.grading_source = getattr(review, "grading_source", None)
            card_resp.short_term_requeue = bool(getattr(review, "short_term_requeue", False))
            summary = format_student_memory_summary(
                state=review.state,
                stability=float(review.stability or 0.0),
                difficulty=float(review.difficulty or 0.0),
                due_date=review.due_date,
                last_review_date=review.last_review_date,
                lapses=int(review.lapses or 0),
                short_term_requeue=bool(getattr(review, "short_term_requeue", False)),
            )
            card_resp.retention_pct = summary["retention_pct"]
            card_resp.status_label_vi = summary["status_label_vi"]
            card_resp.next_review_label_vi = summary["next_review_label_vi"]
            card_resp.is_difficult = summary["is_difficult"]
        else:
            card_resp.review_state = "new"
            card_resp.status_label_vi = "Từ mới"
            card_resp.next_review_label_vi = "Chưa có lịch ôn — bắt đầu ôn để xếp lịch"
        result.append(card_resp.model_dump())

    return ApiResponse(data=result, message=f"{len(result)} card(s) ready for review.")


@router.post(
    "/flashcards/reviews",
    response_model=ApiResponse[ReviewResponse],
    status_code=201,
    summary="Submit kết quả ôn thẻ (FSRS)",
)
async def submit_review(
    payload: ReviewSubmitRequest,
    current_user=Depends(_require_student),
    db: Session = Depends(get_db),
):
    """
    **Submit kết quả ôn tập một thẻ.**

    Rating:
    - `1` = Again (quên hoàn toàn)
    - `2` = Hard (nhớ mang máng, mất công)
    - `3` = Good (nhớ được nhưng chật vật)
    - `4` = Easy (nhớ ngay, không cần suy nghĩ)

    FSRSEngine sẽ tính toán `due_date` tiếp theo và trả về trạng thái FSRS mới.

    **Acceptance**: rating=3 với thẻ mới → `due_date` khoảng 4–8 ngày từ now.
    """
    is_guest = current_user.role in (UserRole.GUEST, UserRole.GUEST_STUDENT)
    if is_guest:
        await flashcard_review_guest_limiter.check_and_consume(current_user.id, current_user.role)
    try:
        review = await flashcard_review_service.submit_review(
            db,
            user_id=current_user.id,
            payload=payload,
            user_role=current_user.role.value if hasattr(current_user.role, "value") else str(current_user.role),
        )
    except Exception:
        if is_guest:
            await flashcard_review_guest_limiter.rollback(current_user.id)
        raise
    daily_goal_repo.increment_flashcards(db, current_user.id)
    try:
        from app.models.streak import StreakActivityType
        from app.services.streak import streak_service
        streak_service.record_activity(
            db=db,
            user_id=current_user.id,
            activity_type=StreakActivityType.FLASHCARD,
            xp=2,
        )
    except Exception:
        pass

    from datetime import datetime as _dt
    interval_days = (review.due_date - _dt.now(review.due_date.tzinfo)).days if review.due_date else 0
    summary = format_student_memory_summary(
        state=review.state,
        stability=float(review.stability or 0.0),
        difficulty=float(review.difficulty or 0.0),
        due_date=review.due_date,
        last_review_date=review.last_review_date,
        lapses=int(review.lapses or 0),
        short_term_requeue=bool(getattr(review, "short_term_requeue", False)),
    )

    return ApiResponse(
        data=ReviewResponse(
            card_id=review.card_id,
            state=review.state.value if hasattr(review.state, "value") else review.state,
            stability=review.stability,
            difficulty=review.difficulty,
            retrievability=review.retrievability,
            repetition_count=review.repetition_count,
            lapses=review.lapses,
            interval_days=max(0, interval_days),
            due_date=review.due_date,
            last_rating=review.last_rating.value if hasattr(review.last_rating, "value") else review.last_rating,
            grading_source=getattr(review, "grading_source", "manual_legacy") or "manual_legacy",
            short_term_requeue=bool(getattr(review, "short_term_requeue", False)),
            last_inferred_prob=getattr(review, "last_inferred_prob", None),
            retention_pct=summary["retention_pct"],
            status_label_vi=summary["status_label_vi"],
            next_review_label_vi=summary["next_review_label_vi"],
            is_difficult=summary["is_difficult"],
        ),
        message="Review submitted successfully.",
    )


@router.post(
    "/flashcards/quick-check/prepare",
    response_model=ApiResponse[QuickCheckPrepareResponse],
    summary="Lưu tín hiệu xem thẻ (exposure-only) và lấy mẫu Quick Check cuối phiên",
)
async def prepare_quick_check(
    payload: QuickCheckPrepareRequest,
    current_user=Depends(_require_student),
    db: Session = Depends(get_db),
):
    exposures = [
        ExposureSignal(
            card_id=e.card_id,
            dwell_ms=e.dwell_ms,
            audio_replays=e.audio_replays,
            hint_opened=e.hint_opened,
            went_back=e.went_back,
        )
        for e in payload.exposures
    ]
    data = await flashcard_review_service.prepare_quick_check(
        db=db,
        user_id=current_user.id,
        deck_id=payload.deck_id,
        exposures=exposures,
        user_role=current_user.role.value if hasattr(current_user.role, "value") else str(current_user.role),
    )
    return ApiResponse(data=QuickCheckPrepareResponse(**data), message="Đã chọn câu kiểm tra nhanh.")


@router.post(
    "/flashcards/quick-check/complete",
    response_model=ApiResponse[QuickCheckCompleteResponse],
    summary="Chấm Quick Check trực tiếp và suy luận lịch ôn FSRS cho thẻ còn lại",
)
async def complete_quick_check(
    payload: QuickCheckCompleteRequest,
    current_user=Depends(_require_student),
    db: Session = Depends(get_db),
):
    exposures = [
        ExposureSignal(
            card_id=e.card_id,
            dwell_ms=e.dwell_ms,
            audio_replays=e.audio_replays,
            hint_opened=e.hint_opened,
            went_back=e.went_back,
        )
        for e in payload.exposures
    ]
    answers = [
        QuickCheckOutcome(
            card_id=a.card_id,
            is_correct=a.is_correct,
            response_ms=a.response_ms,
            hint_opened=a.hint_opened,
        )
        for a in payload.answers
    ]
    data = await flashcard_review_service.complete_quick_check(
        db=db,
        user_id=current_user.id,
        deck_id=payload.deck_id,
        exposures=exposures,
        answers=answers,
        user_role=current_user.role.value if hasattr(current_user.role, "value") else str(current_user.role),
    )
    daily_goal_repo.increment_flashcards(db, current_user.id)
    try:
        from app.models.streak import StreakActivityType
        from app.services.streak import streak_service
        streak_service.record_activity(
            db=db,
            user_id=current_user.id,
            activity_type=StreakActivityType.FLASHCARD,
            xp=5,
        )
    except Exception:
        pass
    try:
        from app.services.roadmap.roadmap_service import roadmap_service

        roadmap_service.record_learning_event(
            db=db,
            student_id=current_user.id,
            event_type="flashcard_completed",
            payload={"asked_count": data["asked_count"], "inferred_count": data["inferred_count"]},
        )
    except Exception:
        pass
    return ApiResponse(data=QuickCheckCompleteResponse(**data), message="Đã cập nhật lịch ôn tập tự động.")


@router.post(
    "/flashcards/implicit-review",
    response_model=ApiResponse[ReviewResponse],
    summary="Chấm FSRS ngầm từ câu hỏi trắc nghiệm / nghe / gõ từ / sửa lỗi sai",
)
async def submit_implicit_review(
    payload: ImplicitReviewRequest,
    current_user=Depends(_require_student),
    db: Session = Depends(get_db),
):
    review = await flashcard_review_service.submit_implicit_review(
        db=db,
        user_id=current_user.id,
        card_id=payload.card_id,
        is_correct=payload.is_correct,
        response_ms=payload.response_ms,
        hint_opened=payload.hint_opened,
        user_role=current_user.role.value if hasattr(current_user.role, "value") else str(current_user.role),
    )
    daily_goal_repo.increment_flashcards(db, current_user.id)
    try:
        from app.models.streak import StreakActivityType
        from app.services.streak import streak_service
        streak_service.record_activity(
            db=db,
            user_id=current_user.id,
            activity_type=StreakActivityType.FLASHCARD,
            xp=2,
        )
    except Exception:
        pass
    from datetime import datetime as _dt
    interval_days = (review.due_date - _dt.now(review.due_date.tzinfo)).days if review.due_date else 0
    summary = format_student_memory_summary(
        state=review.state,
        stability=float(review.stability or 0.0),
        difficulty=float(review.difficulty or 0.0),
        due_date=review.due_date,
        last_review_date=review.last_review_date,
        lapses=int(review.lapses or 0),
        short_term_requeue=bool(getattr(review, "short_term_requeue", False)),
    )
    return ApiResponse(
        data=ReviewResponse(
            card_id=review.card_id,
            state=review.state.value if hasattr(review.state, "value") else review.state,
            stability=review.stability,
            difficulty=review.difficulty,
            retrievability=review.retrievability,
            repetition_count=review.repetition_count,
            lapses=review.lapses,
            interval_days=max(0, interval_days),
            due_date=review.due_date,
            last_rating=review.last_rating.value if hasattr(review.last_rating, "value") else review.last_rating,
            grading_source=getattr(review, "grading_source", "quiz") or "quiz",
            short_term_requeue=bool(getattr(review, "short_term_requeue", False)),
            last_inferred_prob=getattr(review, "last_inferred_prob", None),
            retention_pct=summary["retention_pct"],
            status_label_vi=summary["status_label_vi"],
            next_review_label_vi=summary["next_review_label_vi"],
            is_difficult=summary["is_difficult"],
        ),
        message="Đã cập nhật lịch ôn tập.",
    )


@router.post(
    "/flashcards/from-mistake",
    response_model=ApiResponse[FromMistakeResponse],
    status_code=201,
    summary="1-click chuyển câu sai (IELTS Test / CAT / Sổ tay lỗi sai) thành Flashcard ôn tập",
)
async def create_from_mistake(
    payload: FromMistakeRequest,
    current_user=Depends(_require_student),
    db: Session = Depends(get_db),
):
    data = await flashcard_review_service.create_flashcard_from_mistake(
        db=db,
        user_id=current_user.id,
        mistake_id=payload.mistake_id,
        deck_id=payload.deck_id,
        question_id=payload.question_id,
        skill=payload.skill,
        word=payload.word,
        definition_vi=payload.definition_vi,
        definition_en=payload.definition_en,
        example_sentence=payload.example_sentence,
    )
    msg = (
        "Thẻ này đã có sẵn trong bộ thẻ ôn tập."
        if data["already_existed"]
        else "Đã lưu câu sai thành Flashcard ôn tập."
    )
    return ApiResponse(data=FromMistakeResponse(**data), message=msg)


@router.get(
    "/flashcards/stats",
    response_model=ApiResponse[FlashcardStatsResponse],
    summary="Thống kê cá nhân flashcard",
)
async def get_stats(
    current_user=Depends(_require_student),
    db: Session = Depends(get_db),
):
    """
    **Lấy thống kê ôn tập cá nhân.**

    Bao gồm:
    - `streak_days`: Số ngày liên tiếp ôn bài
    - `total_mastered`: Số thẻ đã thuộc (review ≥ 3 lần)
    - `due_today`: Số thẻ cần ôn hôm nay
    - `heatmap`: Hoạt động 30 ngày gần nhất (ngày + số thẻ)
    """
    stats_data = await flashcard_stats_service.get_stats(db, user_id=current_user.id)
    return ApiResponse(
        data=FlashcardStatsResponse(
            total_reviews=stats_data["total_reviews"],
            total_mastered=stats_data["total_mastered"],
            streak_days=stats_data["streak_days"],
            due_today=stats_data["due_today"],
            avg_stability=stats_data.get("avg_stability", 0.0),
            quiz_graded_count=stats_data.get("quiz_graded_count", 0),
            inferred_count=stats_data.get("inferred_count", 0),
            requeue_count=stats_data.get("requeue_count", 0),
            heatmap=[DailyActivity(**d) for d in stats_data["heatmap"]],
        )
    )


@router.post(
    "/flashcards/import-from-vocabulary",
    response_model=ApiResponse[dict],
    status_code=201,
    summary="Import từ vựng cá nhân vào deck",
)
async def import_from_vocabulary(
    payload: ImportFromVocabularyRequest,
    current_user=Depends(get_current_active_user),
    db: Session = Depends(get_db),
):
    """
    **Import từ user_vocabulary sang Flashcard deck.**

    - Tự động bỏ qua các từ đã tồn tại trong deck.
    - Trả về số từ đã import thành công và số từ bị skip.
    """
    success_count, skipped_count = await flashcard_card_service.import_from_vocabulary(
        db, user_id=current_user.id, payload=payload
    )
    return ApiResponse(
        data={"imported": success_count, "skipped": skipped_count},
        message=f"Imported {success_count} card(s), skipped {skipped_count} duplicate(s).",
    )
