from typing import Optional
from fastapi import APIRouter, Depends, Query, HTTPException
from sqlalchemy.orm import Session

from app.core.route import ResponseWrapperRoute
from app.core.database import get_db
from app.schemas.base_schema import ApiResponse
from app.schemas.vocabulary.dictionary import IpaBatchRequest, IpaBatchResponse, IpaItem
from app.services.vocabulary.dictionary_service import dictionary_service
from app.dependencies import get_current_active_user, require_non_guest

router = APIRouter(
    tags=["Dictionary"],
    prefix="/dictionary",
    route_class=ResponseWrapperRoute,
)

@router.get("/lookup", response_model=ApiResponse)
async def lookup_word(
    word: str = Query(..., min_length=1, max_length=150),
    context: Optional[str] = Query(None, max_length=400),
    db: Session = Depends(get_db),
    current_user=Depends(get_current_active_user)
):
    """
    **Tra từ điển từ đơn hoặc cụm từ (tự động lưu cache)**
    
    Tìm trong DB trước. Nếu là từ đơn chưa có, gọi Free Dictionary API hoặc AI và lưu DB.
    Hỗ trợ ngữ cảnh (`context`) để trả nghĩa tiếng Việt sát câu gốc và link audio phát âm (nếu có).
    """
    result = await dictionary_service.lookup_word(db, word, context=context)
    if not result:
        # Trả về 200 nhưng rỗng hoặc 404 tuỳ quy ước. Chọn 404 để frontend báo lỗi dễ hơn
        raise HTTPException(status_code=404, detail="Word not found in dictionary")
    
    return ApiResponse(
        data=result,
        message="Lookup successful"
    )


@router.post("/ipa", response_model=ApiResponse[IpaBatchResponse])
async def lookup_ipa(
    payload: IpaBatchRequest,
    db: Session = Depends(get_db),
    current_user=Depends(require_non_guest),
):
    """
    **Tra IPA US/UK cho nhiều từ hoặc câu (tối đa 20 chuỗi).**

    Thứ tự nguồn: cache DB -> Free Dictionary API -> Gemini. Câu/cụm từ được tra
    từng từ rồi ghép. Không tra được thì `ipa_us`/`ipa_uk` = null (không trả lại chính chữ).
    """
    items = await dictionary_service.lookup_ipa_batch(db, payload.texts)
    return ApiResponse(
        data=IpaBatchResponse(items=[IpaItem(**i) for i in items]),
        message="IPA lookup successful",
    )
