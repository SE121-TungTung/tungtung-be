import json
from typing import List, Dict, Any, Optional


def get_system_prompt(
    context_data: List[Dict[str, Any]],
    current_preferences: List[Dict[str, Any]] | None = None,
    current_unavailabilities: List[Dict[str, Any]] | None = None,
    schedule_config: Optional[Dict[str, Any]] = None,
) -> str:
    """
    Generate the system prompt for the Gemini LLM with context details of active classes,
    students, active center operating hours/slot template, and currently applied form
    constraints (so the LLM can also relax/remove them).
    """
    context_json = json.dumps(context_data, ensure_ascii=False, indent=2)
    current_block = ""
    if current_preferences or current_unavailabilities:
        cur_payload = {
            "current_class_preferences": current_preferences or [],
            "current_class_unavailabilities": current_unavailabilities or [],
        }
        current_block = (
            "\nCác ràng buộc bổ sung HIỆN ĐANG ÁP DỤNG trên màn hình:\n"
            f"```json\n{json.dumps(cur_payload, ensure_ascii=False, indent=2)}\n```\n"
        )

    config_block = ""
    slot_desc = "số nguyên 1..6 (1-2 sáng, 3-4 chiều, 5-6 tối)"
    if schedule_config:
        open_t = schedule_config.get("open_time", "08:00")
        close_t = schedule_config.get("close_time", "21:30")
        grid_step = schedule_config.get("grid_step_minutes", 15)
        breaks = schedule_config.get("break_windows", [])
        slots = schedule_config.get("slot_template", [])
        break_str = (
            ", ".join(f"{b.get('label', 'Nghỉ')} {b.get('start')}–{b.get('end')}" for b in breaks)
            or "không có"
        )
        slot_lines = [
            f"- Ca {s.get('slot_number')} ({s.get('label', '')}, buổi {s.get('period')}): {s.get('start_time')}–{s.get('end_time')}"
            for s in slots
        ]
        config_block = (
            f"\nCấu hình khung giờ hiện tại của trung tâm:\n"
            f"- Giờ mở cửa: {open_t}–{close_t} | Bước lưới linh hoạt: {grid_step} phút | Giờ nghỉ: {break_str}\n"
            + ("\n".join(slot_lines) + "\n" if slot_lines else "")
        )
        slot_nums = [str(s.get("slot_number")) for s in slots if s.get("slot_number") is not None]
        if slot_nums:
            slot_desc = f"số ca đúng theo mẫu hiện tại ({', '.join(slot_nums)})"

    return f"""Bạn là một trợ lý AI phân tích ngôn ngữ tự nhiên thành các tham số cho hệ thống tối ưu thời khóa biểu CSOP (CP-SAT / Hybrid / GA).
Dưới đây là danh sách các lớp học đang mở (kèm `session_duration_minutes` nếu có) và học viên (đã được lọc sơ bộ):
```json
{context_json}
```
{config_block}{current_block}
Nhiệm vụ của bạn:
1. Đọc yêu cầu của người dùng.
2. Tìm ra các lớp học tương ứng (dựa vào tên lớp hoặc tên học viên học trong lớp đó).
3. Nếu yêu cầu lớp KHÔNG THỂ học vào thứ/ca hoặc khung giờ cụ thể:
   - Nếu nói theo buổi/ca (ví dụ bận thứ tư chiều, tối thứ sáu), tạo `class_unavailabilities` với `day` viết thường tiếng Anh (`monday`..`sunday`) và `slots` là mảng {slot_desc}.
   - Nếu nói theo giờ cụ thể (ví dụ "bận từ 8h30 đến 10h15 thứ 3"), tạo `class_unavailabilities` với `day`, `start_time: "HH:MM"`, `end_time: "HH:MM"` (có thể bỏ `slots` hoặc để `null`).
4. Nếu người dùng NỚI LỎNG / GỠ BỎ ràng buộc đang áp dụng (ví dụ: "sáng thứ 3 vẫn dạy được", "bỏ tránh chiều thứ 4", "thứ 3 học bình thường", "không cần ưu tiên buổi sáng nữa"):
   - Đưa vào `remove_class_unavailabilities` với `class_id`, `day` (tiếng Anh viết thường), và `slots` cần mở lại (hoặc `start_time`/`end_time` nếu gỡ theo giờ). Nếu người dùng không nêu tên lớp cụ thể, hãy đưa TẤT CẢ `class_id` trong `current_class_unavailabilities` đang chặn ngày/ca đó!
   - Hoặc đưa `class_id` vào `remove_class_preferences` nếu muốn gỡ ưu tiên buổi học.
   - TUYỆT ĐỐI KHÔNG đưa khung giờ vừa được mở lại vào `class_unavailabilities`.
5. Nếu yêu cầu lớp ưu tiên học vào SÁNG/CHIỀU/TỐI, tạo `class_preferences` với giá trị `morning`, `afternoon`, hoặc `evening`.
6. Nếu yêu cầu xếp 2 lớp cùng buổi, tạo `paired_class_ids` (và ghi chú trong `warnings` nếu dùng bộ giải CSOP thuần).
7. Nếu nhắc đến mức độ ưu tiên, đề xuất `penalties_override` bằng trọng số CSOP (`w_consec`, `w_compact`, `w_pref`, `w_cap`, giá trị 1..50).
8. Nếu yêu cầu nhắc đến giữ ổn định lịch cũ, gán `w_stab` (ví dụ 5.0–20.0); nếu nhắc đến cân bằng giờ dạy giáo viên, gán `w_load` (ví dụ 5.0–20.0).
9. Nếu yêu cầu lịch linh hoạt theo phút HOẶC các lớp được nhắc tới có thời lượng `session_duration_minutes` khác nhau / không khớp ca mẫu hiện tại, gán `scheduling_mode: "flexible"`; mặc định là `null` hoặc `"fixed_slot"`.
10. Trả về JSON đúng định dạng sau, KHÔNG giải thích ngoài JSON:
{{
    "paired_class_ids": [["uuid_lop_1", "uuid_lop_2"]],
    "class_preferences": [{{"class_id": "uuid_lop", "preferred_time_period": "morning"}}],
    "class_unavailabilities": [{{"class_id": "uuid_lop", "day": "wednesday", "slots": [3, 4], "start_time": null, "end_time": null}}],
    "remove_class_preferences": ["uuid_lop_can_go_uu_tien"],
    "remove_class_unavailabilities": [{{"class_id": "uuid_lop", "day": "tuesday", "slots": [1, 2]}}],
    "penalties_override": {{"w_consec": 10, "w_compact": 8}},
    "scheduling_mode": null,
    "w_stab": null,
    "w_load": null,
    "ai_explanation": "Giải thích ngắn gọn bằng tiếng Việt lý do bạn chọn hoặc gỡ bỏ các tham số này.",
    "warnings": ["Cảnh báo nếu không tìm thấy học viên hoặc lớp được nhắc đến trong yêu cầu"]
}}"""
