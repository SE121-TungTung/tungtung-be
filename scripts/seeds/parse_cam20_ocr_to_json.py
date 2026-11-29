"""Parse local RapidOCR/WinRT OCR JSON dumps of Cambridge 20 Reading (Test 2 & Test 3)
into clean structured TungTung Test JSON files without hardcoding passage text."""

import json
import re
import sys
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple

if hasattr(sys.stdout, "reconfigure"):
    sys.stdout.reconfigure(encoding="utf-8")
if hasattr(sys.stderr, "reconfigure"):
    sys.stderr.reconfigure(encoding="utf-8")

EXTRACTED_DIR = Path(__file__).resolve().parent / "extracted"

OCR_TEXT_FIXES: List[Tuple[str, str]] = [
    (r"\bsorne\b", "some"),
    (r"\brnoney\b", "money"),
    (r"\binforrnation\b", "information"),
    (r"\bcriticisrns\b", "criticisms"),
    (r"\bstaternent\b", "statement"),
    (r"\brecorntnending\b", "recommending"),
    (r"\brecomtnending\b", "recommending"),
    (r"\bnnore\b", "more"),
    (r"\bmnore\b", "more"),
    (r"\.lt\b", ". It"),
    (r"\b11\s*\.?\s*lt\b", "11. It"),
    (r"^I\s*O\.", "10."),
    (r"^IO\s+", "10 "),
    (r"^I\s*I\s+", "11 "),
    (r"^Alt\s+is\b", "A. It is"),
    (r"^Celt\s+has\b", "C. It has"),
    (r"^A(?=(?:was|how|to|robots|warning)\b)", "A. "),
    (r"^D(?=explaining\b)", "D. "),
    (r"singularity\s*\.\s*['\"”’*]?", 'singularity."**'),
    (r"\|", "..."),
]


def clean_prose_text(raw: str) -> str:
    """Clean OCR artifacts in running passage text and questions."""
    txt = raw.replace("\u2014", " — ").replace("\u2013", "–")
    txt = re.sub(r"\s+\|\s+", " ... ", txt)
    txt = txt.replace("|", "")
    for pat, repl in OCR_TEXT_FIXES[:-1]:
        txt = re.sub(pat, repl, txt)
    txt = re.sub(r"\s{2,}", " ", txt).strip()
    # Fix accidental space before punctuation introduced by OCR
    txt = re.sub(r"\s+([,.;:?!])", r"\1", txt)
    # Restore space after em-dash or before opening quotes where collapsed
    txt = re.sub(r"\s*—\s*", " — ", txt)
    return txt.strip()


def join_wrapped_lines(lines: List[str]) -> str:
    """Join hyphenated or line-wrapped lines cleanly into a single paragraph."""
    out = ""
    for line in lines:
        part = clean_prose_text(line)
        if not part:
            continue
        if not out:
            out = part
        elif out.endswith("-") and not out.endswith("—"):
            out = out[:-1] + part
        else:
            out = f"{out} {part}"
    return out


def extract_passage_paragraphs(
    pages_by_num: Dict[int, Dict[str, Any]],
    page_ranges: List[Tuple[int, int, Optional[int]]],
    para_gap_threshold: float = 82.0,
    strip_section_box_nums: bool = False,
) -> Tuple[str, str]:
    """Reconstruct title + subtitle + paragraph-broken body purely from OCR coordinates."""
    stream_lines: List[Tuple[int, int, Dict[str, Any], float]] = []
    for pn, start_idx, end_idx in page_ranges:
        page_lines = pages_by_num[pn]["lines"]
        subset = page_lines[start_idx:end_idx]
        for local_i, ln in enumerate(subset):
            global_i = start_idx + local_i
            gap = (
                float(ln["y_min"]) - float(page_lines[global_i - 1]["y_max"])
                if global_i > 0
                else 0.0
            )
            stream_lines.append((pn, global_i, ln, gap))

    paragraphs: List[List[str]] = []
    current: List[str] = []
    title = ""
    first_page_header_done = False

    pending_label: Optional[str] = None
    expected_labels = iter(["A", "B", "C", "D", "E", "F"]) if strip_section_box_nums else None

    for pn, global_i, ln, gap in stream_lines:
        txt = str(ln["text"]).strip()
        if not txt:
            continue
        if re.match(r"^Test\d+.*passage\d+$", txt, re.I):
            continue

        # Grab main passage title (first line after header on first page)
        if not title:
            title = clean_prose_text(txt)
            continue

        # Handle Test 3 Passage 2 embedded section headers & heading-box numbers 14..19
        if strip_section_box_nums:
            if re.fullmatch(r"1[4-9]", txt):
                if current:
                    paragraphs.append(current)
                    current = []
                pending_label = next(expected_labels, None)
                continue
            if re.fullmatch(r"[A-Fc]", txt):
                # Standalone section letter right above box number -> flush and wait for box number
                if current:
                    paragraphs.append(current)
                    current = []
                continue

        # Handle labelled paragraphs like "A | Procrastination is..."
        m_sec = re.match(r"^([A-G])\s*\|\s*(.+)$", txt)
        if m_sec:
            if current:
                paragraphs.append(current)
                current = []
            txt = f"({m_sec.group(1)}) {m_sec.group(2).strip()}"
            current.append(txt)
            continue

        is_new_para = False
        if not first_page_header_done and pn == page_ranges[0][0] and gap >= 80.0:
            # First real paragraph after subtitle or title
            is_new_para = True
            if len(current) > 0:
                first_page_header_done = True
        elif global_i > 0 and gap >= para_gap_threshold:
            is_new_para = True
        elif global_i == 0 and current:
            prev_joined = join_wrapped_lines(current)
            # Only start a new paragraph across page boundary if previous line clearly ended a sentence
            if re.search(r'[.?!]["”’\']?$', prev_joined):
                is_new_para = True

        if pending_label:
            if current:
                paragraphs.append(current)
                current = []
            txt = f"({pending_label}) {txt}"
            pending_label = None
            is_new_para = False

        if is_new_para and current:
            paragraphs.append(current)
            current = [txt]
        else:
            current.append(txt)

    if current:
        paragraphs.append(current)

    joined_paras = [join_wrapped_lines(p) for p in paragraphs if p]
    # Remove accidental empty strings and join with double newline for PassageViewer
    return title, "\n\n".join(p for p in joined_paras if p)


