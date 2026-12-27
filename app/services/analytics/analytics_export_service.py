"""Styled Excel (.xlsx) Export Service for Center & Class Analytics."""

import io
from datetime import date
from typing import Any, Dict, List, Optional, Set, Tuple

import openpyxl
from openpyxl.cell.cell import MergedCell
from openpyxl.styles import Alignment, Border, Font, PatternFill, Side
from openpyxl.utils import get_column_letter

# TungTung brand palette (matches src/styles/tokens.css)
COLOR_PRIMARY = "175676"       # Lapis Lazuli
COLOR_SUBTITLE = "D6EAF4"      # Soft cyan-white subtitle text on primary banner
COLOR_SECTION_BG = "E8F2F7"    # Light Lapis section band
COLOR_SUMMARY_BG = "F4F8FA"    # Summary / total row fill
COLOR_ZEBRA = "F9FAFB"         # Alternating table row fill
COLOR_BORDER = "CBD5E1"        # Neutral soft border
COLOR_TEXT_DARK = "0F172A"
COLOR_TEXT_MUTED = "475569"
COLOR_DANGER_TEXT = "D62839"   # Crimson
COLOR_DANGER_BG = "FDECEF"
COLOR_OK_TEXT = "137333"
COLOR_OK_BG = "E6F4EA"

FONT_NAME = "Segoe UI"

THIN_BORDER = Border(
    left=Side(style="thin", color=COLOR_BORDER),
    right=Side(style="thin", color=COLOR_BORDER),
    top=Side(style="thin", color=COLOR_BORDER),
    bottom=Side(style="thin", color=COLOR_BORDER),
)

HEADER_BORDER = Border(
    left=Side(style="thin", color=COLOR_PRIMARY),
    right=Side(style="thin", color=COLOR_PRIMARY),
    top=Side(style="thin", color=COLOR_PRIMARY),
    bottom=Side(style="medium", color=COLOR_PRIMARY),
)

TOTAL_BORDER = Border(
    left=Side(style="thin", color=COLOR_BORDER),
    right=Side(style="thin", color=COLOR_BORDER),
    top=Side(style="medium", color=COLOR_PRIMARY),
    bottom=Side(style="double", color=COLOR_PRIMARY),
)

FONT_BANNER_TITLE = Font(name=FONT_NAME, size=14, bold=True, color="FFFFFF")
FONT_BANNER_SUBTITLE = Font(name=FONT_NAME, size=10, italic=True, color=COLOR_SUBTITLE)
FONT_SECTION = Font(name=FONT_NAME, size=11, bold=True, color=COLOR_PRIMARY)
FONT_HEADER = Font(name=FONT_NAME, size=10, bold=True, color="FFFFFF")
FONT_NORMAL = Font(name=FONT_NAME, size=10, color=COLOR_TEXT_DARK)
FONT_BOLD = Font(name=FONT_NAME, size=10, bold=True, color=COLOR_TEXT_DARK)
FONT_MUTED = Font(name=FONT_NAME, size=10, color=COLOR_TEXT_MUTED)
FONT_DANGER_BOLD = Font(name=FONT_NAME, size=10, bold=True, color=COLOR_DANGER_TEXT)
FONT_OK_BOLD = Font(name=FONT_NAME, size=10, bold=True, color=COLOR_OK_TEXT)

FILL_PRIMARY = PatternFill(start_color=COLOR_PRIMARY, end_color=COLOR_PRIMARY, fill_type="solid")
FILL_SECTION = PatternFill(start_color=COLOR_SECTION_BG, end_color=COLOR_SECTION_BG, fill_type="solid")
FILL_SUMMARY = PatternFill(start_color=COLOR_SUMMARY_BG, end_color=COLOR_SUMMARY_BG, fill_type="solid")
FILL_ZEBRA = PatternFill(start_color=COLOR_ZEBRA, end_color=COLOR_ZEBRA, fill_type="solid")
FILL_DANGER = PatternFill(start_color=COLOR_DANGER_BG, end_color=COLOR_DANGER_BG, fill_type="solid")
FILL_OK = PatternFill(start_color=COLOR_OK_BG, end_color=COLOR_OK_BG, fill_type="solid")

ALIGN_LEFT = Alignment(horizontal="left", vertical="center")
ALIGN_LEFT_WRAP = Alignment(horizontal="left", vertical="center", wrap_text=True)
ALIGN_CENTER = Alignment(horizontal="center", vertical="center")
ALIGN_CENTER_WRAP = Alignment(horizontal="center", vertical="center", wrap_text=True)
ALIGN_RIGHT = Alignment(horizontal="right", vertical="center")

