import asyncio
import httpx
import json
import re
import os
import logging
import time
from typing import Dict, List, Optional, Tuple
from sqlalchemy.orm import Session
from app.models.dictionary import DictionaryWord
from app.core.config import settings
from app.core.exceptions import APIException
from app.services.infra.gemini_client import call_gemini_json

logger = logging.getLogger(__name__)

_TOKEN_RE = re.compile(r"[a-zA-Z]+(?:['\-][a-zA-Z]+)*")
MAX_TEXTS = 20
MAX_TOKENS_PER_TEXT = 40
MAX_ENRICH_CACHE = 512

# Cache tạm trong bộ nhớ cho nghĩa tiếng Việt / cụm từ theo ngữ cảnh và URL audio.
_LOOKUP_ENRICH_CACHE: Dict[str, dict] = {}
# Cache riêng cho bản dịch nhanh nhằm tránh đụng capacity hoặc lẫn với payload dict của từ.
_FAST_VI_CACHE: Dict[str, str] = {}
MAX_FAST_VI_CACHE = 1024
_GTX_COOLDOWN_UNTIL: float = 0.0
_GTX_COOLDOWN_SEC: float = 600.0


def reset_translation_cooldowns() -> None:
    """Xóa trạng thái cooldown của nguồn dịch nhanh (phục vụ kiểm thử)."""
    global _GTX_COOLDOWN_UNTIL
    _GTX_COOLDOWN_UNTIL = 0.0


def _set_fast_vi_cache(key: str, value: str) -> None:
    if len(_FAST_VI_CACHE) >= MAX_FAST_VI_CACHE:
        oldest = next(iter(_FAST_VI_CACHE), None)
        if oldest is not None:
            _FAST_VI_CACHE.pop(oldest, None)
    _FAST_VI_CACHE[key] = value


def _set_enrich_cache(key: str, value: dict) -> None:
    if len(_LOOKUP_ENRICH_CACHE) >= MAX_ENRICH_CACHE:
        oldest = next(iter(_LOOKUP_ENRICH_CACHE), None)
        if oldest is not None:
            _LOOKUP_ENRICH_CACHE.pop(oldest, None)
    _LOOKUP_ENRICH_CACHE[key] = value


def _clean_ipa(value: Optional[str]) -> Optional[str]:
    """Bỏ dấu / / bao quanh; trả None nếu rỗng."""
    if not value:
        return None
    v = str(value).strip().strip("/").strip()
    return v or None


