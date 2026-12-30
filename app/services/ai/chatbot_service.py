import httpx
import os
import logging
import time
import unicodedata
import json
from fastapi import HTTPException, UploadFile
from app.core import config
from app.core.metrics import record_ai_call

CHATBOT_SERVICE_URL = config.settings.CHATBOT_SERVICE_URL
CHATBOT_API_KEY = config.settings.CHATBOT_API_KEY

# Setup logging thay vì dùng print
logger = logging.getLogger(__name__)

VALID_AUDIENCES: tuple[str, ...] = ("public", "student", "teacher", "staff", "admin")
DEFAULT_DOCUMENT_AUDIENCE: list[str] = ["student", "teacher", "staff", "admin"]

ROLE_TO_AUDIENCES: dict[str, list[str]] = {
    "guest": ["public"],
    "guest_student": ["public"],
    "public": ["public"],
    "anonymous": ["public"],
    "general": ["public"],
    "student": ["public", "student"],
    "teacher": ["public", "teacher"],
    "ta": ["public", "teacher"],
    "office_admin": ["public", "staff"],
    "staff": ["public", "staff"],
    "center_admin": ["public", "student", "teacher", "staff", "admin"],
    "system_admin": ["public", "student", "teacher", "staff", "admin"],
    "admin": ["public", "student", "teacher", "staff", "admin"],
}


def normalize_audience(raw_audience: list[str] | str | None, fallback: list[str] | None = None) -> list[str]:
    default_list = list(fallback) if fallback is not None else list(DEFAULT_DOCUMENT_AUDIENCE)
    if raw_audience is None:
        return default_list
    items: list[str] = []
    if isinstance(raw_audience, str):
        s = raw_audience.strip()
        if s.startswith("[") and s.endswith("]"):
            try:
                parsed = json.loads(s)
                if isinstance(parsed, list):
                    items = [str(x).strip().lower() for x in parsed]
            except Exception:
                items = [x.strip().lower() for x in s.strip("[]").split(",") if x.strip()]
        else:
            items = [x.strip().lower() for x in s.split(",") if x.strip()]
    elif isinstance(raw_audience, (list, tuple, set)):
        items = [str(x).strip().lower() for x in raw_audience if str(x).strip()]

    valid_set = {x for x in items if x in VALID_AUDIENCES}
    ordered = [aud for aud in VALID_AUDIENCES if aud in valid_set]
    return ordered if ordered else default_list


def resolve_allowed_audiences(user_role: str | None) -> list[str]:
    role_key = (user_role or "guest").strip().lower()
    return list(ROLE_TO_AUDIENCES.get(role_key, ["public"]))


