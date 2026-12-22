import io
import zipfile

from PIL import Image

from app.services.test.exam_ingestion_agent import (
    _extract_docx_images,
    _extract_image_regions,
    _extract_pdf_images,
)


def _make_png_bytes(width: int = 160, height: int = 120, color=(23, 86, 118)) -> bytes:
    import os

    raw_rgb = os.urandom(width * height * 3)
    img = Image.frombytes("RGB", (width, height), raw_rgb)
    buf = io.BytesIO()
    img.save(buf, format="PNG")
    return buf.getvalue()


def test_extract_docx_images_reads_media():
    png = _make_png_bytes()
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w") as zf:
        zf.writestr("word/document.xml", "<w:document/>")
        zf.writestr("word/media/image1.png", png)
        zf.writestr("word/media/tiny.png", b"tiny")
    assets = _extract_docx_images(buf.getvalue())
    assert len(assets) == 1
    assert assets[0]["source"] == "docx_embedded"
    assert assets[0]["data_url"].startswith("data:image/png;base64,")


def test_extract_pdf_images_reads_embedded_image():
    import pymupdf

    png = _make_png_bytes()
    doc = pymupdf.open()
    page = doc.new_page(width=400, height=400)
    page.insert_image(pymupdf.Rect(50, 50, 250, 200), stream=png)
    pdf_bytes = doc.tobytes()
    doc.close()

    assets = _extract_pdf_images(pdf_bytes)
    assert len(assets) == 1
    assert assets[0]["source"] == "pdf_embedded"
    assert assets[0]["page_number"] == 1
    assert assets[0]["data_url"].startswith("data:image/")


def test_extract_image_regions_crops_valid_box():
    png = _make_png_bytes(width=300, height=300)
    assets = _extract_image_regions(
        raw_bytes=png,
        file_name="exam.png",
        mime_type="image/png",
        visual_regions=[{"label": "Chart 1", "box_2d": [100, 100, 600, 600]}],
    )
    assert len(assets) == 1
    assert assets[0]["source"] == "image_crop"
    assert assets[0]["label"] == "Chart 1"
