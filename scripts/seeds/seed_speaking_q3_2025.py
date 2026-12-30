"""
Ingest & Mix Script for:
"D:\\Work\\Lotus\\Offline\\BỘ ĐỀ DỰ ĐOÁN SỚM IELTS SPEAKING QUÝ III - 2025.pdf"

Workflow:
  1. Parse native PDF text via PyMuPDF (Part 1: pages 6-14, Part 2+3: pages 16-39).
  2. Clean known source PDF typos/duplicates/punctuation & validate exact counts:
       - 38 Part 1 topics, 206 unique Part 1 questions
       - 6 Part 2/3 categories (Person, Object, Event, Activity, Place, Others)
       - 33 Part 2 cue cards (4 bullets each), 192 Part 3 questions
  3. Write parsed snapshot to scripts/data/speaking_q3_2025.json.
  4. Insert 431 canonical, non-duplicated QuestionBank rows with structured JSONB dict tags
     (compatible with SpeakingRandomService & TestService JSONB containment filters).
  5. Assemble 40 diverse published practice tests with 100% coverage of all 38 Part 1 topics
     and all 33 Part 2 cue cards:
       - 10 Full Speaking Tests (Part 1 + 2 + 3)         [TestType.IELTS_FULL, 15 min]
       -  8 Only Part 1 Practice Sets                    [TestType.PRACTICE,    6 min]
       -  6 Part 1 + Part 2 Combo Sets                   [TestType.PRACTICE,   10 min]
       -  6 Part 2 + Part 3 Deep-Dive Sets               [TestType.PRACTICE,   10 min]
       -  6 Only Part 2 Cue Card Sets (3 cards / set)    [TestType.PRACTICE,   12 min]
       -  4 Only Part 3 Discussion Sets                  [TestType.PRACTICE,    8 min]

Usage:
  python scripts/seeds/seed_speaking_q3_2025.py --dry-run
  python scripts/seeds/seed_speaking_q3_2025.py
  python scripts/seeds/seed_speaking_q3_2025.py --force --seed 202503
"""
from __future__ import annotations

import argparse
import json
import random
import re
import sys
from collections import defaultdict
from dataclasses import asdict, dataclass, field
from decimal import Decimal
from pathlib import Path
from typing import Dict, List, Optional, Tuple
from uuid import UUID

import pymupdf

ROOT_DIR = Path(__file__).resolve().parents[2]
if str(ROOT_DIR) not in sys.path:
    sys.path.insert(0, str(ROOT_DIR))

if hasattr(sys.stdout, "reconfigure"):
    sys.stdout.reconfigure(encoding="utf-8")
if hasattr(sys.stderr, "reconfigure"):
    sys.stderr.reconfigure(encoding="utf-8")

DEFAULT_PDF_PATH = (
    r"D:\Work\Lotus\Offline\BỘ ĐỀ DỰ ĐOÁN SỚM IELTS SPEAKING QUÝ III - 2025.pdf"
)
SNAPSHOT_PATH = ROOT_DIR / "scripts" / "data" / "speaking_q3_2025.json"

TITLE_PREFIX = "IELTS Speaking Q3/2025 - "
BATCH_TAG = "speaking_q3_2025"
TAG_SOURCE = "ielts_speaking_q3_2025"
META_SOURCE = "BỘ ĐỀ DỰ ĐOÁN SỚM IELTS SPEAKING QUÝ III - 2025"

EXPECTED_CATEGORIES = ["Person", "Object", "Event", "Activity", "Place", "Others"]
EXPECTED_CATEGORY_COUNTS = {
    "Person": 7,
    "Object": 5,
    "Event": 4,
    "Activity": 7,
    "Place": 5,
    "Others": 5,
}
EXPECTED_PART1_TOPICS = 38
EXPECTED_PART1_QUESTIONS = 206
EXPECTED_PART2_CARDS = 33
EXPECTED_PART3_QUESTIONS = 192

# 0-indexed page ranges in PyMuPDF (1-indexed: Part 1 = 6..14, Part 2+3 = 16..39)
PART1_PAGE_RANGE = range(5, 14)
PART23_PAGE_RANGE = range(15, 39)

# Exact source-PDF typo fixes for Part 1
PART1_TYPO_FIXES = {
    "is wearing that's popular in your country?": "Is wearing hats popular in your country?",
}


@dataclass
class Part1Topic:
    topic_number: int
    topic_name: str
    questions: List[str] = field(default_factory=list)


@dataclass
class CueCard:
    category: str
    card_number: int
    title: str
    bullets: List[str] = field(default_factory=list)
    part3_questions: List[str] = field(default_factory=list)

    @property
    def formatted_text(self) -> str:
        bullet_lines = "\n".join(f"- {b}" for b in self.bullets)
        return f"{self.title}\n\nYou should say:\n{bullet_lines}"


@dataclass
class ParsedDataset:
    source_pdf: str
    part1_topics: List[Part1Topic]
    cue_cards: List[CueCard]


def normalize_text(text: str) -> str:
    """Normalize smart quotes, dashes, and whitespace."""
    replacements = {
        "\u2018": "'",
        "\u2019": "'",
        "\u201c": '"',
        "\u201d": '"',
        "\u2013": "-",
        "\u2014": "-",
        "\u00a0": " ",
        "\r": "",
    }
    for src, dst in replacements.items():
        text = text.replace(src, dst)
    text = re.sub(r"[ \t]+", " ", text)
    return text.strip()


def extract_clean_lines(page: pymupdf.Page) -> List[str]:
    """Extract non-empty lines from a page, stripping the standalone page number header."""
    raw_lines = page.get_text("text").splitlines()
    lines = [normalize_text(line) for line in raw_lines]
    lines = [line for line in lines if line]
    if lines and re.fullmatch(r"\d{1,3}", lines[0]):
        lines = lines[1:]
    if lines and re.fullmatch(r"\d{1,3}", lines[-1]):
        lines = lines[:-1]
    return lines


def _clean_part1_question(q: str) -> str:
    q = normalize_text(q)
    key = q.lower()
    if key in PART1_TYPO_FIXES:
        return PART1_TYPO_FIXES[key]
    return q


def _ensure_question_mark(q: str) -> str:
    q = normalize_text(q)
    if q and not q.endswith("?"):
        q = q.rstrip(".") + "?"
    return q


