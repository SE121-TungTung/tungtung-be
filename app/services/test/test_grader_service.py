import math
import re
from typing import Any, Dict, List, Optional, Tuple

from app.models.test import QuestionType

# ============================================================
# CAMBRIDGE IELTS BAND CONVERSION & RUBRIC NORMALIZATION
# ============================================================

LISTENING_BAND_TABLE: List[Tuple[int, float]] = [
    (39, 9.0), (37, 8.5), (35, 8.0), (32, 7.5), (30, 7.0),
    (26, 6.5), (23, 6.0), (18, 5.5), (16, 5.0), (13, 4.5),
    (10, 4.0), (8, 3.5), (6, 3.0), (4, 2.5), (2, 2.0), (1, 1.0),
]

ACADEMIC_READING_BAND_TABLE: List[Tuple[int, float]] = [
    (39, 9.0), (37, 8.5), (35, 8.0), (33, 7.5), (30, 7.0),
    (27, 6.5), (23, 6.0), (19, 5.5), (15, 5.0), (13, 4.5),
    (10, 4.0), (8, 3.5), (6, 3.0), (4, 2.5), (2, 2.0), (1, 1.0),
]

_COMPOUND_SLASH_TOKENS = {
    "km/h", "m/s", "mi/h", "and/or", "w/o", "a/c", "n/a", "c/o", "km/hr", "lb/in",
}

_WRITING_RUBRIC_KEYS = [
    ("task_response", "taskResponse", ("task_response", "taskResponse", "task_achievement", "taskAchievement", "Task Response", "Task Achievement")),
    ("coherence_cohesion", "coherenceCohesion", ("coherence_cohesion", "coherenceCohesion", "Coherence and Cohesion", "Coherence & Cohesion")),
    ("lexical_resource", "lexicalResource", ("lexical_resource", "lexicalResource", "Lexical Resource")),
    ("grammatical_range", "grammaticalRange", ("grammatical_range", "grammaticalRange", "Grammatical Range and Accuracy", "Grammatical Range")),
]

_SPEAKING_RUBRIC_KEYS = [
    ("fluency_coherence", "fluencyCoherence", ("fluency_coherence", "fluencyCoherence", "Fluency and Coherence", "Fluency & Coherence", "Fluency")),
    ("lexical_resource", "lexicalResource", ("lexical_resource", "lexicalResource", "Lexical Resource", "Vocabulary")),
    ("grammatical_range", "grammaticalRange", ("grammatical_range", "grammaticalRange", "Grammatical Range and Accuracy", "Grammar")),
    ("pronunciation", "pronunciation", ("pronunciation", "Pronunciation")),
]


def round_ielts_band(score: float) -> float:
    """Standard IELTS half-band rounding (half-up: 6.25 -> 6.5, 6.75 -> 7.0)."""
    clamped = max(0.0, min(9.0, float(score)))
    return math.floor(clamped * 2.0 + 0.5) / 2.0


def raw_score_to_ielts_band(
    correct_points: float,
    max_points: float,
    skill: str = "listening",
) -> float:
    """Convert raw objective score to IELTS Band using official 40-question lookup tables."""
    if max_points <= 0 or correct_points <= 0:
        return 0.0
    scaled = int(math.floor((float(correct_points) / float(max_points)) * 40.0 + 0.5))
    scaled = max(0, min(40, scaled))
    table = ACADEMIC_READING_BAND_TABLE if skill == "reading" else LISTENING_BAND_TABLE
    for min_raw, band in table:
        if scaled >= min_raw:
            return band
    return 0.0


def compute_writing_band(
    task1_band: Optional[float],
    task2_band: Optional[float],
) -> Optional[float]:
    """IELTS Writing overall weighting: Task 2 carries double weight of Task 1."""
    if task1_band is not None and task2_band is not None:
        return round_ielts_band((float(task1_band) + 2.0 * float(task2_band)) / 3.0)
    if task2_band is not None:
        return round_ielts_band(float(task2_band))
    if task1_band is not None:
        return round_ielts_band(float(task1_band))
    return None


def normalize_rubric_scores(
    scores: Optional[Dict[str, Any]],
    skill: str,
) -> Optional[Dict[str, float]]:
    """Normalize rubric dict to both snake_case and camelCase keys clamped to IELTS half-bands."""
    if not isinstance(scores, dict) or not scores:
        return None
    spec = _SPEAKING_RUBRIC_KEYS if skill == "speaking" else _WRITING_RUBRIC_KEYS
    normalized: Dict[str, float] = {}
    found_any = False
    for snake_key, camel_key, aliases in spec:
        raw_val: Any = None
        for alias in aliases:
            if alias in scores and scores[alias] is not None and scores[alias] != "":
                raw_val = scores[alias]
                break
        if raw_val is None:
            continue
        try:
            band_val = round_ielts_band(float(raw_val))
        except (TypeError, ValueError):
            continue
        normalized[snake_key] = band_val
        normalized[camel_key] = band_val
        found_any = True
    return normalized if found_any else None


# ============================================================
# OBJECTIVE GRADERS (READING / LISTENING)
# ============================================================

def _normalize_text(val: Any) -> str:
    text = str(val)
    text = text.replace("\u2019", "'").replace("\u2018", "'")
    text = text.replace("\u201c", '"').replace("\u201d", '"')
    text = re.sub(r"\s+", " ", text.strip().lower())
    return text


def _strip_trailing_punct(text: str) -> str:
    return re.sub(r"[.,;!?]+$", "", text).strip()


