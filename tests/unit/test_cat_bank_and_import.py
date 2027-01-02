"""Phase 2 unit tests for CAT Question Bank CRUD, validation, import pipeline, and batch validator."""

import json
from datetime import datetime, timezone
from unittest.mock import AsyncMock, MagicMock, patch
from uuid import uuid4

import pytest
from fastapi.testclient import TestClient

from app.core.database import get_db
from app.core.exceptions import APIException
from app.dependencies import get_current_active_user
from app.main import app
from app.models.test import ContentStatus, DifficultyLevel, QuestionBank, QuestionType, SkillArea
from app.models.user import UserRole, UserStatus
from app.services.adaptive_quiz.cat_bank_service import (
    CATBankService,
    assign_speaker_voices,
    infer_initial_irt,
    normalize_cat_options,
    parse_dialogue_turns,
    validate_cat_item_dict,
)
from app.services.adaptive_quiz.cat_import_service import (
    CATImportService,
    flatten_ingestion_draft,
    get_cat_import_job,
)
from scripts.cat_bank.validator import get_b_tier, validate_items

client = TestClient(app, base_url="http://testserver/api/v1")


def _make_user(role=UserRole.SYSTEM_ADMIN):
    u = MagicMock()
    u.id = uuid4()
    u.role = role
    u.status = UserStatus.ACTIVE
    return u


def _make_qb(skill=SkillArea.READING, qtype=QuestionType.MULTIPLE_CHOICE, b=0.0):
    return QuestionBank(
        id=uuid4(),
        title="Sample Title",
        question_text="What is the primary goal?",
        question_type=qtype,
        skill_area=skill,
        difficulty_level=DifficultyLevel.MEDIUM,
        options=[{"id": "A", "text": "Reduce waste"}, {"id": "B", "text": "Increase cost"}],
        correct_answer="A",
        explanation="Because text says reduce waste.",
        audio_url=None,
        extra_metadata={"passage_title": "Waste", "passage_text": "A long enough reading passage describing urban waste reduction goals in modern cities."},
        irt_discrimination=1.3,
        irt_difficulty=b,
        irt_guessing=0.25,
        irt_calibrated=False,
        is_cat_eligible=True,
        usage_count=0,
        status=ContentStatus.ACTIVE,
        created_at=datetime.now(timezone.utc),
    )