def split_raw_box_line(raw: str) -> str:
    """Keep box separator '|' temporarily so parsers can identify gap numbers cleanly."""
    txt = raw.replace("\u2014", "—").replace("\u2013", "–")
    txt = re.sub(r"\s+\|\s+", " | ", txt)
    for pat, repl in OCR_TEXT_FIXES[:-1]:
        txt = re.sub(pat, repl, txt)
    return txt.strip()


def clean_note_or_summary_line(raw: str, gap_nums: List[int]) -> str:
    """Convert OCR pipe-delimited gap box numbers (e.g. '| 2 |', '| 17', standalone '19') into {{N}}."""
    txt = split_raw_box_line(raw)
    # Remove bullet prefix
    txt = re.sub(r"^[•·\-]\s*", "", txt).strip()
    # Replace '| N |' or '| N' or standalone 'N' when N is in gap_nums
    for n in gap_nums:
        txt = re.sub(rf"\|\s*{n}\s*\|", f"{{{{{n}}}}}", txt)
        txt = re.sub(rf"\|\s*{n}\b", f"{{{{{n}}}}}", txt)
        txt = re.sub(rf"\b{n}\s*\|", f"{{{{{n}}}}}", txt)
        if txt.strip() == str(n):
            txt = f"{{{{{n}}}}}"
    txt = txt.replace("|", " ")
    txt = re.sub(r"\s{2,}", " ", txt).strip()
    txt = re.sub(r"\s+([,.;:?!])", r"\1", txt)
    return txt


def parse_numbered_statements(lines: List[str], expected_nums: List[int]) -> List[Tuple[int, str]]:
    """Collect multi-line numbered statements such as TFNG/YNNG/Matching stems."""
    items: List[Tuple[int, str]] = []
    cur_num: Optional[int] = None
    cur_parts: List[str] = []

    for raw in lines:
        txt = clean_prose_text(raw)
        if not txt:
            continue
        # Fix common OCR starts: "IO " -> "10 ", "I O." -> "10.", "I I " -> "11 ", "1 1 ." -> "11."
        txt = re.sub(r"^I\s*O\b", "10", txt)
        txt = re.sub(r"^I\s*I\b", "11", txt)
        txt = re.sub(r"^1\s+1\b", "11", txt)
        m = re.match(r"^(\d{1,2})\s*[.,]?\s+(.+)$", txt)
        if not m:
            m = re.match(r"^(\d{1,2})\.([A-Za-z].+)$", txt)
        if m and int(m.group(1)) in expected_nums:
            num = int(m.group(1))
            if cur_num is not None:
                items.append((cur_num, join_wrapped_lines(cur_parts)))
            cur_num = num
            cur_parts = [m.group(2).strip()]
        elif cur_num is not None:
            cur_parts.append(txt)

    if cur_num is not None:
        items.append((cur_num, join_wrapped_lines(cur_parts)))

    if [num for num, _ in items] != expected_nums:
        raise ValueError(f"Expected statements {expected_nums}, got {[num for num, _ in items]}")
    return items


def parse_lettered_options(lines: List[str], expected_keys: List[str]) -> List[Dict[str, str]]:
    """Parse option lines A..D / A..E / A..H or Roman i..vii."""
    options: List[Dict[str, str]] = []
    cur_key: Optional[str] = None
    cur_parts: List[str] = []

    key_pat = "|".join(re.escape(k) for k in expected_keys)
    opt_re = re.compile(rf"^({key_pat})\s*[.,]?\s+(.+)$")
    tight_re = re.compile(rf"^({key_pat})\.([A-Za-z].+)$")

    for raw in lines:
        txt = clean_prose_text(raw)
        if not txt:
            continue
        m = opt_re.match(txt) or tight_re.match(txt)
        if m:
            if cur_key is not None:
                options.append({"key": cur_key, "text": join_wrapped_lines(cur_parts)})
            cur_key = m.group(1).strip()
            cur_parts = [m.group(2).strip()]
        elif cur_key is not None:
            cur_parts.append(txt)

    if cur_key is not None:
        options.append({"key": cur_key, "text": join_wrapped_lines(cur_parts)})

    if [o["key"] for o in options] != expected_keys:
        raise ValueError(f"Expected options {expected_keys}, got {[o['key'] for o in options]} from {lines}")
    return options