class ChatbotService:
    def __init__(self):
        self._http_client: httpx.AsyncClient | None = None

    def _get_http_client(self) -> httpx.AsyncClient:
        if self._http_client is None or self._http_client.is_closed:
            self._http_client = httpx.AsyncClient(
                limits=httpx.Limits(max_connections=100, max_keepalive_connections=50)
            )
        return self._http_client

    async def close(self) -> None:
        if self._http_client is not None and not self._http_client.is_closed:
            await self._http_client.aclose()
        self._http_client = None

    def _internal_headers(self) -> dict[str, str]:
        from app.core.logging_config import get_request_id

        headers: dict[str, str] = {}
        if CHATBOT_API_KEY:
            headers["x-api-key"] = CHATBOT_API_KEY
        req_id = get_request_id()
        if req_id and req_id != "-":
            headers["X-Request-ID"] = req_id
        return headers
    def _match_quick_chitchat(self, message: str) -> str | None:
        q = unicodedata.normalize('NFC', message.strip()).lower()
        for char in [".", ",", "?", "!", "\"", "'"]:
            q = q.replace(char, "")

        nfkd_form = unicodedata.normalize('NFKD', q)
        q_no_accents = "".join([c for c in nfkd_form if not unicodedata.combining(c)]).replace('đ', 'd').replace('Đ', 'D')

        greetings = {
            "xin chao", "hello", "hi", "chao", "chao ban", "chao ad", "chao chatbot",
            "hey", "alo", "e", "hello ad", "hello chatbot", "hi ad", "chao buoi sang",
            "chao buoi chieu", "chao buoi toi", "good morning", "good afternoon", "good evening"
        }
        thanks = {
            "cam on", "thank you", "thanks", "tks", "cam on ban", "cam on ad"
        }
        goodbyes = {
            "tam biet", "bye", "goodbye", "tam biet ad", "tam biet chatbot"
        }

        if q_no_accents in greetings:
            return "Xin chào! Tôi là trợ lý ảo TungTung AI. Tôi có thể giúp gì cho bạn hôm nay? Bạn có thể hỏi tôi các thông tin về lớp học, học phí hoặc nhờ tôi giải thích kiến thức tiếng Anh nhé!"
        elif q_no_accents in thanks:
            return "Dạ, không có gì ạ! Rất vui được hỗ trợ bạn. Chúc bạn học tập tốt và gặt hái nhiều kết quả cao nhé!"
        elif q_no_accents in goodbyes:
            return "Tạm biệt bạn nhé! Chúc bạn một ngày vui vẻ và hẹn gặp lại bạn trong những buổi học tới!"
        return None

    async def ask_bot(
        self,
        message: str,
        user_role: str,
        history: list = None,
        retrieval_mode: str = "hybrid_rerank",
        top_k: int = 4,
        user_id: str | None = None,
        auth_token: str | None = None,
        simulate_429: bool = False,
        client_key: str | None = None,
        catalog_snapshot: dict | None = None,
        agent_rpm_exceeded: bool = False,
        gateway_rpm_checked: bool = False,
        page_context: dict | None = None,
    ):
        """
        Gửi tin nhắn sang Chatbot Service (trả về reply, danh sách sources trích dẫn, ui_actions và tool_calls).
        """
        quick_reply = self._match_quick_chitchat(message)
        if quick_reply:
            return {
                "reply": quick_reply,
                "sources": [],
                "retrieval_mode": retrieval_mode,
                "mode": "quick_chitchat",
                "ui_actions": [],
                "tool_calls": [],
                "steps_used": 0,
                "llm_calls": 0,
            }

        url = f"{CHATBOT_SERVICE_URL}/message"
        allowed_audiences = resolve_allowed_audiences(user_role)
        payload = {
            "message": message,
            "user_role": user_role,
            "user_id": str(user_id) if user_id else None,
            "allowed_audiences": allowed_audiences,
            "history": history or [],
            "retrieval_mode": retrieval_mode,
            "top_k": top_k,
            "auth_token": auth_token,
            "simulate_429": simulate_429,
            "agent_rpm_exceeded": agent_rpm_exceeded,
            "gateway_rpm_checked": gateway_rpm_checked,
        }
        if client_key is not None:
            payload["client_key"] = client_key
        if catalog_snapshot is not None:
            payload["catalog_snapshot"] = catalog_snapshot
        if page_context is not None:
            payload["page_context"] = page_context

        from app.core.circuit_breaker import chatbot_cb
        from app.core.exceptions import APIException

        if await chatbot_cb.is_open():
            record_ai_call("chatbot", "ask", "circuit_open", 0.0)
            logger.warning("Chatbot Circuit Breaker OPEN - failing fast")
            raise APIException(
                status_code=503,
                code="CHATBOT_CIRCUIT_OPEN",
                message="Chatbot Service đang tạm gián đoạn (Circuit Breaker OPEN). Vui lòng thử lại sau giây lát.",
            )

        client = self._get_http_client()
        started = time.perf_counter()
        try:
            response = await client.post(
                url,
                json=payload,
                headers=self._internal_headers(),
                timeout=httpx.Timeout(connect=3.0, read=45.0, write=10.0, pool=5.0),
            )
            elapsed_ms = (time.perf_counter() - started) * 1000.0

            if response.status_code >= 500:
                await chatbot_cb.record_failure()
                record_ai_call("chatbot", "ask", "error", elapsed_ms)
                logger.error("Chatbot Server Error: HTTP %s %s", response.status_code, response.text[:200])
                return {"reply": "Xin lỗi, Chatbot đang gặp sự cố kỹ thuật.", "sources": []}
            if response.status_code != 200:
                record_ai_call("chatbot", "ask", "error", elapsed_ms)
                logger.error("Chatbot Error: HTTP %s %s", response.status_code, response.text[:200])
                return {"reply": "Xin lỗi, Chatbot đang gặp sự cố kỹ thuật.", "sources": []}

            await chatbot_cb.record_success()
            record_ai_call("chatbot", "ask", "success", elapsed_ms)
            return response.json()
        except httpx.TimeoutException as e:
            await chatbot_cb.record_failure()
            record_ai_call("chatbot", "ask", "timeout", (time.perf_counter() - started) * 1000.0)
            logger.error("Chatbot Connection Error: %s", e)
            raise APIException(
                status_code=503,
                code="CHATBOT_UNAVAILABLE",
                message="Không thể kết nối tới Chatbot Service",
            )
        except httpx.RequestError as e:
            await chatbot_cb.record_failure()
            record_ai_call("chatbot", "ask", "error", (time.perf_counter() - started) * 1000.0)
            logger.error("Chatbot Connection Error: %s", e)
            raise APIException(
                status_code=503,
                code="CHATBOT_UNAVAILABLE",
                message="Không thể kết nối tới Chatbot Service",
            )

    async def ask_bot_stream(
        self,
        message: str,
        user_role: str,
        history: list = None,
        retrieval_mode: str = "hybrid_rerank",
        top_k: int = 4,
        user_id: str | None = None,
        auth_token: str | None = None,
        simulate_429: bool = False,
        client_key: str | None = None,
        catalog_snapshot: dict | None = None,
        agent_rpm_exceeded: bool = False,
        gateway_rpm_checked: bool = False,
        page_context: dict | None = None,
    ):
        """
        Gửi tin nhắn dạng stream (SSE) sang Chatbot Service, bảo toàn cả token text,
        metadata sources trích dẫn và các sự kiện Agent (tool_call, ui_action, done).
        """
        quick_reply = self._match_quick_chitchat(message)
        if quick_reply:
            async def quick_generator():
                yield {"text": quick_reply, "sources": []}
                yield {"done": True, "mode": "quick_chitchat", "steps_used": 0, "llm_calls": 0}
            return quick_generator()

        url = f"{CHATBOT_SERVICE_URL}/message/stream"
        allowed_audiences = resolve_allowed_audiences(user_role)
        payload = {
            "message": message,
            "user_role": user_role,
            "user_id": str(user_id) if user_id else None,
            "allowed_audiences": allowed_audiences,
            "history": history or [],
            "retrieval_mode": retrieval_mode,
            "top_k": top_k,
            "auth_token": auth_token,
            "simulate_429": simulate_429,
            "agent_rpm_exceeded": agent_rpm_exceeded,
            "gateway_rpm_checked": gateway_rpm_checked,
        }
        if client_key is not None:
            payload["client_key"] = client_key
        if catalog_snapshot is not None:
            payload["catalog_snapshot"] = catalog_snapshot
        if page_context is not None:
            payload["page_context"] = page_context

        async def stream_generator():
            from app.core.circuit_breaker import chatbot_cb

            if await chatbot_cb.is_open():
                record_ai_call("chatbot", "stream", "circuit_open", 0.0)
                logger.warning("Chatbot Stream Circuit Breaker OPEN - failing fast")
                yield {"text": "Hệ thống Chatbot AI đang tạm gián đoạn để tự phục hồi. Vui lòng thử lại sau giây lát."}
                return

            headers = self._internal_headers()
            client = self._get_http_client()
            started = time.perf_counter()
            try:
                async with client.stream(
                    "POST",
                    url,
                    json=payload,
                    headers=headers,
                    timeout=httpx.Timeout(connect=3.0, read=60.0, write=10.0, pool=5.0),
                ) as response:
                    if response.status_code >= 500:
                        await chatbot_cb.record_failure()
                        record_ai_call("chatbot", "stream", "error", (time.perf_counter() - started) * 1000.0)
                        logger.error("Chatbot Stream Error: Status %s", response.status_code)
                        yield {"text": "Xin lỗi, Chatbot đang gặp sự cố kỹ thuật stream."}
                        return
                    if response.status_code != 200:
                        record_ai_call("chatbot", "stream", "error", (time.perf_counter() - started) * 1000.0)
                        logger.error("Chatbot Stream Error: Status %s", response.status_code)
                        yield {"text": "Xin lỗi, Chatbot đang gặp sự cố kỹ thuật stream."}
                        return
                    await chatbot_cb.record_success()
                    async for line in response.aiter_lines():
                        if line.startswith("data: "):
                            try:
                                data = json.loads(line[6:])
                                if any(
                                    k in data
                                    for k in ("sources", "text", "error", "tool_call", "ui_action", "done")
                                ):
                                    yield data
                            except json.JSONDecodeError:
                                continue
                    record_ai_call("chatbot", "stream", "success", (time.perf_counter() - started) * 1000.0)
            except httpx.TimeoutException as e:
                await chatbot_cb.record_failure()
                record_ai_call("chatbot", "stream", "timeout", (time.perf_counter() - started) * 1000.0)
                logger.error("Chatbot Stream Connection Error: %s", e)
                yield {"text": "Không thể kết nối tới Chatbot Service"}
            except httpx.RequestError as e:
                await chatbot_cb.record_failure()
                record_ai_call("chatbot", "stream", "error", (time.perf_counter() - started) * 1000.0)
                logger.error("Chatbot Stream Connection Error: %s", e)
                yield {"text": "Không thể kết nối tới Chatbot Service"}

        return stream_generator()

    async def trigger_ragas_benchmark(
        self,
        sample_size: int | None = None,
        use_llm_judge: bool = True,
    ):
        """
        Kích hoạt đánh giá định lượng RAGAs trên Chatbot Service.
        """
        url = f"{CHATBOT_SERVICE_URL}/evaluation/ragas-benchmark"
        params: dict = {"use_llm_judge": str(bool(use_llm_judge)).lower()}
        if sample_size:
            params["sample_size"] = sample_size
        client = self._get_http_client()
        try:
            response = await client.post(url, params=params, headers=self._internal_headers(), timeout=180.0)
            if response.status_code != 200:
                raise HTTPException(status_code=response.status_code, detail=response.text)
            return response.json().get("data", response.json())
        except httpx.RequestError as e:
            logger.error(f"Connection Error triggering RAGAs benchmark: {e}")
            raise HTTPException(status_code=503, detail="Không thể kết nối tới Chatbot Service")

    async def get_ragas_results(self):
        """
        Lấy bảng số liệu đánh giá định lượng RAGAs từ Chatbot Service.
        """
        url = f"{CHATBOT_SERVICE_URL}/evaluation/results"
        client = self._get_http_client()
        try:
            response = await client.get(url, headers=self._internal_headers(), timeout=60.0)
            if response.status_code != 200:
                raise HTTPException(status_code=response.status_code, detail=response.text)
            return response.json().get("data", response.json())
        except httpx.RequestError as e:
            logger.error(f"Connection Error fetching RAGAs results: {e}")
            raise HTTPException(status_code=503, detail="Không thể kết nối tới Chatbot Service")

    async def upload_document(
        self,
        file: UploadFile,
        doc_category: str = "business",
        audience: list[str] | None = None,
        audience_reviewed: bool = True,
    ):
        """
        Forward file từ Admin -> Main BE -> Chatbot Service kèm phân quyền audience.
        """
        url = f"{CHATBOT_SERVICE_URL}/upload"
        headers = self._internal_headers()
        normalized_aud = normalize_audience(audience)
        params = {
            "doc_category": doc_category,
            "audience": ",".join(normalized_aud),
            "audience_reviewed": str(bool(audience_reviewed)).lower(),
        }

        try:
            file_content = await file.read()
            files = {
                "file": (file.filename, file_content, file.content_type)
            }

            client = self._get_http_client()
            response = await client.post(url, files=files, headers=headers, params=params, timeout=60.0)

            if response.status_code != 200:
                detail_msg = ""
                try:
                    err_json = response.json()
                    if isinstance(err_json, dict):
                        detail_msg = str(err_json.get("detail") or err_json.get("message") or "").strip()
                except Exception:
                    detail_msg = ""
                if not detail_msg:
                    detail_msg = response.text.strip() or "Lỗi khi upload tài liệu sang AI Server"
                raise HTTPException(status_code=response.status_code, detail=detail_msg)

            payload = response.json()
            if isinstance(payload, dict) and (payload.get("status") == "error" or not payload.get("doc_id")):
                err_msg = (
                    str(payload.get("message") or payload.get("detail") or "").strip()
                    or "AI Server không trả về mã tài liệu (doc_id)."
                )
                raise HTTPException(status_code=422, detail=err_msg)

            return payload

        except HTTPException:
            raise
        except httpx.TimeoutException as e:
            logger.error(f"Upload Timeout Error: {e}")
            raise HTTPException(
                status_code=504,
                detail="Hết thời gian chờ khi gửi tài liệu sang AI Server (timeout).",
            )
        except httpx.RequestError as e:
            logger.error(f"Upload Connection Error: {e}")
            raise HTTPException(
                status_code=503,
                detail="Không thể kết nối tới AI Server.",
            )
        except Exception as e:
            logger.error(f"Upload Error: {e}")
            raise HTTPException(status_code=500, detail="Lỗi khi upload tài liệu sang AI Server")
        finally:
            await file.seek(0)

    async def update_document_audience(
        self,
        doc_id: str,
        audience: list[str],
        audience_reviewed: bool = True,
    ):
        """
        Cập nhật danh sách audience cho tài liệu đã tồn tại trên AI Server (set_payload trong Qdrant).
        """
        url = f"{CHATBOT_SERVICE_URL}/documents/{doc_id}/audience"
        headers = self._internal_headers()
        normalized_aud = normalize_audience(audience, fallback=[])
        if not normalized_aud:
            raise HTTPException(status_code=400, detail="Danh sách audience không hợp lệ")

        client = self._get_http_client()
        try:
            response = await client.patch(
                url,
                json={"audience": normalized_aud, "audience_reviewed": bool(audience_reviewed)},
                headers=headers,
                timeout=30.0,
            )
            if response.status_code != 200:
                logger.error(f"Chatbot Update Audience Error: {response.text}")
                raise HTTPException(
                    status_code=response.status_code,
                    detail="Lỗi khi cập nhật quyền truy cập tài liệu trên AI Server",
                )
            return response.json()
        except httpx.RequestError as e:
            logger.error(f"Connection Error updating document audience: {e}")
            raise HTTPException(status_code=503, detail="Không thể kết nối tới Chatbot Service")

    async def delete_document(self, doc_id: str):
        """
        Gửi yêu cầu xóa document sang Chatbot Service
        """
        url = f"{CHATBOT_SERVICE_URL}/documents/{doc_id}"
        headers = self._internal_headers()
        client = self._get_http_client()
        try:
            response = await client.delete(url, headers=headers, timeout=30.0)
            if response.status_code != 200:
                logger.error(f"Chatbot Error: {response.text}")
                raise HTTPException(status_code=response.status_code, detail="Lỗi khi xoá tài liệu trên AI Server")
            return response.json()
        except httpx.RequestError as e:
            logger.error(f"Connection Error: {e}")
            raise HTTPException(status_code=503, detail="Không thể kết nối tới Chatbot Service")

    async def sync_documents_metadata(self, documents: list[dict]):
        """Đồng bộ metadata audience các tài liệu từ PostgreSQL sang Qdrant Cloud trên Chatbot Service."""
        url = f"{CHATBOT_SERVICE_URL}/documents/sync-metadata"
        headers = self._internal_headers()
        client = self._get_http_client()
        try:
            response = await client.post(
                url,
                json={"documents": documents},
                headers=headers,
                timeout=30.0,
            )
            if response.status_code != 200:
                logger.error(f"Chatbot Sync Metadata Error: {response.text}")
                raise HTTPException(
                    status_code=response.status_code,
                    detail="Lỗi khi đồng bộ metadata tài liệu sang AI Server",
                )
            return response.json()
        except httpx.RequestError as e:
            logger.error(f"Connection Error syncing document metadata: {e}")
            raise HTTPException(status_code=503, detail="Không thể kết nối tới Chatbot Service")


chatbot_service = ChatbotService()
