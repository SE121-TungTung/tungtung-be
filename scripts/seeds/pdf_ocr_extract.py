"""Reusable local PDF OCR extractor using pypdfium2 + Windows WinRT OCR (or RapidOCR)."""

import argparse
import json
import re
import subprocess
import sys
import tempfile
from pathlib import Path
from typing import Any, Dict, List

import pypdfium2 as pdfium

if hasattr(sys.stdout, "reconfigure"):
    sys.stdout.reconfigure(encoding="utf-8")
if hasattr(sys.stderr, "reconfigure"):
    sys.stderr.reconfigure(encoding="utf-8")

WATERMARK_RE = re.compile(r"real\s+ielts\s+exams\s*[-–—]?\s*\d*", re.IGNORECASE)
WIN_OCR_PS1 = Path(__file__).resolve().with_name("win_ocr.ps1")


def parse_page_range(spec: str, total_pages: int) -> List[int]:
    """Parse 1-indexed page ranges like '42-58' or '42-50,55-58' into 0-based indices."""
    indices: List[int] = []
    for chunk in spec.split(","):
        chunk = chunk.strip()
        if not chunk:
            continue
        if "-" in chunk:
            start_s, end_s = chunk.split("-", 1)
            start = max(1, int(start_s.strip()))
            end = min(total_pages, int(end_s.strip()))
            indices.extend(range(start - 1, end))
        else:
            p = int(chunk)
            if 1 <= p <= total_pages:
                indices.append(p - 1)
    return indices


def reconstruct_lines_from_words(raw_lines: List[Dict[str, Any]]) -> List[Dict[str, Any]]:
    """Re-group OCR words by Y-center so inline boxes stay on their logical reading line."""
    boxes: List[Dict[str, Any]] = []
    for raw_line in raw_lines:
        raw_text = str(raw_line.get("text") or "").strip()
        if not raw_text or WATERMARK_RE.search(raw_text):
            continue
        for w in raw_line.get("words") or []:
            txt = str(w.get("text") or "").strip()
            if not txt:
                continue
            x = float(w["x"])
            y = float(w["y"])
            width = float(w["w"])
            height = max(1.0, float(w["h"]))
            boxes.append(
                {
                    "text": txt,
                    "x_min": round(x, 1),
                    "x_max": round(x + width, 1),
                    "y_min": round(y, 1),
                    "y_max": round(y + height, 1),
                    "y_center": round(y + height / 2.0, 1),
                    "height": round(height, 1),
                }
            )

    if not boxes:
        return []

    boxes.sort(key=lambda b: (b["y_center"], b["x_min"]))
    grouped: List[Dict[str, Any]] = []
    for box in boxes:
        placed = False
        for line in reversed(grouped[-5:]):
            avg_h = max(line["avg_height"], box["height"])
            if abs(box["y_center"] - line["y_center"]) <= max(12.0, avg_h * 0.6):
                line["boxes"].append(box)
                n = len(line["boxes"])
                line["y_center"] = sum(b["y_center"] for b in line["boxes"]) / n
                line["avg_height"] = sum(b["height"] for b in line["boxes"]) / n
                placed = True
                break
        if not placed:
            grouped.append({"y_center": box["y_center"], "avg_height": box["height"], "boxes": [box]})

    grouped.sort(key=lambda l: l["y_center"])
    out_lines: List[Dict[str, Any]] = []
    for line in grouped:
        sorted_boxes = sorted(line["boxes"], key=lambda b: b["x_min"])
        parts: List[str] = []
        for idx, b in enumerate(sorted_boxes):
            if idx == 0:
                parts.append(b["text"])
                continue
            prev = sorted_boxes[idx - 1]
            gap = b["x_min"] - prev["x_max"]
            # Preserve visible column separation for inline gaps/table headers while joining words
            if gap > max(26.0, line["avg_height"] * 1.15):
                parts.append(" | " + b["text"])
            else:
                parts.append(" " + b["text"])
        line_text = "".join(parts).strip()
        if line_text and not WATERMARK_RE.search(line_text):
            out_lines.append(
                {
                    "y": round(line["y_center"], 1),
                    "y_min": round(min(b["y_min"] for b in sorted_boxes), 1),
                    "y_max": round(max(b["y_max"] for b in sorted_boxes), 1),
                    "avg_height": round(line["avg_height"], 1),
                    "text": line_text,
                    "boxes": sorted_boxes,
                }
            )
    return out_lines