def parse_part1(doc: pymupdf.Document) -> List[Part1Topic]:
    lines: List[str] = []
    for p_idx in PART1_PAGE_RANGE:
        lines.extend(extract_clean_lines(doc[p_idx]))

    topics: List[Part1Topic] = []
    current_topic: Optional[Part1Topic] = None
    current_q: Optional[str] = None
    seen_in_topic: set[str] = set()

    def flush_question() -> None:
        nonlocal current_q
        if current_topic is not None and current_q:
            cleaned = _clean_part1_question(current_q)
            dedup_key = re.sub(r"\s+", " ", cleaned.lower()).strip()
            if dedup_key not in seen_in_topic:
                seen_in_topic.add(dedup_key)
                current_topic.questions.append(cleaned)
        current_q = None

    for line in lines:
        if re.fullmatch(r"PART\s*1\s*:?", line, flags=re.IGNORECASE):
            continue

        topic_match = re.match(r"^(\d{1,2})\.\s*(.+)$", line)
        if topic_match:
            num = int(topic_match.group(1))
            if num == len(topics) + 1:
                flush_question()
                topic_name = normalize_text(topic_match.group(2))
                current_topic = Part1Topic(topic_number=num, topic_name=topic_name)
                topics.append(current_topic)
                seen_in_topic = set()
                continue

        if line.startswith("•"):
            flush_question()
            current_q = normalize_text(line.lstrip("•").strip())
            continue

        if current_q is not None:
            current_q = f"{current_q} {line}".strip()
        elif line == "•":
            flush_question()
            current_q = ""
        else:
            raise ValueError(f"Unexpected stray line in Part 1 parser: {line!r}")

    flush_question()
    return topics


def parse_part2_and_3(doc: pymupdf.Document) -> List[CueCard]:
    # Split pages 16-39 into category blocks based on "TOPIC X: CATEGORY"
    categories_lines: Dict[str, List[str]] = {}
    current_category: Optional[str] = None

    for p_idx in PART23_PAGE_RANGE:
        page_lines = extract_clean_lines(doc[p_idx])
        joined = "\n".join(page_lines)
        cat_match = re.fullmatch(
            r"TOPIC\s+\d+\s*:\s*\n?\s*(PERSON|OBJECT|EVENT|ACTIVITY|PLACE|OTHERS)",
            joined.strip(),
            flags=re.IGNORECASE,
        )
        if cat_match:
            current_category = cat_match.group(1).title()
            categories_lines.setdefault(current_category, [])
            continue
        if current_category is None:
            raise ValueError(
                f"Encountered content on PDF page {p_idx + 1} before any TOPIC header."
            )
        categories_lines[current_category].extend(page_lines)

    all_cards: List[CueCard] = []

    for category in EXPECTED_CATEGORIES:
        lines = categories_lines.get(category)
        if not lines:
            raise ValueError(f"Missing category section in PDF: {category}")

        cat_cards: List[CueCard] = []
        current_card: Optional[CueCard] = None
        state = "idle"  # idle | title | bullets | part3
        current_bullet: Optional[str] = None
        current_p3: Optional[str] = None
        expected_card_num = 1
        expected_p3_num = 1

        def flush_bullet() -> None:
            nonlocal current_bullet
            if current_card is not None and current_bullet:
                current_card.bullets.append(normalize_text(current_bullet))
            current_bullet = None

        def flush_p3() -> None:
            nonlocal current_p3
            if current_card is not None and current_p3:
                current_card.part3_questions.append(_ensure_question_mark(current_p3))
            current_p3 = None

        def flush_card() -> None:
            nonlocal current_card
            flush_bullet()
            flush_p3()
            if current_card is not None:
                current_card.title = normalize_text(current_card.title)
                cat_cards.append(current_card)
            current_card = None

        for line in lines:
            # Check for new Cue Card header (always starts with "<n>. Describe ...")
            card_match = re.match(r"^(\d{1,2})\.\s*(Describe\b.+)$", line, flags=re.IGNORECASE)
            if card_match and int(card_match.group(1)) == expected_card_num:
                flush_card()
                current_card = CueCard(
                    category=category,
                    card_number=expected_card_num,
                    title=normalize_text(card_match.group(2)),
                )
                expected_card_num += 1
                expected_p3_num = 1
                state = "title"
                continue

            if state == "title":
                if re.fullmatch(r"You should say\s*:?", line, flags=re.IGNORECASE):
                    state = "bullets"
                    continue
                if current_card is not None:
                    current_card.title = f"{current_card.title} {line}".strip()
                continue

            if state == "bullets":
                if re.match(r"^Part\s*3\b.*:$", line, flags=re.IGNORECASE):
                    flush_bullet()
                    state = "part3"
                    continue
                if line == "•":
                    flush_bullet()
                    current_bullet = ""
                    continue
                if line.startswith("•"):
                    flush_bullet()
                    current_bullet = normalize_text(line.lstrip("•").strip())
                    continue
                if current_bullet is not None:
                    current_bullet = f"{current_bullet} {line}".strip()
                else:
                    raise ValueError(
                        f"Unexpected line while parsing bullets in {category} "
                        f"card #{expected_card_num - 1}: {line!r}"
                    )
                continue

            if state == "part3":
                p3_match = re.match(r"^(\d{1,2})\.\s*(.+)$", line)
                if p3_match and int(p3_match.group(1)) == expected_p3_num:
                    flush_p3()
                    current_p3 = normalize_text(p3_match.group(2))
                    expected_p3_num += 1
                    continue
                if current_p3 is not None:
                    current_p3 = f"{current_p3} {line}".strip()
                else:
                    raise ValueError(
                        f"Unexpected line while parsing Part 3 in {category} "
                        f"card #{expected_card_num - 1}: {line!r}"
                    )
                continue

            raise ValueError(
                f"Unexpected line in idle state for category {category}: {line!r}"
            )

        flush_card()
        all_cards.extend(cat_cards)

    return all_cards


def validate_dataset(dataset: ParsedDataset) -> None:
    if len(dataset.part1_topics) != EXPECTED_PART1_TOPICS:
        raise AssertionError(
            f"Expected {EXPECTED_PART1_TOPICS} Part 1 topics, got {len(dataset.part1_topics)}"
        )

    total_p1_qs = sum(len(t.questions) for t in dataset.part1_topics)
    if total_p1_qs != EXPECTED_PART1_QUESTIONS:
        details = [(t.topic_number, t.topic_name, len(t.questions)) for t in dataset.part1_topics]
        raise AssertionError(
            f"Expected {EXPECTED_PART1_QUESTIONS} unique Part 1 questions, got {total_p1_qs}.\n"
            f"Breakdown: {details}"
        )

    for t in dataset.part1_topics:
        if not t.questions:
            raise AssertionError(f"Part 1 topic {t.topic_number} ({t.topic_name}) has 0 questions")
        seen = set()
        for q in t.questions:
            k = q.lower()
            if k in seen:
                raise AssertionError(f"Duplicate Part 1 Q in topic {t.topic_name}: {q}")
            seen.add(k)

    if len(dataset.cue_cards) != EXPECTED_PART2_CARDS:
        raise AssertionError(
            f"Expected {EXPECTED_PART2_CARDS} Part 2 cue cards, got {len(dataset.cue_cards)}"
        )

    counts_by_cat: Dict[str, int] = defaultdict(int)
    total_p3_qs = 0
    for c in dataset.cue_cards:
        counts_by_cat[c.category] += 1
        if len(c.bullets) != 4:
            raise AssertionError(
                f"Cue card ({c.category} #{c.card_number}) '{c.title}' has "
                f"{len(c.bullets)} bullets (expected 4): {c.bullets}"
            )
        if not (5 <= len(c.part3_questions) <= 6):
            raise AssertionError(
                f"Cue card ({c.category} #{c.card_number}) '{c.title}' has "
                f"{len(c.part3_questions)} Part 3 questions (expected 5-6)"
            )
        for pq in c.part3_questions:
            if not pq.endswith("?"):
                raise AssertionError(f"Part 3 question does not end with '?': {pq!r}")
        total_p3_qs += len(c.part3_questions)

    for cat, expected in EXPECTED_CATEGORY_COUNTS.items():
        if counts_by_cat[cat] != expected:
            raise AssertionError(
                f"Category {cat}: expected {expected} cards, got {counts_by_cat[cat]}"
            )

    if total_p3_qs != EXPECTED_PART3_QUESTIONS:
        raise AssertionError(
            f"Expected {EXPECTED_PART3_QUESTIONS} Part 3 questions, got {total_p3_qs}"
        )


