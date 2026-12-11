"""
Service: Flashcard AI
- extract: trích xuất từ vựng đáng học từ một đoạn văn bản
- enrich:  sinh IPA, từ loại, nghĩa Việt/Anh, câu ví dụ cho danh sách từ cho trước

Gọi Gemini REST qua httpx (cùng cách với dictionary_service). Kết quả chỉ là GỢI Ý,
không ghi DB; người dùng review rồi mới lưu qua endpoint bulk.
"""
import json
import logging
import os
import random
import re
from typing import List, Optional, Tuple

import httpx

from app.core.config import settings
from app.core.exceptions import APIException
from app.models.flashcard import WordType
from app.services.infra.gemini_client import call_gemini_json

logger = logging.getLogger(__name__)

_VALID_WORD_TYPES = {wt.value for wt in WordType}
_WORD_TYPE_ALIASES = {
    "adj": "adjective", "adv": "adverb", "n": "noun", "v": "verb",
    "phrasal verb": "phrase", "idiom": "phrase", "collocation": "phrase",
    "prep": "preposition", "conj": "conjunction", "pron": "pronoun",
}


def _normalize_word_type(value: Optional[str]) -> Optional[str]:
    if not value:
        return None
    v = str(value).strip().lower()
    v = _WORD_TYPE_ALIASES.get(v, v)
    return v if v in _VALID_WORD_TYPES else None


def _clean_ipa(value: Optional[str]) -> Optional[str]:
    if not value:
        return None
    v = str(value).strip().strip("/").strip()
    return v or None