class TestCATBankValidationAndHelpers:
    def test_infer_initial_irt_and_normalize_options(self):
        a, b, c = infer_initial_irt("hard", "sentence_completion")
        assert a == 1.45 and b == 1.0 and c == 0.0

        tfng = normalize_cat_options(None, "true_false_not_given")
        assert [o["id"] for o in tfng] == ["TRUE", "FALSE", "NOT GIVEN"]
        ynng = normalize_cat_options(None, "yes_no_not_given")
        assert [o["id"] for o in ynng] == ["YES", "NO", "NOT GIVEN"]

        from_dict = normalize_cat_options({"A": "One", "B": {"text": "Two"}}, "multiple_choice")
        assert from_dict == [{"id": "A", "text": "One"}, {"id": "B", "text": "Two"}]

        from_str = normalize_cat_options(["A. Alpha", "B) Beta"], "multiple_choice")
        assert from_str == [{"id": "A", "text": "Alpha"}, {"id": "B", "text": "Beta"}]

    def test_validate_cat_item_dict_flags(self):
        valid_reading = {
            "title": "Urban Trees",
            "skill_area": "reading",
            "question_type": "multiple_choice",
            "question_text": "What do trees do?",
            "passage_text": "Urban trees lower summer air temperatures across dense metropolitan neighborhoods significantly.",
            "options": [{"id": "A", "text": "Cool cities"}, {"id": "B", "text": "Heat cities"}],
            "correct_answer": "A",
            "irt_discrimination": 1.3,
            "irt_difficulty": 0.2,
            "irt_guessing": 0.25,
        }
        assert validate_cat_item_dict(valid_reading) == []

        bad = {
            "title": "",
            "skill_area": "writing",
            "question_type": "writing_task_2",
            "question_text": "",
            "correct_answer": "",
            "irt_difficulty": 9.9,
        }
        flags = validate_cat_item_dict(bad)
        for expected in ("INVALID_SKILL", "UNSUPPORTED_FOR_CAT", "MISSING_TITLE", "MISSING_QUESTION_TEXT", "MISSING_ANSWER", "INVALID_IRT_PARAMS"):
            assert expected in flags

        bad_mc = {
            **valid_reading,
            "correct_answer": "Z",
        }
        assert "INVALID_OPTIONS" in validate_cat_item_dict(bad_mc)

        listening_no_audio = {
            "title": "Audio Q",
            "skill_area": "listening",
            "question_type": "sentence_completion",
            "question_text": "Meet at _______.",
            "correct_answer": "noon",
            "transcript": "Let us meet at noon near the gate.",
        }
        assert validate_cat_item_dict(listening_no_audio) == ["MISSING_AUDIO"]

        bad_blank_tr = {
            **listening_no_audio,
            "audio_url": "https://res.cloudinary.com/demo/video/upload/test.mp3",
            "transcript": "Return equipment by _______.",
        }
        assert "TRANSCRIPT_CONTAINS_BLANK" in validate_cat_item_dict(bad_blank_tr)

        missing_blank_comp = {
            "title": "No Blank",
            "skill_area": "vocabulary",
            "question_type": "sentence_completion",
            "question_text": "Users can easily download course materials. (download)",
            "correct_answer": "download",
        }
        comp_flags = validate_cat_item_dict(missing_blank_comp)
        assert "COMPLETION_MISSING_BLANK" in comp_flags
        assert "ANSWER_LEAKED_IN_QUESTION" in comp_flags

    def test_parse_dialogue_turns_and_distinct_voices(self):
        # 1. Standard 2-speaker dialogue
        turns = parse_dialogue_turns(
            "Professor: Come in, Mark. How is your draft? Mark: Pretty good, thanks."
        )
        assert turns == [
            ("Professor", "Come in, Mark. How is your draft?"),
            ("Mark", "Pretty good, thanks."),
        ]

        # 2. Unlabeled opening utterance + explicit speaker B
        turns_open = parse_dialogue_turns(
            "Hello, maintenance office. How can I help you?\n"
            "Student: My Wi-Fi is broken.\n"
            "Maintenance Staff: We will fix it today."
        )
        assert len(turns_open) == 3
        assert turns_open[0][0] == "Speaker 1"
        assert turns_open[1][0] == "Student"
        assert turns_open[2][0] == "Maintenance Staff"

        # 3. Multi-word lowercase second word label
        turns_multi = parse_dialogue_turns(
            "Resident: Where is the laundry? Staff member: On the ground floor."
        )
        assert [sp for sp, _ in turns_multi] == ["Resident", "Staff member"]

        # 4. Monologue with single label strips the label
        turns_mono = parse_dialogue_turns("Advisor: Good morning everyone. Please take a seat.")
        assert turns_mono == [("Advisor", "Good morning everyone. Please take a seat.")]

        # 5. Distinct contrasting voices for 2-speaker dialogue
        voices = assign_speaker_voices(["Professor", "Mark"], primary_voice="en-GB-SoniaNeural")
        assert len(set(voices.values())) == 2