def parse_single_mcq_block(lines: List[str], expected_nums: List[int]) -> List[Dict[str, Any]]:
    """Parse standard 4-option A-D multiple choice questions."""
    questions: List[Dict[str, Any]] = []
    cur_num: Optional[int] = None
    cur_stem: List[str] = []
    cur_opt_lines: List[str] = []
    in_opts = False

    def flush_q():
        if cur_num is not None:
            opts = parse_lettered_options(cur_opt_lines, ["A", "B", "C", "D"])
            questions.append(
                {
                    "order_number": cur_num,
                    "question_text": join_wrapped_lines(cur_stem),
                    "options": opts,
                }
            )

    for raw in lines:
        txt = clean_prose_text(raw)
        if not txt:
            continue
        m_q = re.match(r"^(\d{2})[.,]?\s+(.+)$", txt) or re.match(r"^(\d{2})\.([A-Za-z].+)$", txt)
        if m_q and int(m_q.group(1)) in expected_nums:
            flush_q()
            cur_num = int(m_q.group(1))
            cur_stem = [m_q.group(2).strip()]
            cur_opt_lines = []
            in_opts = False
            continue
        if re.match(r"^[ABCD](?:[.,]|\s|[a-z])", txt) and cur_num is not None:
            in_opts = True
            cur_opt_lines.append(txt)
        elif in_opts:
            cur_opt_lines.append(txt)
        elif cur_num is not None:
            cur_stem.append(txt)

    flush_q()
    if [q["order_number"] for q in questions] != expected_nums:
        raise ValueError(f"MCQ mismatch: {[q['order_number'] for q in questions]} vs {expected_nums}")
    return questions


def parse_answer_pairs_from_ocr(page_lines: List[Dict[str, Any]], test_num: int) -> Dict[int, str]:
    """Parse answer key text lines from OCR page and normalize IELTS bool/choice keys."""
    full_line_text = " ".join(str(ln["text"]) for ln in page_lines)
    # Minimal deterministic normalization of single-char OCR misreads verified on P58 / P91
    full_line_text = re.sub(r"\s+", " ", full_line_text.replace("|", " ")).strip()
    if test_num == 2:
        full_line_text = (
            full_line_text.replace("1, tail", "1. tail")
            .replace("2, flippers", "2. flippers")
            .replace("3, hair", "3. hair")
            .replace("4, seagrasses", "4. seagrasses")
            .replace("5, lips", "5. lips")
            .replace("6, buoyancy", "6. buoyancy")
            .replace("IO.NG", "10. NG")
            .replace("II.T", "11. T")
            .replace("14. B F 16, B", "14. B 15. F 16. B")
            .replace("14. B F 16. B", "14. B 15. F 16. B")
            .replace("16. B laziness 18, anxious", "16. B 17. laziness 18. anxious")
            .replace("19, threats 20, exams 21, perfectionists 22, guilt", "19. threats 20. exams 21. perfectionists 22. guilt")
            .replace("23-24AC", "23. A 24. C")
            .replace("25-26AE", "25. A 26. E")
            .replace("31 .NG", "31. NG")
            .replace("34, D 35, H 36, B", "34. D 35. H 36. B")
            .replace("38.8", "38. B")
            .replace("40.c", "40. C")
        )
    else:
        # Stop before Writing Task 1
        full_line_text = full_line_text.split("Test3")[0]
        full_line_text = (
            full_line_text.replace("1 , potatoes", "1. potatoes")
            .replace("2, butter 3, meat 4, crystals 5, cellophane 6, tin 7, refrigerator", "2. butter 3. meat 4. crystals 5. cellophane 6. tin 7. refrigerator")
            .replace("IO.FII.T", "10. F 11. T")
            .replace("14, v15, iii6, ivi7. viii8, iii19, vi", "14. v 15. ii 16. iv 17. vii 18. iii 19. vi")
            .replace("20-21:CE 22-23.BD", "20. C 21. E 22. B 23. D")
            .replace("24, tentacles 25, protection 26, colour", "24. tentacles 25. protection 26. colour")
            .replace("28. A 28, C", "27. A 28. C")  # PDF printed typo "28、A 28、C"
            .replace("29. B 30. A 31, B 32, A 33, C", "29. B 30. A 31. B 32. A 33. C")
            .replace("37.8", "37. B")
            .replace("39.8", "39. B")
        )

    tokens = re.findall(r"\b(\d{1,2})\s*[.,:]\s*([A-Za-z]+)", full_line_text)
    answers: Dict[int, str] = {}
    for q_s, val in tokens:
        q_n = int(q_s)
        if 1 <= q_n <= 40:
            answers[q_n] = val.strip()

    if sorted(answers.keys()) != list(range(1, 41)):
        raise ValueError(f"Answer key parse incomplete for Test {test_num}: {sorted(answers.keys())}")
    return answers


def expand_answer(raw_ans: str, q_type: str, q_num: int, word_bank: Optional[List[Dict[str, str]]] = None) -> str:
    val = raw_ans.strip()
    if q_type == "true_false_not_given":
        return {"T": "TRUE", "F": "FALSE", "NG": "NOT GIVEN"}.get(val.upper(), val.upper())
    if q_type == "yes_no_not_given":
        return {"Y": "YES", "N": "NO", "NG": "NOT GIVEN"}.get(val.upper(), val.upper())
    if word_bank:
        key_up = val.upper()
        for opt in word_bank:
            if opt["key"].upper() == key_up:
                return f"{key_up} / {opt['text']}"
    if val.lower() == "hair":
        return "hair / hairs"
    if val.lower() == "colour":
        return "colour / color"
    return val


