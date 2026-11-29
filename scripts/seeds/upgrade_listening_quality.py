"""
Idempotent in-place database upgrade for Listening (and global option/blank) quality.

Preserves all existing Test, QuestionGroup, QuestionBank, TestAttempt, and
TestResponse UUIDs so student attempt histories remain intact while fixing:
1. String-array MCQ options -> standard [{"key": "A", "text": "..."}] objects.
2. Malformed blanks (`[[_______]_]`) -> clean `[_______]`.
3. IELTS Official Practice - Listening Vol 1:
   - Part 1 (Q1-10) & Part 4 (Q31-40) -> `note_completion` with structured Form /
     Lecture Notes templates stored in Q1 / Q31 `extra_metadata["group_template"]`.
   - Part 2 Group 2 (Q16-20) -> `diagram_labeling` with
     `group.image_url = "/assets/maps/terminal-3-map.svg"` and clean A-G options.
   - Part 3 Group 2 (Q26-30) -> `matching_features` with normalized A-F options.
4. IELTS Academic Listening Placement:
   - Attach generated `/assets/audio/ielts-listening-placement-part1.mp3` and a
     combined `ContentPassage` transcript so audio & transcript review work cleanly.
"""

import logging
import re
import sys
from pathlib import Path
from typing import Any, Dict, List, Optional

BE_ROOT = Path(__file__).resolve().parents[2]
if str(BE_ROOT) not in sys.path:
    sys.path.insert(0, str(BE_ROOT))

logging.getLogger("sqlalchemy.engine").setLevel(logging.WARNING)

if hasattr(sys.stdout, "reconfigure"):
    sys.stdout.reconfigure(encoding="utf-8")
if hasattr(sys.stderr, "reconfigure"):
    sys.stderr.reconfigure(encoding="utf-8")

from app.core.database import SessionLocal
from app.models.test import (
    ContentPassage,
    ContentStatus,
    QuestionBank,
    QuestionGroup,
    QuestionType,
    Test,
    TestQuestion,
    TestSection,
    TestSectionPart,
)
from scripts.seeds.seed_official_ielts_tests import (
    PART_1_FORM_TEMPLATE,
    PART_4_NOTES_TEMPLATE,
    TERMINAL_3_LETTERS,
    TERMINAL_3_MAP_URL,
    clean_completion_blanks,
    normalize_options,
)

LISTENING_PLACEMENT_AUDIO_URL = "/assets/audio/ielts-listening-placement-part1.mp3"
LISTENING_PLACEMENT_TRANSCRIPT = (
    "Recording 1 (Question 1 — University Library Orientation):\n"
    "Librarian: Welcome to the Main University Library. During the academic semester, our weekday opening hours "
    "run from 8:00 AM until 9:00 PM Monday through Friday. On Saturdays and Sundays, the building closes earlier "
    "at 5:00 PM, though the 24-hour study lounge remains accessible with your student ID.\n\n"
    "Recording 2 (Question 2 — Horizon Travel Agency Customer Call):\n"
    "Agent: Good morning, Horizon Travel Agency, how may I assist you?\n"
    "Caller: Hi, I have a confirmed flight reservation to Sydney under booking reference HT-409. I don't want to "
    "cancel the trip, but a conference came up and I need to change my departure date from the 14th to the 18th "
    "of next month.\n\n"
    "Recording 3 (Question 3 — City Sports & Fitness Center Enquiry):\n"
    "Receptionist: We offer three annual membership tiers. Our Basic gym-only plan is $120 per year, the Standard "
    "plan including swimming pool access is $150, and our Advanced membership—which covers all group coaching "
    "sessions and sauna access—costs $180 per year.\n\n"
    "Recording 4 (Question 4 — Campus Freshman Orientation Announcement):\n"
    "Coordinator: Attention all incoming first-year students: due to the high number of registrants, this "
    "afternoon's welcome orientation session has been moved from Room 204 to the main auditorium on the ground "
    "floor of the Student Union building.\n\n"
    "Recording 5 (Question 5 — Academic Seminar Discussion on Assessment Design):\n"
    "Student: Professor, some students feel that graded group projects take more coordination time than individual essays.\n"
    "Professor: I understand the scheduling challenge, but I firmly believe group projects are invaluable because "
    "they help students develop essential collaborative teamwork and conflict-resolution skills that employers demand."
)