class TestCATBankService:
    def test_create_update_delete_question(self):
        repo = MagicMock()
        created_qb = _make_qb()
        repo.create_question.return_value = created_qb
        repo.get_question_by_id.return_value = created_qb
        repo.update_question.return_value = created_qb
        svc = CATBankService(pool_repo=repo)
        user = _make_user()
        db = MagicMock()

        created = svc.create_question(
            db,
            user,
            {
                "title": "New Q",
                "skill_area": "reading",
                "question_type": "multiple_choice",
                "difficulty_level": "hard",
                "question_text": "Which is true?",
                "passage_text": "A complete academic paragraph with more than forty characters explaining energy storage.",
                "options": [{"id": "A", "text": "Yes"}, {"id": "B", "text": "No"}],
                "correct_answer": "A",
            },
        )
        assert created["skill_area"] == "reading"
        repo.create_question.assert_called_once()

        updated = svc.update_question(
            db,
            user,
            created_qb.id,
            {"title": "Updated Q", "irt_difficulty": 1.2, "irt_calibrated": True},
        )
        assert updated["id"] == created_qb.id
        repo.update_question.assert_called_once()

        svc.delete_question(db, user, created_qb.id)
        repo.soft_delete_question.assert_called_once()

    def test_create_question_rejects_invalid(self):
        svc = CATBankService(pool_repo=MagicMock())
        user = _make_user()
        with pytest.raises(APIException) as exc1:
            svc.create_question(MagicMock(), user, {"skill_area": "speaking", "question_type": "multiple_choice"})
        assert exc1.value.code == "INVALID_SKILL_AREA"

        with pytest.raises(APIException) as exc2:
            svc.create_question(MagicMock(), user, {"skill_area": "reading", "question_type": "writing_task_2"})
        assert exc2.value.code == "UNSUPPORTED_QUESTION_TYPE"

        with pytest.raises(APIException) as exc3:
            svc.create_question(
                MagicMock(),
                user,
                {
                    "title": "Bad MC",
                    "skill_area": "grammar",
                    "question_type": "multiple_choice",
                    "question_text": "Fill blank",
                    "options": [{"id": "A", "text": "go"}],
                    "correct_answer": "A",
                },
            )
        assert exc3.value.code == "INVALID_CAT_QUESTION"

    def test_upload_audio_and_tts_cloudinary(self):
        repo = MagicMock()
        qb = _make_qb(skill=SkillArea.LISTENING)
        qb.extra_metadata = {"transcript": "Good morning, the train departs at nine."}
        repo.get_question_by_id.return_value = qb
        repo.update_question.return_value = qb
        svc = CATBankService(pool_repo=repo)
        user = _make_user()

        with pytest.raises(APIException) as exc_fmt:
            svc.upload_question_audio(MagicMock(), user, qb.id, b"data", "bad.txt")
        assert exc_fmt.value.code == "INVALID_AUDIO_FORMAT"

        with patch(
            "app.services.adaptive_quiz.cat_bank_service.upload_bytes_to_cloudinary",
            return_value={"file_url": "https://res.cloudinary.com/demo/video/upload/test.mp3"},
        ) as mock_up:
            svc.upload_question_audio(MagicMock(), user, qb.id, b"ID3mp3bytes", "clip.mp3")
            assert mock_up.call_args.kwargs["resource_type"] == "video"
            assert mock_up.call_args.kwargs["folder_name"] == "cat_listening_audio"

    @pytest.mark.asyncio
    async def test_generate_tts_audio_for_question(self):
        repo = MagicMock()
        qb = _make_qb(skill=SkillArea.LISTENING)
        qb.extra_metadata = {"transcript": "Welcome to campus orientation."}
        repo.get_question_by_id.return_value = qb
        repo.update_question.return_value = qb
        svc = CATBankService(pool_repo=repo)
        user = _make_user()

        with (
            patch(
                "app.services.adaptive_quiz.cat_bank_service.synthesize_tts_mp3",
                new=AsyncMock(return_value=b"fake_mp3_bytes"),
            ),
            patch(
                "app.services.adaptive_quiz.cat_bank_service.upload_bytes_to_cloudinary",
                return_value={"file_url": "https://res.cloudinary.com/demo/video/upload/tts.mp3"},
            ) as mock_up,
        ):
            await svc.generate_tts_audio_for_question(MagicMock(), user, qb.id, voice="en-AU-NatashaNeural")
            assert mock_up.call_args.kwargs["resource_type"] == "video"

        qb.extra_metadata = {}
        with pytest.raises(APIException) as exc:
            await svc.generate_tts_audio_for_question(MagicMock(), user, qb.id, transcript_text="")
        assert exc.value.code == "MISSING_TRANSCRIPT"