def extract_with_winrt(pdf_path: Path, indices: List[int], scale: float) -> List[Dict[str, Any]]:
    doc = pdfium.PdfDocument(str(pdf_path))
    pages_meta: Dict[str, Dict[str, Any]] = {}

    with tempfile.TemporaryDirectory(prefix="pdf_winrt_ocr_") as tmp_dir:
        tmp_path = Path(tmp_dir)
        for idx in indices:
            page_num = idx + 1
            pil_img = doc[idx].render(scale=scale).to_pil()
            img_name = f"page_{page_num:04d}.png"
            pil_img.save(tmp_path / img_name)
            pages_meta[img_name] = {
                "page": page_num,
                "width": pil_img.width,
                "height": pil_img.height,
            }

        raw_ocr_json = tmp_path / "win_ocr_raw.json"
        cmd = [
            "powershell",
            "-NoProfile",
            "-ExecutionPolicy",
            "Bypass",
            "-File",
            str(WIN_OCR_PS1),
            "-ImageDir",
            str(tmp_path),
            "-OutJson",
            str(raw_ocr_json),
        ]
        proc = subprocess.run(cmd, capture_output=True, text=True, check=False)
        if proc.returncode != 0:
            raise RuntimeError(f"win_ocr.ps1 failed: {proc.stderr or proc.stdout}")

        raw_pages = json.loads(raw_ocr_json.read_text(encoding="utf-8-sig"))
        if isinstance(raw_pages, dict):
            raw_pages = [raw_pages]

        pages_out: List[Dict[str, Any]] = []
        for entry in raw_pages:
            meta = pages_meta[entry["file"]]
            lines = reconstruct_lines_from_words(entry.get("lines") or [])
            pages_out.append(
                {
                    "page": meta["page"],
                    "width": meta["width"],
                    "height": meta["height"],
                    "lines": lines,
                    "raw_text": "\n".join(line["text"] for line in lines),
                }
            )
        pages_out.sort(key=lambda p: p["page"])
        return pages_out


def extract_with_rapidocr(pdf_path: Path, indices: List[int], scale: float) -> List[Dict[str, Any]]:
    import numpy as np
    from rapidocr_onnxruntime import RapidOCR

    doc = pdfium.PdfDocument(str(pdf_path))
    ocr = RapidOCR(use_cls=False)
    pages_out: List[Dict[str, Any]] = []

    for idx in indices:
        page_num = idx + 1
        pil_img = doc[idx].render(scale=scale).to_pil()
        res, _ = ocr(np.array(pil_img), use_cls=False)
        raw_lines = []
        for item in res or []:
            coords, txt = item[0], str(item[1]).strip()
            xs = [float(pt[0]) for pt in coords]
            ys = [float(pt[1]) for pt in coords]
            raw_lines.append(
                {
                    "text": txt,
                    "words": [
                        {
                            "text": txt,
                            "x": min(xs),
                            "y": min(ys),
                            "w": max(xs) - min(xs),
                            "h": max(ys) - min(ys),
                        }
                    ],
                }
            )
        lines = reconstruct_lines_from_words(raw_lines)
        pages_out.append(
            {
                "page": page_num,
                "width": pil_img.width,
                "height": pil_img.height,
                "lines": lines,
                "raw_text": "\n".join(line["text"] for line in lines),
            }
        )
        print(f"[RapidOCR] Page {page_num}: {len(lines)} lines")
    return pages_out


def extract_pdf(pdf_path: Path, page_spec: str, out_json: Path, scale: float, engine: str) -> None:
    if not pdf_path.exists():
        raise FileNotFoundError(f"PDF not found: {pdf_path}")

    doc = pdfium.PdfDocument(str(pdf_path))
    indices = parse_page_range(page_spec, len(doc))
    if not indices:
        raise ValueError(f"No valid pages resolved from '{page_spec}' (total={len(doc)})")

    if engine == "winrt":
        pages_out = extract_with_winrt(pdf_path, indices, scale)
    else:
        pages_out = extract_with_rapidocr(pdf_path, indices, scale)

    out_json.parent.mkdir(parents=True, exist_ok=True)
    out_json.write_text(json.dumps(pages_out, ensure_ascii=False, indent=2), encoding="utf-8")

    out_txt = out_json.with_suffix(".txt")
    txt_chunks = [f"=== PAGE {p['page']} ===\n{p['raw_text']}" for p in pages_out]
    out_txt.write_text("\n\n".join(txt_chunks) + "\n", encoding="utf-8")
    print(f"[OK] Extracted {len(pages_out)} pages via {engine}")
    print(f"[OK] Saved JSON: {out_json}")
    print(f"[OK] Saved TXT : {out_txt}")


def main() -> None:
    parser = argparse.ArgumentParser(description="Extract scanned PDF pages via local open-source OCR.")
    parser.add_argument("--pdf", required=True, help="Path to source PDF")
    parser.add_argument("--pages", required=True, help="1-indexed page range, e.g. 42-58")
    parser.add_argument("--out", required=True, help="Output JSON file path")
    parser.add_argument("--scale", type=float, default=2.5, help="Render scale factor (default: 2.5)")
    parser.add_argument("--engine", choices=["winrt", "rapidocr"], default="winrt", help="OCR engine")
    args = parser.parse_args()

    extract_pdf(Path(args.pdf), args.pages, Path(args.out), args.scale, args.engine)


if __name__ == "__main__":
    main()