def parse_pdf(pdf_path: Path) -> ParsedDataset:
    if not pdf_path.exists():
        raise FileNotFoundError(f"PDF not found: {pdf_path}")
    doc = pymupdf.open(str(pdf_path))
    try:
        p1_topics = parse_part1(doc)
        cue_cards = parse_part2_and_3(doc)
    finally:
        doc.close()

    dataset = ParsedDataset(
        source_pdf=str(pdf_path),
        part1_topics=p1_topics,
        cue_cards=cue_cards,
    )
    validate_dataset(dataset)
    return dataset


def save_snapshot(dataset: ParsedDataset, path: Path) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    payload = {
        "source_pdf": dataset.source_pdf,
        "summary": {
            "part1_topics": len(dataset.part1_topics),
            "part1_questions": sum(len(t.questions) for t in dataset.part1_topics),
            "part2_cue_cards": len(dataset.cue_cards),
            "part3_questions": sum(len(c.part3_questions) for c in dataset.cue_cards),
            "categories": {
                cat: sum(1 for c in dataset.cue_cards if c.category == cat)
                for cat in EXPECTED_CATEGORIES
            },
        },
        "part1_topics": [asdict(t) for t in dataset.part1_topics],
        "cue_cards": [
            {
                **asdict(c),
                "formatted_text": c.formatted_text,
            }
            for c in dataset.cue_cards
        ],
    }
    path.write_text(json.dumps(payload, ensure_ascii=False, indent=2), encoding="utf-8")


# ---------------------------------------------------------------------------
# Mixing / Test Assembly Plan (pure in-memory, validated before DB writes)
# ---------------------------------------------------------------------------

def _short_cue_label(title: str, max_len: int = 44) -> str:
    clean = re.sub(r"^Describe\s+", "", title, flags=re.IGNORECASE).strip()
    clean = clean.rstrip(".")
    if len(clean) <= max_len:
        return clean
    return clean[: max_len - 3].rstrip() + "..."


def _stratified_card_order(cards: List[CueCard], rng: random.Random) -> List[int]:
    """Return card indices interleaved round-robin across shuffled categories."""
    by_cat: Dict[str, List[int]] = defaultdict(list)
    for idx, card in enumerate(cards):
        by_cat[card.category].append(idx)

    cats = list(EXPECTED_CATEGORIES)
    rng.shuffle(cats)
    for cat in cats:
        rng.shuffle(by_cat[cat])

    ordered: List[int] = []
    max_len = max(len(v) for v in by_cat.values())
    for row in range(max_len):
        for cat in cats:
            if row < len(by_cat[cat]):
                ordered.append(by_cat[cat][row])
    return ordered


def _pick_p1_questions_for_topics(
    topic_indices: List[int],
    p1_topics: List[Part1Topic],
    target_total: int,
    rng: random.Random,
) -> List[Tuple[int, List[int]]]:
    """
    Distribute target_total questions evenly across the given topics without exceeding
    any topic's available question count. Returns list of (topic_idx, [q_local_indices]).
    """
    pools: Dict[int, List[int]] = {}
    selected: Dict[int, List[int]] = {}
    for ti in topic_indices:
        q_idxs = list(range(len(p1_topics[ti].questions)))
        rng.shuffle(q_idxs)
        pools[ti] = q_idxs
        selected[ti] = []

    picked = 0
    # Round-robin pick until target_total reached
    while picked < target_total:
        progressed = False
        for ti in topic_indices:
            if picked >= target_total:
                break
            if pools[ti]:
                selected[ti].append(pools[ti].pop(0))
                picked += 1
                progressed = True
        if not progressed:
            break

    if picked != target_total:
        raise AssertionError(
            f"Could not pick {target_total} Part 1 questions from topics {topic_indices} (got {picked})"
        )

    return [(ti, selected[ti]) for ti in topic_indices]


@dataclass
class PlannedGroup:
    name: str
    question_type: str
    instructions: str
    items: List[Tuple[str, Decimal]]  # (canonical_key, points)


@dataclass
class PlannedPart:
    name: str
    instructions: str
    groups: List[PlannedGroup]


@dataclass
class PlannedTest:
    title: str
    description: str
    instructions: str
    test_type: str  # "ielts_full" | "practice"
    time_limit_minutes: int
    parts: List[PlannedPart]
    format_label: str