class TestCATImportService:
    @pytest.mark.asyncio
    async def test_json_and_csv_import_and_dedupe(self):
        repo = MagicMock()
        repo.find_existing_texts.return_value = {("grammar", "she has gone home.")}
        svc = CATImportService(pool_repo=repo)

        payload = json.dumps(
            [
                {
                    "title": "Grammar Dup",
                    "skill_area": "grammar",
                    "question_type": "multiple_choice",
                    "question_text": "She has gone home.",
                    "options": [{"id": "A", "text": "x"}, {"id": "B", "text": "y"}],
                    "correct_answer": "A",
                },
                {
                    "title": "Grammar Fresh",
                    "skill_area": "grammar",
                    "question_type": "multiple_choice",
                    "question_text": "He _______ every morning.",
                    "options": [{"id": "A", "text": "runs"}, {"id": "B", "text": "run"}],
                    "correct_answer": "A",
                },
            ]
        ).encode("utf-8")

        snap = await svc.create_and_process_structured(
            MagicMock(), owner_id=str(uuid4()), file_name="items.json", raw_bytes=payload
        )
        assert snap["status"] == "completed"
        assert snap["summary"]["total"] == 2
        assert snap["summary"]["duplicates"] == 1
        assert snap["summary"]["ready"] == 1

        csv_bytes = (
            "title,skill_area,question_type,difficulty_level,question_text,options_json,correct_answer,explanation\n"
            'Vocab 1,vocabulary,multiple_choice,medium,"Choose word.","[{""id"":""A"",""text"":""conduct""},{""id"":""B"",""text"":""invent""}]",A,Collocation\n'
        ).encode("utf-8")
        snap_csv = await svc.create_and_process_structured(
            MagicMock(), owner_id=str(uuid4()), file_name="items.csv", raw_bytes=csv_bytes
        )
        assert snap_csv["summary"]["total"] == 1
        assert snap_csv["summary"]["ready"] == 1

    @pytest.mark.asyncio
    async def test_ai_job_flattens_and_flags_subjective(self):
        repo = MagicMock()
        svc = CATImportService(pool_repo=repo)
        draft = {
            "sections": [
                {
                    "skill_area": "reading",
                    "parts": [
                        {
                            "name": "P1",
                            "passage": {"title": "Solar", "content": "Solar panels convert sunlight directly into electrical current for urban homes."},
                            "question_groups": [
                                {
                                    "question_type": "multiple_choice",
                                    "questions": [
                                        {
                                            "question_number": 1,
                                            "question_text": "What do solar panels convert?",
                                            "options": [{"id": "A", "text": "Sunlight"}, {"id": "B", "text": "Wind"}],
                                            "correct_answer": "A",
                                        }
                                    ],
                                }
                            ],
                        }
                    ],
                },
                {
                    "skill_area": "writing",
                    "parts": [
                        {
                            "name": "Task 2",
                            "question_groups": [
                                {
                                    "question_type": "writing_task_2",
                                    "questions": [{"question_number": 2, "question_text": "Discuss both views."}],
                                }
                            ],
                        }
                    ],
                },
            ]
        }

        flat = flatten_ingestion_draft(draft, skill_hint=None)
        assert len(flat) == 2

        job = await svc.create_ai_job(owner_id=str(uuid4()), file_name="exam.pdf", skill_hint="reading")
        with patch(
            "app.services.test.exam_ingestion_agent._run_ingestion_pipeline_bytes",
            new=AsyncMock(return_value=draft),
        ):
            await svc.run_ai_job(
                job_id=job["job_id"],
                raw_bytes=b"%PDF-1.4",
                file_name="exam.pdf",
                skill_hint="reading",
                existing_keys=set(),
            )

        done = await get_cat_import_job(job["job_id"])
        assert done["status"] == "completed"
        assert done["summary"]["total"] == 2
        assert done["summary"]["unsupported"] == 1
        assert done["summary"]["ready"] == 1

    def test_confirm_import_creates_and_skips(self):
        repo = MagicMock()
        repo.find_existing_texts.return_value = {("grammar", "duplicate text")}
        bank = MagicMock()
        svc = CATImportService(pool_repo=repo, bank_service=bank)
        user = _make_user()

        res = svc.confirm_import(
            MagicMock(),
            user,
            [
                {"selected": False, "skill_area": "grammar", "question_type": "multiple_choice", "question_text": "skip me"},
                {"selected": True, "skill_area": "grammar", "question_type": "multiple_choice", "question_text": "duplicate text"},
                {"selected": True, "skill_area": "writing", "question_type": "writing_task_2", "question_text": "essay"},
                {"selected": True, "skill_area": "grammar", "question_type": "multiple_choice", "question_text": "fresh q", "title": "T", "options": [{"id": "A", "text": "a"}, {"id": "B", "text": "b"}], "correct_answer": "A"},
            ],
        )
        assert res["created"] == 1
        assert res["skipped"] == 3
        bank.create_question.assert_called_once()


