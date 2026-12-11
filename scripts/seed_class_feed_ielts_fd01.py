"""
Idempotent seed script for IELTS-FD-01 class feed (posts, materials, comments, reactions, views, downloads).
Run from tungtung-be:
    .\\venv\\Scripts\\python.exe scripts/seed_class_feed_ielts_fd01.py
"""

from datetime import datetime, timedelta, timezone
from pathlib import Path
import sys

ROOT_DIR = Path(__file__).resolve().parent.parent
if str(ROOT_DIR) not in sys.path:
    sys.path.insert(0, str(ROOT_DIR))

from app.core.database import SessionLocal
from app.models.academic import Class, ClassEnrollment, EnrollmentStatus
from app.models.class_post import ClassPost, ClassPostType, MaterialCategory
from app.models.class_post_comment import ClassPostComment
from app.models.class_post_download import ClassPostDownload
from app.models.class_post_reaction import ClassPostReaction, ReactionType
from app.models.class_post_view import ClassPostView
from app.models.user import User


def seed_ielts_fd01_feed() -> None:
    db = SessionLocal()
    try:
        cls = db.query(Class).filter(Class.name.ilike("%IELTS-FD-01%")).first()
        if not cls:
            raise RuntimeError("Khong tim thay lop IELTS-FD-01 trong DB.")

        existing_count = (
            db.query(ClassPost)
            .filter(ClassPost.class_id == cls.id, ClassPost.deleted_at.is_(None))
            .count()
        )
        if existing_count > 0:
            print(f"IELTS-FD-01 ({cls.id}) da co {existing_count} bai viet. Bo qua seed.")
            return

        teacher = db.query(User).filter(User.id == cls.teacher_id).first()
        ta = db.query(User).filter(User.id == cls.ta_id).first() if cls.ta_id else teacher
        if not teacher:
            raise RuntimeError("Khong tim thay giang vien chu nhiem cua lop IELTS-FD-01.")
        if not ta:
            ta = teacher

        students = (
            db.query(User)
            .join(ClassEnrollment, ClassEnrollment.student_id == User.id)
            .filter(
                ClassEnrollment.class_id == cls.id,
                ClassEnrollment.status == EnrollmentStatus.ACTIVE,
                ClassEnrollment.deleted_at.is_(None),
                User.deleted_at.is_(None),
            )
            .order_by(User.email.asc())
            .all()
        )
        if not students:
            raise RuntimeError("Khong tim thay hoc vien active nao trong lop IELTS-FD-01.")

        now = datetime.now(timezone.utc)

        def dt(days_ago: int, hours: int = 0) -> datetime:
            return now - timedelta(days=days_ago, hours=hours)

        posts_spec = [
            {
                "key": "pinned_midterm",
                "author": teacher,
                "title": "[Quan trọng] Lịch kiểm tra giữa khóa IELTS Foundation — Tuần 6",
                "content": (
                    "Chào cả lớp IELTS-FD-01,\n\n"
                    "Tuần 6 lớp mình sẽ làm bài Progress Test đủ 4 kỹ năng (Listening, Reading, Writing Task 1 & 2, Speaking 1-1 cùng TA).\n"
                    "- Thời gian: Thứ 7 tuần tới, 08:30 – 11:30.\n"
                    "- Hình thức: Làm trực tiếp trên hệ thống TungTung tại phòng học.\n\n"
                    "Các bạn xem kỹ file PDF lịch thi & quy chế phòng thi đính kèm bên dưới nhé. Có thắc mắc bình luận ngay dưới bài này."
                ),
                "post_type": ClassPostType.ANNOUNCEMENT,
                "material_category": None,
                "attachments": [
                    {
                        "file_name": "Lich_Thi_Giua_Khoa_IELTS_FD_01.pdf",
                        "file_url": "https://res.cloudinary.com/tungtung-demo/raw/upload/v1/class_materials/Lich_Thi_Giua_Khoa_IELTS_FD_01.pdf",
                        "file_size": 482300,
                        "mime_type": "application/pdf",
                    }
                ],
                "is_pinned": True,
                "pinned_at": dt(2, 2),
                "is_comment_locked": False,
                "is_edited": False,
                "created_at": dt(2, 4),
            },
            {
                "key": "pinned_slides",
                "author": teacher,
                "title": "Tổng hợp Slide bài giảng Tuần 1–5 (Listening, Reading & Grammar Core)",
                "content": (
                    "Cô tổng hợp toàn bộ slide lý thuyết 5 tuần đầu để lớp dễ ôn tập trước kỳ kiểm tra giữa khóa:\n"
                    "1. Cách xác định keywords & paraphrase trong Reading.\n"
                    "2. Phân biệt False vs Not Given và Yes/No/Not Given.\n"
                    "3. Cấu trúc câu phức & mệnh đề quan hệ cho Writing Band 6.0+."
                ),
                "post_type": ClassPostType.MATERIAL,
                "material_category": MaterialCategory.LECTURE_SLIDE,
                "attachments": [
                    {
                        "file_name": "IELTS_FD_01_Slides_Tuan_1_5.pdf",
                        "file_url": "https://res.cloudinary.com/tungtung-demo/raw/upload/v1/class_materials/IELTS_FD_01_Slides_Tuan_1_5.pdf",
                        "file_size": 3450120,
                        "mime_type": "application/pdf",
                    },
                    {
                        "file_name": "Grammar_Complex_Sentences_Deck.pptx",
                        "file_url": "https://res.cloudinary.com/tungtung-demo/raw/upload/v1/class_materials/Grammar_Complex_Sentences_Deck.pptx",
                        "file_size": 2180400,
                        "mime_type": "application/vnd.openxmlformats-officedocument.presentationml.presentation",
                    },
                ],
                "is_pinned": True,
                "pinned_at": dt(4, 1),
                "is_comment_locked": False,
                "is_edited": False,
                "created_at": dt(4, 3),
            },
            {
                "key": "pinned_rules",
                "author": ta,
                "title": "Nội quy nộp bài Writing & hướng dẫn dùng AI chấm sơ bộ",
                "content": (
                    "Hi cả lớp, TA Giang nhắc nhẹ quy trình nộp bài hàng tuần:\n"
                    "- Nộp trước 22:00 tối Chủ Nhật để cô An và TA chấm chữa chi tiết.\n"
                    "- Khuyến khích nộp thử trên mục Luyện Đề TungTung để xem AI gợi ý sửa lỗi ngữ pháp & từ vựng trước khi gửi bản hoàn chỉnh.\n"
                    "- Các bạn thả reaction 'Đã hiểu' để TA nắm sĩ số đã đọc nội quy nhé!"
                ),
                "post_type": ClassPostType.ANNOUNCEMENT,
                "material_category": None,
                "attachments": [],
                "is_pinned": True,
                "pinned_at": dt(9, 1),
                "is_comment_locked": False,
                "is_edited": False,
                "created_at": dt(9, 2),
            },
            {
                "key": "mat_exercise_reading",
                "author": teacher,
                "title": "Bài tập về nhà Tuần 5: Reading True/False/Not Given & Note Completion",
                "content": (
                    "Bài tập tuần này tập trung vào 2 dạng dễ mất điểm nhất ở Passage 1 & 2.\n"
                    "Các bạn làm bản PDF trước, sau đó đối chiếu với phiếu đáp án giải thích từng câu trong file Word nhé."
                ),
                "post_type": ClassPostType.MATERIAL,
                "material_category": MaterialCategory.EXERCISE,
                "attachments": [
                    {
                        "file_name": "Homework_Week5_Reading_TFNG_NoteCompletion.pdf",
                        "file_url": "https://res.cloudinary.com/tungtung-demo/raw/upload/v1/class_materials/Homework_Week5_Reading_TFNG_NoteCompletion.pdf",
                        "file_size": 912400,
                        "mime_type": "application/pdf",
                    },
                    {
                        "file_name": "Answer_Key_Explanation_Week5.docx",
                        "file_url": "https://res.cloudinary.com/tungtung-demo/raw/upload/v1/class_materials/Answer_Key_Explanation_Week5.docx",
                        "file_size": 318700,
                        "mime_type": "application/vnd.openxmlformats-officedocument.wordprocessingml.document",
                    },
                ],
                "is_pinned": False,
                "pinned_at": None,
                "is_comment_locked": False,
                "is_edited": False,
                "created_at": dt(1, 5),
            },
            {
                "key": "mat_audio_listening",
                "author": ta,
                "title": "Audio luyện nghe Section 1 & 2 (Form Completion & Map Labelling)",
                "content": (
                    "Mình gửi bộ 2 file nghe chuẩn tốc độ phòng thi + transcript đánh dấu các bẫy thường gặp (sửa lại thông tin, số điện thoại, đánh vần tên riêng).\n"
                    "Mẹo nhỏ: Nghe lần 1 không nhìn transcript, lần 2 vừa nghe vừa shadowing theo tốc độ người nói."
                ),
                "post_type": ClassPostType.MATERIAL,
                "material_category": MaterialCategory.AUDIO,
                "attachments": [
                    {
                        "file_name": "Track_01_Section1_Hotel_Booking.mp3",
                        "file_url": "https://res.cloudinary.com/tungtung-demo/raw/upload/v1/class_materials/Track_01_Section1_Hotel_Booking.mp3",
                        "file_size": 4620800,
                        "mime_type": "audio/mpeg",
                    },
                    {
                        "file_name": "Track_02_Section2_University_Campus_Map.mp3",
                        "file_url": "https://res.cloudinary.com/tungtung-demo/raw/upload/v1/class_materials/Track_02_Section2_University_Campus_Map.mp3",
                        "file_size": 5340200,
                        "mime_type": "audio/mpeg",
                    },
                    {
                        "file_name": "Transcript_Trap_Analysis_Sec1_2.pdf",
                        "file_url": "https://res.cloudinary.com/tungtung-demo/raw/upload/v1/class_materials/Transcript_Trap_Analysis_Sec1_2.pdf",
                        "file_size": 642100,
                        "mime_type": "application/pdf",
                    },
                ],
                "is_pinned": False,
                "pinned_at": None,
                "is_comment_locked": False,
                "is_edited": False,
                "created_at": dt(3, 6),
            },
            {
                "key": "mat_reference_vocab",
                "author": teacher,
                "title": "Bộ từ vựng Academic Word List (AWL) & Collocations Band 5.5–6.5",
                "content": (
                    "Cô đã cập nhật thêm cột ví dụ ngữ cảnh cho 150 từ vựng chủ đề Education, Environment và Technology.\n"
                    "File Excel có sẵn cột Self-check để các bạn tự lọc các từ chưa thuộc."
                ),
                "post_type": ClassPostType.MATERIAL,
                "material_category": MaterialCategory.REFERENCE,
                "attachments": [
                    {
                        "file_name": "IELTS_AWL_Collocations_Handbook.pdf",
                        "file_url": "https://res.cloudinary.com/tungtung-demo/raw/upload/v1/class_materials/IELTS_AWL_Collocations_Handbook.pdf",
                        "file_size": 1245000,
                        "mime_type": "application/pdf",
                    },
                    {
                        "file_name": "Vocabulary_Tracker_FD01.xlsx",
                        "file_url": "https://res.cloudinary.com/tungtung-demo/raw/upload/v1/class_materials/Vocabulary_Tracker_FD01.xlsx",
                        "file_size": 185400,
                        "mime_type": "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
                    },
                ],
                "is_pinned": False,
                "pinned_at": None,
                "is_comment_locked": False,
                "is_edited": True,
                "created_at": dt(5, 2),
            },
            {
                "key": "mat_video_pronunciation",
                "author": ta,
                "title": "Hướng dẫn phát âm đuôi -ed / -s và kỹ thuật nối âm (Connected Speech)",
                "content": (
                    "Tài liệu bổ trợ cho buổi Speaking cuối tuần: tổng hợp khẩu hình miệng, bảng quy tắc phát âm chuẩn IPA và bài tập đọc đoạn văn mẫu."
                ),
                "post_type": ClassPostType.MATERIAL,
                "material_category": MaterialCategory.VIDEO,
                "attachments": [
                    {
                        "file_name": "Speaking_Connected_Speech_Handout.pdf",
                        "file_url": "https://res.cloudinary.com/tungtung-demo/raw/upload/v1/class_materials/Speaking_Connected_Speech_Handout.pdf",
                        "file_size": 784200,
                        "mime_type": "application/pdf",
                    }
                ],
                "is_pinned": False,
                "pinned_at": None,
                "is_comment_locked": False,
                "is_edited": False,
                "created_at": dt(6, 4),
            },
            {
                "key": "ann_locked_makeup",
                "author": teacher,
                "title": "Thông báo lịch học bù buổi Thứ 5 (Chuyển sang 19:30 tối Thứ 7)",
                "content": (
                    "Lịch học bù đã được chốt trên thời khóa biểu chính thức của lớp.\n"
                    "Nếu bạn nào có lịch bận đột xuất vui lòng nhắn tin trực tiếp cho TA Giang để được gửi bản ghi buổi học."
                ),
                "post_type": ClassPostType.ANNOUNCEMENT,
                "material_category": None,
                "attachments": [],
                "is_pinned": False,
                "pinned_at": None,
                "is_comment_locked": True,
                "is_edited": False,
                "created_at": dt(8, 3),
            },
        ]

        created_posts: dict[str, ClassPost] = {}
        for spec in posts_spec:
            author = spec["author"]
            post = ClassPost(
                class_id=cls.id,
                author_id=author.id,
                title=spec["title"],
                content=spec["content"],
                post_type=spec["post_type"],
                material_category=spec["material_category"],
                attachments=spec["attachments"],
                is_pinned=spec["is_pinned"],
                pinned_at=spec["pinned_at"],
                is_comment_locked=spec["is_comment_locked"],
                is_edited=spec["is_edited"],
                created_at=spec["created_at"],
                updated_at=spec["created_at"],
                created_by=author.id,
                updated_by=author.id,
            )
            db.add(post)
            db.flush()
            created_posts[spec["key"]] = post

        # Comments (top-level + 1-level replies)
        comment_threads = [
            {
                "post_key": "pinned_midterm",
                "author": students[0],
                "content": "Cô ơi bài thi Speaking 1-1 sẽ kiểm tra theo bộ đề Part 1 & Part 2 mình đã luyện tuần 1–5 hay có chủ đề mới ạ?",
                "minutes_offset": 60,
                "is_edited": False,
                "replies": [
                    (
                        teacher,
                        "80% câu hỏi nằm trong 6 chủ đề quen thuộc của Tuần 1–5 (Hometown, Study, Hobbies, Describe a person/place), phần còn lại là câu follow-up mở rộng nhẹ thôi em nhé.",
                        20,
                        False,
                    ),
                    (
                        students[1 % len(students)],
                        "Dạ em cảm ơn cô ạ! Vậy em ôn kỹ lại note Part 2 tuần trước luôn.",
                        40,
                        False,
                    ),
                ],
            },
            {
                "post_key": "pinned_midterm",
                "author": students[2 % len(students)],
                "content": "Phòng thi mình vẫn giữ nguyên phòng B204 hay chuyển sang phòng máy ạ?",
                "minutes_offset": 40,
                "is_edited": False,
                "replies": [
                    (
                        ta,
                        "Vẫn ở phòng B204 và lớp mang theo laptop cá nhân để làm phần Reading/Listening/Writing trên TungTung nha bạn.",
                        15,
                        False,
                    )
                ],
            },
            {
                "post_key": "pinned_slides",
                "author": students[3 % len(students)],
                "content": "Slide tuần 3 về mệnh đề quan hệ không xác định rõ lắm ạ, em tải về xem lại rất dễ hiểu.",
                "minutes_offset": 90,
                "is_edited": False,
                "replies": [],
            },
            {
                "post_key": "pinned_rules",
                "author": students[4 % len(students)],
                "content": "TA ơi nộp xong trên hệ thống có cần gửi thêm link Google Docs vào nhóm không ạ?",
                "minutes_offset": 120,
                "is_edited": True,
                "replies": [
                    (
                        ta,
                        "Không cần đâu bạn ơi, nộp trực tiếp trên TungTung là cô và TA nhận được ngay rồi nhé.",
                        80,
                        False,
                    )
                ],
            },
            {
                "post_key": "mat_exercise_reading",
                "author": students[1 % len(students)],
                "content": "Câu 14 phần Note Completion điền '1995' hay 'in 1995' mới đúng yêu cầu ONE WORD AND/OR A NUMBER vậy cô?",
                "minutes_offset": 75,
                "is_edited": False,
                "replies": [
                    (
                        teacher,
                        "Trước chỗ trống đã có giới từ 'in' rồi nên đáp án chuẩn chỉ là '1995' thôi em nhé! Điền dư chữ 'in' sẽ bị tính sai đó.",
                        45,
                        False,
                    )
                ],
            },
            {
                "post_key": "mat_exercise_reading",
                "author": students[5 % len(students)],
                "content": "Đáp án giải thích file Word rất chi tiết luôn ạ, chỉ rõ đoạn paraphrase ở paragraph nào.",
                "minutes_offset": 30,
                "is_edited": False,
                "replies": [],
            },
            {
                "post_key": "mat_audio_listening",
                "author": students[6 % len(students)],
                "content": "Track 02 khúc 02:15 người nói đánh bẫy hướng rẽ trái xong đổi sang opposite the library, nghe lần 2 mới bắt được ạ.",
                "minutes_offset": 110,
                "is_edited": False,
                "replies": [
                    (
                        ta,
                        "Chuẩn bài đó bạn! Section 2 Map rất hay dùng 'used to be / initially / actually it's opposite...' để đổi hướng phút chót.",
                        50,
                        True,
                    )
                ],
            },
            {
                "post_key": "mat_reference_vocab",
                "author": students[7 % len(students)],
                "content": "File Excel có filter theo Band và chủ đề rất tiện tự học mỗi ngày 15 từ ạ.",
                "minutes_offset": 95,
                "is_edited": False,
                "replies": [],
            },
            {
                "post_key": "mat_video_pronunciation",
                "author": students[0],
                "content": "Phần nối âm phụ âm + nguyên âm ở trang 3 handout giúp em đọc câu trôi chảy hơn hẳn.",
                "minutes_offset": 65,
                "is_edited": False,
                "replies": [
                    (
                        ta,
                        "Bạn nhớ luyện thêm ở phần Luyện Phát Âm AI trên TungTung để xem điểm Accuracy từng âm luôn nhé!",
                        30,
                        False,
                    )
                ],
            },
        ]

        comment_count = 0
        for thread in comment_threads:
            post = created_posts[thread["post_key"]]
            c_time = post.created_at + timedelta(minutes=thread["minutes_offset"])
            parent = ClassPostComment(
                post_id=post.id,
                author_id=thread["author"].id,
                parent_comment_id=None,
                content=thread["content"],
                is_edited=thread["is_edited"],
                created_at=c_time,
                updated_at=c_time,
                created_by=thread["author"].id,
                updated_by=thread["author"].id,
            )
            db.add(parent)
            db.flush()
            comment_count += 1

            for r_author, r_content, r_offset, r_edited in thread["replies"]:
                r_time = c_time + timedelta(minutes=r_offset)
                reply = ClassPostComment(
                    post_id=post.id,
                    author_id=r_author.id,
                    parent_comment_id=parent.id,
                    content=r_content,
                    is_edited=r_edited,
                    created_at=r_time,
                    updated_at=r_time,
                    created_by=r_author.id,
                    updated_by=r_author.id,
                )
                db.add(reply)
                comment_count += 1

        # Reactions across posts (unique per post_id, user_id, reaction_type)
        reaction_count = 0
        post_list = list(created_posts.values())
        reaction_types = [
            ReactionType.LIKE.value,
            ReactionType.HEART.value,
            ReactionType.UNDERSTOOD.value,
        ]
        for idx, post in enumerate(post_list):
            reactors = students[: 5 + (idx % 3)]
            for s_idx, student in enumerate(reactors):
                r_type = reaction_types[(idx + s_idx) % len(reaction_types)]
                db.add(
                    ClassPostReaction(
                        post_id=post.id,
                        user_id=student.id,
                        reaction_type=r_type,
                        created_at=post.created_at + timedelta(minutes=15 + s_idx * 10),
                    )
                )
                reaction_count += 1
            if idx % 2 == 0 and students:
                extra_student = students[0]
                extra_type = ReactionType.UNDERSTOOD.value if idx != 0 else ReactionType.HEART.value
                # Only add if different from primary reaction for student 0
                primary_type = reaction_types[idx % len(reaction_types)]
                if extra_type != primary_type:
                    db.add(
                        ClassPostReaction(
                            post_id=post.id,
                            user_id=extra_student.id,
                            reaction_type=extra_type,
                            created_at=post.created_at + timedelta(minutes=45),
                        )
                    )
                    reaction_count += 1

        # Views (student views only, matching router policy)
        view_count = 0
        for idx, post in enumerate(post_list):
            num_viewers = min(len(students), 5 + (idx % 4))
            for s_idx in range(num_viewers):
                db.add(
                    ClassPostView(
                        post_id=post.id,
                        user_id=students[s_idx].id,
                        viewed_at=post.created_at + timedelta(hours=1, minutes=s_idx * 12),
                    )
                )
                view_count += 1

        # Downloads on posts with attachments
        download_count = 0
        for idx, post in enumerate(post_list):
            atts = post.attachments or []
            if not atts:
                continue
            for a_idx, att in enumerate(atts):
                downloaders = students[: 2 + ((idx + a_idx) % 3)]
                for s_idx, student in enumerate(downloaders):
                    db.add(
                        ClassPostDownload(
                            post_id=post.id,
                            user_id=student.id,
                            file_name=att["file_name"],
                            file_url=att["file_url"],
                            downloaded_at=post.created_at + timedelta(hours=2, minutes=s_idx * 15),
                        )
                    )
                    download_count += 1

        db.commit()
        print(
            f"Seed thanh cong cho lop {cls.name} ({cls.id}): "
            f"{len(post_list)} posts, {comment_count} comments, "
            f"{reaction_count} reactions, {view_count} views, {download_count} downloads."
        )
    except Exception:
        db.rollback()
        raise
    finally:
        db.close()


if __name__ == "__main__":
    seed_ielts_fd01_feed()