def build_test_plan(dataset: ParsedDataset, seed: int) -> Tuple[List[PlannedTest], dict]:
    """
    Build 40 diverse Speaking practice tests referencing canonical question keys:
      - Part 1 key: ("p1", topic_idx, q_local_idx) -> "p1:{topic_idx}:{q_local_idx}"
      - Part 2 key: ("p2", card_idx)               -> "p2:{card_idx}"
      - Part 3 key: ("p3", card_idx, p3_local_idx) -> "p3:{card_idx}:{p3_local_idx}"
    """
    rng = random.Random(seed)
    p1_topics = dataset.part1_topics
    cards = dataset.cue_cards

    card_order = _stratified_card_order(cards, rng)
    assert len(card_order) == 33

    full_cards = card_order[0:10]       # 10 cards
    p12_cards = card_order[10:16]       # 6 cards
    p23_cards = card_order[16:22]       # 6 cards
    remaining_cards = card_order[22:33] # 11 cards

    # Prepare Part 1 topic queue that cycles smoothly without excessive repeats
    p1_usage = [0] * len(p1_topics)

    def draw_p1_topics(count: int) -> List[int]:
        candidates = list(range(len(p1_topics)))
        rng.shuffle(candidates)
        # Prefer topics with at least 3 questions for 2-topic combos, and lowest usage count
        candidates.sort(key=lambda i: (p1_usage[i], 0 if len(p1_topics[i].questions) >= 3 else 1))
        chosen = candidates[:count]
        for i in chosen:
            p1_usage[i] += 1
        return chosen

    tests: List[PlannedTest] = []
    covered_p1_topics: set[int] = set()
    covered_cards: set[int] = set()

    # ------------------------------------------------------------------
    # 1. 10 Full Speaking Tests (Part 1 + Part 2 + Part 3)
    # ------------------------------------------------------------------
    for i, c_idx in enumerate(full_cards, start=1):
        card = cards[c_idx]
        covered_cards.add(c_idx)
        t_idxs = draw_p1_topics(2)
        covered_p1_topics.update(t_idxs)
        p1_picks = _pick_p1_questions_for_topics(t_idxs, p1_topics, 6, rng)
        topic_names = [p1_topics[ti].topic_name for ti in t_idxs]

        p3_idxs = list(range(len(card.part3_questions)))
        rng.shuffle(p3_idxs)
        p3_chosen = sorted(p3_idxs[:4])

        p1_groups = [
            PlannedGroup(
                name=f"Topic: {p1_topics[ti].topic_name}",
                question_type="speaking_part_1",
                instructions=f"Answer the interviewer's questions about {p1_topics[ti].topic_name}.",
                items=[(f"p1:{ti}:{qi}", Decimal("0.50")) for qi in q_list],
            )
            for ti, q_list in p1_picks
        ]
        p2_group = PlannedGroup(
            name="Part 2 Cue Card",
            question_type="speaking_part_2",
            instructions="Read the cue card carefully. Take 1 minute to prepare notes, then speak for 1-2 minutes.",
            items=[(f"p2:{c_idx}", Decimal("3.00"))],
        )
        p3_group = PlannedGroup(
            name=f"Discussion: {card.category}",
            question_type="speaking_part_3",
            instructions="Develop extended answers with reasons and concrete examples.",
            items=[(f"p3:{c_idx}:{pi}", Decimal("0.75")) for pi in p3_chosen],
        )

        tests.append(
            PlannedTest(
                title=f"{TITLE_PREFIX}Full Test #{i:02d} ({card.category})",
                description=(
                    f"Đề thi thử IELTS Speaking đầy đủ 3 phần (Dự đoán Quý III/2025). "
                    f"Part 1: {', '.join(topic_names)} | Part 2 & 3 ({card.category}): {card.title}."
                ),
                instructions=(
                    "Hoàn thành đầy đủ 3 phần thi Nói chuẩn IELTS: "
                    "Part 1 (6 câu phỏng vấn), Part 2 (Cue Card: 1 phút chuẩn bị, 2 phút nói), "
                    "Part 3 (4 câu thảo luận chuyên sâu)."
                ),
                test_type="ielts_full",
                time_limit_minutes=15,
                format_label="full_1_2_3",
                parts=[
                    PlannedPart(
                        name="Part 1: Introduction & Interview",
                        instructions=(
                            f"Topics: {', '.join(topic_names)}. "
                            "Answer each question naturally in 2-3 sentences."
                        ),
                        groups=p1_groups,
                    ),
                    PlannedPart(
                        name=f"Part 2: Cue Card — {card.category}",
                        instructions="You have 1 minute to prepare and up to 2 minutes to speak on the topic card.",
                        groups=[p2_group],
                    ),
                    PlannedPart(
                        name="Part 3: Two-way Discussion",
                        instructions="Discuss broader ideas connected to the Part 2 topic (4-5 minutes).",
                        groups=[p3_group],
                    ),
                ],
            )
        )

    # ------------------------------------------------------------------
    # 2. 8 Only Part 1 Practice Sets (100% coverage of all 38 topics)
    # ------------------------------------------------------------------
    all_topic_idxs = list(range(len(p1_topics)))
    rng.shuffle(all_topic_idxs)
    # Partition 38 topics across 8 sets: 6 sets of 5, 2 sets of 4
    set_sizes = [5, 5, 5, 5, 5, 5, 4, 4]
    assert sum(set_sizes) == len(all_topic_idxs)
    cursor = 0
    for i, sz in enumerate(set_sizes, start=1):
        t_idxs = all_topic_idxs[cursor : cursor + sz]
        cursor += sz
        covered_p1_topics.update(t_idxs)
        p1_picks = _pick_p1_questions_for_topics(t_idxs, p1_topics, 12, rng)
        topic_names = [p1_topics[ti].topic_name for ti in t_idxs]
        preview = ", ".join(topic_names[:3]) + ("..." if len(topic_names) > 3 else "")
        title = f"{TITLE_PREFIX}Only Part 1 #{i:02d} ({preview})"
        if len(title) > 120:
            title = title[:116].rstrip() + "...)"

        p1_groups = [
            PlannedGroup(
                name=f"Topic: {p1_topics[ti].topic_name}",
                question_type="speaking_part_1",
                instructions=f"Answer the Part 1 questions about {p1_topics[ti].topic_name}.",
                items=[(f"p1:{ti}:{qi}", Decimal("0.75")) for qi in q_list],
            )
            for ti, q_list in p1_picks
        ]

        tests.append(
            PlannedTest(
                title=title,
                description=(
                    f"Bộ đề luyện tập chuyên sâu IELTS Speaking Part 1 (Dự đoán Quý III/2025). "
                    f"Gồm {len(topic_names)} chủ đề: {', '.join(topic_names)}."
                ),
                instructions="Trả lời nhanh, tự nhiên mỗi câu Part 1 trong khoảng 2-4 câu ngắn (15-30 giây/câu).",
                test_type="practice",
                time_limit_minutes=6,
                format_label="only_part_1",
                parts=[
                    PlannedPart(
                        name="Part 1: Introduction & Interview",
                        instructions=f"Topics: {', '.join(topic_names)}.",
                        groups=p1_groups,
                    )
                ],
            )
        )

    # ------------------------------------------------------------------
    # 3. 6 Part 1 + Part 2 Combo Sets
    # ------------------------------------------------------------------
    for i, c_idx in enumerate(p12_cards, start=1):
        card = cards[c_idx]
        covered_cards.add(c_idx)
        t_idxs = draw_p1_topics(2)
        covered_p1_topics.update(t_idxs)
        p1_picks = _pick_p1_questions_for_topics(t_idxs, p1_topics, 6, rng)
        topic_names = [p1_topics[ti].topic_name for ti in t_idxs]

        p1_groups = [
            PlannedGroup(
                name=f"Topic: {p1_topics[ti].topic_name}",
                question_type="speaking_part_1",
                instructions=f"Answer the questions about {p1_topics[ti].topic_name}.",
                items=[(f"p1:{ti}:{qi}", Decimal("0.75")) for qi in q_list],
            )
            for ti, q_list in p1_picks
        ]
        p2_group = PlannedGroup(
            name="Part 2 Cue Card",
            question_type="speaking_part_2",
            instructions="Prepare notes for 1 minute and speak for 1-2 minutes.",
            items=[(f"p2:{c_idx}", Decimal("4.50"))],
        )

        tests.append(
            PlannedTest(
                title=f"{TITLE_PREFIX}Part 1 + 2 #{i:02d} ({card.category})",
                description=(
                    f"Bộ đề kết hợp IELTS Speaking Part 1 + Part 2 (Dự đoán Quý III/2025). "
                    f"Part 1: {', '.join(topic_names)} | Part 2 ({card.category}): {card.title}."
                ),
                instructions="Khởi động với 6 câu hỏi Part 1, sau đó chuyển sang phần độc thoại Cue Card Part 2.",
                test_type="practice",
                time_limit_minutes=10,
                format_label="part_1_2",
                parts=[
                    PlannedPart(
                        name="Part 1: Introduction & Interview",
                        instructions=f"Topics: {', '.join(topic_names)}.",
                        groups=p1_groups,
                    ),
                    PlannedPart(
                        name=f"Part 2: Cue Card — {card.category}",
                        instructions="You have 1 minute to prepare and up to 2 minutes to speak.",
                        groups=[p2_group],
                    ),
                ],
            )
        )

    # ------------------------------------------------------------------
    # 4. 6 Part 2 + Part 3 Deep-Dive Sets
    # ------------------------------------------------------------------
    for i, c_idx in enumerate(p23_cards, start=1):
        card = cards[c_idx]
        covered_cards.add(c_idx)
        p3_idxs = list(range(len(card.part3_questions)))
        rng.shuffle(p3_idxs)
        p3_chosen = sorted(p3_idxs[:5])

        tests.append(
            PlannedTest(
                title=f"{TITLE_PREFIX}Part 2 + 3 #{i:02d} ({card.category})",
                description=(
                    f"Bộ đề luyện sâu mạch Cue Card IELTS Speaking Part 2 + Part 3 (Dự đoán Quý III/2025). "
                    f"Chủ đề ({card.category}): {card.title}."
                ),
                instructions="Thực hành Cue Card Part 2 (1 phút chuẩn bị, 2 phút nói), sau đó trả lời 5 câu thảo luận Part 3 cùng chủ đề.",
                test_type="practice",
                time_limit_minutes=10,
                format_label="part_2_3",
                parts=[
                    PlannedPart(
                        name=f"Part 2: Cue Card — {card.category}",
                        instructions="You have 1 minute to prepare and up to 2 minutes to speak.",
                        groups=[
                            PlannedGroup(
                                name="Part 2 Cue Card",
                                question_type="speaking_part_2",
                                instructions="Cover all bullet points on the cue card clearly.",
                                items=[(f"p2:{c_idx}", Decimal("4.50"))],
                            )
                        ],
                    ),
                    PlannedPart(
                        name="Part 3: Two-way Discussion",
                        instructions="Answer the follow-up discussion questions connected to the Part 2 topic.",
                        groups=[
                            PlannedGroup(
                                name=f"Discussion: {card.category}",
                                question_type="speaking_part_3",
                                instructions="Give well-developed opinions supported by reasons and examples.",
                                items=[(f"p3:{c_idx}:{pi}", Decimal("0.90")) for pi in p3_chosen],
                            )
                        ],
                    ),
                ],
            )
        )

    # ------------------------------------------------------------------
    # 5. 6 Only Part 2 Cue Card Sets (3 cards per set = 18 slots)
    #    Includes all 11 remaining unused cards + 7 shuffled extras
    # ------------------------------------------------------------------
    extras_pool = list(card_order[0:22])
    rng.shuffle(extras_pool)
    part2_slots = list(remaining_cards) + extras_pool[:7]
    assert len(part2_slots) == 18

    # Assign 18 cards into 6 sets of 3 distinct cards with category variety
    part2_sets: List[List[int]] = [[] for _ in range(6)]
    rng.shuffle(part2_slots)
    # Greedy placement preferring sets without the same card or same category
    for c_idx in part2_slots:
        cat = cards[c_idx].category
        candidates = [s for s in part2_sets if len(s) < 3 and c_idx not in s]
        candidates.sort(key=lambda s: (sum(1 for x in s if cards[x].category == cat), len(s)))
        candidates[0].append(c_idx)

    for i, card_group in enumerate(part2_sets, start=1):
        covered_cards.update(card_group)
        cats_label = " / ".join(cards[ci].category for ci in card_group)
        card_titles_desc = "; ".join(f"({cards[ci].category}) {cards[ci].title}" for ci in card_group)
        parts = []
        for k, ci in enumerate(card_group, start=1):
            c = cards[ci]
            parts.append(
                PlannedPart(
                    name=f"Part 2 — Card {k}: {_short_cue_label(c.title)}",
                    instructions="You have 1 minute to prepare notes and up to 2 minutes to speak.",
                    groups=[
                        PlannedGroup(
                            name=f"Cue Card {k} ({c.category})",
                            question_type="speaking_part_2",
                            instructions="Read the cue card carefully, prepare notes for 1 minute, then speak for 1-2 minutes.",
                            items=[(f"p2:{ci}", Decimal("3.00"))],
                        )
                    ],
                )
            )

        tests.append(
            PlannedTest(
                title=f"{TITLE_PREFIX}Only Part 2 #{i:02d} ({cats_label})",
                description=(
                    f"Bộ đề luyện tập 3 Cue Card IELTS Speaking Part 2 (Dự đoán Quý III/2025). "
                    f"Gồm: {card_titles_desc}."
                ),
                instructions="Mỗi tab là 1 Cue Card độc lập với đồng hồ chuẩn bị 1 phút và khung ghi chú riêng.",
                test_type="practice",
                time_limit_minutes=12,
                format_label="only_part_2",
                parts=parts,
            )
        )

    # ------------------------------------------------------------------
    # 6. 4 Only Part 3 Discussion Sets (6 Qs per set, 2 thematic groups of 3)
    # ------------------------------------------------------------------
    priority_p3_cards = list(p12_cards) + list(remaining_cards)  # 17 cards not in Full/P2+3
    rng.shuffle(priority_p3_cards)
    # Select 8 distinct cards so each of 4 sets gets 2 distinct card themes (3 Qs each = 6 Qs)
    selected_p3_cards = priority_p3_cards[:8]

    for i in range(4):
        c_a_idx = selected_p3_cards[i * 2]
        c_b_idx = selected_p3_cards[i * 2 + 1]
        c_a = cards[c_a_idx]
        c_b = cards[c_b_idx]

        qa_idxs = list(range(len(c_a.part3_questions)))
        qb_idxs = list(range(len(c_b.part3_questions)))
        rng.shuffle(qa_idxs)
        rng.shuffle(qb_idxs)
        qa_chosen = sorted(qa_idxs[:3])
        qb_chosen = sorted(qb_idxs[:3])

        theme_label = f"{c_a.category} & {c_b.category}" if c_a.category != c_b.category else c_a.category
        tests.append(
            PlannedTest(
                title=f"{TITLE_PREFIX}Only Part 3 #{i + 1:02d} ({theme_label})",
                description=(
                    f"Bộ đề luyện thảo luận chuyên sâu IELTS Speaking Part 3 (Dự đoán Quý III/2025). "
                    f"Xoay quanh 2 chủ đề: {_short_cue_label(c_a.title)} ({c_a.category}) & "
                    f"{_short_cue_label(c_b.title)} ({c_b.category})."
                ),
                instructions="Trả lời phân tích sâu theo hướng xã hội/khái quát (30-60 giây/câu), kèm lập luận và ví dụ.",
                test_type="practice",
                time_limit_minutes=8,
                format_label="only_part_3",
                parts=[
                    PlannedPart(
                        name="Part 3: Two-way Discussion",
                        instructions="Discuss the broader questions in depth with reasoned arguments.",
                        groups=[
                            PlannedGroup(
                                name=f"Theme 1 ({c_a.category}): {_short_cue_label(c_a.title)}",
                                question_type="speaking_part_3",
                                instructions="Answer each discussion question thoroughly.",
                                items=[(f"p3:{c_a_idx}:{pi}", Decimal("1.50")) for pi in qa_chosen],
                            ),
                            PlannedGroup(
                                name=f"Theme 2 ({c_b.category}): {_short_cue_label(c_b.title)}",
                                question_type="speaking_part_3",
                                instructions="Answer each discussion question thoroughly.",
                                items=[(f"p3:{c_b_idx}:{pi}", Decimal("1.50")) for pi in qb_chosen],
                            ),
                        ],
                    )
                ],
            )
        )

    # ------------------------------------------------------------------
    # Validate plan invariants
    # ------------------------------------------------------------------
    if len(tests) != 40:
        raise AssertionError(f"Expected 40 planned tests, got {len(tests)}")
    if len(covered_p1_topics) != len(p1_topics):
        raise AssertionError(
            f"Part 1 topic coverage incomplete: {len(covered_p1_topics)}/{len(p1_topics)}"
        )
    if len(covered_cards) != len(cards):
        raise AssertionError(
            f"Part 2 cue card coverage incomplete: {len(covered_cards)}/{len(cards)}"
        )

    seen_titles = set()
    format_counts: Dict[str, int] = defaultdict(int)
    for t in tests:
        if t.title in seen_titles:
            raise AssertionError(f"Duplicate test title: {t.title}")
        seen_titles.add(t.title)
        format_counts[t.format_label] += 1

        q_keys = set()
        total_pts = Decimal("0.00")
        for p in t.parts:
            for g in p.groups:
                for key, pts in g.items:
                    if key in q_keys:
                        raise AssertionError(f"Duplicate question {key} inside test '{t.title}'")
                    q_keys.add(key)
                    total_pts += pts
        if total_pts != Decimal("9.00"):
            raise AssertionError(f"Test '{t.title}' total_points={total_pts} != 9.00")

    stats = {
        "total_tests": len(tests),
        "format_counts": dict(format_counts),
        "covered_p1_topics": len(covered_p1_topics),
        "covered_cue_cards": len(covered_cards),
    }
    return tests, stats