class TestBatchValidator:
    def test_get_b_tier_and_validate_items(self):
        assert get_b_tier(-2.2) == "tier1_very_easy"
        assert get_b_tier(-1.0) == "tier2_easy"
        assert get_b_tier(0.0) == "tier3_medium"
        assert get_b_tier(1.0) == "tier4_hard"
        assert get_b_tier(2.5) == "tier5_very_hard"
        assert get_b_tier(3.5) is None

        items = [
            {
                "title": "Valid 1",
                "skill_area": "grammar",
                "question_type": "multiple_choice",
                "question_text": "She _______ home.",
                "options": [{"id": "A", "text": "went"}, {"id": "B", "text": "go"}],
                "correct_answer": "A",
                "irt_difficulty": -1.2,
                "irt_discrimination": 1.2,
                "irt_guessing": 0.25,
            },
            {
                "title": "Dup 1",
                "skill_area": "grammar",
                "question_type": "multiple_choice",
                "question_text": "She _______ home.",
                "options": [{"id": "A", "text": "went"}, {"id": "B", "text": "go"}],
                "correct_answer": "A",
                "irt_difficulty": 1.2,
                "irt_discrimination": 1.2,
                "irt_guessing": 0.25,
            },
        ]
        rep = validate_items(items)
        assert rep["valid"] is False
        assert any("duplicate" in e for e in rep["errors"])


class TestCATBankRouterEndpoints:
    def test_student_forbidden_on_crud_and_import(self, mock_db_session):
        app.dependency_overrides[get_db] = lambda: mock_db_session
        app.dependency_overrides[get_current_active_user] = lambda: _make_user(UserRole.STUDENT)

        try:
            assert client.post("/adaptive-quiz/questions", json={}).status_code == 403
            assert client.post("/adaptive-quiz/questions/import-confirm", json={"items": [{}]}).status_code == 403
            assert client.delete(f"/adaptive-quiz/questions/{uuid4()}").status_code == 403
        finally:
            app.dependency_overrides.clear()

    def test_admin_can_list_with_filters_and_create_delete(self, mock_db_session):
        admin = _make_user(UserRole.SYSTEM_ADMIN)
        app.dependency_overrides[get_db] = lambda: mock_db_session
        app.dependency_overrides[get_current_active_user] = lambda: admin

        sample = {
            "id": uuid4(),
            "title": "Admin Q",
            "question_text": "What?",
            "question_type": "multiple_choice",
            "skill_area": "grammar",
            "irt_discrimination": 1.2,
            "irt_difficulty": 0.0,
            "irt_guessing": 0.25,
            "irt_calibrated": False,
            "is_cat_eligible": True,
            "usage_count": 0,
        }
        try:
            with patch("app.routers.adaptive_quiz.cat_bank_service.list_questions", return_value=([sample], 1)):
                res = client.get(
                    "/adaptive-quiz/questions?skill_area=grammar&has_audio=false&b_min=-1&b_max=1&sort_by=irt_difficulty&sort_dir=asc"
                )
                assert res.status_code == 200
                assert res.json()["meta"]["total"] == 1

            with patch("app.routers.adaptive_quiz.cat_bank_service.create_question", return_value=sample):
                res_c = client.post(
                    "/adaptive-quiz/questions",
                    json={
                        "title": "Admin Q",
                        "skill_area": "grammar",
                        "question_type": "multiple_choice",
                        "question_text": "What is this?",
                        "options": [{"id": "A", "text": "x"}, {"id": "B", "text": "y"}],
                        "correct_answer": "A",
                    },
                )
                assert res_c.status_code == 200

            with patch("app.routers.adaptive_quiz.cat_bank_service.delete_question", return_value=None):
                res_d = client.delete(f"/adaptive-quiz/questions/{sample['id']}")
                assert res_d.status_code == 200
                assert res_d.json()["data"]["deleted"] is True
        finally:
            app.dependency_overrides.clear()


