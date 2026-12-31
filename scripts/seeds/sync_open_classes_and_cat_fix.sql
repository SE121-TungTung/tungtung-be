-- Idempotent PRD/STG DB sync script:
-- 1) Add approval workflow statuses to enrollment_status enum
-- 2) Fix draft explanation on CAT Listening question Sports Club Equipment Rental
-- 3) Create 4 realistic OPEN recruitment classes if not already present

ALTER TYPE enrollment_status ADD VALUE IF NOT EXISTS 'pending_approval';
ALTER TYPE enrollment_status ADD VALUE IF NOT EXISTS 'rejected';

UPDATE question_bank
SET explanation = 'The speaker states that all rented sports equipment must be returned to the front desk by ten p.m.'
WHERE id = 'b8dbe36c-b005-4b3e-bb6c-74a876d33e0b'
   OR explanation LIKE '%Wait, let''s fix the missing time%';

INSERT INTO classes (
    id, name, course_id, teacher_id, room_id,
    start_date, end_date, max_students, current_students,
    fee_amount, sessions_per_week, is_online, status, notes,
    preferred_slots, unavailable_slots, enforce_same_start_time
)
SELECT
    gen_random_uuid(),
    v.cls_name,
    c.id,
    t.id,
    CASE WHEN v.is_online THEN NULL ELSE r.id END,
    v.start_date::date,
    (v.start_date::date + INTERVAL '90 days')::date,
    20,
    0,
    c.fee_amount,
    v.spw,
    v.is_online,
    'open'::class_status,
    v.note,
    '[]'::jsonb,
    '[]'::jsonb,
    false
FROM (
    VALUES
        ('IELTS Foundation K27-01', 'IELTS Foundation', false, 3, '2027-01-18', 'Lớp nền tảng 4 kỹ năng, lịch học tối T2/T4/T6.'),
        ('Business Communication K27-01', 'Business Communication', true, 2, '2027-01-25', 'Giao tiếp công sở thực chiến Online, tối T3/T5.'),
        ('IELTS Intensive K27-01', 'IELTS Intensive', true, 3, '2027-02-01', 'Luyện thi tăng tốc mục tiêu 6.5+, học Online.'),
        ('High School IELTS Prep K27-01', 'High School IELTS Prep (THPT)', false, 2, '2027-02-08', 'Luyện thi IELTS kết hợp THPT Quốc gia, sáng T7/CN.')
) AS v(cls_name, course_name, is_online, spw, start_date, note)
JOIN courses c ON c.name = v.course_name AND c.status = 'active' AND c.deleted_at IS NULL
CROSS JOIN (
    SELECT id FROM users
    WHERE role = 'teacher' AND status = 'active' AND deleted_at IS NULL
    LIMIT 1
) t
LEFT JOIN (
    SELECT id FROM rooms WHERE deleted_at IS NULL LIMIT 1
) r ON true
WHERE NOT EXISTS (
    SELECT 1 FROM classes existing
    WHERE existing.name = v.cls_name AND existing.deleted_at IS NULL
);