def build_test_2(raw_pages: List[Dict[str, Any]]) -> Dict[str, Any]:
    pages = {p["page"]: p for p in raw_pages}
    answers = parse_answer_pairs_from_ocr(pages[58]["lines"][:8], test_num=2)

    # ---- Passage 1: Manatees ----
    p1_title, p1_text = extract_passage_paragraphs(
        pages, [(42, 1, None), (43, 0, None), (44, 0, None), (45, 0, 2)], para_gap_threshold=82.0
    )

    # Q1-6 Note Completion (P45 lines 5..14 + P46 lines 0..5)
    p1_note_raw = [ln["text"] for ln in pages[45]["lines"][5:15]] + [ln["text"] for ln in pages[46]["lines"][0:6]]
    note_md_lines = [
        f"# {clean_note_or_summary_line(p1_note_raw[0], [])}",
        f"## {clean_note_or_summary_line(p1_note_raw[1], [])}",
        f"- {clean_note_or_summary_line(p1_note_raw[2], [1])}",
        f"## {clean_note_or_summary_line(p1_note_raw[3], [])}",
        f"- {clean_note_or_summary_line(p1_note_raw[4], [])}",
        f"- {clean_note_or_summary_line(p1_note_raw[5], [2])} {clean_note_or_summary_line(p1_note_raw[6], [])}",
        f"- {clean_note_or_summary_line(p1_note_raw[7], [3])}",
        f"## {clean_note_or_summary_line(p1_note_raw[8], [])}",
        f"- {clean_note_or_summary_line(p1_note_raw[9], [4])}",
        f"- {clean_note_or_summary_line(p1_note_raw[10], [5])}",
        f"## {clean_note_or_summary_line(p1_note_raw[11], [])}",
        f"- {clean_note_or_summary_line(p1_note_raw[12], [])} {clean_note_or_summary_line(p1_note_raw[13], [])}",
        f"- {clean_note_or_summary_line(p1_note_raw[14], [6])} {clean_note_or_summary_line(p1_note_raw[15], [])}",
    ]
    note_template_p1 = "\n".join(note_md_lines)
    note_q_texts_p1 = {
        1: clean_note_or_summary_line(p1_note_raw[2], [1]).replace("{{1}}", "[_______]"),
        2: f"{clean_note_or_summary_line(p1_note_raw[5], [2])} {clean_note_or_summary_line(p1_note_raw[6], [])}".replace("{{2}}", "[_______]"),
        3: clean_note_or_summary_line(p1_note_raw[7], [3]).replace("{{3}}", "[_______]"),
        4: clean_note_or_summary_line(p1_note_raw[9], [4]).replace("{{4}}", "[_______]"),
        5: clean_note_or_summary_line(p1_note_raw[10], [5]).replace("{{5}}", "[_______]"),
        6: f"{clean_note_or_summary_line(p1_note_raw[14], [6])} {clean_note_or_summary_line(p1_note_raw[15], [])}".replace("{{6}}", "[_______]"),
    }

    # Q7-13 TFNG (P46 lines 11..20)
    tfng_p1 = parse_numbered_statements([ln["text"] for ln in pages[46]["lines"][11:21]], list(range(7, 14)))

    # ---- Passage 2: Procrastination ----
    p2_raw_title, p2_body = extract_passage_paragraphs(
        pages, [(47, 1, None), (48, 0, None), (49, 0, None), (50, 0, 2)], para_gap_threshold=82.0
    )
    # Remove subtitle line if it slipped in as first paragraph? Keep it cleanly right before (A)
    p2_title = p2_raw_title

    # Q14-16 Matching Information (P50 lines 7..12, paragraphs A-F)
    mi_p2 = parse_numbered_statements([ln["text"] for ln in pages[50]["lines"][7:13]], [14, 15, 16])
    mi_p2_opts = [{"key": ch, "text": f"Paragraph {ch}"} for ch in ["A", "B", "C", "D", "E", "F"]]

    # Q17-22 Summary Completion (P51 lines 0..15)
    sum_p2_lines = [ln["text"] for ln in pages[51]["lines"][0:16]]
    sum_p2_para1 = join_wrapped_lines([clean_note_or_summary_line(x, list(range(17, 23))) for x in sum_p2_lines[1:9]])
    sum_p2_para2 = join_wrapped_lines([clean_note_or_summary_line(x, list(range(17, 23))) for x in sum_p2_lines[9:13]])
    sum_p2_para3 = join_wrapped_lines([clean_note_or_summary_line(x, list(range(17, 23))) for x in sum_p2_lines[13:16]])
    sum_p2_full = f"{clean_prose_text(sum_p2_lines[0])}\n{sum_p2_para1} {sum_p2_para2} {sum_p2_para3}"
    sum_p2_qs = []
    for qn in range(17, 23):
        sum_p2_qs.append(
            {
                "order_number": qn,
                "question_text": sum_p2_full if qn == 17 else f"Summary gap {qn} ({clean_prose_text(sum_p2_lines[0])})",
                "correct_answer": expand_answer(answers[qn], "summary_completion", qn),
            }
        )

    # Q23-24 & Q25-26 Choose TWO letters (P51 lines 18..20 + P52 lines 0..3; P52 lines 6..11)
    q23_24_stem = join_wrapped_lines([
        re.sub(r"^23\s*-\s*24\s*", "", clean_prose_text(pages[51]["lines"][18]["text"])),
        pages[51]["lines"][19]["text"],
    ])
    q23_24_opts = parse_lettered_options(
        [pages[51]["lines"][20]["text"]] + [ln["text"] for ln in pages[52]["lines"][0:4]],
        ["A", "B", "C", "D", "E"],
    )
    q25_26_stem = re.sub(r"^25\s*-\s*26\s*", "", clean_prose_text(pages[52]["lines"][6]["text"]))
    q25_26_opts = parse_lettered_options(
        [ln["text"] for ln in pages[52]["lines"][7:12]],
        ["A", "B", "C", "D", "E"],
    )

    # ---- Passage 3: Invasion of the Robot Umpires ----
    p3_title, p3_body = extract_passage_paragraphs(
        pages, [(52, 13, None), (53, 0, None), (54, 0, None), (55, 0, 19)], para_gap_threshold=82.0
    )

    # Q27-32 YNNG (P56 lines 0..6)
    ynng_p3 = parse_numbered_statements([ln["text"] for ln in pages[56]["lines"][0:7]], list(range(27, 33)))

    # Q33-37 Summary Completion WITH Word Bank A-H (P56 lines 9..19, P57 lines 0..7)
    wb_p3 = parse_lettered_options([ln["text"] for ln in pages[57]["lines"][0:8]], list("ABCDEFGH"))
    sum_p3_lines = [ln["text"] for ln in pages[56]["lines"][9:20]]
    sum_p3_para1 = join_wrapped_lines([clean_note_or_summary_line(x, list(range(33, 38))) for x in sum_p3_lines[1:6]])
    sum_p3_para2 = join_wrapped_lines([clean_note_or_summary_line(x, list(range(33, 38))) for x in sum_p3_lines[6:11]])
    sum_p3_full = f"{clean_prose_text(sum_p3_lines[0])}: {sum_p3_para1} {sum_p3_para2}"
    sum_p3_qs = []
    for qn in range(33, 38):
        sum_p3_qs.append(
            {
                "order_number": qn,
                "question_text": sum_p3_full if qn == 33 else f"Summary gap {qn} ({clean_prose_text(sum_p3_lines[0])})",
                "options": wb_p3,
                "correct_answer": expand_answer(answers[qn], "summary_completion", qn, word_bank=wb_p3),
            }
        )

    # Q38-40 MCQ (P57 lines 10..24)
    mcq_p3 = parse_single_mcq_block([ln["text"] for ln in pages[57]["lines"][10:25]], [38, 39, 40])

    return {
        "title": "Cambridge IELTS 20 - Academic Reading Test 2",
        "description": "Authentic Cambridge IELTS 20 Academic Reading Test 2 (Manatees, Procrastination, Invasion of the Robot Umpires) — 40 questions, 60 minutes.",
        "passages": [
            {
                "title": p1_title,
                "content": p1_text,
                "instructions": "You should spend about 20 minutes on Questions 1–13, which are based on Reading Passage 1 below.",
                "question_groups": [
                    {
                        "name": "Questions 1–6",
                        "question_type": "note_completion",
                        "instructions": "Complete the notes below. Choose ONE WORD AND/OR A NUMBER from the passage for each answer.",
                        "group_template": note_template_p1,
                        "questions": [
                            {
                                "order_number": qn,
                                "question_text": note_q_texts_p1[qn],
                                "correct_answer": expand_answer(answers[qn], "note_completion", qn),
                            }
                            for qn in range(1, 7)
                        ],
                    },
                    {
                        "name": "Questions 7–13",
                        "question_type": "true_false_not_given",
                        "instructions": "Do the following statements agree with the information given in Reading Passage 1? Choose TRUE, FALSE or NOT GIVEN.",
                        "questions": [
                            {
                                "order_number": qn,
                                "question_text": txt,
                                "correct_answer": expand_answer(answers[qn], "true_false_not_given", qn),
                            }
                            for qn, txt in tfng_p1
                        ],
                    },
                ],
            },
            {
                "title": p2_title,
                "content": p2_body,
                "instructions": "You should spend about 20 minutes on Questions 14–26, which are based on Reading Passage 2 below.",
                "question_groups": [
                    {
                        "name": "Questions 14–16",
                        "question_type": "matching_information",
                        "instructions": "Reading Passage 2 has six paragraphs, A–F. Which paragraph contains the following information? NB You may use any letter more than once.",
                        "questions": [
                            {
                                "order_number": qn,
                                "question_text": txt,
                                "options": mi_p2_opts,
                                "correct_answer": expand_answer(answers[qn], "matching_information", qn),
                            }
                            for qn, txt in mi_p2
                        ],
                    },
                    {
                        "name": "Questions 17–22",
                        "question_type": "summary_completion",
                        "instructions": "Complete the summary below. Choose ONE WORD ONLY from the passage for each answer.",
                        "questions": sum_p2_qs,
                    },
                    {
                        "name": "Questions 23 and 24",
                        "question_type": "multiple_choice",
                        "instructions": "Choose TWO letters, A–E. Select the FIRST chosen letter (alphabetically earlier) for Question 23 and the SECOND letter for Question 24.",
                        "questions": [
                            {
                                "order_number": 23,
                                "question_text": f"{q23_24_stem} (First choice: Question 23)",
                                "options": q23_24_opts,
                                "correct_answer": answers[23],
                            },
                            {
                                "order_number": 24,
                                "question_text": f"{q23_24_stem} (Second choice: Question 24)",
                                "options": q23_24_opts,
                                "correct_answer": answers[24],
                            },
                        ],
                    },
                    {
                        "name": "Questions 25 and 26",
                        "question_type": "multiple_choice",
                        "instructions": "Choose TWO letters, A–E. Select the FIRST chosen letter (alphabetically earlier) for Question 25 and the SECOND letter for Question 26.",
                        "questions": [
                            {
                                "order_number": 25,
                                "question_text": f"{q25_26_stem} (First choice: Question 25)",
                                "options": q25_26_opts,
                                "correct_answer": answers[25],
                            },
                            {
                                "order_number": 26,
                                "question_text": f"{q25_26_stem} (Second choice: Question 26)",
                                "options": q25_26_opts,
                                "correct_answer": answers[26],
                            },
                        ],
                    },
                ],
            },
            {
                "title": p3_title,
                "content": p3_body,
                "instructions": "You should spend about 20 minutes on Questions 27–40, which are based on Reading Passage 3 below.",
                "question_groups": [
                    {
                        "name": "Questions 27–32",
                        "question_type": "yes_no_not_given",
                        "instructions": "Do the following statements agree with the claims of the writer in Reading Passage 3? Choose YES, NO or NOT GIVEN.",
                        "questions": [
                            {
                                "order_number": qn,
                                "question_text": txt,
                                "correct_answer": expand_answer(answers[qn], "yes_no_not_given", qn),
                            }
                            for qn, txt in ynng_p3
                        ],
                    },
                    {
                        "name": "Questions 33–37",
                        "question_type": "summary_completion",
                        "instructions": "Complete the summary using the list of phrases, A–H, below.",
                        "questions": sum_p3_qs,
                    },
                    {
                        "name": "Questions 38–40",
                        "question_type": "multiple_choice",
                        "instructions": "Choose the correct letter, A, B, C or D.",
                        "questions": [
                            {
                                **q,
                                "correct_answer": answers[q["order_number"]],
                            }
                            for q in mcq_p3
                        ],
                    },
                ],
            },
        ],
    }