class TestCATBankCoverageBoost:
    def test_extra_validation_and_update_branches(self):
        repo = MagicMock()
        svc = CATBankService(pool_repo=repo)
        user = _make_user()

        # list_questions delegation
        qb = _make_qb()
        repo.list_questions.return_value = ([qb], 1)
        rows, total = svc.list_questions(MagicMock(), skill_area="reading", has_audio=False)
        assert total == 1 and rows[0]["title"] == qb.title

        # TFNG / YNNG / bad IRT string / reading short passage
        assert "INVALID_OPTIONS" in validate_cat_item_dict({
            "title": "T", "skill_area": "reading", "question_type": "true_false_not_given",
            "question_text": "Q?", "correct_answer": "MAYBE", "passage_text": "short"
        })
        assert "INVALID_OPTIONS" in validate_cat_item_dict({
            "title": "T", "skill_area": "reading", "question_type": "yes_no_not_given",
            "question_text": "Q?", "correct_answer": "MAYBE", "passage_text": "x" * 60
        })
        assert "INVALID_IRT_PARAMS" in validate_cat_item_dict({
            "title": "T", "skill_area": "grammar", "question_type": "sentence_completion",
            "question_text": "Q?", "correct_answer": "go", "irt_discrimination": "not_num"
        })
        assert "MISSING_AUDIO" in validate_cat_item_dict({
            "title": "T", "skill_area": "listening", "question_type": "sentence_completion",
            "question_text": "Q?", "correct_answer": "go"
        })

        # 404 paths
        repo.get_question_by_id.return_value = None
        with pytest.raises(APIException) as e1:
            svc.update_question(MagicMock(), user, uuid4(), {"title": "X"})
        assert e1.value.status_code == 404
        with pytest.raises(APIException) as e2:
            svc.delete_question(MagicMock(), user, uuid4())
        assert e2.value.status_code == 404
        with pytest.raises(APIException) as e3:
            svc.upload_question_audio(MagicMock(), user, uuid4(), b"abc", "a.mp3")
        assert e3.value.status_code == 404

        # Full update branch coverage (listening transcript, options, metadata, flags)
        qb_l = _make_qb(skill=SkillArea.LISTENING)
        repo.get_question_by_id.return_value = qb_l
        repo.update_question.return_value = qb_l
        svc.update_question(
            MagicMock(), user, qb_l.id,
            {
                "skill_area": "listening",
                "question_type": "multiple_choice",
                "question_text": "Listen?",
                "options": [{"id": "A", "text": "Yes"}, {"id": "B", "text": "No"}],
                "correct_answer": "A",
                "explanation": "Expl",
                "audio_url": "https://res.cloudinary.com/x/video/upload/a.mp3",
                "difficulty_level": "hard",
                "passage_title": "PT",
                "instructions": "Listen carefully",
                "grammar_tip": "Tip",
                "transcript": "Spoken words here",
                "irt_discrimination": 1.4,
                "irt_guessing": 0.25,
                "is_cat_eligible": True,
                "irt_calibrated": True,
                "extra_metadata": {"note": "ok"},
            },
        )
        # Invalid skill/qtype on update
        with pytest.raises(APIException):
            svc.update_question(MagicMock(), user, qb_l.id, {"skill_area": "writing"})
        with pytest.raises(APIException):
            svc.update_question(MagicMock(), user, qb_l.id, {"question_type": "writing_task_1"})
        # Oversized audio
        with pytest.raises(APIException) as e4:
            svc.upload_question_audio(MagicMock(), user, qb_l.id, b"", "a.mp3")
        assert e4.value.code == "INVALID_AUDIO_SIZE"

    @pytest.mark.asyncio
    async def test_import_error_and_edge_branches(self):
        repo = MagicMock()
        repo.find_existing_texts.return_value = set()
        svc = CATImportService(pool_repo=repo)

        with pytest.raises(APIException) as e1:
            await svc.create_and_process_structured(
                MagicMock(), owner_id="u1", file_name="bad.json", raw_bytes=b"{not json"
            )
        assert e1.value.code == "INVALID_JSON_FILE"

        with pytest.raises(APIException) as e2:
            await svc.create_and_process_structured(
                MagicMock(), owner_id="u1", file_name="bad.json", raw_bytes=b'{"wrong": 1}'
            )
        assert e2.value.code == "INVALID_JSON_SCHEMA"

        with pytest.raises(APIException) as e3:
            await svc.create_ai_job(owner_id="u1", file_name="bad.exe")
        assert e3.value.code == "UNSUPPORTED_FILE_TYPE"

        # AI job failure branch sets status=failed
        job = await svc.create_ai_job(owner_id="u1", file_name="fail.pdf")
        with patch(
            "app.services.test.exam_ingestion_agent._run_ingestion_pipeline_bytes",
            new=AsyncMock(side_effect=APIException(status_code=500, code="BOOM", message="boom")),
        ):
            await svc.run_ai_job(job_id=job["job_id"], raw_bytes=b"%PDF", file_name="fail.pdf", existing_keys=set())
        failed = await get_cat_import_job(job["job_id"])
        assert failed["status"] == "failed"

        # Structured listening item moves passage_text -> transcript & flags duplicate in file
        payload = json.dumps({
            "items": [
                {
                    "title": "L1", "skill_area": "listening", "question_type": "sentence_completion",
                    "question_text": "Open at _______.", "passage_text": "We open at nine.", "correct_answer": "nine"
                },
                {
                    "title": "L1 dup", "skill_area": "listening", "question_type": "sentence_completion",
                    "question_text": "Open at _______.", "passage_text": "We open at nine.", "correct_answer": "nine"
                },
            ]
        }).encode("utf-8")
        snap = await svc.create_and_process_structured(
            MagicMock(), owner_id="u1", file_name="l.json", raw_bytes=payload
        )
        assert snap["items"][0]["transcript"] == "We open at nine."
        assert "DUPLICATE_IN_FILE" in snap["items"][1]["review_flags"]


