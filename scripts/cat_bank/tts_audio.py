"""Async Edge-TTS synthesizer + Cloudinary uploader for CAT Listening batches."""

from __future__ import annotations

import argparse
import asyncio
import hashlib
import json
import sys
from pathlib import Path
from typing import Any, Dict, List

BE_ROOT = Path(__file__).resolve().parents[2]
if str(BE_ROOT) not in sys.path:
    sys.path.insert(0, str(BE_ROOT))

from app.services.adaptive_quiz.cat_bank_service import synthesize_tts_mp3
from app.services.infra.cloudinary import upload_bytes_to_cloudinary

IELTS_VOICES = [
    "en-GB-SoniaNeural",
    "en-GB-RyanNeural",
    "en-AU-NatashaNeural",
    "en-AU-WilliamNeural",
    "en-US-JennyNeural",
    "en-US-GuyNeural",
]


def _pick_voice(index: int, explicit: str | None = None) -> str:
    if explicit and explicit in IELTS_VOICES:
        return explicit
    return IELTS_VOICES[index % len(IELTS_VOICES)]


async def process_batch_file(
    batch_path: Path,
    *,
    concurrency: int = 4,
) -> Dict[str, int]:
    items: List[Dict[str, Any]] = json.loads(batch_path.read_text(encoding="utf-8"))
    semaphore = asyncio.Semaphore(concurrency)
    uploaded = 0
    skipped = 0
    failed = 0

    async def _one(idx: int, item: Dict[str, Any]) -> None:
        nonlocal uploaded, skipped, failed
        if str(item.get("skill_area") or "").lower() != "listening":
            return
        existing_url = str(item.get("audio_url") or "")
        if existing_url.startswith("https://res.cloudinary.com/"):
            skipped += 1
            return
        transcript = str(item.get("transcript") or item.get("passage_text") or "").strip()
        if not transcript:
            failed += 1
            return
        voice = _pick_voice(idx, item.get("tts_voice"))
        digest = hashlib.sha256(f"{voice}:{transcript}".encode("utf-8")).hexdigest()[:12]
        public_id = f"cat_l_{digest}"

        async with semaphore:
            for attempt in range(3):
                try:
                    mp3_bytes = await synthesize_tts_mp3(transcript, voice=voice)
                    res = await asyncio.to_thread(
                        upload_bytes_to_cloudinary,
                        mp3_bytes,
                        public_id,
                        "cat_listening_audio",
                        "video",
                        True,
                    )
                    item["audio_url"] = res["file_url"]
                    item["tts_voice"] = voice
                    uploaded += 1
                    return
                except Exception as exc:
                    if attempt == 2:
                        print(f"[FAIL] {batch_path.name} #{idx + 1}: {exc}", flush=True)
                        failed += 1
                        return
                    await asyncio.sleep(1.5 * (attempt + 1))

    await asyncio.gather(*[_one(i, it) for i, it in enumerate(items)])
    batch_path.write_text(json.dumps(items, indent=2, ensure_ascii=False), encoding="utf-8")
    return {"uploaded": uploaded, "skipped": skipped, "failed": failed}


async def main_async(input_dir: Path, concurrency: int) -> int:
    paths = sorted(input_dir.glob("batch_*.json"))
    totals = {"uploaded": 0, "skipped": 0, "failed": 0}
    for p in paths:
        stats = await process_batch_file(p, concurrency=concurrency)
        for k in totals:
            totals[k] += stats[k]
        if stats["uploaded"] or stats["skipped"] or stats["failed"]:
            print(f"{p.name}: {stats}", flush=True)
    print(f"TOTAL AUDIO: {totals}", flush=True)
    return 0 if totals["failed"] == 0 else 1


def main() -> int:
    parser = argparse.ArgumentParser(description="Synthesize TTS MP3 and upload to Cloudinary")
    parser.add_argument("--input-dir", type=Path, default=BE_ROOT / "data" / "private_cat_bank")
    parser.add_argument("--concurrency", type=int, default=4)
    args = parser.parse_args()
    return asyncio.run(main_async(args.input_dir, args.concurrency))


if __name__ == "__main__":
    raise SystemExit(main())