# ---------------------------------------------------------------------------
# Database Persistence
# ---------------------------------------------------------------------------

def _resolve_admin_id(db) -> UUID:
    from app.models.user import User, UserRole

    admin = db.query(User).filter(User.email == "admin@tungtung.edu.vn").first()
    if admin:
        return admin.id
    admin = (
        db.query(User)
        .filter(User.role.in_([UserRole.CENTER_ADMIN, UserRole.SYSTEM_ADMIN]))
        .first()
    )
    if admin:
        return admin.id
    fallback = db.query(User).first()
    if not fallback:
        raise RuntimeError("No user found in users table to assign as created_by.")
    return fallback.id


def cleanup_previous_seed(db) -> Tuple[int, int, int]:
    """
    Safely delete previous Q3/2025 Speaking tests & unreferenced QuestionBank rows.
    Never hard-deletes tests with TestAttempt rows or questions referenced elsewhere.
    Returns (deleted_tests, skipped_tests_with_attempts, deleted_questions).
    """
    from app.models.test import (
        QuestionBank,
        QuestionGroup,
        Test,
        TestAttempt,
        TestQuestion,
        TestResponse,
        TestSection,
        TestSectionPart,
    )

    old_tests = db.query(Test).filter(Test.title.like(f"{TITLE_PREFIX}%")).all()
    deleted_tests = 0
    skipped_tests = 0

    for t in old_tests:
        attempt_count = db.query(TestAttempt).filter(TestAttempt.test_id == t.id).count()
        if attempt_count > 0:
            print(
                f"[SKIP] Test '{t.title}' has {attempt_count} attempt(s); preserving history."
            )
            skipped_tests += 1
            continue

        db.query(TestQuestion).filter(TestQuestion.test_id == t.id).delete(synchronize_session=False)
        sec_ids = [s.id for s in db.query(TestSection.id).filter(TestSection.test_id == t.id).all()]
        if sec_ids:
            part_ids = [
                p.id
                for p in db.query(TestSectionPart.id)
                .filter(TestSectionPart.test_section_id.in_(sec_ids))
                .all()
            ]
            if part_ids:
                db.query(QuestionGroup).filter(QuestionGroup.part_id.in_(part_ids)).delete(
                    synchronize_session=False
                )
                db.query(TestSectionPart).filter(TestSectionPart.id.in_(part_ids)).delete(
                    synchronize_session=False
                )
            db.query(TestSection).filter(TestSection.id.in_(sec_ids)).delete(
                synchronize_session=False
            )
        db.delete(t)
        deleted_tests += 1

    db.flush()

    batch_questions = (
        db.query(QuestionBank)
        .filter(QuestionBank.extra_metadata["batch_tag"].astext == BATCH_TAG)
        .all()
    )
    deleted_questions = 0
    for qb in batch_questions:
        in_test = db.query(TestQuestion).filter(TestQuestion.question_id == qb.id).count()
        in_resp = db.query(TestResponse).filter(TestResponse.question_id == qb.id).count()
        if in_test == 0 and in_resp == 0:
            db.delete(qb)
            deleted_questions += 1

    db.commit()
    return deleted_tests, skipped_tests, deleted_questions