class TestCATPoolRepositoryScoping:
    def test_cat_enums_match_allowed_service_constants(self):
        from app.repositories.adaptive_quiz_repository import (
            CAT_QUESTION_TYPE_ENUMS,
            CAT_SKILL_ENUMS,
        )
        from app.services.adaptive_quiz.cat_bank_service import (
            ALLOWED_CAT_QUESTION_TYPES,
            ALLOWED_CAT_SKILLS,
        )

        assert {s.value for s in CAT_SKILL_ENUMS} == ALLOWED_CAT_SKILLS
        assert {t.value for t in CAT_QUESTION_TYPE_ENUMS} == ALLOWED_CAT_QUESTION_TYPES

    def test_list_questions_filters_to_cat_skills_and_types(self):
        from app.repositories.adaptive_quiz_repository import (
            AdaptiveQuestionPoolRepository,
        )

        repo = AdaptiveQuestionPoolRepository()
        db = MagicMock()
        query_mock = db.query.return_value
        filtered_mock = query_mock.filter.return_value
        filtered_mock.count.return_value = 0
        filtered_mock.order_by.return_value.offset.return_value.limit.return_value.all.return_value = []

        items, total = repo.list_questions(db, page=1, page_size=15)
        assert items == [] and total == 0

        filter_args = query_mock.filter.call_args[0]
        compiled_clauses = [str(expr) for expr in filter_args]
        assert any("skill_area" in c and "IN" in c.upper() for c in compiled_clauses)
        assert any("question_type" in c and "IN" in c.upper() for c in compiled_clauses)