class DictionaryService:
    async def _translate_vi_mymemory(self, clean: str) -> str:
        """Nguồn dịch dự phòng MyMemory khi Google GTX bị giới hạn tần suất (429)."""
        try:
            async with httpx.AsyncClient() as client:
                resp = await client.get(
                    "https://api.mymemory.translated.net/get",
                    params={"q": clean, "langpair": "en|vi"},
                    timeout=3.0,
                )
            if resp.status_code == 200:
                payload = resp.json()
                status_val = payload.get("responseStatus")
                translated = (
                    (payload.get("responseData") or {}).get("translatedText") or ""
                ).strip()
                if (
                    status_val == 200
                    and translated
                    and "MYMEMORY WARNING" not in translated.upper()
                    and translated.lower() != clean.lower()
                ):
                    return translated
        except Exception as e:
            logger.debug("MyMemory EN->VI translation failed for '%s': %s", clean, e)
        return ""

    async def _fast_translate_vi(self, text: str) -> str:
        """Dịch nhanh Anh -> Việt qua HTTP (<3s) với auto-fallback MyMemory khi GTX 429."""
        global _GTX_COOLDOWN_UNTIL

        clean = " ".join((text or "").strip().split())
        if not clean:
            return ""
        cache_key = clean.lower()
        cached = _FAST_VI_CACHE.get(cache_key)
        if cached is not None:
            return cached

        translated = ""
        if time.monotonic() >= _GTX_COOLDOWN_UNTIL:
            url = "https://translate.googleapis.com/translate_a/single"
            params = {
                "client": "gtx",
                "sl": "en",
                "tl": "vi",
                "dt": "t",
                "q": clean,
            }
            try:
                async with httpx.AsyncClient() as client:
                    resp = await client.get(url, params=params, timeout=2.2)
                    if resp.status_code == 200:
                        data = resp.json()
                        if isinstance(data, list) and data and isinstance(data[0], list):
                            candidate = "".join(
                                seg[0]
                                for seg in data[0]
                                if isinstance(seg, list) and seg and isinstance(seg[0], str)
                            ).strip()
                            if candidate:
                                translated = candidate
                    elif resp.status_code in (429, 403):
                        _GTX_COOLDOWN_UNTIL = time.monotonic() + _GTX_COOLDOWN_SEC
                        logger.warning(
                            "Google translate GTX rate-limited (%s), switching to MyMemory fallback for %ss.",
                            resp.status_code,
                            int(_GTX_COOLDOWN_SEC),
                        )
            except Exception as e:
                logger.debug("Fast EN->VI translation GTX failed for '%s': %s", clean, e)

        if not translated:
            translated = await self._translate_vi_mymemory(clean)

        if translated:
            _set_fast_vi_cache(cache_key, translated)
            return translated
        return ""

    async def _fetch_free_dictionary(self, word: str) -> Optional[list]:
        """Tra từ đơn từ Free Dictionary API với timeout ngắn."""
        url = f"https://api.dictionaryapi.dev/api/v2/entries/en/{word}"
        try:
            async with httpx.AsyncClient() as client:
                response = await client.get(url, timeout=3.0)
                if response.status_code == 200:
                    parsed = response.json()
                    if isinstance(parsed, list) and parsed:
                        return parsed
        except Exception as e:
            logger.warning(f"Free dictionary API error: {e}")
        return None

    def _compose_phrase_ipa_from_db(self, db: Session, phrase: str) -> Tuple[Optional[str], Optional[str]]:
        """Ghép nhanh IPA US/UK từ các từ đơn đã có trong DB (không tốn network)."""
        tokens = [m.group(0).lower() for m in _TOKEN_RE.finditer(phrase or "")]
        if not tokens or len(tokens) > 8:
            return None, None
        rows = db.query(DictionaryWord).filter(DictionaryWord.word.in_(set(tokens))).all()
        row_map = {r.word: r for r in rows}
        us_parts: list[str] = []
        uk_parts: list[str] = []
        for tok in tokens:
            row = row_map.get(tok)
            if not row:
                return None, None
            us_val = _clean_ipa(row.ipa_us) or _clean_ipa(row.ipa)
            uk_val = _clean_ipa(row.ipa_uk) or _clean_ipa(row.ipa)
            if not us_val or not uk_val:
                return None, None
            us_parts.append(us_val)
            uk_parts.append(uk_val)
        return " ".join(us_parts), " ".join(uk_parts)

    async def lookup_word(
        self,
        db: Session,
        word: str,
        context: Optional[str] = None,
    ) -> Optional[dict]:
        clean = " ".join((word or "").strip().split())
        clean = re.sub(r"^[^a-zA-Z0-9']+|[^a-zA-Z0-9']+$", "", clean)
        if not clean:
            return None

        clean_lower = clean.lower()
        ctx_key = (context or "").strip()[:80].lower()
        is_phrase = " " in clean_lower

        # Cụm từ / collocation: chạy song song dịch nhanh + AI nhanh (gemini-2.5-flash thinkingBudget=0)
        if is_phrase:
            cache_key = f"phrase::{clean_lower}::{ctx_key}"
            cached = _LOOKUP_ENRICH_CACHE.get(cache_key)
            if cached:
                return dict(cached)

            fast_vi, ai_data = await asyncio.gather(
                self._fast_translate_vi(clean),
                self._lookup_ai(clean, context=context, timeout=6.5, max_models=2),
            )
            if ai_data:
                ipa_us = _clean_ipa(ai_data.get("ipa_us")) or _clean_ipa(ai_data.get("ipa"))
                ipa_uk = _clean_ipa(ai_data.get("ipa_uk")) or _clean_ipa(ai_data.get("ipa"))
                if not ipa_us or not ipa_uk:
                    db_us, db_uk = self._compose_phrase_ipa_from_db(db, clean_lower)
                    ipa_us = ipa_us or db_us
                    ipa_uk = ipa_uk or db_uk
                ipa = _clean_ipa(ai_data.get("ipa")) or ipa_us or ipa_uk or ""
                def_vi = (ai_data.get("definition_vi") or "").strip() or fast_vi
                payload = {
                    "word": clean,
                    "ipa": ipa,
                    "ipa_us": ipa_us,
                    "ipa_uk": ipa_uk,
                    "word_type": ai_data.get("word_type") or "phrase",
                    "definition_vi": def_vi,
                    "definition_en": ai_data.get("definition_en") or "",
                    "example_sentence": ai_data.get("example_sentence") or "",
                    "audio_url": None,
                }
                _set_enrich_cache(cache_key, payload)
                return dict(payload)

            if fast_vi:
                db_us, db_uk = self._compose_phrase_ipa_from_db(db, clean_lower)
                payload = {
                    "word": clean,
                    "ipa": db_us or db_uk or "",
                    "ipa_us": db_us,
                    "ipa_uk": db_uk,
                    "word_type": "phrase",
                    "definition_vi": fast_vi,
                    "definition_en": "",
                    "example_sentence": "",
                    "audio_url": None,
                }
                _set_enrich_cache(cache_key, payload)
                return dict(payload)

            return None

        # 1. Từ đơn: Tra trong DB cache
        existing = db.query(DictionaryWord).filter(DictionaryWord.word == clean_lower).first()
        if existing:
            enrich = await self._enrich_vi_and_audio(
                word=clean_lower,
                word_type=existing.word_type or "",
                definition_en=existing.definition_en or "",
                context=context,
                allow_slow_ai=False,
            )
            return {
                "word": existing.word,
                "ipa": existing.ipa or "",
                "ipa_us": existing.ipa_us or existing.ipa,
                "ipa_uk": existing.ipa_uk or existing.ipa,
                "word_type": existing.word_type or "",
                "definition_vi": enrich.get("definition_vi", ""),
                "definition_en": existing.definition_en or "",
                "example_sentence": existing.example_sentence or "",
                "audio_url": enrich.get("audio_url"),
            }

        # 2. Song song Free Dictionary API + dịch nhanh tiếng Việt khi chưa có trong DB
        data, fast_vi = await asyncio.gather(
            self._fetch_free_dictionary(clean_lower),
            self._fast_translate_vi(clean_lower),
        )

        ipa = ""
        ipa_us: Optional[str] = None
        ipa_uk: Optional[str] = None
        word_type = ""
        definition_en = ""
        definition_vi = ""
        example = ""
        audio_url: Optional[str] = None

        if not data or not isinstance(data, list):
            ai_data = await self._lookup_ai(clean_lower, context=context, timeout=6.0, max_models=2)
            if not ai_data:
                if not fast_vi:
                    return None
                return {
                    "word": clean_lower,
                    "ipa": "",
                    "ipa_us": None,
                    "ipa_uk": None,
                    "word_type": "",
                    "definition_vi": fast_vi,
                    "definition_en": "",
                    "example_sentence": "",
                    "audio_url": None,
                }

            ipa = ai_data.get("ipa", "") or ""
            ipa_us = _clean_ipa(ai_data.get("ipa_us"))
            ipa_uk = _clean_ipa(ai_data.get("ipa_uk"))
            word_type = ai_data.get("word_type", "") or ""
            definition_en = ai_data.get("definition_en", "") or ""
            definition_vi = (ai_data.get("definition_vi", "") or "").strip() or fast_vi
            example = ai_data.get("example_sentence", "") or ""
        else:
            entry = data[0]
            phonetics = entry.get("phonetics", [])
            ipa_us, ipa_uk, ipa = self._parse_phonetics(phonetics)
            audio_url = self._extract_audio_url(phonetics)
            ipa = ipa or ""

            meanings = entry.get("meanings", [])
            if meanings:
                first_meaning = meanings[0]
                word_type = first_meaning.get("partOfSpeech", "") or ""
                definitions = first_meaning.get("definitions", [])
                if definitions:
                    definition_en = definitions[0].get("definition", "") or ""
                    example = definitions[0].get("example", "") or ""

            if fast_vi and fast_vi.lower() != clean_lower:
                definition_vi = fast_vi
            elif definition_en:
                definition_vi = await self._fast_translate_vi(definition_en)

        # Tái sử dụng phiên âm chung từ Free Dictionary API mà không chặn request để gọi Gemini lần nữa
        clean_generic = _clean_ipa(ipa)
        ipa_us = _clean_ipa(ipa_us) or clean_generic
        ipa_uk = _clean_ipa(ipa_uk) or clean_generic
        ipa = clean_generic or ipa_us or ipa_uk or ""

        if not definition_vi:
            enrich = await self._enrich_vi_and_audio(
                word=clean_lower,
                word_type=word_type,
                definition_en=definition_en,
                context=context,
                audio_url=audio_url,
                allow_slow_ai=True,
            )
            definition_vi = enrich.get("definition_vi", "")
        else:
            cache_entry = {"definition_vi": definition_vi, "audio_url": audio_url}
            _set_enrich_cache(f"word::{clean_lower}::{ctx_key}", cache_entry)
            _set_enrich_cache(f"word_vi::{clean_lower}", cache_entry)

        # 3. Lưu xuống DB
        new_word = DictionaryWord(
            word=clean_lower,
            ipa=ipa,
            ipa_us=ipa_us,
            ipa_uk=ipa_uk,
            word_type=word_type,
            definition_en=definition_en,
            example_sentence=example,
            created_by=None,
            updated_by=None,
        )
        try:
            db.add(new_word)
            db.commit()
            db.refresh(new_word)
        except Exception:
            db.rollback()

        return {
            "word": clean_lower,
            "ipa": ipa,
            "ipa_us": ipa_us,
            "ipa_uk": ipa_uk,
            "word_type": word_type,
            "definition_vi": definition_vi,
            "definition_en": definition_en,
            "example_sentence": example,
            "audio_url": audio_url,
        }

    # ------------------------------------------------------------------
    # IPA US / UK & Audio
    # ------------------------------------------------------------------
    @staticmethod
    def _extract_audio_url(phonetics: list) -> Optional[str]:
        """Lấy URL MP3 phát âm từ Free Dictionary API (ưu tiên giọng US)."""
        fallback_url: Optional[str] = None
        for p in phonetics or []:
            raw = (p.get("audio") or "").strip()
            if not raw:
                continue
            if raw.startswith("//"):
                raw = f"https:{raw}"
            if not raw.startswith(("http://", "https://")):
                continue
            lower = raw.lower()
            if lower.endswith("-us.mp3") or "-us." in lower:
                return raw
            if not fallback_url:
                fallback_url = raw
        return fallback_url

    @staticmethod
    def _parse_phonetics(phonetics: list) -> Tuple[Optional[str], Optional[str], Optional[str]]:
        """Từ phonetics của Free Dictionary API -> (us, uk, generic). Phân giọng theo hậu tố audio."""
        us = uk = generic = None
        for p in phonetics or []:
            text = _clean_ipa(p.get("text"))
            if not text:
                continue
            audio = (p.get("audio") or "").lower()
            if audio.endswith("-us.mp3") or "-us." in audio:
                us = us or text
            elif audio.endswith("-uk.mp3") or "-uk." in audio or "-au." in audio:
                uk = uk or text
            else:
                generic = generic or text
        return us, uk, generic

    async def lookup_ipa_batch(self, db: Session, texts: List[str]) -> List[dict]:
        """
        Tra IPA US/UK cho nhiều từ/câu. Thứ tự: cache DB -> Free Dictionary API -> Gemini.
        Không bao giờ trả lại chính chữ làm IPA; không tìm được thì ipa_us/ipa_uk = None.
        """
        texts = [t for t in (texts or [])][:MAX_TEXTS]
        tokenized: List[List[str]] = []
        all_words: List[str] = []
        for t in texts:
            tokens = [m.group(0).lower() for m in _TOKEN_RE.finditer(t or "")][:MAX_TOKENS_PER_TEXT]
            tokenized.append(tokens)
            for w in tokens:
                if w not in all_words:
                    all_words.append(w)

        word_ipa = await self._resolve_words(db, all_words)

        results: List[dict] = []
        for text, tokens in zip(texts, tokenized):
            if not tokens:
                results.append({"text": text, "ipa_us": None, "ipa_uk": None, "source": "none"})
                continue
            us_parts = [word_ipa.get(w, (None, None, ""))[0] for w in tokens]
            uk_parts = [word_ipa.get(w, (None, None, ""))[1] for w in tokens]
            if all(us_parts) and all(uk_parts):
                src = "cache" if all(word_ipa[w][2] == "cache" for w in tokens) else "dictionary"
                if any(word_ipa[w][2] == "ai" for w in tokens):
                    src = "ai"
                results.append({
                    "text": text,
                    "ipa_us": " ".join(us_parts),
                    "ipa_uk": " ".join(uk_parts),
                    "source": src,
                })
            else:
                results.append({"text": text, "ipa_us": None, "ipa_uk": None, "source": "none"})
        return results

    async def _resolve_words(
        self, db: Session, words: List[str]
    ) -> Dict[str, Tuple[Optional[str], Optional[str], str]]:
        """Trả {word: (us, uk, source)} cho các từ tra được; ghi cache DB."""
        out: Dict[str, Tuple[Optional[str], Optional[str], str]] = {}
        if not words:
            return out

        rows = db.query(DictionaryWord).filter(DictionaryWord.word.in_(words)).all()
        row_map = {r.word: r for r in rows}
        need_ai: List[str] = []
        pending: Dict[str, dict] = {}  # từ cần tra dict API / AI

        for w in words:
            row = row_map.get(w)
            if row and row.ipa_us and row.ipa_uk:
                out[w] = (row.ipa_us, row.ipa_uk, "cache")
            else:
                pending[w] = {"row": row}

        # Free Dictionary API cho từ chưa có đủ US/UK
        for w, ctx in pending.items():
            us = uk = generic = None
            row = ctx["row"]
            if row:
                us, uk, generic = row.ipa_us, row.ipa_uk, _clean_ipa(row.ipa)
            else:
                try:
                    async with httpx.AsyncClient() as client:
                        resp = await client.get(
                            f"https://api.dictionaryapi.dev/api/v2/entries/en/{w}", timeout=5.0
                        )
                    if resp.status_code == 200:
                        entry = resp.json()[0]
                        us, uk, generic = self._parse_phonetics(entry.get("phonetics", []))
                        ctx["entry"] = entry
                except Exception as e:
                    logger.warning(f"Free dictionary API error for '{w}': {e}")
            ctx.update(us=us, uk=uk, generic=generic)
            if not (us and uk):
                need_ai.append(w)

        ai_map: Dict[str, Tuple[str, str]] = {}
        if need_ai:
            ai_map = await self._ai_ipa_for_words(need_ai)

        for w, ctx in pending.items():
            us, uk, generic = ctx["us"], ctx["uk"], ctx["generic"]
            source = "dictionary"
            pair = ai_map.get(w)
            if pair:
                if not us or not uk:
                    source = "ai"
                us = us or pair[0]
                uk = uk or pair[1]
            # Không phân biệt được giọng -> dùng phiên âm chung của dict API
            us = us or generic
            uk = uk or generic
            if not (us or uk):
                continue
            out[w] = (us, uk, source)
            self._save_word_ipa(db, w, ctx, us, uk, generic)
        return out

    @staticmethod
    def _save_word_ipa(db: Session, word: str, ctx: dict, us: Optional[str], uk: Optional[str], generic: Optional[str]) -> None:
        try:
            row = ctx.get("row")
            if row:
                row.ipa_us = us
                row.ipa_uk = uk
                row.ipa = row.ipa or generic or us or uk
            else:
                entry = ctx.get("entry") or {}
                word_type = ""
                definition_en = ""
                example = ""
                meanings = entry.get("meanings") or []
                if meanings:
                    word_type = meanings[0].get("partOfSpeech", "")
                    defs = meanings[0].get("definitions") or []
                    if defs:
                        definition_en = defs[0].get("definition", "")
                        example = defs[0].get("example", "")
                db.add(DictionaryWord(
                    word=word, ipa=generic or us or uk, ipa_us=us, ipa_uk=uk,
                    word_type=word_type, definition_en=definition_en,
                    example_sentence=example, created_by=None, updated_by=None,
                ))
            db.commit()
        except Exception:
            db.rollback()

    async def _ai_ipa_for_words(self, words: List[str]) -> Dict[str, Tuple[str, str]]:
        """Gemini: IPA GenAm (US) và RP (UK) cho danh sách từ. Lỗi AI -> {} (IPA là thông tin phụ)."""
        if not words:
            return {}
        prompt = (
            "You are a phonetics expert. For each English word below give the IPA transcription "
            "for American English (General American) and British English (Received Pronunciation). "
            "Use standard IPA symbols WITHOUT surrounding slashes. "
            "Return ONLY a raw JSON object mapping each given word (lowercase) to "
            "{\"us\": \"...\", \"uk\": \"...\"}. Skip words that are not real English words.\n\n"
            "WORDS:\n" + "\n".join(f"- {w}" for w in words)
        )
        try:
            data = await call_gemini_json(prompt, temperature=0.1, timeout=8.0, max_models=2)
        except APIException:
            return {}
        result: Dict[str, Tuple[str, str]] = {}
        if isinstance(data, dict):
            for w in words:
                item = data.get(w) or data.get(w.capitalize())
                if isinstance(item, dict):
                    us = _clean_ipa(item.get("us"))
                    uk = _clean_ipa(item.get("uk"))
                    if us and uk:
                        result[w] = (us, uk)
        return result

    async def _enrich_vi_and_audio(
        self,
        word: str,
        word_type: str,
        definition_en: str,
        context: Optional[str] = None,
        audio_url: Optional[str] = None,
        allow_slow_ai: bool = False,
    ) -> dict:
        """Lấy nghĩa tiếng Việt nhanh (cache bộ nhớ -> dịch nhanh HTTP -> fallback AI timeout ngắn)."""
        ctx_key = (context or "").strip()[:80].lower()
        cache_key = f"word::{word}::{ctx_key}"
        word_fallback_key = f"word_vi::{word}"
        cached = _LOOKUP_ENRICH_CACHE.get(cache_key) or _LOOKUP_ENRICH_CACHE.get(word_fallback_key)
        if cached:
            out = dict(cached)
            if audio_url and not out.get("audio_url"):
                out["audio_url"] = audio_url
            return out

        definition_vi = await self._fast_translate_vi(word)
        if (not definition_vi or definition_vi.lower() == word.lower()) and definition_en:
            translated_def = await self._fast_translate_vi(definition_en)
            if translated_def:
                definition_vi = translated_def

        if not definition_vi and allow_slow_ai:
            ctx_line = f"\nContext sentence: {context.strip()}" if context and context.strip() else ""
            def_line = f"\nEnglish meaning: {definition_en}" if definition_en else ""
            type_line = f" ({word_type})" if word_type else ""
            prompt = (
                f"Translate the meaning of '{word}'{type_line} into concise, natural Vietnamese "
                "(under 18 words, suitable for IELTS learners)."
                f"{def_line}{ctx_line}\n"
                'Return ONLY a raw JSON object: {"definition_vi": "..."}'
            )
            try:
                parsed = await call_gemini_json(prompt, temperature=0.1, timeout=3.0, max_models=1)
                if isinstance(parsed, dict) and isinstance(parsed.get("definition_vi"), str):
                    definition_vi = parsed["definition_vi"].strip()
            except Exception as e:
                logger.warning(f"Vietnamese enrichment failed for '{word}': {e}")

        entry = {"definition_vi": definition_vi, "audio_url": audio_url}
        if definition_vi or audio_url:
            _set_enrich_cache(cache_key, entry)
            _set_enrich_cache(word_fallback_key, entry)
        return entry

    async def _lookup_ai(
        self,
        word: str,
        context: Optional[str] = None,
        timeout: float = 4.5,
        max_models: int = 2,
    ) -> Optional[dict]:
        ctx_block = (
            f"\nContext where it appeared: \"{context.strip()}\""
            if context and context.strip()
            else ""
        )
        prompt = (
            f"You are an IELTS English-Vietnamese dictionary API. Provide the dictionary entry for '{word}'.{ctx_block}\n"
            "Return ONLY a raw JSON object (without markdown code blocks) with the following string keys: "
            "'word' (the word or phrase itself), "
            "'ipa' (the phonetic transcription without slashes), "
            "'ipa_us' (American IPA without slashes), "
            "'ipa_uk' (British IPA without slashes), "
            "'word_type' (one of: 'noun', 'verb', 'adjective', 'adverb', 'pronoun', 'preposition', 'conjunction', 'interjection', 'phrase'), "
            "'definition_vi' (concise, natural Vietnamese meaning matching the context if provided), "
            "'definition_en' (a short, clear English definition), "
            "'example_sentence' (a natural IELTS-style example sentence using the word or phrase)."
        )
        try:
            parsed = await call_gemini_json(
                prompt,
                temperature=0.1,
                timeout=timeout,
                max_models=max_models,
            )
            if isinstance(parsed, dict) and ("word" in parsed or "definition_en" in parsed or "definition_vi" in parsed):
                parsed.setdefault("word", word)
                return parsed
        except Exception as e:
            logger.warning(f"AI lookup failed for word {word}: {e}")
        return None

dictionary_service = DictionaryService()