class FlashcardAIService:
    async def generate(
        self,
        *,
        mode: str,
        text: Optional[str],
        words: Optional[List[str]],
        max_items: int,
        level: Optional[str],
        topic: Optional[str],
    ) -> List[dict]:
        api_key = settings.GEMINI_API_KEY or os.environ.get("GEMINI_API_KEY")
        if not api_key:
            raise APIException(
                status_code=503,
                code="AI_NOT_CONFIGURED",
                message="Dịch vụ AI chưa được cấu hình (thiếu GEMINI_API_KEY).",
            )

        prompt = self._build_prompt(mode, text, words, max_items, level, topic)
        raw_items = await self._call_gemini(api_key, prompt)
        return self._sanitize(raw_items, mode, words, max_items)

    # ------------------------------------------------------------------
    def _build_prompt(self, mode, text, words, max_items, level, topic) -> str:
        schema = (
            "Return ONLY a raw JSON array (no markdown). Each element is an object with string keys: "
            "'word' (lowercase base form, or the phrase), "
            "'ipa' (IPA without slashes, empty string if unsure), "
            "'word_type' (one of: noun, verb, adjective, adverb, pronoun, preposition, conjunction, "
            "interjection, phrase), "
            "'definition_vi' (concise Vietnamese meaning fitting this context), "
            "'definition_en' (short, clear English definition), "
            "'example_sentence' (one natural English example sentence). "
            "Never invent words that are not real English."
        )
        level_hint = f" Target learner level: {level}." if level else ""
        topic_hint = f" Topic: {topic}." if topic else ""

        if mode == "enrich":
            word_list = "\n".join(f"- {w}" for w in (words or []))
            return (
                "You are an English vocabulary teacher for Vietnamese learners."
                f"{level_hint}{topic_hint} Create flashcard data for EXACTLY these words, "
                f"one object per word, keeping the given words:\n{word_list}\n\n{schema}"
            )

        return (
            "You are an English vocabulary teacher for Vietnamese learners."
            f"{level_hint}{topic_hint} From the text below, pick up to {max_items} useful, "
            "non-trivial words or phrases worth studying (skip very basic words, names and numbers). "
            "Give the definition that matches the meaning in the text.\n\n"
            f"TEXT:\n\"\"\"\n{text}\n\"\"\"\n\n{schema}"
        )

    async def _call_gemini(self, api_key: str, prompt: str) -> list:
        try:
            parsed = await call_gemini_json(prompt, temperature=0.3, timeout=45.0)
            if isinstance(parsed, dict):
                parsed = parsed.get("cards") or parsed.get("words") or parsed.get("items") or []
            return parsed if isinstance(parsed, list) else []
        except APIException:
            raise
        except Exception as e:
            logger.error("Flashcard AI unexpected error: %s", e)
            raise APIException(status_code=502, code="AI_FAILED", message="AI không phản hồi hợp lệ, vui lòng thử lại.")

    def _sanitize(self, raw_items: list, mode: str, words: Optional[List[str]], max_items: int) -> List[dict]:
        results: List[dict] = []
        seen = set()
        for item in raw_items:
            if not isinstance(item, dict):
                continue
            word = str(item.get("word", "")).strip()[:200]
            key = word.lower()
            if not word or key in seen:
                continue
            seen.add(key)
            results.append({
                "word": word,
                "ipa": _clean_ipa(item.get("ipa")),
                "word_type": _normalize_word_type(item.get("word_type")),
                "definition_vi": (str(item.get("definition_vi") or "").strip() or None),
                "definition_en": (str(item.get("definition_en") or "").strip() or None),
                "example_sentence": (str(item.get("example_sentence") or "").strip() or None),
            })
        limit = len(words) if mode == "enrich" and words else max_items
        return results[:limit]

    # ------------------------------------------------------------------
    # AI Study Quiz & Card Insight (with 100% deterministic fallback)
    # ------------------------------------------------------------------
    _FALLBACK_ENGLISH_DISTRACTORS = [
        "analyze", "considerable", "implement", "sustainable",
        "perspective", "collaborate", "efficient", "distinct",
        "contribute", "significant", "allocate", "emerge",
    ]
    _FALLBACK_VI_DISTRACTORS = [
        "phân tích một cách chi tiết",
        "có tính bền vững lâu dài",
        "triển khai kế hoạch thực tế",
        "mang lại góc nhìn mới mẻ",
        "phối hợp làm việc nhóm",
        "đạt hiệu quả tối ưu",
    ]

    async def generate_study_quiz(
        self,
        *,
        cards: list,
        question_count: int = 8,
        prefer_ai: bool = True,
    ) -> Tuple[str, List[dict]]:
        """Sinh bộ câu hỏi trắc nghiệm từ danh sách thẻ (ưu tiên Gemini AI, tự động fallback cục bộ)."""
        valid_cards = [c for c in cards if getattr(c, "word", None)]
        if not valid_cards:
            return "smart_local", []

        target_count = min(max(1, question_count), max(len(valid_cards) * 2, 3), 15)
        api_key = settings.GEMINI_API_KEY or os.environ.get("GEMINI_API_KEY")

        if prefer_ai and api_key:
            try:
                ai_items = await self._generate_quiz_with_gemini(
                    valid_cards, target_count
                )
                if ai_items:
                    return "ai", ai_items[:target_count]
            except Exception as exc:
                logger.warning("AI Study Quiz fallback to smart_local: %s", exc)

        return "smart_local", self._build_deterministic_quiz(
            valid_cards, target_count
        )

    async def _generate_quiz_with_gemini(
        self, cards: list, question_count: int
    ) -> List[dict]:
        sample = list(cards)
        if len(sample) > 20:
            sample = random.sample(sample, 20)

        vocab_lines = []
        card_by_word = {}
        for c in sample:
            w = str(c.word).strip()
            card_by_word[w.lower()] = c
            meaning = c.definition_vi or c.definition_en or ""
            ex = getattr(c, "example_sentence", None) or ""
            vocab_lines.append(f"- {w} | {meaning} | {ex}".strip())

        prompt = (
            "You are an English vocabulary coach creating an interactive Quizlet-style quiz for Vietnamese learners.\n"
            f"Create {question_count} diverse multiple-choice questions using ONLY target words from this deck:\n"
            + "\n".join(vocab_lines)
            + "\n\nReturn ONLY a raw JSON array (no markdown). Each item must have:\n"
            "- 'word': exact target word from the list above\n"
            "- 'question_type': one of 'contextual_mcq', 'cloze_sentence', 'synonym_usage'\n"
            "- 'prompt': natural English question or fill-in-the-blank sentence (use '_____' for blank)\n"
            "- 'options': array of EXACTLY 4 distinct choices (strings)\n"
            "- 'correct_index': integer 0..3 matching the single correct option\n"
            "- 'explanation_vi': concise Vietnamese explanation (1-2 sentences) why the answer fits\n"
            "- 'memory_tip': optional short Vietnamese mnemonic or usage cue\n"
            "Ensure distractors are plausible and same part of speech."
        )

        parsed = await call_gemini_json(prompt, temperature=0.35, timeout=30.0)
        if isinstance(parsed, dict):
            parsed = parsed.get("questions") or parsed.get("items") or []
        if not isinstance(parsed, list):
            return []

        sanitized: List[dict] = []
        for idx, item in enumerate(parsed):
            if not isinstance(item, dict):
                continue
            word_raw = str(item.get("word") or "").strip()
            matched_card = card_by_word.get(word_raw.lower())
            if not matched_card:
                continue
            options = [str(o).strip() for o in (item.get("options") or []) if str(o).strip()]
            # Deduplicate while preserving order
            dedup_opts: List[str] = []
            for opt in options:
                if opt not in dedup_opts:
                    dedup_opts.append(opt)
            if len(dedup_opts) != 4:
                continue
            try:
                correct_idx = int(item.get("correct_index"))
            except (TypeError, ValueError):
                continue
            if not (0 <= correct_idx < 4):
                continue
            q_type = str(item.get("question_type") or "contextual_mcq")
            if q_type not in ("contextual_mcq", "cloze_sentence", "definition_match", "synonym_usage"):
                q_type = "contextual_mcq"
            prompt_text = str(item.get("prompt") or "").strip()
            explanation = str(item.get("explanation_vi") or "").strip() or (
                matched_card.definition_vi or matched_card.definition_en or "Ghi nhớ từ trong ngữ cảnh."
            )
            if not prompt_text:
                continue
            sanitized.append({
                "id": f"ai-q-{idx + 1}-{matched_card.id}",
                "card_id": matched_card.id,
                "word": matched_card.word,
                "question_type": q_type,
                "prompt": prompt_text,
                "options": dedup_opts,
                "correct_index": correct_idx,
                "explanation_vi": explanation,
                "memory_tip": (str(item.get("memory_tip") or "").strip() or None),
            })

        return sanitized

    def _build_deterministic_quiz(
        self, cards: list, question_count: int
    ) -> List[dict]:
        """Sinh câu hỏi cục bộ đa dạng từ dữ liệu thẻ khi không dùng AI."""
        pool = list(cards)
        random.shuffle(pool)
        selected = [pool[i % len(pool)] for i in range(question_count)]
        questions: List[dict] = []

        all_words = [str(c.word).strip() for c in cards if getattr(c, "word", None)]
        all_meanings = [
            str(c.definition_vi or c.definition_en).strip()
            for c in cards
            if (getattr(c, "definition_vi", None) or getattr(c, "definition_en", None))
        ]

        for idx, card in enumerate(selected):
            word = str(card.word).strip()
            meaning = (card.definition_vi or card.definition_en or word).strip()
            example = getattr(card, "example_sentence", None)

            # Decide question flavor: cloze if word appears in example, otherwise alternate meaning <-> word
            can_cloze = bool(
                example and re.search(rf"\b{re.escape(word)}\b", example, flags=re.IGNORECASE)
            )
            if can_cloze and idx % 2 == 0:
                q_type = "cloze_sentence"
                masked = re.sub(
                    rf"\b{re.escape(word)}\b", "_____", example, count=1, flags=re.IGNORECASE
                )
                prompt_text = f"Điền từ thích hợp vào chỗ trống:\n\"{masked}\""
                correct_val = word
                distractor_pool = [w for w in all_words if w.lower() != word.lower()] + self._FALLBACK_ENGLISH_DISTRACTORS
            elif idx % 2 == 1 or len(all_meanings) < 2:
                q_type = "definition_match"
                prompt_text = f"Từ nào mang ý nghĩa: \"{meaning}\"?"
                correct_val = word
                distractor_pool = [w for w in all_words if w.lower() != word.lower()] + self._FALLBACK_ENGLISH_DISTRACTORS
            else:
                q_type = "contextual_mcq"
                prompt_text = f"Chọn nghĩa phù hợp nhất cho từ \"{word}\":"
                correct_val = meaning
                distractor_pool = [m for m in all_meanings if m.lower() != meaning.lower()] + self._FALLBACK_VI_DISTRACTORS

            distractors: List[str] = []
            for candidate in distractor_pool:
                if candidate.lower() != correct_val.lower() and candidate not in distractors:
                    distractors.append(candidate)
                if len(distractors) == 3:
                    break

            options = distractors + [correct_val]
            random.shuffle(options)
            correct_idx = options.index(correct_val)

            word_type_label = getattr(card.word_type, "value", card.word_type) if getattr(card, "word_type", None) else None
            tip = f"Từ loại: {word_type_label}" if word_type_label else None
            if getattr(card, "ipa", None):
                ipa_clean = str(card.ipa).strip("/")
                tip = f"{tip} • /{ipa_clean}/" if tip else f"Phiên âm: /{ipa_clean}/"

            questions.append({
                "id": f"local-q-{idx + 1}-{card.id}",
                "card_id": card.id,
                "word": word,
                "question_type": q_type,
                "prompt": prompt_text,
                "options": options,
                "correct_index": correct_idx,
                "explanation_vi": f"\"{word}\" có nghĩa là: {meaning}.",
                "memory_tip": tip,
            })

        return questions

    async def generate_card_insight(self, *, card) -> dict:
        """Sinh mẹo nhớ tiếng Việt, từ đồng nghĩa và collocations cho 1 thẻ."""
        word = str(card.word).strip()
        api_key = settings.GEMINI_API_KEY or os.environ.get("GEMINI_API_KEY")
        if api_key:
            try:
                wt = getattr(card.word_type, "value", card.word_type) if getattr(card, "word_type", None) else ""
                meaning = card.definition_vi or card.definition_en or ""
                prompt = (
                    "You are an English vocabulary tutor for Vietnamese learners. "
                    f"Give study insights for the word '{word}' ({wt}: {meaning}).\n"
                    "Return ONLY a JSON object with keys:\n"
                    "- 'memory_tip_vi': concise, memorable Vietnamese tip or root/sound association (1-2 sentences)\n"
                    "- 'synonyms': array of 3-4 English synonyms or related expressions\n"
                    "- 'collocations': array of 2-3 natural English collocations containing or pairing with this word\n"
                )
                parsed = await call_gemini_json(prompt, temperature=0.35, timeout=20.0)
                if isinstance(parsed, dict) and parsed.get("memory_tip_vi"):
                    return {
                        "card_id": card.id,
                        "word": word,
                        "memory_tip_vi": str(parsed["memory_tip_vi"]).strip(),
                        "synonyms": [str(s).strip() for s in (parsed.get("synonyms") or []) if str(s).strip()][:5],
                        "collocations": [str(c).strip() for c in (parsed.get("collocations") or []) if str(c).strip()][:4],
                        "source": "ai",
                    }
            except Exception as exc:
                logger.warning("AI Card Insight fallback to smart_local: %s", exc)

        return self._build_deterministic_insight(card)

    def _build_deterministic_insight(self, card) -> dict:
        word = str(card.word).strip()
        wt = getattr(card.word_type, "value", card.word_type) if getattr(card, "word_type", None) else "vocabulary"
        meaning = card.definition_vi or card.definition_en or "từ vựng trọng tâm"
        syllable_hint = f"đọc chậm theo /{str(card.ipa).strip('/')}/" if getattr(card, "ipa", None) else f"đánh vần {len(word)} ký tự"

        collocations: List[str] = []
        if getattr(card, "example_sentence", None):
            match = re.search(rf"(\b\w+\s+{re.escape(word)}|{re.escape(word)}\s+\w+\b)", card.example_sentence, flags=re.IGNORECASE)
            if match:
                collocations.append(match.group(0))
        if not collocations:
            collocations = [f"use {word} effectively", f"key {word}"]

        return {
            "card_id": card.id,
            "word": word,
            "memory_tip_vi": f"Hãy {syllable_hint} và tự đặt một câu ngắn gắn với nghĩa \"{meaning}\" ({wt}) để kích hoạt trí nhớ ngữ cảnh.",
            "synonyms": [wt] if wt != "vocabulary" else ["contextual term"],
            "collocations": collocations,
            "source": "smart_local",
        }


flashcard_ai_service = FlashcardAIService()
