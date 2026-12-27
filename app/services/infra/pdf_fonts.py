"""
Shared ReportLab Vietnamese font registration (Roboto).
Reused by certificate_service and payslip_pdf_service.
"""

import os
from pathlib import Path
from reportlab.pdfbase import pdfmetrics
from reportlab.pdfbase.ttfonts import TTFont

BACKEND_ROOT = str(Path(__file__).resolve().parents[3])
FONT_DIR = os.path.join(BACKEND_ROOT, "media", "fonts")
REGULAR_FONT_PATH = os.path.join(FONT_DIR, "Roboto-Regular.ttf")
BOLD_FONT_PATH = os.path.join(FONT_DIR, "Roboto-Bold.ttf")

REGULAR_FONT_NAME = "Helvetica"
BOLD_FONT_NAME = "Helvetica-Bold"


def _register_fonts() -> tuple[str, str]:
    reg = "Helvetica"
    bold = "Helvetica-Bold"
    registered = set(pdfmetrics.getRegisteredFontNames())

    if os.path.exists(REGULAR_FONT_PATH):
        try:
            if "Roboto" not in registered:
                pdfmetrics.registerFont(TTFont("Roboto", REGULAR_FONT_PATH))
            reg = "Roboto"
        except Exception as e:
            print(f"Error registering Roboto: {e}")

    if os.path.exists(BOLD_FONT_PATH):
        try:
            if "Roboto-Bold" not in registered:
                pdfmetrics.registerFont(TTFont("Roboto-Bold", BOLD_FONT_PATH))
            bold = "Roboto-Bold"
        except Exception as e:
            print(f"Error registering Roboto-Bold: {e}")

    return reg, bold


REGULAR_FONT_NAME, BOLD_FONT_NAME = _register_fonts()
