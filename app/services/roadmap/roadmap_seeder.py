"""Idempotent seeder for 4 IELTS band-range curriculum roadmap templates.

Each template contains 3 stages and 10 structured units (40 units total),
linking dynamically to real public FlashcardDeck / published Test records in DB
when available, with safe route fallbacks otherwise.
"""

from __future__ import annotations

from typing import Any, Dict, List, Optional, Tuple
from uuid import UUID

from sqlalchemy.orm import Session

from app.models.roadmap import RoadmapTemplate, RoadmapTemplateUnit

TEMPLATE_SPECS: List[Dict[str, Any]] = [
    {
        "code": "band_35_45",
        "title": "Lộ trình Nền tảng IELTS (3.5 → 4.5)",
        "description": "Củng cố từ vựng cốt lõi, phát âm chuẩn IPA, ngữ pháp nền và làm quen dạng bài Reading/Listening cơ bản.",
        "band_min": 0.0,
        "band_max": 4.5,
        "target_band": 4.5,
        "estimated_weeks": 12,
        "stages": [
            (
                1,
                "Chặng 1: Xây nền Từ vựng & Phát âm",
                [
                    ("Từ vựng thiết yếu hàng ngày (Flashcard)", "Làm quen 20 từ cốt lõi theo phiên lật xem + kiểm tra nhanh cuối phiên.", "vocabulary", "flashcard", 15, "/student/flashcards", False),
                    ("Luyện phát âm nguyên âm & phụ âm gốc", "Cải thiện độ rõ từng âm cơ bản với chấm điểm AI theo âm vị.", "speaking", "pronunciation", 15, "/student/pronunciation", False),
                    ("Ôn lỗi sai nền tảng đầu tiên", "Xem lại và sửa các câu sai thường gặp ở ngữ pháp/từ vựng cơ bản.", "grammar", "mistake_drill", 15, "/student/mistakes", False),
                ],
            ),
            (
                2,
                "Chặng 2: Làm quen Reading & Listening",
                [
                    ("Chiến thuật đọc tìm ý chính (Skimming)", "Luyện câu hỏi trắc nghiệm & True/False/Not Given ở mức cơ bản.", "reading", "practice_test", 25, "/student/tests", False),
                    ("Nghe bắt từ khóa số liệu & địa điểm", "Làm quen audio tốc độ vừa và ghi chép thông tin ngắn.", "listening", "practice_test", 25, "/student/tests", False),
                    ("Củng cố từ vựng chủ đề học tập & đời sống", "Ôn các từ sắp quên bằng câu hỏi trộn dạng (không tự chấm tay).", "vocabulary", "flashcard", 15, "/student/flashcards", False),
                    ("Kiểm tra năng lực giữa kỳ (CAT)", "Đo lại trình độ thích ứng 4 kỹ năng để mở khóa Chặng 3.", "mixed", "cat_checkpoint", 20, "/student/assessments", True),
                ],
            ),
            (
                3,
                "Chặng 3: Hoàn thiện Phản xạ & Đạt Band 4.5",
                [
                    ("Luyện nối âm & trọng âm câu", "Thực hành phát âm câu hoàn chỉnh theo ngữ điệu tự nhiên.", "speaking", "pronunciation", 20, "/student/pronunciation", False),
                    ("Tổng duyệt sửa sổ tay lỗi sai", "Xử lý dứt điểm các câu sai còn tồn đọng trong tháng.", "reading", "mistake_drill", 20, "/student/mistakes", False),
                    ("Đánh giá mốc Band 4.5 (CAT Checkpoint)", "Xác nhận mức tăng trưởng Band để nâng cấp sang lộ trình 4.5 → 5.5.", "mixed", "cat_checkpoint", 25, "/student/assessments", True),
                ],
            ),
        ],
    },
    {
        "code": "band_45_55",
        "title": "Lộ trình Tăng tốc IELTS (4.5 → 5.5)",
        "description": "Chuẩn hóa chiến thuật xử lý từng dạng bài IELTS, mở rộng vốn từ học thuật B1–B2 và giảm lỗi sai lặp lại.",
        "band_min": 4.5,
        "band_max": 5.5,
        "target_band": 5.5,
        "estimated_weeks": 12,
        "stages": [
            (
                1,
                "Chặng 1: Vá lỗ hổng & Tăng tốc Từ vựng",
                [
                    ("Bộ thẻ Collocations B1–B2", "Học cụm từ thông dụng để nâng tốc độ đọc hiểu và diễn đạt.", "vocabulary", "flashcard", 15, "/student/flashcards", False),
                    ("Sửa âm cuối & âm dễ nhầm (AI Coach)", "Tập trung các âm vị có điểm thấp nhất trong lịch sử luyện tập.", "speaking", "pronunciation", 15, "/student/pronunciation", False),
                    ("Khắc phục nhóm lỗi sai lặp lại", "Chuyển câu sai thành thẻ ghi nhớ và làm phiên luyện lại.", "grammar", "mistake_drill", 15, "/student/mistakes", False),
                ],
            ),
            (
                2,
                "Chặng 2: Làm chủ Dạng bài Listening & Reading",
                [
                    ("Luyện dạng Matching & Sentence Completion", "Thực hành theo đề IELTS có phân tích đáp án chi tiết.", "reading", "practice_test", 30, "/student/tests", False),
                    ("Nghe điền khuyết Section 1–2", "Tăng khả năng dự đoán loại từ trước khi audio chạy.", "listening", "practice_test", 30, "/student/tests", False),
                    ("Ôn thẻ đến hạn bằng câu hỏi trộn dạng", "Duy trì tỷ lệ nhớ ~90% nhờ lịch ôn tự động giãn dần.", "vocabulary", "flashcard", 15, "/student/flashcards", False),
                    ("Kiểm tra giữa chặng (CAT Checkpoint)", "Tự động đánh giá lại band và cập nhật kỹ năng ưu tiên.", "mixed", "cat_checkpoint", 20, "/student/assessments", True),
                ],
            ),
            (
                3,
                "Chặng 3: Mô phỏng Thi & Chốt mốc 5.5",
                [
                    ("Luyện đề Reading/Listening có bấm giờ", "Làm quen áp lực phân bổ thời gian giống kỳ thi thật.", "reading", "practice_test", 35, "/student/tests", False),
                    ("Tối ưu phát âm câu dài & Fluency", "Ghi âm và nhận phản hồi ngữ điệu tức thì.", "speaking", "pronunciation", 20, "/student/pronunciation", False),
                    ("Đánh giá mốc Band 5.5 (CAT Checkpoint)", "Kiểm chứng mức tăng trưởng để mở khóa lộ trình 5.5 → 6.5.", "mixed", "cat_checkpoint", 25, "/student/assessments", True),
                ],
            ),
        ],
    },
    {
        "code": "band_55_65",
        "title": "Lộ trình Bứt phá IELTS (5.5 → 6.5)",
        "description": "Tối ưu độ chính xác Reading/Listening, mở rộng Academic Word List, luyện phản xạ Writing/Speaking và quản trị lỗi sai chuyên sâu.",
        "band_min": 5.5,
        "band_max": 6.5,
        "target_band": 6.5,
        "estimated_weeks": 10,
        "stages": [
            (
                1,
                "Chặng 1: Chuẩn hóa Kỹ thuật Điểm yếu",
                [
                    ("Academic Word List & Paraphrasing", "Ôn từ học thuật theo ngữ cảnh thực tế, lưu tự động vào lịch ôn.", "vocabulary", "flashcard", 20, "/student/flashcards", False),
                    ("Phát âm nâng cao: Stress & Intonation", "Cải thiện độ tự nhiên và rõ ràng cho tiêu chí Pronunciation.", "speaking", "pronunciation", 15, "/student/pronunciation", False),
                    ("Phân tích & sửa triệt để lỗi sai học thuật", "Rà soát các câu T/F/NG và Y/N/NG hay sai nhất.", "reading", "mistake_drill", 20, "/student/mistakes", False),
                ],
            ),
            (
                2,
                "Chặng 2: Đẩy mạnh Reading & Listening 6.5+",
                [
                    ("Luyện Passage học thuật & Matching Headings", "Tập trung nhận diện paraphrase và cấu trúc lập luận.", "reading", "practice_test", 35, "/student/tests", False),
                    ("Listening Section 3–4 tốc độ chuẩn", "Rèn khả năng bắt ý chính hội thoại học thuật nhiều người.", "listening", "practice_test", 30, "/student/tests", False),
                    ("Ôn tập từ vựng đến hạn (hàng đợi ưu tiên)", "Xử lý hết thẻ cần ôn sớm để không mất đà ghi nhớ.", "vocabulary", "flashcard", 15, "/student/flashcards", False),
                    ("Kiểm tra giữa chặng (CAT Checkpoint)", "Cập nhật năng lực thích ứng 3PL-IRT & mở Chặng 3.", "mixed", "cat_checkpoint", 20, "/student/assessments", True),
                ],
            ),
            (
                3,
                "Chặng 3: Về đích Band 6.5+",
                [
                    ("Luyện đề IELTS Full Test", "Rèn sức bền và kiểm soát sai sót cuối giờ.", "mixed", "practice_test", 45, "/student/tests", False),
                    ("Xử lý toàn bộ lỗi sai còn mở", "Đảm bảo không lặp lại lỗi cũ trước ngày thi.", "grammar", "mistake_drill", 20, "/student/mistakes", False),
                    ("Đánh giá mốc Band 6.5 (CAT Checkpoint)", "Xác nhận sẵn sàng chinh phục Band 6.5+.", "mixed", "cat_checkpoint", 25, "/student/assessments", True),
                ],
            ),
        ],
    },
    {
        "code": "band_65_75",
        "title": "Lộ trình Chuyên sâu IELTS (6.5 → 7.5+)",
        "description": "Tinh chỉnh sắc thái từ vựng C1, độ chuẩn xác cao trong các dạng bài bẫy và ổn định phong độ ở Band 7.5+.",
        "band_min": 6.5,
        "band_max": 9.0,
        "target_band": 7.5,
        "estimated_weeks": 8,
        "stages": [
            (
                1,
                "Chặng 1: Tinh chỉnh Ngôn ngữ Học thuật C1",
                [
                    ("Từ vựng & Idioms học thuật C1", "Mở rộng vốn từ ít gặp với lịch ôn giãn dài.", "vocabulary", "flashcard", 20, "/student/flashcards", False),
                    ("Phát âm tự nhiên & nối âm tốc độ cao", "Chuẩn hóa từng âm vị yếu để tối đa tiêu chí Fluency & Pronunciation.", "speaking", "pronunciation", 20, "/student/pronunciation", False),
                    ("Rà soát bẫy câu hỏi khó trong sổ lỗi sai", "Chuyển mọi câu sai tinh vi thành thẻ ôn tập chủ động.", "reading", "mistake_drill", 20, "/student/mistakes", False),
                ],
            ),
            (
                2,
                "Chặng 2: Độ chính xác cao (35+/40)",
                [
                    ("Luyện đề Reading Passage 3 chuyên sâu", "Rèn kỹ năng suy luận ẩn ý và Summary Completion không gợi ý.", "reading", "practice_test", 35, "/student/tests", False),
                    ("Luyện Listening Section 4 học thuật khó", "Nâng tốc độ ghi chú chính tả và nắm bắt chuyển ý.", "listening", "practice_test", 30, "/student/tests", False),
                    ("Ôn từ vựng khó với bạn", "Ưu tiên các từ hay quên hoặc thời gian phản hồi chậm.", "vocabulary", "flashcard", 15, "/student/flashcards", False),
                    ("Kiểm tra giữa chặng (CAT Checkpoint)", "Thử sức với ngân hàng câu hỏi b ∈ [+1.0, +2.5].", "mixed", "cat_checkpoint", 20, "/student/assessments", True),
                ],
            ),
            (
                3,
                "Chặng 3: Ổn định Phong độ Band 7.5+",
                [
                    ("Đề thi mô phỏng áp lực thực tế", "Duy trì sự tập trung và nhịp phân bổ thời gian chuẩn.", "mixed", "practice_test", 50, "/student/tests", False),
                    ("Tổng duyệt lỗi sai tinh vi cuối kỳ", "Loại bỏ sai sót bất cẩn ở những câu lấy điểm 7.5+.", "grammar", "mistake_drill", 20, "/student/mistakes", False),
                    ("Đánh giá mốc Band 7.5+ (CAT Checkpoint)", "Xác nhận năng lực ổn định ở vùng điểm cao.", "mixed", "cat_checkpoint", 25, "/student/assessments", True),
                ],
            ),
        ],
    },
]