CLASS_STATUS_LABELS: Dict[str, str] = {
    "ACTIVE": "Đang học",
    "ONGOING": "Đang học",
    "OPEN": "Đang mở",
    "SCHEDULED": "Đã xếp lịch",
    "COMPLETED": "Hoàn thành",
    "CANCELLED": "Đã hủy",
    "DRAFT": "Bản nháp",
    "CLOSED": "Đã đóng",
}


def _status_label(raw_status: Any) -> str:
    key = str(raw_status or "").upper()
    return CLASS_STATUS_LABELS.get(key, str(raw_status or "—"))


def _apply_banner(ws: Any, max_col: int, title: str, subtitle: str) -> None:
    """Apply branded two-row header banner across 1..max_col."""
    ws.merge_cells(start_row=1, start_column=1, end_row=1, end_column=max_col)
    ws.merge_cells(start_row=2, start_column=1, end_row=2, end_column=max_col)

    for r in (1, 2):
        for c in range(1, max_col + 1):
            ws.cell(r, c).fill = FILL_PRIMARY

    c_title = ws.cell(1, 1, title)
    c_title.font = FONT_BANNER_TITLE
    c_title.alignment = Alignment(horizontal="left", vertical="center", indent=1)
    ws.row_dimensions[1].height = 28

    c_sub = ws.cell(2, 1, subtitle)
    c_sub.font = FONT_BANNER_SUBTITLE
    c_sub.alignment = Alignment(horizontal="left", vertical="center", indent=1)
    ws.row_dimensions[2].height = 20


def _configure_sheet_print(ws: Any, landscape: bool = True) -> None:
    """Enable gridlines and configure clean fit-to-1-page-wide printing."""
    ws.views.sheetView[0].showGridLines = True
    ws.page_setup.orientation = ws.ORIENTATION_LANDSCAPE if landscape else ws.ORIENTATION_PORTRAIT
    ws.page_setup.paperSize = ws.PAPERSIZE_A4
    ws.sheet_properties.pageSetUpPr.fitToPage = True
    ws.page_setup.fitToWidth = 1
    ws.page_setup.fitToHeight = 0


def _auto_fit_columns(
    ws: Any,
    min_width: int = 12,
    max_width: int = 42,
    skip_rows: Optional[Set[int]] = None,
) -> None:
    """Estimate readable column widths safely ignoring merged cells and banner rows."""
    ignored = skip_rows if skip_rows is not None else {1, 2}
    for col in ws.columns:
        first_cell = col[0]
        col_letter = get_column_letter(first_cell.column)
        max_len = 0
        for cell in col:
            if isinstance(cell, MergedCell) or cell.row in ignored:
                continue
            if cell.value is None:
                continue
            text = str(cell.value)
            # Account for multi-line wrapped header/text
            line_len = max((len(part) for part in text.splitlines()), default=0)
            fmt = str(cell.number_format or "")
            if "%" in fmt:
                line_len = max(line_len, 8)
            elif "đ" in fmt:
                line_len += 6
            elif "#,##0" in fmt:
                line_len += 3
            if line_len > max_len:
                max_len = line_len
        ws.column_dimensions[col_letter].width = min(max(max_len + 4, min_width), max_width)


def _write_section_title(ws: Any, row: int, max_col: int, text: str) -> None:
    ws.merge_cells(start_row=row, start_column=1, end_row=row, end_column=max_col)
    for c in range(1, max_col + 1):
        cell = ws.cell(row, c)
        cell.fill = FILL_SECTION
        cell.border = THIN_BORDER
    cell = ws.cell(row, 1, text)
    cell.font = FONT_SECTION
    cell.alignment = Alignment(horizontal="left", vertical="center", indent=1)
    ws.row_dimensions[row].height = 24


def _write_table_header(ws: Any, row: int, headers: List[str], height: int = 26) -> None:
    ws.row_dimensions[row].height = height
    for idx, label in enumerate(headers, start=1):
        cell = ws.cell(row, idx, label)
        cell.font = FONT_HEADER
        cell.fill = FILL_PRIMARY
        cell.alignment = ALIGN_CENTER_WRAP
        cell.border = HEADER_BORDER