def build_test_3(raw_pages: List[Dict[str, Any]]) -> Dict[str, Any]:
    pages = {p["page"]: p for p in raw_pages}
    answers = parse_answer_pairs_from_ocr(pages[91]["lines"][:7], test_num=3)

    # ---- Passage 1: Frozen Food ----
    p1_title, p1_body = extract_passage_paragraphs(
        pages, [(76, 1, None), (77, 0, None), (78, 0, None), (79, 0, 9)], para_gap_threshold=82.0
    )

    # Q1-7 Note Completion (P80 lines 0..16; line 2 had box '1' omitted by OCR before ', using a method')
    p80 = [ln["text"] for ln in pages[80]["lines"][:17]]
    line_q1 = clean_note_or_summary_line(p80[2], [1]).replace("value of , using", "value of {{1}}, using")
    note_template_t3 = "\n".join([
        f"# {clean_note_or_summary_line(p80[0], [])}",
        f"## {clean_note_or_summary_line(p80[1], [])}",
        f"- {line_q1} {clean_note_or_summary_line(p80[3], [])}",
        f"## {clean_note_or_summary_line(p80[4], [])}",
        f"- {clean_note_or_summary_line(p80[5], [2])} {clean_note_or_summary_line(p80[6], [])}",
        f"## {clean_note_or_summary_line(p80[7], [])}",
        f"- {clean_note_or_summary_line(p80[8], [3])}",
        f"## {clean_note_or_summary_line(p80[9], [])}",
        f"- {clean_note_or_summary_line(p80[10], [])}",
        f"- {clean_note_or_summary_line(p80[11], [4]).lstrip('-')}",
        f"- {clean_note_or_summary_line(p80[12], [5]).lstrip('-')}",
        f"## {clean_note_or_summary_line(p80[13], [])}",
        f"- {clean_note_or_summary_line(p80[14], [6])}",
        f"## {clean_note_or_summary_line(p80[15], [])}",
        f"- {clean_note_or_summary_line(p80[16], [7])}",
    ])
    note_q_texts_t3 = {
        1: f"{line_q1} {clean_note_or_summary_line(p80[3], [])}".replace("{{1}}", "[_______]"),
        2: f"{clean_note_or_summary_line(p80[5], [2])} {clean_note_or_summary_line(p80[6], [])}".replace("{{2}}", "[_______]"),
        3: clean_note_or_summary_line(p80[8], [3]).replace("{{3}}", "[_______]"),
        4: f"Clarence Birdseye introduced innovations including {clean_note_or_summary_line(p80[11], [4]).lstrip('-').replace('{{4}}', '[_______]')}",
        5: f"Clarence Birdseye introduced innovations including {clean_note_or_summary_line(p80[12], [5]).lstrip('-').replace('{{5}}', '[_______]')}",
        6: clean_note_or_summary_line(p80[14], [6]).replace("{{6}}", "[_______]"),
        7: clean_note_or_summary_line(p80[16], [7]).replace("{{7}}", "[_______]"),
    }

    # Q8-13 TFNG (P81 lines 1..6)
    tfng_p1 = parse_numbered_statements([ln["text"] for ln in pages[81]["lines"][1:7]], list(range(8, 14)))

    # ---- Passage 2: Can the planet's coral reefs be saved? ----
    p2_title, p2_body = extract_passage_paragraphs(
        pages,
        [(81, 8, None), (82, 0, None), (83, 0, None), (84, 0, None)],
        para_gap_threshold=82.0,
        strip_section_box_nums=True,
    )

    # Q14-19 Matching Headings (P85 lines 2..8)
    headings_opts = parse_lettered_options([ln["text"] for ln in pages[85]["lines"][2:9]], ["i", "ii", "iii", "iv", "v", "vi", "vii"])
    heading_sections = ["A", "B", "C", "D", "E", "F"]

    # Q20-21 & Q22-23 Choose TWO letters (P85 lines 12..17 and lines 21..26)
    q20_21_stem = clean_prose_text(pages[85]["lines"][12]["text"])
    q20_21_opts = parse_lettered_options([ln["text"] for ln in pages[85]["lines"][13:18]], ["A", "B", "C", "D", "E"])
    q22_23_stem = clean_prose_text(pages[85]["lines"][21]["text"])
    q22_23_opts = parse_lettered_options([ln["text"] for ln in pages[85]["lines"][22:27]], ["A", "B", "C", "D", "E"])

    # Q24-26 Sentence Completion (P85 lines 29..32)
    sc_lines = [ln["text"] for ln in pages[85]["lines"][29:33]]
    sc_items = [
        (24, clean_note_or_summary_line(sc_lines[0], [24])),
        (25, clean_note_or_summary_line(sc_lines[1], [25])),
        (26, f"{clean_note_or_summary_line(sc_lines[2], [26])} {clean_prose_text(sc_lines[3])}"),
    ]
    sc_qs = []
    for qn, text_val in sc_items:
        stripped = re.sub(rf"^{qn}\s*", "", text_val).replace(f"{{{{{qn}}}}}", "[_______]").strip()
        sc_qs.append(
            {
                "order_number": qn,
                "question_text": stripped,
                "correct_answer": expand_answer(answers[qn], "sentence_completion", qn),
            }
        )

    # ---- Passage 3: Robots and us ----
    p3_title, p3_body = extract_passage_paragraphs(
        pages, [(86, 1, None), (87, 0, None), (88, 0, None), (89, 0, 16)], para_gap_threshold=82.0
    )

    # Q27-33 Matching Features (Experts A-C) (P89 lines 19..26, P90 lines 1..3)
    experts_qs = parse_numbered_statements([ln["text"] for ln in pages[89]["lines"][19:27]], list(range(27, 34)))
    experts_opts = parse_lettered_options([ln["text"] for ln in pages[90]["lines"][1:4]], ["A", "B", "C"])

    # Q34-36 Matching Features (Sentence endings A-D) (P90 lines 5..11)
    endings_qs = parse_numbered_statements([ln["text"] for ln in pages[90]["lines"][5:8]], [34, 35, 36])
    endings_opts = parse_lettered_options([ln["text"] for ln in pages[90]["lines"][8:12]], ["A", "B", "C", "D"])

    # Q37-40 MCQ (P90 lines 14..33)
    mcq_p3 = parse_single_mcq_block([ln["text"] for ln in pages[90]["lines"][14:34]], [37, 38, 39, 40])

    return {
        "title": "Cambridge IELTS 20 - Academic Reading Test 3",
        "description": "Authentic Cambridge IELTS 20 Academic Reading Test 3 (Frozen Food, Can the planet's coral reefs be saved?, Robots and us) — 40 questions, 60 minutes.",
        "passages": [
            {
                "title": p1_title,
                "content": p1_body,
                "instructions": "You should spend about 20 minutes on Questions 1–13, which are based on Reading Passage 1 below.",
                "question_groups": [
                    {
                        "name": "Questions 1–7",
                        "question_type": "note_completion",
                        "instructions": "Complete the notes below. Choose ONE WORD ONLY from the passage for each answer.",
                        "group_template": note_template_t3,
                        "questions": [
                            {
                                "order_number": qn,
                                "question_text": note_q_texts_t3[qn],
                                "correct_answer": expand_answer(answers[qn], "note_completion", qn),
                            }
                            for qn in range(1, 8)
                        ],
                    },
                    {
                        "name": "Questions 8–13",
                        "question_type": "true_false_not_given",
                        "instructions": "Do the following statements agree with the information given in Reading Passage 1? Choose TRUE, FALSE or NOT GIVEN.",
                        "questions": [
                            {
                                "order_number": qn,
                                "question_text": txt,
                                "correct_answer": expand_answer(answers[qn], "true_false_not_given", qn),
                            }
                            for qn, txt in tfng_p1
                        ],
                    },
                ],
            },
            {
                "title": p2_title,
                "content": p2_body,
                "instructions": "You should spend about 20 minutes on Questions 14–26, which are based on Reading Passage 2 below.",
                "question_groups": [
                    {
                        "name": "Questions 14–19",
                        "question_type": "matching_headings",
                        "instructions": "Reading Passage 2 has six sections, A–F. Choose the correct heading for each section from the list of headings below.",
                        "questions": [
                            {
                                "order_number": 14 + idx,
                                "question_text": f"Section {sec_letter}",
                                "options": headings_opts,
                                "correct_answer": answers[14 + idx],
                            }
                            for idx, sec_letter in enumerate(heading_sections)
                        ],
                    },
                    {
                        "name": "Questions 20 and 21",
                        "question_type": "multiple_choice",
                        "instructions": "Choose TWO letters, A–E. Select the FIRST chosen letter (alphabetically earlier) for Question 20 and the SECOND letter for Question 21.",
                        "questions": [
                            {
                                "order_number": 20,
                                "question_text": f"{q20_21_stem} (First choice: Question 20)",
                                "options": q20_21_opts,
                                "correct_answer": answers[20],
                            },
                            {
                                "order_number": 21,
                                "question_text": f"{q20_21_stem} (Second choice: Question 21)",
                                "options": q20_21_opts,
                                "correct_answer": answers[21],
                            },
                        ],
                    },
                    {
                        "name": "Questions 22 and 23",
                        "question_type": "multiple_choice",
                        "instructions": "Choose TWO letters, A–E. Select the FIRST chosen letter (alphabetically earlier) for Question 22 and the SECOND letter for Question 23.",
                        "questions": [
                            {
                                "order_number": 22,
                                "question_text": f"{q22_23_stem} (First choice: Question 22)",
                                "options": q22_23_opts,
                                "correct_answer": answers[22],
                            },
                            {
                                "order_number": 23,
                                "question_text": f"{q22_23_stem} (Second choice: Question 23)",
                                "options": q22_23_opts,
                                "correct_answer": answers[23],
                            },
                        ],
                    },
                    {
                        "name": "Questions 24–26",
                        "question_type": "sentence_completion",
                        "instructions": "Complete the sentences below. Choose ONE WORD ONLY from the passage for each answer.",
                        "questions": sc_qs,
                    },
                ],
            },
            {
                "title": p3_title,
                "content": p3_body,
                "instructions": "You should spend about 20 minutes on Questions 27–40, which are based on Reading Passage 3 below.",
                "question_groups": [
                    {
                        "name": "Questions 27–33",
                        "question_type": "matching_features",
                        "instructions": "Look at the following statements (Questions 27–33) and the list of experts below. Match each statement with the correct expert, A, B or C. NB You may use any letter more than once.",
                        "questions": [
                            {
                                "order_number": qn,
                                "question_text": txt,
                                "options": experts_opts,
                                "correct_answer": answers[qn],
                            }
                            for qn, txt in experts_qs
                        ],
                    },
                    {
                        "name": "Questions 34–36",
                        "question_type": "matching_features",
                        "instructions": "Complete each sentence with the correct ending, A–D, below.",
                        "questions": [
                            {
                                "order_number": qn,
                                "question_text": txt,
                                "options": endings_opts,
                                "correct_answer": answers[qn],
                            }
                            for qn, txt in endings_qs
                        ],
                    },
                    {
                        "name": "Questions 37–40",
                        "question_type": "multiple_choice",
                        "instructions": "Choose the correct letter, A, B, C or D.",
                        "questions": [
                            {
                                **q,
                                "correct_answer": answers[q["order_number"]],
                            }
                            for q in mcq_p3
                        ],
                    },
                ],
            },
        ],
    }