def load_snapshot(path: Path) -> ParsedDataset:
    raw = json.loads(path.read_text(encoding="utf-8"))
    p1 = [Part1Topic(**t) for t in raw["part1_topics"]]
    p2 = [
        CueCard(
            category=c["category"],
            card_number=c["card_number"],
            title=c["title"],
            bullets=c["bullets"],
            part3_questions=c["part3_questions"],
        )
        for c in raw["cue_cards"]
    ]
    dataset = ParsedDataset(source_pdf=raw.get("source_pdf", str(path)), part1_topics=p1, cue_cards=p2)
    validate_dataset(dataset)
    return dataset


def seed_database(
    dataset: ParsedDataset,
    planned_tests: List[PlannedTest],
    force: bool,
    bank_only: bool = False,
) -> None:
    from sqlalchemy import func
    from app.core.database import SessionLocal
    from app.models.test import (
        ContentScope,
        ContentStatus,
        DifficultyLevel,
        QuestionBank,
        QuestionGroup,
        QuestionType,
        SkillArea,
        Test,
        TestQuestion,
        TestSection,
        TestSectionPart,
        TestStatus,
        TestType,
    )

    db = SessionLocal()
    try:
        existing_tests = db.query(Test).filter(Test.title.like(f"{TITLE_PREFIX}%")).count()
        existing_qbs = (
            db.query(QuestionBank)
            .filter(QuestionBank.extra_metadata["batch_tag"].astext == BATCH_TAG)
            .count()
        )

        if (existing_tests > 0 or existing_qbs > 0) and not force:
            if bank_only and existing_qbs > 0:
                print(
                    f"[INFO] Found existing Q3/2025 Speaking bank ({existing_qbs} questions). "
                    "Skipping (bank-only idempotent)."
                )
                return
            print(
                f"[INFO] Found existing Q3/2025 Speaking seed ({existing_tests} tests, "
                f"{existing_qbs} questions). Run with --force to replace safely."
            )
            return

        if force and (existing_tests > 0 or existing_qbs > 0):
            del_t, skip_t, del_q = cleanup_previous_seed(db)
            print(
                f"[FORCE] Cleaned up {del_t} old tests (skipped {skip_t} with attempts) "
                f"and {del_q} unreferenced questions."
            )
            if skip_t > 0:
                print(
                    "[WARN] Some existing tests were preserved due to student attempts. "
                    "Skipping re-seed of colliding titles to avoid duplicates."
                )

        existing_title_set = {
            row[0]
            for row in db.query(Test.title).filter(Test.title.like(f"{TITLE_PREFIX}%")).all()
        }

        admin_id = _resolve_admin_id(db)
        print(f"[*] Using admin created_by={admin_id}")

        # ------------------------------------------------------------------
        # Step A: Upsert canonical QuestionBank records (431 unique rows)
        # ------------------------------------------------------------------
        key_to_qb_id: Dict[str, UUID] = {}

        # Load any existing batch questions (in case some were kept due to attempts)
        existing_batch_qbs = (
            db.query(QuestionBank)
            .filter(QuestionBank.extra_metadata["batch_tag"].astext == BATCH_TAG)
            .all()
        )
        existing_by_key: Dict[str, UUID] = {}
        for qb in existing_batch_qbs:
            meta = qb.extra_metadata or {}
            ck = meta.get("canonical_key")
            if ck:
                existing_by_key[ck] = qb.id

        inserted_qbs = 0

        def ensure_qb(
            canonical_key: str,
            title: str,
            question_text: str,
            q_type: QuestionType,
            difficulty: DifficultyLevel,
            points: Decimal,
            tags: dict,
            extra_metadata: dict,
        ) -> UUID:
            nonlocal inserted_qbs
            if canonical_key in existing_by_key:
                key_to_qb_id[canonical_key] = existing_by_key[canonical_key]
                return existing_by_key[canonical_key]
            qb = QuestionBank(
                title=title[:255],
                question_text=question_text,
                question_type=q_type,
                skill_area=SkillArea.SPEAKING,
                difficulty_level=difficulty,
                points=points,
                tags=tags,
                status=ContentStatus.ACTIVE,
                extra_metadata={**extra_metadata, "canonical_key": canonical_key},
                created_by=admin_id,
            )
            db.add(qb)
            db.flush()
            key_to_qb_id[canonical_key] = qb.id
            inserted_qbs += 1
            return qb.id

        # Part 1 canonical questions (206)
        for ti, topic in enumerate(dataset.part1_topics):
            for qi, q_text in enumerate(topic.questions, start=1):
                ck = f"p1:{ti}:{qi - 1}"
                ensure_qb(
                    canonical_key=ck,
                    title=f"Speaking Part 1 - {topic.topic_name} #{qi}",
                    question_text=q_text,
                    q_type=QuestionType.SPEAKING_PART_1,
                    difficulty=DifficultyLevel.EASY,
                    points=Decimal("1.00"),
                    tags={
                        "topic": topic.topic_name,
                        "part": "part_1",
                        "source": TAG_SOURCE,
                    },
                    extra_metadata={
                        "batch_tag": BATCH_TAG,
                        "source": META_SOURCE,
                        "topic": topic.topic_name,
                        "topic_number": topic.topic_number,
                    },
                )

        # Part 2 & Part 3 canonical questions (33 + 192) with parent_question_id links
        for ci, card in enumerate(dataset.cue_cards):
            p2_id = ensure_qb(
                canonical_key=f"p2:{ci}",
                title=f"Speaking Part 2 ({card.category}) - {card.title}",
                question_text=card.formatted_text,
                q_type=QuestionType.SPEAKING_PART_2,
                difficulty=DifficultyLevel.MEDIUM,
                points=Decimal("3.00"),
                tags={
                    "topic": card.category,
                    "part": "part_2",
                    "source": TAG_SOURCE,
                },
                extra_metadata={
                    "batch_tag": BATCH_TAG,
                    "source": META_SOURCE,
                    "category": card.category,
                    "cue_card_title": card.title,
                },
            )
            short_cue = _short_cue_label(card.title, max_len=60)
            for pi, p3_text in enumerate(card.part3_questions, start=1):
                p3_id = ensure_qb(
                    canonical_key=f"p3:{ci}:{pi - 1}",
                    title=f"Speaking Part 3 ({card.category}) - {short_cue} #{pi}",
                    question_text=p3_text,
                    q_type=QuestionType.SPEAKING_PART_3,
                    difficulty=DifficultyLevel.HARD,
                    points=Decimal("1.00"),
                    tags={
                        "topic": card.category,
                        "part": "part_3",
                        "source": TAG_SOURCE,
                    },
                    extra_metadata={
                        "batch_tag": BATCH_TAG,
                        "source": META_SOURCE,
                        "category": card.category,
                        "cue_card_title": card.title,
                    },
                )
                db.query(QuestionBank).filter(QuestionBank.id == p3_id).update(
                    {"parent_question_id": p2_id, "content_scope": ContentScope.IELTS},
                    synchronize_session=False,
                )

        print(
            f"[*] Canonical QuestionBank ready: {inserted_qbs} inserted, "
            f"{len(key_to_qb_id)} total tracked."
        )

        if bank_only:
            db.commit()
            print(f"[SUCCESS] Bank-only mode: ensured {len(key_to_qb_id)} canonical Speaking questions (0 static tests created).")
            return

        # ------------------------------------------------------------------
        # Step B: Insert 40 diverse Published Practice Tests
        # ------------------------------------------------------------------
        qtype_map = {
            "speaking_part_1": QuestionType.SPEAKING_PART_1,
            "speaking_part_2": QuestionType.SPEAKING_PART_2,
            "speaking_part_3": QuestionType.SPEAKING_PART_3,
        }
        ttype_map = {
            "ielts_full": TestType.IELTS_FULL,
            "practice": TestType.PRACTICE,
        }

        created_tests = 0
        for p_test in planned_tests:
            if p_test.title in existing_title_set:
                print(f"[SKIP] Existing preserved test: {p_test.title}")
                continue

            total_pts = sum(
                pts
                for p in p_test.parts
                for g in p.groups
                for _, pts in g.items
            )

            test = Test(
                title=p_test.title[:255],
                description=p_test.description,
                instructions=p_test.instructions,
                total_points=total_pts,
                time_limit_minutes=p_test.time_limit_minutes,
                passing_score=Decimal("60.00"),
                max_attempts=999,
                status=TestStatus.PUBLISHED,
                ai_grading_enabled=True,
                show_results_immediately=True,
                class_id=None,
                course_id=None,
                created_by=admin_id,
                test_type=ttype_map[p_test.test_type],
            )
            db.add(test)
            db.flush()

            sec = TestSection(
                test_id=test.id,
                name="Speaking Section",
                skill_area=SkillArea.SPEAKING,
                order_number=1,
                time_limit_minutes=p_test.time_limit_minutes,
                instructions=p_test.instructions,
                created_by=admin_id,
            )
            db.add(sec)
            db.flush()

            global_order = 0
            for part_order, p_part in enumerate(p_test.parts, start=1):
                part_q_count = sum(len(g.items) for g in p_part.groups)
                part = TestSectionPart(
                    test_section_id=sec.id,
                    name=p_part.name[:255],
                    order_number=part_order,
                    instructions=p_part.instructions,
                    min_questions=part_q_count,
                    max_questions=part_q_count,
                    created_by=admin_id,
                )
                db.add(part)
                db.flush()

                for grp_order, p_grp in enumerate(p_part.groups, start=1):
                    grp = QuestionGroup(
                        part_id=part.id,
                        name=p_grp.name[:255],
                        instructions=p_grp.instructions,
                        order_number=grp_order,
                        question_type=qtype_map[p_grp.question_type],
                        created_by=admin_id,
                    )
                    db.add(grp)
                    db.flush()

                    for local_order, (ck, pts) in enumerate(p_grp.items, start=1):
                        global_order += 1
                        tq = TestQuestion(
                            test_id=test.id,
                            question_id=key_to_qb_id[ck],
                            group_id=grp.id,
                            order_number=global_order,
                            group_order_number=local_order,
                            points=pts,
                            required=True,
                            created_by=admin_id,
                        )
                        db.add(tq)

            created_tests += 1

        db.flush()

        # ------------------------------------------------------------------
        # Step C: Update accurate usage_count on canonical batch questions
        # ------------------------------------------------------------------
        qb_ids = list(key_to_qb_id.values())
        usage_rows = (
            db.query(TestQuestion.question_id, func.count(func.distinct(TestQuestion.test_id)))
            .filter(TestQuestion.question_id.in_(qb_ids))
            .group_by(TestQuestion.question_id)
            .all()
        )
        usage_map = {qid: int(cnt) for qid, cnt in usage_rows}
        for qid in qb_ids:
            db.query(QuestionBank).filter(QuestionBank.id == qid).update(
                {"usage_count": usage_map.get(qid, 0)},
                synchronize_session=False,
            )

        db.commit()
        print(
            f"[SUCCESS] Seeded {created_tests} published Speaking practice tests "
            f"referencing {len(qb_ids)} canonical questions."
        )
    except Exception:
        db.rollback()
        raise
    finally:
        db.close()


