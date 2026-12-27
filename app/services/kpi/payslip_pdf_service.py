"""
Payslip PDF Generator (ReportLab + bundled Roboto Vietnamese font) & Payroll CSV Exporter.
"""

import csv
import io
from datetime import datetime, timezone
from decimal import Decimal
from typing import Optional, Tuple
from uuid import UUID

from reportlab.lib import colors
from reportlab.lib.pagesizes import A4
from reportlab.lib.units import mm
from reportlab.pdfgen import canvas
from sqlalchemy.orm import Session

from app.models.kpi import AdjustmentType, KPIPeriod, KPIRecord, Salary, SalaryStatus
from app.models.user import User
from app.services.infra.pdf_fonts import BOLD_FONT_NAME, REGULAR_FONT_NAME
from app.services.kpi.payroll_service import salary_service

BRAND_PRIMARY = colors.HexColor("#175676")    # Lapis Lazuli
BRAND_SECONDARY = colors.HexColor("#d62839")  # Crimson
BRAND_ACCENT = colors.HexColor("#4ba3c3")     # Pacific Cyan
SURFACE_LIGHT = colors.HexColor("#f4f8fa")
BORDER_SOFT = colors.HexColor("#cbd5e1")
TEXT_DARK = colors.HexColor("#0f172a")
TEXT_MUTED = colors.HexColor("#475569")

CONTRACT_LABELS = {
    "FULL_TIME": "Toàn thời gian (Full-time)",
    "PART_TIME": "Bán thời gian (Part-time)",
    "NATIVE": "Giáo viên bản xứ (Native)",
}

STATUS_LABELS = {
    "DRAFT": "Bản nháp (DRAFT)",
    "APPROVED": "Đã duyệt (APPROVED)",
    "PAID": "Đã thanh toán (PAID)",
}


def _fmt_vnd(amount: float | Decimal | int | None) -> str:
    val = int(round(float(amount or 0)))
    return f"{val:,}".replace(",", ".") + " VNĐ"


def _number_to_vi_words(n: int) -> str:
    """Convert non-negative integer VND amount into readable Vietnamese words."""
    if n == 0:
        return "Không đồng"
    negative = n < 0
    n = abs(n)

    digits = ["không", "một", "hai", "ba", "bốn", "năm", "sáu", "bảy", "tám", "chín"]
    units = ["", "nghìn", "triệu", "tỷ", "nghìn tỷ"]

    def read_triple(num: int, full: bool) -> str:
        tr = num // 100
        ch = (num % 100) // 10
        dv = num % 10
        parts = []
        if tr > 0 or full:
            parts.append(f"{digits[tr]} trăm")
        if ch > 1:
            parts.append(f"{digits[ch]} mươi")
            if dv == 1:
                parts.append("mốt")
            elif dv == 5:
                parts.append("lăm")
            elif dv > 0:
                parts.append(digits[dv])
        elif ch == 1:
            parts.append("mười")
            if dv == 5:
                parts.append("lăm")
            elif dv > 0:
                parts.append(digits[dv])
        elif ch == 0 and dv > 0:
            if tr > 0 or full:
                parts.append("lẻ")
            parts.append(digits[dv])
        return " ".join(parts)

    groups = []
    temp = n
    while temp > 0:
        groups.append(temp % 1000)
        temp //= 1000

    words = []
    for idx in range(len(groups) - 1, -1, -1):
        g = groups[idx]
        if g == 0:
            continue
        is_full = idx < len(groups) - 1
        words.append(f"{read_triple(g, is_full)} {units[idx]}".strip())

    result = " ".join(words).strip()
    if negative:
        result = f"Âm {result}"
    return (result[0].upper() + result[1:] + " đồng chẵn.").replace("  ", " ")


