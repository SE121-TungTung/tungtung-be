"""
Routers for Unified IELTS Content Bank & Dynamic Practice Generation.

All routes follow TungTung Golden Rules:
  - Thin routers: Pydantic validation + RBAC dependency + delegate to Service layer.
  - Standard API Envelope: ApiResponse / PaginationResponse.
  - Strict CAT vs IELTS bank isolation enforced inside ContentBankService & DynamicPracticeService.
"""
from __future__ import annotations

import math
from typing import List, Literal, Optional
from uuid import UUID

from fastapi import APIRouter, Depends, Query
from sqlalchemy.orm import Session

from app.core.database import get_db
from app.dependencies import get_current_active_user
from app.models.test import DifficultyLevel, SkillArea
from app.repositories.test_repository import STAFF_ROLES
from app.schemas.base_schema import ApiResponse, PaginationMetadata, PaginationResponse
from app.schemas.test.content_bank import (
    BankFacetsResponse,
    PracticeGenerateRequest,
    PracticeGenerateResponse,
    SectionBundleBankItem,
    SectionBundleDetailResponse,
    SpeakingCueCardBankItem,
    SpeakingTopicBankItem,
    WritingBankItem,
)
from app.services.test.content_bank_service import content_bank_service
from app.services.test.dynamic_practice_service import dynamic_practice_service

bank_router = APIRouter(prefix="/question-bank", tags=["Question Bank"])
practice_router = APIRouter(prefix="/practice", tags=["Dynamic Practice"])


@bank_router.get("/facets", response_model=ApiResponse[BankFacetsResponse])
def get_bank_facets(
    skill: SkillArea = Query(..., description="reading | listening | writing | speaking"),
    db: Session = Depends(get_db),
    current_user=Depends(get_current_active_user),
):
    data = content_bank_service.get_facets(db=db, skill=skill)
    return ApiResponse(data=data)


@bank_router.get("/speaking/topics", response_model=ApiResponse[List[SpeakingTopicBankItem]])
def list_speaking_topics(
    search: Optional[str] = Query(None),
    source: Optional[str] = Query(None),
    db: Session = Depends(get_db),
    current_user=Depends(get_current_active_user),
):
    data = content_bank_service.list_speaking_topics(db=db, search=search, source=source)
    return ApiResponse(data=data)


@bank_router.get("/speaking/cue-cards", response_model=ApiResponse[List[SpeakingCueCardBankItem]])
def list_speaking_cue_cards(
    category: Optional[str] = Query(None),
    source: Optional[str] = Query(None),
    search: Optional[str] = Query(None),
    include_part3: bool = Query(True),
    db: Session = Depends(get_db),
    current_user=Depends(get_current_active_user),
):
    data = content_bank_service.list_speaking_cue_cards(
        db=db,
        category=category,
        source=source,
        search=search,
        include_part3=include_part3,
    )
    return ApiResponse(data=data)


@bank_router.get("/writing", response_model=PaginationResponse[WritingBankItem])
def list_writing_prompts(
    task: Optional[int] = Query(None, ge=1, le=2),
    chart_type: Optional[str] = Query(None),
    essay_type: Optional[str] = Query(None),
    topic: Optional[str] = Query(None),
    difficulty: Optional[DifficultyLevel] = Query(None),
    source: Optional[str] = Query(None),
    has_sample_essay: Optional[bool] = Query(None),
    search: Optional[str] = Query(None),
    skip: int = Query(0, ge=0),
    limit: int = Query(20, ge=1, le=100),
    db: Session = Depends(get_db),
    current_user=Depends(get_current_active_user),
):
    items, total = content_bank_service.list_writing_prompts(
        db=db,
        task=task,
        chart_type=chart_type,
        essay_type=essay_type,
        topic=topic,
        difficulty=difficulty,
        source=source,
        has_sample_essay=has_sample_essay,
        search=search,
        skip=skip,
        limit=limit,
    )
    page = (skip // limit) + 1 if limit > 0 else 1
    total_pages = math.ceil(total / limit) if limit > 0 else 1
    return PaginationResponse(
        data=items,
        meta=PaginationMetadata(page=page, limit=limit, total=total, total_pages=total_pages),
    )


@bank_router.get("/sections", response_model=PaginationResponse[SectionBundleBankItem])
def list_section_bundles(
    skill: Optional[SkillArea] = Query(None, description="reading | listening"),
    part_number: Optional[int] = Query(None, ge=1, le=4),
    question_types: Optional[str] = Query(None, description="Comma-separated question_type values"),
    source: Optional[str] = Query(None),
    difficulty: Optional[DifficultyLevel] = Query(None),
    topic: Optional[str] = Query(None),
    search: Optional[str] = Query(None),
    status: Optional[Literal["unseen", "attempted"]] = Query(None, description="unseen | attempted"),
    skip: int = Query(0, ge=0),
    limit: int = Query(20, ge=1, le=100),
    db: Session = Depends(get_db),
    current_user=Depends(get_current_active_user),
):
    qt_list = [x.strip() for x in question_types.split(",") if x.strip()] if question_types else None
    items, total = content_bank_service.list_section_bundles(
        db=db,
        skill=skill,
        part_number=part_number,
        question_types=qt_list,
        source=source,
        difficulty=difficulty,
        topic=topic,
        search=search,
        user_id=current_user.id,
        status_filter=status,
        skip=skip,
        limit=limit,
    )
    page = (skip // limit) + 1 if limit > 0 else 1
    total_pages = math.ceil(total / limit) if limit > 0 else 1
    return PaginationResponse(
        data=items,
        meta=PaginationMetadata(page=page, limit=limit, total=total, total_pages=total_pages),
    )


@bank_router.get("/sections/{passage_id}", response_model=ApiResponse[SectionBundleDetailResponse])
def get_section_bundle_detail(
    passage_id: UUID,
    db: Session = Depends(get_db),
    current_user=Depends(get_current_active_user),
):
    include_answers = getattr(current_user, "role", None) in STAFF_ROLES
    data = content_bank_service.get_section_bundle_detail(
        db=db,
        passage_id=passage_id,
        user_id=current_user.id,
        include_answers=include_answers,
    )
    return ApiResponse(data=data)


@practice_router.post("/generate", response_model=ApiResponse[PracticeGenerateResponse])
def generate_practice(
    payload: PracticeGenerateRequest,
    db: Session = Depends(get_db),
    current_user=Depends(get_current_active_user),
):
    data = dynamic_practice_service.generate_practice(
        db=db,
        current_user=current_user,
        req=payload,
    )
    return ApiResponse(data=data, message="Đã tạo phiên luyện tập cá nhân.")