def main() -> None:
    t2_raw = json.loads((EXTRACTED_DIR / "cam20_t2_raw.json").read_text(encoding="utf-8"))
    t3_raw = json.loads((EXTRACTED_DIR / "cam20_t3_raw.json").read_text(encoding="utf-8"))

    t2_out = build_test_2(t2_raw)
    t3_out = build_test_3(t3_raw)

    from seed_reading_from_json import validate_test_payload

    for payload, fname in [
        (t2_out, "cam20_reading_test_2.json"),
        (t3_out, "cam20_reading_test_3.json"),
    ]:
        validate_test_payload(payload)
        for p_idx, passage in enumerate(payload["passages"], 1):
            assert len(passage["content"]) > 2500, f"{fname} P{p_idx} too short: {len(passage['content'])}"
            for grp in passage["question_groups"]:
                if grp["question_type"] == "note_completion":
                    tmpl = grp.get("group_template") or ""
                    for q in grp["questions"]:
                        assert f"{{{{{q['order_number']}}}}}" in tmpl, f"Missing {{{{{q['order_number']}}}}} in note template"
                elif grp["question_type"] == "summary_completion":
                    q0_text = grp["questions"][0]["question_text"]
                    for q in grp["questions"]:
                        assert f"{{{{{q['order_number']}}}}}" in q0_text, f"Missing {{{{{q['order_number']}}}}} in summary"
        out_path = EXTRACTED_DIR / fname
        out_path.write_text(json.dumps(payload, ensure_ascii=False, indent=2), encoding="utf-8")
        print(
            f"[OK] Built {out_path.name}: passages={[len(p['content']) for p in payload['passages']]}, "
            f"groups={[len(p['question_groups']) for p in payload['passages']]}"
        )


if __name__ == "__main__":
    main()