class PayslipPdfService:
    def generate_payslip_pdf(
        self, db: Session, salary_id: UUID, current_user: User
    ) -> Tuple[bytes, str]:
        """Generate an A4 Vietnamese PDF payslip for a salary record."""
        salary = salary_service.get_salary(db, salary_id, current_user)
        teacher = db.query(User).filter(User.id == salary.teacher_id).first()

        kpi_period = None
        kpi_score_pct = None
        if salary.bonus_from_kpi_period_id:
            kpi_period = (
                db.query(KPIPeriod)
                .filter(KPIPeriod.id == salary.bonus_from_kpi_period_id)
                .first()
            )
            kpi_rec = (
                db.query(KPIRecord)
                .filter(
                    KPIRecord.staff_id == salary.teacher_id,
                    KPIRecord.period_id == salary.bonus_from_kpi_period_id,
                )
                .first()
            )
            if kpi_rec and kpi_rec.total_score is not None:
                kpi_score_pct = f"{float(kpi_rec.total_score) * 100:.1f}%"

        buffer = io.BytesIO()
        c = canvas.Canvas(buffer, pagesize=A4)
        width, height = A4
        margin_x = 18 * mm

        # Top header band (Lapis Lazuli + Crimson accent strip)
        band_h = 34 * mm
        c.setFillColor(BRAND_PRIMARY)
        c.rect(0, height - band_h, width, band_h, stroke=0, fill=1)
        c.setFillColor(BRAND_SECONDARY)
        c.rect(0, height - band_h - 2 * mm, width, 2 * mm, stroke=0, fill=1)

        c.setFillColor(colors.white)
        c.setFont(BOLD_FONT_NAME, 18)
        c.drawString(margin_x, height - 15 * mm, "LOTUS ENGLISH CENTER")
        c.setFont(REGULAR_FONT_NAME, 10)
        c.drawString(margin_x, height - 22 * mm, "Hệ thống Quản trị Đào tạo & Nhân sự TungTung")

        c.setFont(BOLD_FONT_NAME, 16)
        c.drawRightString(width - margin_x, height - 16 * mm, "PHIẾU LƯƠNG")
        c.setFont(REGULAR_FONT_NAME, 10)
        c.drawRightString(width - margin_x, height - 23 * mm, f"Kỳ lương: {salary.period}")

        # Employee & Payslip metadata box
        y = height - band_h - 14 * mm
        box_h = 30 * mm
        c.setFillColor(SURFACE_LIGHT)
        c.setStrokeColor(BORDER_SOFT)
        c.roundRect(margin_x, y - box_h, width - 2 * margin_x, box_h, 4, stroke=1, fill=1)

        teacher_name = salary.teacher_name or (teacher.full_name if teacher else "Giáo viên")
        teacher_email = teacher.email if teacher else "—"
        contract_key = (
            salary.contract_type.value
            if hasattr(salary.contract_type, "value")
            else str(salary.contract_type)
        )
        status_key = (
            salary.status.value if hasattr(salary.status, "value") else str(salary.status)
        )

        c.setFillColor(TEXT_DARK)
        c.setFont(BOLD_FONT_NAME, 10)
        c.drawString(margin_x + 6 * mm, y - 9 * mm, "Họ và tên:")
        c.setFont(REGULAR_FONT_NAME, 10)
        c.drawString(margin_x + 32 * mm, y - 9 * mm, teacher_name)

        c.setFont(BOLD_FONT_NAME, 10)
        c.drawString(margin_x + 6 * mm, y - 16 * mm, "Email:")
        c.setFont(REGULAR_FONT_NAME, 10)
        c.drawString(margin_x + 32 * mm, y - 16 * mm, teacher_email)

        c.setFont(BOLD_FONT_NAME, 10)
        c.drawString(margin_x + 6 * mm, y - 23 * mm, "Loại hợp đồng:")
        c.setFont(REGULAR_FONT_NAME, 10)
        c.drawString(
            margin_x + 32 * mm,
            y - 23 * mm,
            CONTRACT_LABELS.get(contract_key, contract_key),
        )

        right_col = width / 2 + 10 * mm
        c.setFont(BOLD_FONT_NAME, 10)
        c.drawString(right_col, y - 9 * mm, "Mã phiếu:")
        c.setFont(REGULAR_FONT_NAME, 10)
        c.drawString(right_col + 26 * mm, y - 9 * mm, str(salary.id)[:8].upper())

        c.setFont(BOLD_FONT_NAME, 10)
        c.drawString(right_col, y - 16 * mm, "Số giờ dạy:")
        c.setFont(REGULAR_FONT_NAME, 10)
        c.drawString(right_col + 26 * mm, y - 16 * mm, f"{salary.lesson_count} giờ")

        c.setFont(BOLD_FONT_NAME, 10)
        c.drawString(right_col, y - 23 * mm, "Trạng thái:")
        c.setFont(BOLD_FONT_NAME, 10)
        c.setFillColor(BRAND_PRIMARY if status_key in ("APPROVED", "PAID") else BRAND_SECONDARY)
        c.drawString(right_col + 26 * mm, y - 23 * mm, STATUS_LABELS.get(status_key, status_key))

        # Breakdown table
        y = y - box_h - 12 * mm
        table_w = width - 2 * margin_x
        row_h = 9 * mm

        c.setFillColor(BRAND_PRIMARY)
        c.rect(margin_x, y - row_h, table_w, row_h, stroke=0, fill=1)
        c.setFillColor(colors.white)
        c.setFont(BOLD_FONT_NAME, 10)
        c.drawString(margin_x + 4 * mm, y - 6.2 * mm, "Khoản mục")
        c.drawString(margin_x + 92 * mm, y - 6.2 * mm, "Ghi chú")
        c.drawRightString(width - margin_x - 4 * mm, y - 6.2 * mm, "Số tiền (VNĐ)")
        y -= row_h

        kpi_note = ""
        if kpi_period:
            kpi_note = f"{kpi_period.name}" + (f" ({kpi_score_pct})" if kpi_score_pct else "")

        rows = [
            ("Lương cơ bản / theo giờ", CONTRACT_LABELS.get(contract_key, contract_key), float(salary.base_salary_calc), False),
            ("Thưởng hiệu suất KPI", kpi_note or "Theo kỳ KPI đã duyệt", float(salary.kpi_bonus_calc), False),
            ("Phụ cấp cố định", "Theo cấu hình hợp đồng", float(salary.fixed_allowance), False),
        ]

        for adj in salary.adjustments or []:
            adj_type = (
                adj.adjustment_type.value
                if hasattr(adj.adjustment_type, "value")
                else str(adj.adjustment_type)
            )
            is_deduction = adj_type == AdjustmentType.DEDUCTION.value
            amt = -float(adj.amount) if is_deduction else float(adj.amount)
            label = "Khấu trừ phát sinh" if is_deduction else "Phụ cấp / Dạy thế"
            rows.append((label, adj.reason, amt, is_deduction))

        for idx, (title, note, amount, is_neg) in enumerate(rows):
            if y < 55 * mm:
                c.showPage()
                y = height - 25 * mm
            if idx % 2 == 1:
                c.setFillColor(SURFACE_LIGHT)
                c.rect(margin_x, y - row_h, table_w, row_h, stroke=0, fill=1)
            c.setStrokeColor(BORDER_SOFT)
            c.line(margin_x, y - row_h, width - margin_x, y - row_h)

            c.setFillColor(TEXT_DARK)
            c.setFont(REGULAR_FONT_NAME, 9.5)
            c.drawString(margin_x + 4 * mm, y - 6.2 * mm, title)
            c.setFillColor(TEXT_MUTED)
            c.drawString(margin_x + 92 * mm, y - 6.2 * mm, (note or "")[:36])
            c.setFillColor(BRAND_SECONDARY if is_neg else TEXT_DARK)
            c.setFont(BOLD_FONT_NAME if is_neg else REGULAR_FONT_NAME, 9.5)
            prefix = "+" if amount > 0 and idx >= 3 else ""
            c.drawRightString(width - margin_x - 4 * mm, y - 6.2 * mm, f"{prefix}{_fmt_vnd(amount)}")
            y -= row_h

        # Net salary highlight row
        y -= 4 * mm
        net_h = 13 * mm
        c.setFillColor(colors.HexColor("#e8f2f7"))
        c.setStrokeColor(BRAND_PRIMARY)
        c.setLineWidth(1.2)
        c.roundRect(margin_x, y - net_h, table_w, net_h, 3, stroke=1, fill=1)
        c.setFillColor(BRAND_PRIMARY)
        c.setFont(BOLD_FONT_NAME, 12)
        c.drawString(margin_x + 5 * mm, y - 8.2 * mm, "THỰC NHẬN (NET SALARY)")
        c.setFont(BOLD_FONT_NAME, 13)
        c.drawRightString(width - margin_x - 5 * mm, y - 8.2 * mm, _fmt_vnd(salary.net_salary))
        y -= net_h + 6 * mm

        # Amount in Vietnamese words
        c.setFillColor(TEXT_MUTED)
        c.setFont(REGULAR_FONT_NAME, 9.5)
        c.drawString(
            margin_x,
            y,
            f"Bằng chữ: {_number_to_vi_words(int(round(float(salary.net_salary))))}",
        )
        y -= 10 * mm

        # Approval & export timestamps
        approved_txt = (
            salary.approved_at.strftime("%d/%m/%Y %H:%M")
            if salary.approved_at
            else "Chưa duyệt"
        )
        exported_txt = datetime.now(timezone.utc).strftime("%d/%m/%Y %H:%M UTC")
        c.setFont(REGULAR_FONT_NAME, 8.5)
        c.drawString(margin_x, y, f"Ngày duyệt: {approved_txt}")
        c.drawRightString(width - margin_x, y, f"Ngày xuất phiếu: {exported_txt}")

        # Signatures
        sig_y = max(35 * mm, y - 28 * mm)
        c.setStrokeColor(TEXT_MUTED)
        c.setLineWidth(0.6)
        c.setFillColor(TEXT_DARK)
        c.setFont(BOLD_FONT_NAME, 10)
        c.drawCentredString(margin_x + 38 * mm, sig_y + 18 * mm, "Người nhận lương")
        c.line(margin_x + 12 * mm, sig_y, margin_x + 64 * mm, sig_y)
        c.setFont(REGULAR_FONT_NAME, 8.5)
        c.drawCentredString(margin_x + 38 * mm, sig_y - 5 * mm, teacher_name)

        c.setFont(BOLD_FONT_NAME, 10)
        c.drawCentredString(width - margin_x - 38 * mm, sig_y + 18 * mm, "Giám đốc Trung tâm")
        c.line(width - margin_x - 64 * mm, sig_y, width - margin_x - 12 * mm, sig_y)
        c.setFont(REGULAR_FONT_NAME, 8.5)
        c.drawCentredString(width - margin_x - 38 * mm, sig_y - 5 * mm, "(Ký và đóng dấu)")

        c.save()
        filename = f"phieu-luong-{salary.period}-{str(salary.id)[:8]}.pdf"
        return buffer.getvalue(), filename

    def export_payroll_csv(self, db: Session, period: Optional[str] = None) -> Tuple[bytes, str]:
        """Export payroll table as UTF-8-SIG CSV (opens cleanly in Excel)."""
        query = db.query(Salary)
        if period:
            query = query.filter(Salary.period == period)
        salaries = query.order_by(Salary.period.desc()).all()
        enriched = salary_service._enrich_with_teacher_name(db, salaries)

        out = io.StringIO()
        writer = csv.writer(out)
        writer.writerow([
            "Kỳ lương",
            "Giáo viên",
            "Loại hợp đồng",
            "Số giờ dạy",
            "Lương cơ bản (VNĐ)",
            "Thưởng KPI (VNĐ)",
            "Phụ cấp cố định (VNĐ)",
            "Điều chỉnh (VNĐ)",
            "Thực nhận (VNĐ)",
            "Trạng thái",
            "Ngày duyệt",
        ])
        for s in enriched:
            c_type = s.contract_type.value if hasattr(s.contract_type, "value") else str(s.contract_type)
            st = s.status.value if hasattr(s.status, "value") else str(s.status)
            writer.writerow([
                s.period,
                s.teacher_name or "",
                c_type,
                s.lesson_count,
                float(s.base_salary_calc),
                float(s.kpi_bonus_calc),
                float(s.fixed_allowance),
                float(s.total_adjustments),
                float(s.net_salary),
                st,
                s.approved_at.strftime("%Y-%m-%d %H:%M") if s.approved_at else "",
            ])

        filename = f"bang-luong-{period or 'tat-ca'}.csv"
        return out.getvalue().encode("utf-8-sig"), filename

    def export_payroll_xlsx(self, db: Session, period: Optional[str] = None) -> Tuple[bytes, str]:
        """Export payroll table as a branded, formatted Excel (.xlsx) workbook."""
        from datetime import date

        import openpyxl
        from app.services.analytics.analytics_export_service import (
            ALIGN_CENTER,
            ALIGN_LEFT,
            ALIGN_RIGHT,
            FILL_SUMMARY,
            FILL_ZEBRA,
            FONT_BOLD,
            FONT_MUTED,
            FONT_NORMAL,
            THIN_BORDER,
            TOTAL_BORDER,
            _apply_banner,
            _auto_fit_columns,
            _configure_sheet_print,
            _write_table_header,
        )

        query = db.query(Salary)
        if period:
            query = query.filter(Salary.period == period)
        salaries = query.order_by(Salary.period.desc()).all()
        enriched = salary_service._enrich_with_teacher_name(db, salaries)

        wb = openpyxl.Workbook()
        ws = wb.active
        ws.title = "Bảng lương"

        headers = [
            "STT",
            "Kỳ lương",
            "Giáo viên",
            "Loại hợp đồng",
            "Số giờ dạy",
            "Lương cơ bản",
            "Thưởng KPI",
            "Phụ cấp cố định",
            "Điều chỉnh",
            "Thực nhận",
            "Trạng thái",
            "Ngày duyệt",
        ]
        today_display = date.today().strftime("%d/%m/%Y")
        _apply_banner(
            ws,
            len(headers),
            "BẢNG LƯƠNG GIÁO VIÊN — LOTUS ENGLISH CENTER",
            f"Kỳ lương: {period or 'Tất cả'}  •  Ngày xuất: {today_display}",
        )
        ws.row_dimensions[3].height = 8
        _write_table_header(ws, 4, headers, height=28)
        ws.freeze_panes = "A5"

        start_row = 5
        total_hours = 0.0
        total_base = 0.0
        total_kpi = 0.0
        total_allowance = 0.0
        total_adj = 0.0
        total_net = 0.0

        for idx, s in enumerate(enriched):
            r = start_row + idx
            ws.row_dimensions[r].height = 21
            c_type = s.contract_type.value if hasattr(s.contract_type, "value") else str(s.contract_type)
            st = s.status.value if hasattr(s.status, "value") else str(s.status)

            hours_val = float(s.lesson_count or 0)
            base_val = float(s.base_salary_calc or 0)
            kpi_val = float(s.kpi_bonus_calc or 0)
            allowance_val = float(s.fixed_allowance or 0)
            adj_val = float(s.total_adjustments or 0)
            net_val = float(s.net_salary or 0)

            total_hours += hours_val
            total_base += base_val
            total_kpi += kpi_val
            total_allowance += allowance_val
            total_adj += adj_val
            total_net += net_val

            row_vals = [
                idx + 1,
                s.period,
                s.teacher_name or "—",
                CONTRACT_LABELS.get(c_type, c_type),
                hours_val,
                base_val,
                kpi_val,
                allowance_val,
                adj_val,
                net_val,
                STATUS_LABELS.get(st, st),
                s.approved_at.strftime("%d/%m/%Y %H:%M") if s.approved_at else "—",
            ]
            row_fill = FILL_ZEBRA if idx % 2 == 1 else None
            for col_idx, val in enumerate(row_vals, start=1):
                cell = ws.cell(r, col_idx, val)
                cell.border = THIN_BORDER
                cell.font = FONT_NORMAL
                if row_fill:
                    cell.fill = row_fill

                if col_idx in (1, 2, 11, 12):
                    cell.alignment = ALIGN_CENTER
                elif col_idx == 3:
                    cell.alignment = ALIGN_LEFT
                    cell.font = FONT_BOLD
                elif col_idx == 4:
                    cell.alignment = ALIGN_LEFT
                elif col_idx == 5:
                    cell.alignment = ALIGN_RIGHT
                    cell.number_format = "#,##0.0"
                elif col_idx in (6, 7, 8, 9, 10):
                    cell.alignment = ALIGN_RIGHT
                    cell.number_format = '#,##0" đ"'
                    if col_idx == 10:
                        cell.font = FONT_BOLD

        if enriched:
            last_row = start_row + len(enriched) - 1
            ws.auto_filter.ref = f"A4:L{last_row}"
            sum_row = last_row + 1
            ws.row_dimensions[sum_row].height = 24
            ws.merge_cells(start_row=sum_row, start_column=1, end_row=sum_row, end_column=4)
            for col_idx in range(1, len(headers) + 1):
                cell = ws.cell(sum_row, col_idx)
                cell.fill = FILL_SUMMARY
                cell.border = TOTAL_BORDER
                cell.font = FONT_BOLD

            lbl_cell = ws.cell(sum_row, 1, f"Tổng cộng ({len(enriched)} phiếu lương)")
            lbl_cell.alignment = ALIGN_RIGHT

            c_hours = ws.cell(sum_row, 5, total_hours)
            c_hours.number_format = "#,##0.0"
            c_hours.alignment = ALIGN_RIGHT

            for col_idx, amt in (
                (6, total_base),
                (7, total_kpi),
                (8, total_allowance),
                (9, total_adj),
                (10, total_net),
            ):
                cell = ws.cell(sum_row, col_idx, amt)
                cell.number_format = '#,##0" đ"'
                cell.alignment = ALIGN_RIGHT
        else:
            ws.merge_cells("A5:L5")
            empty_cell = ws.cell(5, 1, "Chưa có dữ liệu bảng lương.")
            empty_cell.font = FONT_MUTED
            empty_cell.alignment = ALIGN_CENTER
            empty_cell.border = THIN_BORDER
            ws.row_dimensions[5].height = 28

        _auto_fit_columns(ws, min_width=10, max_width=36, skip_rows={1, 2})
        ws.column_dimensions["A"].width = 7
        _configure_sheet_print(ws, landscape=True)

        buf = io.BytesIO()
        wb.save(buf)
        filename = f"bang-luong-{period or 'tat-ca'}.xlsx"
        return buf.getvalue(), filename


payslip_pdf_service = PayslipPdfService()