def _split_completion_alternatives(correct_norm: str) -> List[str]:
    """
    Split acceptable completion answers safely without breaking dates (12/05),
    fractions (3/4), or units (km/h, m/s, and/or).
    Always retains the full normalized string as an acceptable match.
    """
    candidates: List[str] = [correct_norm]

    pipe_parts = [p.strip() for p in correct_norm.split("|") if p.strip()]
    for part in pipe_parts:
        if part not in candidates:
            candidates.append(part)

        # Space-padded slash ("colour / color") is the canonical FE serializer separator.
        spaced_parts = [sp.strip() for sp in re.split(r"\s+/\s+", part) if sp.strip()]
        for sp in spaced_parts:
            if sp not in candidates:
                candidates.append(sp)
            # Only split bare "/" if it isn't a known compound token and not purely numeric date/fraction.
            if "/" in sp and sp not in _COMPOUND_SLASH_TOKENS:
                bare_parts = [bp.strip() for bp in sp.split("/") if bp.strip()]
                if len(bare_parts) > 1 and not all(bp.isdigit() for bp in bare_parts):
                    # Also guard short unit tokens like "km/h" or "mg/l"
                    is_short_unit = (
                        len(bare_parts) == 2
                        and len(bare_parts[0]) <= 3
                        and len(bare_parts[1]) <= 3
                        and bare_parts[0].isalpha()
                        and bare_parts[1].isalpha()
                    )
                    if not is_short_unit:
                        for bp in bare_parts:
                            if bp not in candidates:
                                candidates.append(bp)

    return candidates


class BaseGrader:
    """Lớp cơ sở cho tất cả bộ chấm điểm"""
    def check(self, user_answer: Any, correct_answer: str) -> bool:
        if not correct_answer or user_answer is None:
            return False
        correct_norm = _normalize_text(correct_answer)
        if not correct_norm:
            return False
        return self._run_logic(user_answer, correct_norm)

    def _run_logic(self, user_answer: Any, correct_norm: str) -> bool:
        raise NotImplementedError


class MultipleChoiceGrader(BaseGrader):
    def _run_logic(self, user_answer: Any, correct_norm: str) -> bool:
        if isinstance(user_answer, list):
            correct_set = {_normalize_text(ans) for ans in correct_norm.split(",") if _normalize_text(ans)}
            user_set = {_normalize_text(ans) for ans in user_answer if _normalize_text(ans)}
            return bool(user_set) and user_set == correct_set

        user_norm = _normalize_text(user_answer)
        if not user_norm:
            return False
        if "," in correct_norm:
            correct_set = {_normalize_text(ans) for ans in correct_norm.split(",") if _normalize_text(ans)}
            user_set = {_normalize_text(ans) for ans in user_norm.split(",") if _normalize_text(ans)}
            return bool(user_set) and user_set == correct_set
        return user_norm == correct_norm


class BooleanGrader(BaseGrader):
    """Xử lý True/False/Not Given và Yes/No/Not Given"""
    MAP = {
        "t": "true", "f": "false", "ng": "not given",
        "y": "yes", "n": "no",
    }

    def _run_logic(self, user_answer: Any, correct_norm: str) -> bool:
        user_norm = _strip_trailing_punct(_normalize_text(user_answer))
        correct_clean = _strip_trailing_punct(correct_norm)
        user_mapped = self.MAP.get(user_norm, user_norm)
        correct_mapped = self.MAP.get(correct_clean, correct_clean)
        return user_mapped == correct_mapped


class CompletionGrader(BaseGrader):
    """Xử lý Short Answer và các loại điền từ (hỗ trợ nhiều đáp án & bảo vệ ngày/phân số/đơn vị)."""
    def _run_logic(self, user_answer: Any, correct_norm: str) -> bool:
        user_norm = _normalize_text(user_answer)
        if not user_norm:
            return False
        user_stripped = _strip_trailing_punct(user_norm)

        acceptable_answers = _split_completion_alternatives(correct_norm)
        for ans in acceptable_answers:
            if user_norm == ans or user_stripped == _strip_trailing_punct(ans):
                return True
        return False


class ExactMatchGrader(BaseGrader):
    """Mặc định (Matching): So khớp chuẩn hóa và hỗ trợ đáp án thay thế qua dấu |."""
    def _run_logic(self, user_answer: Any, correct_norm: str) -> bool:
        user_norm = _strip_trailing_punct(_normalize_text(user_answer))
        if not user_norm:
            return False
        acceptable = [_strip_trailing_punct(p.strip()) for p in correct_norm.split("|") if p.strip()]
        return user_norm in acceptable


mcq_grader = MultipleChoiceGrader()
bool_grader = BooleanGrader()
completion_grader = CompletionGrader()
exact_grader = ExactMatchGrader()

GRADER_MAPPING = {
    QuestionType.MULTIPLE_CHOICE: mcq_grader,

    QuestionType.TRUE_FALSE_NOT_GIVEN: bool_grader,
    QuestionType.YES_NO_NOT_GIVEN: bool_grader,

    QuestionType.SHORT_ANSWER: completion_grader,
    QuestionType.SENTENCE_COMPLETION: completion_grader,
    QuestionType.SUMMARY_COMPLETION: completion_grader,
    QuestionType.NOTE_COMPLETION: completion_grader,
    QuestionType.DIAGRAM_LABELING: completion_grader,

    QuestionType.MATCHING_HEADINGS: exact_grader,
    QuestionType.MATCHING_INFORMATION: exact_grader,
    QuestionType.MATCHING_FEATURES: exact_grader,
}


def get_grader(q_type: QuestionType):
    return GRADER_MAPPING.get(q_type, exact_grader)