def print_summary(dataset: ParsedDataset, planned_tests: List[PlannedTest], stats: dict) -> None:
    print("\n================ PARSE & MIX SUMMARY ================")
    print(f"Part 1 topics:     {len(dataset.part1_topics)}")
    print(f"Part 1 questions:  {sum(len(t.questions) for t in dataset.part1_topics)}")
    print(f"Part 2 cue cards:  {len(dataset.cue_cards)}")
    print(f"Part 3 questions:  {sum(len(c.part3_questions) for c in dataset.cue_cards)}")
    print("Categories:")
    for cat in EXPECTED_CATEGORIES:
        cnt = sum(1 for c in dataset.cue_cards if c.category == cat)
        print(f"  - {cat}: {cnt} cue cards")
    print(f"\nPlanned tests:     {stats['total_tests']}")
    for fmt, cnt in stats["format_counts"].items():
        print(f"  - {fmt}: {cnt}")
    print(f"Topic coverage:    {stats['covered_p1_topics']}/{len(dataset.part1_topics)}")
    print(f"Cue card coverage: {stats['covered_cue_cards']}/{len(dataset.cue_cards)}")
    print("\nSample test titles:")
    for t in planned_tests[:12]:
        print(f"  [{t.format_label}] {t.title}")
    print("  ...")
    for t in planned_tests[-6:]:
        print(f"  [{t.format_label}] {t.title}")
    print("=====================================================\n")


