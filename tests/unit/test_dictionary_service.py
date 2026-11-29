import pytest
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, patch

from app.core.exceptions import APIException
from app.services.infra import gemini_client
from app.services.vocabulary.dictionary_service import (
    DictionaryService,
    _FAST_VI_CACHE,
    _LOOKUP_ENRICH_CACHE,
    reset_translation_cooldowns,
)


@pytest.fixture(autouse=True)
def _clear_caches():
    _LOOKUP_ENRICH_CACHE.clear()
    _FAST_VI_CACHE.clear()
    gemini_client.reset_model_cooldowns()
    reset_translation_cooldowns()
    yield
    _LOOKUP_ENRICH_CACHE.clear()
    _FAST_VI_CACHE.clear()
    gemini_client.reset_model_cooldowns()
    reset_translation_cooldowns()


@pytest.mark.asyncio
async def test_lookup_word_skips_gemini_when_freedict_has_ipa_and_fast_translate_succeeds(
    mock_db_session,
):
    service = DictionaryService()
    mock_db_session.query.return_value.filter.return_value.first.return_value = None

    freedict_payload = [
        {
            "phonetics": [{"text": "/ˈkælsəˌfaɪd/", "audio": ""}],
            "meanings": [
                {
                    "partOfSpeech": "adjective",
                    "definitions": [
                        {
                            "definition": "Hardened from the deposit of calcium salts.",
                            "example": "",
                        }
                    ],
                }
            ],
        }
    ]

    with (
        patch.object(
            service,
            "_fetch_free_dictionary",
            new=AsyncMock(return_value=freedict_payload),
        ),
        patch.object(
            service,
            "_fast_translate_vi",
            new=AsyncMock(return_value="bị vôi hóa"),
        ),
        patch(
            "app.services.vocabulary.dictionary_service.call_gemini_json",
            new_callable=AsyncMock,
        ) as mock_gemini,
    ):
        result = await service.lookup_word(
            db=mock_db_session,
            word="calcified",
            context="the calcified block sat undisturbed",
        )

    assert result is not None
    assert mock_gemini.call_count == 0
    assert result["word"] == "calcified"
    assert result["ipa"] == "ˈkælsəˌfaɪd"
    assert result["ipa_us"] == "ˈkælsəˌfaɪd"
    assert result["ipa_uk"] == "ˈkælsəˌfaɪd"
    assert result["definition_vi"] == "bị vôi hóa"
    assert result["definition_en"] == "Hardened from the deposit of calcium salts."


@pytest.mark.asyncio
async def test_lookup_phrase_falls_back_to_fast_translate_when_gemini_unavailable(
    mock_db_session,
):
    service = DictionaryService()

    with (
        patch.object(
            service,
            "_fast_translate_vi",
            new=AsyncMock(return_value="chiếm phần lớn"),
        ),
        patch.object(
            service,
            "_lookup_ai",
            new=AsyncMock(return_value=None),
        ),
    ):
        result = await service.lookup_word(
            db=mock_db_session,
            word="account for",
            context="Services account for half the output.",
        )

    assert result is not None
    assert result["word"] == "account for"
    assert result["word_type"] == "phrase"
    assert result["definition_vi"] == "chiếm phần lớn"


@pytest.mark.asyncio
async def test_gemini_circuit_breaker_skips_503_model_on_subsequent_calls():
    tried_urls: list[str] = []

    class FakeAsyncClient:
        def __init__(self, *args, **kwargs):
            pass

        async def __aenter__(self):
            return self

        async def __aexit__(self, *args):
            return False

        async def post(self, url, **kwargs):
            tried_urls.append(url)
            if "gemini-2.5-flash" in url:
                return SimpleNamespace(
                    status_code=200,
                    json=lambda: {
                        "candidates": [
                            {"content": {"parts": [{"text": '{"ok": true}'}]}}
                        ]
                    },
                    text='{"ok": true}',
                )
            return SimpleNamespace(status_code=503, text="Service Unavailable")

    with (
        patch.object(gemini_client.settings, "GEMINI_API_KEY", "test-key"),
        patch.object(gemini_client.settings, "GEMINI_MODEL", "gemini-flash-lite-latest"),
        patch("app.services.infra.gemini_client.httpx.AsyncClient", FakeAsyncClient),
    ):
        first = await gemini_client.call_gemini_json("hello", timeout=1.0)
        assert first == {"ok": True}
        first_call_count = len(tried_urls)
        assert first_call_count >= 2

        tried_urls.clear()
        second = await gemini_client.call_gemini_json("hello again", timeout=1.0)
        assert second == {"ok": True}
        # Lần 2 không còn gọi lại các model đang cooldown 503 mà vào thẳng model khỏe mạnh
        assert len(tried_urls) == 1
        assert "gemini-2.5-flash" in tried_urls[0]


@pytest.mark.asyncio
async def test_gemini_circuit_breaker_raises_after_short_failure():
    class AlwaysFailClient:
        async def __aenter__(self):
            return self

        async def __aexit__(self, *args):
            return False

        async def post(self, url, **kwargs):
            return SimpleNamespace(status_code=503, text="overloaded")

    with (
        patch.object(gemini_client.settings, "GEMINI_API_KEY", "test-key"),
        patch("app.services.infra.gemini_client.httpx.AsyncClient", AlwaysFailClient),
    ):
        with pytest.raises(APIException) as exc:
            await gemini_client.call_gemini_json("test", timeout=1.0, max_models=2)
        assert exc.value.status_code == 503


@pytest.mark.asyncio
async def test_fast_translate_switches_to_mymemory_when_gtx_rate_limited(mock_db_session):
    service = DictionaryService()
    called_urls: list[str] = []

    class MockGtx429ThenMyMemoryClient:
        async def __aenter__(self):
            return self

        async def __aexit__(self, *args):
            return False

        async def get(self, url, **kwargs):
            called_urls.append(url)
            if "translate.googleapis.com" in url:
                return SimpleNamespace(status_code=429, text="Too Many Requests")
            return SimpleNamespace(
                status_code=200,
                json=lambda: {
                    "responseStatus": 200,
                    "responseData": {"translatedText": "thợ lặn bắt hải miên"},
                },
            )

    with (
        patch("app.services.vocabulary.dictionary_service.httpx.AsyncClient", MockGtx429ThenMyMemoryClient),
        patch.object(service, "_lookup_ai", new=AsyncMock(return_value=None)),
    ):
        mock_db_session.query.return_value.filter.return_value.all.return_value = []
        first = await service.lookup_word(
            db=mock_db_session,
            word="sponge divers.",
            context="Greek sponge divers sheltered near Antikythera.",
        )
        assert first is not None
        assert first["word"] == "sponge divers"
        assert first["definition_vi"] == "thợ lặn bắt hải miên"
        assert any("translate.googleapis.com" in u for u in called_urls)
        assert any("mymemory.translated.net" in u for u in called_urls)

        # Cụm từ thứ 2 không lặp lại GTX đang cooldown mà đi thẳng sang MyMemory
        called_urls.clear()
        second = await service.lookup_word(
            db=mock_db_session,
            word="bank transfer,",
            context="Pay by bank transfer.",
        )
        assert second is not None
        assert all("mymemory.translated.net" in u for u in called_urls)