def _lookup_live_resources(db: Session) -> Tuple[Optional[UUID], Optional[UUID]]:
    """Best-effort lookup of one real public FlashcardDeck and one published Test."""
    deck_id: Optional[UUID] = None
    test_id: Optional[UUID] = None
    try:
        from app.models.flashcard import FlashcardDeck

        deck = (
            db.query(FlashcardDeck.id)
            .filter(
                FlashcardDeck.is_public.is_(True),
                FlashcardDeck.deleted_at.is_(None),
            )
            .order_by(FlashcardDeck.card_count.desc())
            .first()
        )
        if deck:
            deck_id = deck[0]
    except Exception:
        deck_id = None

    try:
        from app.models.test import Test, TestStatus

        test_row = (
            db.query(Test.id)
            .filter(
                Test.status.in_([TestStatus.PUBLISHED, TestStatus.ACTIVE]),
                Test.deleted_at.is_(None),
            )
            .order_by(Test.created_at.desc())
            .first()
        )
        if test_row:
            test_id = test_row[0]
    except Exception:
        test_id = None

    return deck_id, test_id


def seed_roadmap_templates(db: Session) -> Dict[str, int]:
    """Idempotently seed 4 IELTS band-range templates (40 units total)."""
    deck_id, test_id = _lookup_live_resources(db)
    created_templates = 0
    created_units = 0

    for spec in TEMPLATE_SPECS:
        tpl = (
            db.query(RoadmapTemplate)
            .filter(
                RoadmapTemplate.code == spec["code"],
                RoadmapTemplate.deleted_at.is_(None),
            )
            .first()
        )
        if not tpl:
            tpl = RoadmapTemplate(
                code=spec["code"],
                title=spec["title"],
                description=spec["description"],
                band_min=spec["band_min"],
                band_max=spec["band_max"],
                target_band=spec["target_band"],
                estimated_weeks=spec["estimated_weeks"],
                is_active=True,
            )
            db.add(tpl)
            db.flush()
            created_templates += 1

        existing_orders = {
            row[0]
            for row in db.query(RoadmapTemplateUnit.unit_order)
            .filter(
                RoadmapTemplateUnit.template_id == tpl.id,
                RoadmapTemplateUnit.deleted_at.is_(None),
            )
            .all()
        }
        unit_order = 1
        for stage_num, stage_title, units in spec["stages"]:
            for title, desc, skill, act_type, minutes, default_url, is_cp in units:
                if unit_order not in existing_orders:
                    ref_id: Optional[UUID] = None
                    action_url = default_url
                    if act_type == "flashcard" and deck_id:
                        ref_id = deck_id
                        action_url = f"/student/flashcards/{deck_id}"
                    elif act_type == "practice_test" and test_id:
                        ref_id = test_id
                        action_url = "/student/tests"
                    db.add(
                        RoadmapTemplateUnit(
                            template_id=tpl.id,
                            stage_number=stage_num,
                            stage_title=stage_title,
                            unit_order=unit_order,
                            title=title,
                            description=desc,
                            skill=skill,
                            activity_type=act_type,
                            estimated_minutes=minutes,
                            target_action_url=action_url,
                            resource_ref_id=ref_id,
                            is_checkpoint=is_cp,
                            unlock_criteria={"requires_previous_stage": stage_num > 1},
                        )
                    )
                    created_units += 1
                unit_order += 1

    db.commit()
    return {
        "created_templates": created_templates,
        "created_units": created_units,
    }
