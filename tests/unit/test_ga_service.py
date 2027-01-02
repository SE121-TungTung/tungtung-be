import pytest
from uuid import uuid4
from datetime import date, datetime, timezone
from unittest.mock import MagicMock, patch

from app.services.schedule.ga_service import ga_schedule_service
from app.schemas.schedule.ga_schedule import GAScheduleRequest, TeacherUnavailabilityCreate
from app.models.ga_schedule import GARun, GARunStatus, GAScheduleProposal, TeacherUnavailability
from app.models.academic import Class, Room
from app.models.user import User

@pytest.fixture
def sample_ga_request():
    return GAScheduleRequest(
        start_date=date(2026, 4, 20),
        end_date=date(2026, 4, 26),
        class_ids=[uuid4(), uuid4()],
        population_size=100,
        generations=300
    )

def test_run_ga_schedule(mock_db_session, sample_ga_request):
    """Test GA run schedule triggers GARun creation properly."""
    
    # Mock commit and refresh to populate required fields
    def mock_refresh_run(obj):
        obj.id = uuid4()
        obj.created_at = datetime.now(timezone.utc)
    mock_db_session.refresh.side_effect = mock_refresh_run

    response = ga_schedule_service.run_ga_schedule(mock_db_session, sample_ga_request)
    
    assert response is not None
    assert response.status == GARunStatus.PENDING.value
    assert response.start_date == sample_ga_request.start_date
    assert response.end_date == sample_ga_request.end_date
    
    # Verify that add and commit were called
    mock_db_session.add.assert_called_once()
    mock_db_session.commit.assert_called_once()
    mock_db_session.refresh.assert_called_once()

def test_get_run_result_success(mock_db_session):
    """Test fetching run results."""
    run_id = uuid4()
    
    # Mock finding the GARun
    mock_run = MagicMock(spec=GARun)
    mock_run.id = run_id
    mock_run.status = GARunStatus.COMPLETED
    mock_run.deleted_at = None
    mock_run.best_fitness = 90.0
    mock_run.hard_violations = 0
    mock_run.soft_score = 90.0
    mock_run.generations_run = 50
    mock_run.start_date = date(2026, 4, 20)
    mock_run.end_date = date(2026, 4, 26)
    mock_run.started_at = datetime.now(timezone.utc)
    mock_run.completed_at = datetime.now(timezone.utc)
    mock_run.created_at = datetime.now(timezone.utc)
    mock_run.error_message = None
    mock_run.result_summary = {"total_sessions": 2, "conflict_count": 0}
    mock_run.config = {}
    mock_run.error_message = None

    # Mock DB Query for GARun
    mock_query = mock_db_session.query.return_value
    class1 = MagicMock(spec=Class)
    class1.name = "Math"
    teacher1 = MagicMock(spec=User)
    teacher1.first_name = "John"
    teacher1.last_name = "Doe"
    room1 = MagicMock(spec=Room)
    room1.name = "A1"

    class2 = MagicMock(spec=Class)
    class2.name = "Physics"
    teacher2 = MagicMock(spec=User)
    teacher2.first_name = "Jane"
    teacher2.last_name = "Doe"
    room2 = MagicMock(spec=Room)
    room2.name = "A2"

    # Mock Proposals
    c1_id, c2_id = uuid4(), uuid4()
    t1_id, t2_id = uuid4(), uuid4()
    r1_id, r2_id = uuid4(), uuid4()

    class1.id = c1_id
    class2.id = c2_id
    teacher1.id = t1_id
    teacher2.id = t2_id
    room1.id = r1_id
    room2.id = r2_id

    prop1 = MagicMock(spec=GAScheduleProposal)
    prop1.id = uuid4()
    prop1.class_id = c1_id
    prop1.teacher_id = t1_id
    prop1.room_id = r1_id
    prop1.session_date = date(2026, 4, 20)
    prop1.time_slots = [1, 2]
    prop1.start_time = datetime.now().time()
    prop1.end_time = datetime.now().time()
    prop1.lesson_topic = "Intro"
    prop1.is_conflict = False
    prop1.conflict_details = None

    prop2 = MagicMock(spec=GAScheduleProposal)
    prop2.id = uuid4()
    prop2.class_id = c2_id
    prop2.teacher_id = t2_id
    prop2.room_id = r2_id
    prop2.session_date = date(2026, 4, 21)
    prop2.time_slots = [3, 4]
    prop2.start_time = datetime.now().time()
    prop2.end_time = datetime.now().time()
    prop2.lesson_topic = "Part 2"
    prop2.is_conflict = False
    prop2.conflict_details = None

    mock_run.room_metrics = {"a_room": 0.5, "u_room": 0.4, "f_room": 0.1}
    mock_run.convergence_trace = [{"t": 0.2, "z": 12.5, "hard": 0, "source": "CP_SAT"}]
    mock_run.solver_telemetry = {"n_bool_vars": 120, "hint_used": False}

    # Bulk-lookup sequence: 1) GARun.first() 2) Proposals.all() 3) Classes.all() 4) Teachers.all() 5) Rooms.all()
    mock_query.filter.return_value.first.return_value = mock_run
    mock_query.filter.return_value.all.side_effect = [
        [prop1, prop2],
        [class1, class2],
        [teacher1, teacher2],
        [room1, room2],
    ]

    with patch.object(ga_schedule_service, "_build_overlap_map_for_runs", return_value={}):
        response = ga_schedule_service.get_run_result(mock_db_session, run_id)
    assert response.run_id == run_id
    assert response.status == GARunStatus.COMPLETED.value
    assert len(response.sessions) == 2
    assert response.sessions[0].class_name == "Math"
    assert response.sessions[1].teacher_name == "Jane Doe"
    assert response.sessions[1].room_name == "A2"
    assert response.total_sessions == 2
    assert response.conflict_count == 0
    assert response.room_metrics == {"a_room": 0.5, "u_room": 0.4, "f_room": 0.1}
    assert len(response.convergence_trace or []) == 1
    assert response.solver_telemetry == {"n_bool_vars": 120, "hint_used": False}
    # Assert N+1 eliminated: only 1 .first() (for GARun) and 4 bulk .all() queries
    assert mock_query.filter.return_value.first.call_count == 1
    assert mock_query.filter.return_value.all.call_count == 4

def test_create_teacher_unavailability(mock_db_session):
    """Test creating teacher unavailability."""
    teacher_id = uuid4()
    req = TeacherUnavailabilityCreate(
        teacher_id=teacher_id,
        unavailable_date=date(2026, 4, 25),
        is_recurring=False,
        reason="Vacation"
    )

    # Mock user query
    mock_db_session.query.return_value.filter.return_value.first.return_value = MagicMock(spec=User)
    
    # Mock commit and refresh
    def mock_refresh(obj):
        obj.id = uuid4()
        obj.created_at = datetime.now(timezone.utc)
        
    mock_db_session.refresh.side_effect = mock_refresh

    result = ga_schedule_service.create_teacher_unavailability(mock_db_session, req)
    
    assert result.teacher_id == teacher_id
    assert result.unavailable_date == req.unavailable_date
    assert result.reason == "Vacation"
    assert result.is_recurring is False
    
    mock_db_session.add.assert_called_once()
    mock_db_session.commit.assert_called_once()
    mock_db_session.refresh.assert_called_once()