class AnalyticsExportService:
    """Generates formatted, print-ready Excel (.xlsx) analytics workbooks."""

    def build_center_analytics_xlsx(
        self,
        overview: Dict[str, Any],
        classes: List[Dict[str, Any]],
        days: int,
    ) -> Tuple[bytes, str]:
        today = date.today()
        today_display = today.strftime("%d/%m/%Y")
        kpi = overview.get("kpi", {})
        act = overview.get("activity_summary", {})
        funnel = overview.get("enrollment_funnel", [])
        streak_dist = overview.get("streak_distribution", [])

        wb = openpyxl.Workbook()

        # ── Sheet 1: Tổng quan trung tâm ──────────────────────────────────
        ws1 = wb.active
        ws1.title = "Tổng quan trung tâm"
        _apply_banner(
            ws1,
            3,
            "BÁO CÁO PHÂN TÍCH TRUNG TÂM TUNGTUNG",
            f"Ngày xuất: {today_display}  •  Khoảng thời gian: {days} ngày gần nhất",
        )

        cur_row = 4
        _write_section_title(ws1, cur_row, 3, "1. CHỈ SỐ TỔNG QUAN (KPI)")
        cur_row += 1
        _write_table_header(ws1, cur_row, ["Chỉ số", "Giá trị", "Đơn vị / Ghi chú"], height=24)
        cur_row += 1

        kpi_rows: List[Tuple[str, Any, str, str, bool]] = [
            ("Học viên đang học", kpi.get("active_students", 0), "#,##0", "học viên", False),
            ("Lớp đang hoạt động", kpi.get("active_classes", 0), "#,##0", "lớp", False),
            (
                "Tỷ lệ chuyên cần TB",
                float(kpi.get("avg_attendance_rate", 0)) / 100.0,
                "0.0%",
                "Trung bình các ghi danh đang học",
                False,
            ),
            ("Chuỗi học tập TB", float(kpi.get("avg_streak", 0)), "0.0", "ngày", False),
            ("Học viên hoạt động 7 ngày (WAU)", kpi.get("wau_count", 0), "#,##0", "học viên", False),
            (
                "Tỷ lệ tham gia tuần",
                float(kpi.get("participation_rate", 0)) / 100.0,
                "0.0%",
                "WAU / Tổng HV đang học",
                False,
            ),
            (
                "Học viên cần lưu ý (At-Risk)",
                kpi.get("at_risk_students_count", 0),
                "#,##0",
                "Chuyên cần < 80% hoặc điểm < 7.0",
                int(kpi.get("at_risk_students_count", 0)) > 0,
            ),
            ("Chứng chỉ đã cấp", kpi.get("certificates_issued", 0), "#,##0", "chứng chỉ", False),
        ]

        for idx, (label, val, num_fmt, note, is_danger) in enumerate(kpi_rows):
            ws1.row_dimensions[cur_row].height = 21
            c1 = ws1.cell(cur_row, 1, label)
            c2 = ws1.cell(cur_row, 2, val)
            c3 = ws1.cell(cur_row, 3, note)
            row_fill = FILL_ZEBRA if idx % 2 == 1 else None

            for c in (c1, c2, c3):
                c.border = THIN_BORDER
                if row_fill:
                    c.fill = row_fill

            c1.font = FONT_BOLD
            c1.alignment = ALIGN_LEFT
            c2.number_format = num_fmt
            c2.alignment = ALIGN_RIGHT
            if is_danger:
                c2.font = FONT_DANGER_BOLD
                c2.fill = FILL_DANGER
            else:
                c2.font = FONT_BOLD
            c3.font = FONT_MUTED
            c3.alignment = ALIGN_LEFT
            cur_row += 1

        # Section 2: Enrollment Funnel
        cur_row += 1
        _write_section_title(ws1, cur_row, 3, "2. PHỄU CHUYỂN ĐỔI TUYỂN SINH & ĐÀO TẠO")
        cur_row += 1
        _write_table_header(ws1, cur_row, ["Giai đoạn", "Số lượng", "Ghi chú"], height=24)
        cur_row += 1
        for idx, item in enumerate(funnel):
            ws1.row_dimensions[cur_row].height = 20
            c1 = ws1.cell(cur_row, 1, item.get("stage", ""))
            c2 = ws1.cell(cur_row, 2, int(item.get("count", 0)))
            c3 = ws1.cell(cur_row, 3, "lượt / học viên")
            row_fill = FILL_ZEBRA if idx % 2 == 1 else None
            for c in (c1, c2, c3):
                c.border = THIN_BORDER
                if row_fill:
                    c.fill = row_fill
            c1.font = FONT_NORMAL
            c1.alignment = ALIGN_LEFT
            c2.font = FONT_NORMAL
            c2.number_format = "#,##0"
            c2.alignment = ALIGN_RIGHT
            c3.font = FONT_MUTED
            c3.alignment = ALIGN_LEFT
            cur_row += 1

        # Section 3: Streak Distribution
        cur_row += 1
        _write_section_title(ws1, cur_row, 3, "3. PHÂN BỐ CHUỖI HỌC TẬP (STREAK)")
        cur_row += 1
        _write_table_header(ws1, cur_row, ["Nhóm chuỗi", "Số học viên", "Đơn vị"], height=24)
        cur_row += 1
        for idx, item in enumerate(streak_dist):
            ws1.row_dimensions[cur_row].height = 20
            c1 = ws1.cell(cur_row, 1, item.get("bucket", ""))
            c2 = ws1.cell(cur_row, 2, int(item.get("count", 0)))
            c3 = ws1.cell(cur_row, 3, "học viên")
            row_fill = FILL_ZEBRA if idx % 2 == 1 else None
            for c in (c1, c2, c3):
                c.border = THIN_BORDER
                if row_fill:
                    c.fill = row_fill
            c1.font = FONT_NORMAL
            c1.alignment = ALIGN_LEFT
            c2.font = FONT_NORMAL
            c2.number_format = "#,##0"
            c2.alignment = ALIGN_RIGHT
            c3.font = FONT_MUTED
            c3.alignment = ALIGN_LEFT
            cur_row += 1

        # Section 4: Activity Summary
        cur_row += 1
        _write_section_title(
            ws1,
            cur_row,
            3,
            f"4. HOẠT ĐỘNG HỌC TẬP & VẬN HÀNH ({days} NGÀY GẦN NHẤT)",
        )
        cur_row += 1
        _write_table_header(ws1, cur_row, ["Hoạt động", "Số lượt", "Đơn vị"], height=24)
        cur_row += 1
        activity_rows = [
            ("Bài thi đã nộp", int(act.get("tests_submitted", 0)), "bài thi"),
            ("Lượt ôn Flashcard", int(act.get("flashcard_reviews", 0)), "lượt ôn"),
            ("Lượt luyện phát âm", int(act.get("pronunciation_practices", 0)), "lượt luyện"),
            ("Yêu cầu dạy thay", int(act.get("substitutions_count", 0)), "yêu cầu"),
        ]
        for idx, (label, val, unit) in enumerate(activity_rows):
            ws1.row_dimensions[cur_row].height = 20
            c1 = ws1.cell(cur_row, 1, label)
            c2 = ws1.cell(cur_row, 2, val)
            c3 = ws1.cell(cur_row, 3, unit)
            row_fill = FILL_ZEBRA if idx % 2 == 1 else None
            for c in (c1, c2, c3):
                c.border = THIN_BORDER
                if row_fill:
                    c.fill = row_fill
            c1.font = FONT_NORMAL
            c1.alignment = ALIGN_LEFT
            c2.font = FONT_NORMAL
            c2.number_format = "#,##0"
            c2.alignment = ALIGN_RIGHT
            c3.font = FONT_MUTED
            c3.alignment = ALIGN_LEFT
            cur_row += 1

        _auto_fit_columns(ws1, min_width=16, max_width=46, skip_rows={1, 2})
        # Ensure section title rows don't leave column C cramped
        if ws1.column_dimensions["A"].width < 34:
            ws1.column_dimensions["A"].width = 34
        if ws1.column_dimensions["C"].width < 28:
            ws1.column_dimensions["C"].width = 28
        _configure_sheet_print(ws1, landscape=False)

        # ── Sheet 2: So sánh lớp học ──────────────────────────────────────
        ws2 = wb.create_sheet(title="So sánh lớp học")
        headers = [
            "STT",
            "Tên lớp",
            "Khóa học",
            "Giảng viên",
            "Trạng thái",
            "Sĩ số",
            "Sĩ số tối đa",
            "Tỷ lệ lấp đầy",
            "Chuyên cần TB",
            "Chuỗi TB (ngày)",
            "Điểm TB",
            "Số HV At-Risk",
        ]
        _apply_banner(
            ws2,
            len(headers),
            "SO SÁNH SỨC KHỎE CÁC LỚP HỌC",
            f"Tổng số lớp: {len(classes)}  •  Ngày xuất: {today_display}",
        )
        ws2.row_dimensions[3].height = 8
        _write_table_header(ws2, 4, headers, height=28)
        ws2.freeze_panes = "A5"

        start_row = 5
        total_cur = 0
        total_max = 0
        total_at_risk = 0
        fill_rates: List[float] = []
        att_rates: List[float] = []
        streaks: List[float] = []
        grades: List[float] = []

        for idx, c in enumerate(classes):
            r = start_row + idx
            ws2.row_dimensions[r].height = 21
            cur_st = int(c.get("current_students", 0))
            max_st = int(c.get("max_students", 0))
            fill_pct = float(c.get("fill_rate", 0.0))
            att_pct = float(c.get("avg_attendance_rate", 0.0))
            streak_val = float(c.get("avg_streak", 0.0))
            avg_grade = c.get("avg_grade")
            at_risk = int(c.get("at_risk_count", 0))

            total_cur += cur_st
            total_max += max_st
            total_at_risk += at_risk
            fill_rates.append(fill_pct)
            att_rates.append(att_pct)
            streaks.append(streak_val)
            if avg_grade is not None:
                grades.append(float(avg_grade))

            vals = [
                idx + 1,
                c.get("class_name", "—"),
                c.get("course_name", "—"),
                c.get("teacher_name", "—"),
                _status_label(c.get("status")),
                cur_st,
                max_st,
                fill_pct / 100.0,
                att_pct / 100.0,
                streak_val,
                float(avg_grade) if avg_grade is not None else None,
                at_risk,
            ]
            row_fill = FILL_ZEBRA if idx % 2 == 1 else None
            for col_idx, val in enumerate(vals, start=1):
                cell = ws2.cell(r, col_idx, val)
                cell.border = THIN_BORDER
                cell.font = FONT_NORMAL
                if row_fill:
                    cell.fill = row_fill

                if col_idx == 1:
                    cell.alignment = ALIGN_CENTER
                    cell.number_format = "#,##0"
                elif col_idx in (2, 3, 4):
                    cell.alignment = ALIGN_LEFT
                    if col_idx == 2:
                        cell.font = FONT_BOLD
                elif col_idx == 5:
                    cell.alignment = ALIGN_CENTER
                elif col_idx in (6, 7):
                    cell.alignment = ALIGN_RIGHT
                    cell.number_format = "#,##0"
                elif col_idx in (8, 9):
                    cell.alignment = ALIGN_RIGHT
                    cell.number_format = "0.0%"
                elif col_idx == 10:
                    cell.alignment = ALIGN_RIGHT
                    cell.number_format = "0.0"
                elif col_idx == 11:
                    cell.alignment = ALIGN_RIGHT
                    cell.number_format = "0.00"
                elif col_idx == 12:
                    cell.alignment = ALIGN_CENTER
                    cell.number_format = "#,##0"
                    if at_risk > 0:
                        cell.font = FONT_DANGER_BOLD
                        cell.fill = FILL_DANGER
                    else:
                        cell.font = FONT_OK_BOLD
                        cell.fill = FILL_OK

        if classes:
            last_data_row = start_row + len(classes) - 1
            ws2.auto_filter.ref = f"A4:L{last_data_row}"
            sum_row = last_data_row + 1
            ws2.row_dimensions[sum_row].height = 24
            avg_fill = (sum(fill_rates) / len(fill_rates)) / 100.0 if fill_rates else 0.0
            avg_att = (sum(att_rates) / len(att_rates)) / 100.0 if att_rates else 0.0
            avg_streak = sum(streaks) / len(streaks) if streaks else 0.0
            avg_grade_all = (sum(grades) / len(grades)) if grades else None

            ws2.merge_cells(start_row=sum_row, start_column=1, end_row=sum_row, end_column=5)
            for col_idx in range(1, len(headers) + 1):
                cell = ws2.cell(sum_row, col_idx)
                cell.fill = FILL_SUMMARY
                cell.border = TOTAL_BORDER
                cell.font = FONT_BOLD

            label_cell = ws2.cell(sum_row, 1, f"Tổng / Trung bình ({len(classes)} lớp)")
            label_cell.alignment = Alignment(horizontal="right", vertical="center")

            ws2.cell(sum_row, 6, total_cur).number_format = "#,##0"
            ws2.cell(sum_row, 6).alignment = ALIGN_RIGHT
            ws2.cell(sum_row, 7, total_max).number_format = "#,##0"
            ws2.cell(sum_row, 7).alignment = ALIGN_RIGHT
            ws2.cell(sum_row, 8, avg_fill).number_format = "0.0%"
            ws2.cell(sum_row, 8).alignment = ALIGN_RIGHT
            ws2.cell(sum_row, 9, avg_att).number_format = "0.0%"
            ws2.cell(sum_row, 9).alignment = ALIGN_RIGHT
            ws2.cell(sum_row, 10, round(avg_streak, 1)).number_format = "0.0"
            ws2.cell(sum_row, 10).alignment = ALIGN_RIGHT
            c_grade = ws2.cell(sum_row, 11, round(avg_grade_all, 2) if avg_grade_all is not None else "—")
            if avg_grade_all is not None:
                c_grade.number_format = "0.00"
            c_grade.alignment = ALIGN_RIGHT
            c_risk = ws2.cell(sum_row, 12, total_at_risk)
            c_risk.number_format = "#,##0"
            c_risk.alignment = ALIGN_CENTER
            if total_at_risk > 0:
                c_risk.font = FONT_DANGER_BOLD
                c_risk.fill = FILL_DANGER
        else:
            ws2.merge_cells("A5:L5")
            empty_cell = ws2.cell(5, 1, "Chưa có dữ liệu lớp học.")
            empty_cell.font = FONT_MUTED
            empty_cell.alignment = ALIGN_CENTER
            empty_cell.border = THIN_BORDER
            ws2.row_dimensions[5].height = 28

        _auto_fit_columns(ws2, min_width=10, max_width=36, skip_rows={1, 2})
        ws2.column_dimensions["A"].width = 7
        _configure_sheet_print(ws2, landscape=True)

        buf = io.BytesIO()
        wb.save(buf)
        filename = f"tungtung-center-analytics-{today.isoformat()}.xlsx"
        return buf.getvalue(), filename

    def build_class_analytics_xlsx(
        self,
        class_obj: Any,
        insights_data: Dict[str, Any],
        active_enrolls: List[Any],
        streak_map: Dict[Any, Any],
    ) -> Tuple[bytes, str]:
        today = date.today()
        today_display = today.strftime("%d/%m/%Y")
        course_name = class_obj.course.name if getattr(class_obj, "course", None) else "—"
        teacher_name = class_obj.teacher.full_name if getattr(class_obj, "teacher", None) else "—"

        snapshot_map = {st["student_id"]: st for st in insights_data.get("students", [])}
        skill_avgs = insights_data.get("skill_averages", {}) or {}
        pron_avg = (insights_data.get("pronunciation_summary") or {}).get("average_score")

        sorted_enrolls = sorted(active_enrolls, key=lambda e: e.student.full_name.lower())

        att_list: List[float] = []
        grade_list: List[float] = []
        risk_count = 0
        rows_prepared: List[Dict[str, Any]] = []

        for enroll in sorted_enrolls:
            st = enroll.student
            snap = snapshot_map.get(str(st.id), {})
            sk = snap.get("skill_scores", {}) or {}
            sr = streak_map.get(st.id)
            att_rate = float(enroll.attendance_rate) if enroll.attendance_rate is not None else 0.0
            final_g = float(enroll.final_grade) if enroll.final_grade is not None else None
            is_at_risk = att_rate < 80 or (final_g is not None and final_g < 7.0)
            if is_at_risk:
                risk_count += 1
            att_list.append(att_rate)
            if final_g is not None:
                grade_list.append(final_g)

            rows_prepared.append(
                {
                    "name": st.full_name,
                    "email": st.email,
                    "att_rate": att_rate,
                    "final_g": final_g,
                    "cur_streak": int(sr.current_streak) if sr else 0,
                    "max_streak": int(sr.longest_streak) if sr else 0,
                    "reading": sk.get("reading"),
                    "listening": sk.get("listening"),
                    "writing": sk.get("writing"),
                    "speaking": sk.get("speaking"),
                    "tests": int(snap.get("tests_completed", 0) or 0),
                    "mistakes": int(snap.get("unresolved_mistakes", 0) or 0),
                    "pron": snap.get("avg_pronunciation_score"),
                    "is_at_risk": is_at_risk,
                }
            )

        wb = openpyxl.Workbook()
        ws = wb.active
        ws.title = "Báo cáo lớp học"

        headers = [
            "STT",
            "Họ tên",
            "Email",
            "Chuyên cần",
            "Điểm cuối kỳ",
            "Chuỗi hiện tại",
            "Chuỗi dài nhất",
            "Reading",
            "Listening",
            "Writing",
            "Speaking",
            "Bài thi đã nộp",
            "Lỗi chưa khắc phục",
            "Phát âm TB",
            "Cảnh báo At-Risk",
        ]
        _apply_banner(
            ws,
            len(headers),
            f"BÁO CÁO CHI TIẾT LỚP HỌC — {class_obj.name}",
            f"Khóa học: {course_name}  •  Giảng viên: {teacher_name}  •  Ngày xuất: {today_display}",
        )
        ws.row_dimensions[3].height = 8

        # Compact KPI summary strip (rows 4-5)
        avg_att_all = (sum(att_list) / len(att_list)) / 100.0 if att_list else 0.0
        summary_cards = [
            ("Tổng học viên", len(sorted_enrolls), "#,##0", False, 1, 2),
            ("Số HV At-Risk", risk_count, "#,##0", risk_count > 0, 3, 3),
            ("Chuyên cần TB", avg_att_all, "0.0%", False, 4, 5),
            ("Reading TB", skill_avgs.get("reading"), "0.0", False, 6, 7),
            ("Listening TB", skill_avgs.get("listening"), "0.0", False, 8, 9),
            ("Writing TB", skill_avgs.get("writing"), "0.0", False, 10, 11),
            ("Speaking TB", skill_avgs.get("speaking"), "0.0", False, 12, 13),
            ("Phát âm TB", pron_avg, "0.0", False, 14, 15),
        ]
        ws.row_dimensions[4].height = 19
        ws.row_dimensions[5].height = 24
        for label, val, num_fmt, is_danger, c_start, c_end in summary_cards:
            if c_end > c_start:
                ws.merge_cells(start_row=4, start_column=c_start, end_row=4, end_column=c_end)
                ws.merge_cells(start_row=5, start_column=c_start, end_row=5, end_column=c_end)
            for col_i in range(c_start, c_end + 1):
                lbl_c = ws.cell(4, col_i)
                lbl_c.fill = FILL_SECTION
                lbl_c.border = THIN_BORDER
                val_c = ws.cell(5, col_i)
                val_c.fill = FILL_DANGER if is_danger else FILL_SUMMARY
                val_c.border = THIN_BORDER
            lbl_cell = ws.cell(4, c_start, label)
            lbl_cell.font = FONT_MUTED
            lbl_cell.alignment = ALIGN_CENTER
            val_cell = ws.cell(5, c_start, val if val is not None else "—")
            val_cell.font = FONT_DANGER_BOLD if is_danger else FONT_BOLD
            val_cell.alignment = ALIGN_CENTER
            if val is not None:
                val_cell.number_format = num_fmt

        ws.row_dimensions[6].height = 10
        _write_table_header(ws, 7, headers, height=28)
        ws.freeze_panes = "A8"

        start_row = 8
        for idx, item in enumerate(rows_prepared):
            r = start_row + idx
            ws.row_dimensions[r].height = 21
            vals = [
                idx + 1,
                item["name"],
                item["email"],
                item["att_rate"] / 100.0,
                item["final_g"],
                item["cur_streak"],
                item["max_streak"],
                item["reading"],
                item["listening"],
                item["writing"],
                item["speaking"],
                item["tests"],
                item["mistakes"],
                item["pron"],
                "Có" if item["is_at_risk"] else "Không",
            ]
            row_fill = FILL_ZEBRA if idx % 2 == 1 else None
            for col_idx, val in enumerate(vals, start=1):
                cell = ws.cell(r, col_idx, val)
                cell.border = THIN_BORDER
                cell.font = FONT_NORMAL
                if row_fill:
                    cell.fill = row_fill

                if col_idx == 1:
                    cell.alignment = ALIGN_CENTER
                    cell.number_format = "#,##0"
                elif col_idx == 2:
                    cell.alignment = ALIGN_LEFT
                    cell.font = FONT_BOLD
                elif col_idx == 3:
                    cell.alignment = ALIGN_LEFT
                elif col_idx == 4:
                    cell.alignment = ALIGN_RIGHT
                    cell.number_format = "0.0%"
                    if item["att_rate"] < 80:
                        cell.font = FONT_DANGER_BOLD
                elif col_idx == 5:
                    cell.alignment = ALIGN_RIGHT
                    cell.number_format = "0.00"
                    if item["final_g"] is not None and item["final_g"] < 7.0:
                        cell.font = FONT_DANGER_BOLD
                elif col_idx in (6, 7, 12, 13):
                    cell.alignment = ALIGN_CENTER
                    cell.number_format = "#,##0"
                elif col_idx in (8, 9, 10, 11, 14):
                    cell.alignment = ALIGN_RIGHT
                    cell.number_format = "0.0"
                elif col_idx == 15:
                    cell.alignment = ALIGN_CENTER
                    if item["is_at_risk"]:
                        cell.font = FONT_DANGER_BOLD
                        cell.fill = FILL_DANGER
                    else:
                        cell.font = FONT_OK_BOLD
                        cell.fill = FILL_OK

        if rows_prepared:
            last_data_row = start_row + len(rows_prepared) - 1
            ws.auto_filter.ref = f"A7:O{last_data_row}"
            sum_row = last_data_row + 1
            ws.row_dimensions[sum_row].height = 24
            ws.merge_cells(start_row=sum_row, start_column=1, end_row=sum_row, end_column=3)
            for col_idx in range(1, len(headers) + 1):
                cell = ws.cell(sum_row, col_idx)
                cell.fill = FILL_SUMMARY
                cell.border = TOTAL_BORDER
                cell.font = FONT_BOLD

            lbl_sum = ws.cell(sum_row, 1, f"Trung bình / Tổng ({len(rows_prepared)} học viên)")
            lbl_sum.alignment = Alignment(horizontal="right", vertical="center")

            c_att = ws.cell(sum_row, 4, avg_att_all)
            c_att.number_format = "0.0%"
            c_att.alignment = ALIGN_RIGHT

            avg_g_all = (sum(grade_list) / len(grade_list)) if grade_list else None
            c_fg = ws.cell(sum_row, 5, round(avg_g_all, 2) if avg_g_all is not None else "—")
            if avg_g_all is not None:
                c_fg.number_format = "0.00"
            c_fg.alignment = ALIGN_RIGHT

            ws.cell(sum_row, 6, round(sum(i["cur_streak"] for i in rows_prepared) / len(rows_prepared), 1)).alignment = ALIGN_CENTER
            ws.cell(sum_row, 7, round(sum(i["max_streak"] for i in rows_prepared) / len(rows_prepared), 1)).alignment = ALIGN_CENTER
            for col_idx, sk_key in ((8, "reading"), (9, "listening"), (10, "writing"), (11, "speaking")):
                sv = skill_avgs.get(sk_key)
                cell = ws.cell(sum_row, col_idx, round(float(sv), 1) if sv is not None else "—")
                if sv is not None:
                    cell.number_format = "0.0"
                cell.alignment = ALIGN_RIGHT

            ws.cell(sum_row, 12, sum(i["tests"] for i in rows_prepared)).alignment = ALIGN_CENTER
            ws.cell(sum_row, 12).number_format = "#,##0"
            ws.cell(sum_row, 13, sum(i["mistakes"] for i in rows_prepared)).alignment = ALIGN_CENTER
            ws.cell(sum_row, 13).number_format = "#,##0"
            c_pron = ws.cell(sum_row, 14, round(float(pron_avg), 1) if pron_avg is not None else "—")
            if pron_avg is not None:
                c_pron.number_format = "0.0"
            c_pron.alignment = ALIGN_RIGHT

            c_rk = ws.cell(sum_row, 15, f"{risk_count} HV")
            c_rk.alignment = ALIGN_CENTER
            if risk_count > 0:
                c_rk.font = FONT_DANGER_BOLD
                c_rk.fill = FILL_DANGER
        else:
            ws.merge_cells("A8:O8")
            empty_cell = ws.cell(8, 1, "Lớp chưa có học viên đang hoạt động.")
            empty_cell.font = FONT_MUTED
            empty_cell.alignment = ALIGN_CENTER
            empty_cell.border = THIN_BORDER
            ws.row_dimensions[8].height = 28

        _auto_fit_columns(ws, min_width=10, max_width=36, skip_rows={1, 2, 4, 5})
        ws.column_dimensions["A"].width = 7
        _configure_sheet_print(ws, landscape=True)

        buf = io.BytesIO()
        wb.save(buf)
        filename = f"tungtung-class-report-{today.isoformat()}.xlsx"
        return buf.getvalue(), filename


analytics_export_service = AnalyticsExportService()