def main() -> None:
    parser = argparse.ArgumentParser(description="Ingest IELTS Speaking Q3/2025 PDF into DB.")
    parser.add_argument("--pdf", default=DEFAULT_PDF_PATH, help="Path to source PDF file.")
    parser.add_argument(
        "--from-snapshot",
        default=None,
        help="Load parsed questions directly from JSON snapshot (no PDF required, ideal for VPS).",
    )
    parser.add_argument(
        "--bank-only",
        action="store_true",
        help="Insert canonical QuestionBank rows only (do not create static tests).",
    )
    parser.add_argument("--seed", type=int, default=202503, help="RNG seed for deterministic mixing.")
    parser.add_argument("--dry-run", action="store_true", help="Parse and plan without writing to DB.")
    parser.add_argument(
        "--force",
        action="store_true",
        help="Safely remove existing Q3/2025 Speaking seed (preserving any attempted tests) and re-seed.",
    )
    args = parser.parse_args()

    if args.from_snapshot:
        snap_path = Path(args.from_snapshot)
        print(f"[*] Loading snapshot: {snap_path}")
        dataset = load_snapshot(snap_path)
    else:
        pdf_path = Path(args.pdf)
        print(f"[*] Parsing PDF: {pdf_path}")
        dataset = parse_pdf(pdf_path)
        save_snapshot(dataset, SNAPSHOT_PATH)
        print(f"[*] Saved parsed snapshot to: {SNAPSHOT_PATH}")

    planned_tests, stats = build_test_plan(dataset, seed=args.seed)
    print_summary(dataset, planned_tests, stats)

    if args.dry_run:
        print("[DRY-RUN] Validation passed. No database changes made.")
        return

    seed_database(dataset, planned_tests, force=args.force, bank_only=args.bank_only)


if __name__ == "__main__":
    main()