def _needs_option_normalization(raw: Any) -> bool:
    if isinstance(raw, dict):
        return True
    if not isinstance(raw, list):
        return False
    for item in raw:
        if isinstance(item, str):
            return True
        if isinstance(item, dict):
            if "key" not in item:
                return True
            key = str(item.get("key") or "").strip()
            text_val = str(item.get("text") or "").strip()
            if key and re.match(rf"^{re.escape(key)}\s*[.)\]:-]\s+", text_val, flags=re.IGNORECASE):
                return True
    return False


def upgrade_all() -> None:
    db = SessionLocal()
    try:
        # ------------------------------------------------------------------
        # 1. Global QuestionBank cleanup: options format & malformed blanks
        # ------------------------------------------------------------------
        opt_fixed = 0
        blank_fixed = 0
        all_qbs: List[QuestionBank] = db.query(QuestionBank).all()
        for qb in all_qbs:
            if _needs_option_normalization(qb.options):
                qb.options = normalize_options(qb.options)
                opt_fixed += 1

            if qb.question_text and ("[[" in qb.question_text or "[_" in qb.question_text or "_]" in qb.question_text or "____" in qb.question_text):
                cleaned = clean_completion_blanks(qb.question_text)
                if cleaned != qb.question_text:
                    qb.question_text = cleaned
                    blank_fixed += 1

        db.flush()
        print(f"[1/3] Global cleanup: normalized options={opt_fixed}, fixed blanks={blank_fixed}")

        # ------------------------------------------------------------------
        # 2. Upgrade "IELTS Official Practice - Listening Vol 1"
        # ------------------------------------------------------------------
        vol1: Optional[Test] = (
            db.query(Test)
            .filter(Test.title == "IELTS Official Practice - Listening Vol 1", Test.deleted_at.is_(None))
            .first()
        )
        if not vol1:
            print("[!] IELTS Official Practice - Listening Vol 1 not found; skipping.")
        else:
            sections = (
                db.query(TestSection)
                .filter(TestSection.test_id == vol1.id)
                .order_by(TestSection.order_number)
                .all()
            )
            for sec in sections:
                parts = (
                    db.query(TestSectionPart)
                    .filter(TestSectionPart.test_section_id == sec.id)
                    .order_by(TestSectionPart.order_number)
                    .all()
                )
                for part in parts:
                    groups = (
                        db.query(QuestionGroup)
                        .filter(QuestionGroup.part_id == part.id)
                        .order_by(QuestionGroup.order_number)
                        .all()
                    )
                    for grp in groups:
                        tqs = (
                            db.query(TestQuestion)
                            .filter(TestQuestion.group_id == grp.id)
                            .order_by(TestQuestion.order_number)
                            .all()
                        )
                        if not tqs:
                            continue

                        # Part 1 Group 1 (Q1-10) & Part 4 Group 1 (Q31-40) -> Note Completion Form/Notes
                        if part.order_number in (1, 4) and grp.order_number == 1:
                            grp.question_type = QuestionType.NOTE_COMPLETION
                            template = PART_1_FORM_TEMPLATE if part.order_number == 1 else PART_4_NOTES_TEMPLATE
                            for idx, tq in enumerate(tqs):
                                qb = db.query(QuestionBank).filter(QuestionBank.id == tq.question_id).first()
                                if not qb:
                                    continue
                                qb.question_type = QuestionType.NOTE_COMPLETION
                                qb.question_text = clean_completion_blanks(qb.question_text or "")
                                if idx == 0:
                                    next_meta: Dict[str, Any] = dict(qb.extra_metadata) if isinstance(qb.extra_metadata, dict) else {}
                                    next_meta["group_template"] = template
                                    qb.extra_metadata = next_meta

                        # Part 2 Group 2 (Q16-20) -> Diagram Labeling with Terminal 3 Map SVG
                        elif part.order_number == 2 and grp.order_number == 2:
                            grp.question_type = QuestionType.DIAGRAM_LABELING
                            grp.image_url = TERMINAL_3_MAP_URL
                            grp.instructions = (
                                "Look at the map of Greenwich Airport Terminal 3 below. "
                                "Match each facility (16–20) to the correct letter (A–G)."
                            )
                            clean_map_opts = [{"key": ch, "text": f"Location {ch}"} for ch in TERMINAL_3_LETTERS]
                            for tq in tqs:
                                qb = db.query(QuestionBank).filter(QuestionBank.id == tq.question_id).first()
                                if not qb:
                                    continue
                                qb.question_type = QuestionType.DIAGRAM_LABELING
                                qb.options = list(clean_map_opts)
                                if isinstance(qb.extra_metadata, dict) and "instructions" in qb.extra_metadata:
                                    cleaned_meta = {k: v for k, v in qb.extra_metadata.items() if k != "instructions"}
                                    qb.extra_metadata = cleaned_meta or None

                        # Part 3 Group 2 (Q26-30) -> Matching Features
                        elif part.order_number == 3 and grp.order_number == 2:
                            grp.question_type = QuestionType.MATCHING_FEATURES
                            for tq in tqs:
                                qb = db.query(QuestionBank).filter(QuestionBank.id == tq.question_id).first()
                                if not qb:
                                    continue
                                qb.question_type = QuestionType.MATCHING_FEATURES
                                qb.options = normalize_options(qb.options)

            print("[2/3] Upgraded 'IELTS Official Practice - Listening Vol 1' (Part 1, 2, 3, 4).")

        # ------------------------------------------------------------------
        # 3. Upgrade "IELTS Academic Listening Placement"
        # ------------------------------------------------------------------
        lp_test: Optional[Test] = (
            db.query(Test)
            .filter(Test.title == "IELTS Academic Listening Placement", Test.deleted_at.is_(None))
            .first()
        )
        if not lp_test:
            print("[!] IELTS Academic Listening Placement not found; skipping.")
        else:
            lp_sections = (
                db.query(TestSection)
                .filter(TestSection.test_id == lp_test.id)
                .order_by(TestSection.order_number)
                .all()
            )
            for sec in lp_sections:
                lp_parts = (
                    db.query(TestSectionPart)
                    .filter(TestSectionPart.test_section_id == sec.id)
                    .order_by(TestSectionPart.order_number)
                    .all()
                )
                for part in lp_parts:
                    passage: Optional[ContentPassage] = None
                    if part.passage_id:
                        passage = db.query(ContentPassage).filter(ContentPassage.id == part.passage_id).first()

                    if passage is None:
                        passage = ContentPassage(
                            title="IELTS Academic Listening Placement — Short Recordings (Questions 1–5)",
                            content_type="listening_audio",
                            audio_url=LISTENING_PLACEMENT_AUDIO_URL,
                            text_content=LISTENING_PLACEMENT_TRANSCRIPT,
                            word_count=len(LISTENING_PLACEMENT_TRANSCRIPT.split()),
                            duration_seconds=113,
                            status=ContentStatus.ACTIVE,
                            created_by=lp_test.created_by,
                        )
                        db.add(passage)
                        db.flush()
                        part.passage_id = passage.id
                    else:
                        passage.title = "IELTS Academic Listening Placement — Short Recordings (Questions 1–5)"
                        passage.content_type = "listening_audio"
                        passage.audio_url = LISTENING_PLACEMENT_AUDIO_URL
                        passage.text_content = LISTENING_PLACEMENT_TRANSCRIPT
                        passage.word_count = len(LISTENING_PLACEMENT_TRANSCRIPT.split())
                        passage.duration_seconds = 113

                    part.audio_url = LISTENING_PLACEMENT_AUDIO_URL
                    part.instructions = "Listen to the five short recordings and answer Questions 1–5."

                    tqs = (
                        db.query(TestQuestion)
                        .filter(TestQuestion.test_id == lp_test.id)
                        .all()
                    )
                    for tq in tqs:
                        qb = db.query(QuestionBank).filter(QuestionBank.id == tq.question_id).first()
                        if qb:
                            qb.audio_url = LISTENING_PLACEMENT_AUDIO_URL

            print("[3/3] Upgraded 'IELTS Academic Listening Placement' audio & transcript passage.")

        db.commit()
        print("[OK] Database quality upgrade committed successfully.")
    except Exception:
        db.rollback()
        raise
    finally:
        db.close()


if __name__ == "__main__":
    upgrade_all()
