from .academic import  Room, Course, ClassEnrollment, Class
from .user import User
from .session_attendance import AttendanceRecord, ClassSession
# from .assessment import QuestionBank, Test, TestQuestion, TestAttempt, TestResponse
from .file_upload import FileUpload
from .message import Message, MessageRecipient, ChatRoom, ChatRoomMember
from .exam_structure import ExamType, ExamStructure, ExamStructureSection, ExamStructurePart
from .test import Test, TestSection, TestSectionPart, QuestionBank, TestQuestion, TestAttempt, TestResponse, QuestionGroup
from .notification import Notification
from .kpi import (
    # Lotus KPI models
    KPITemplate, KPITemplateMetric, KPIPeriod, KPIRecord,
    KPIMetricResult, KPIApprovalLog, SupportCalcEntry,
    # Payroll models
    TeacherPayrollConfig, PayrollRun,
    KpiDispute, Salary, SalaryAdjustment
)
from .finance import Invoice, Payment, Refund, ReportExportJob, WalletTransaction
from .ga_schedule import GARun, GAScheduleProposal, TeacherUnavailability
from .recommendation import RecommendationLog
from .substitution import SubstitutionRequest
from .certificate import Certificate
from .chatbot_document import ChatbotDocument, DocCategory
from .class_post import ClassPost, ClassPostType
from .vocabulary import UserVocabulary
from .lead import Lead
from .class_post_comment import ClassPostComment
from .class_post_reaction import ClassPostReaction, ReactionType
from .class_post_view import ClassPostView
from .class_post_download import ClassPostDownload
from .pronunciation import PronunciationPractice, PronunciationPhonemeMastery, PronunciationAssessment, TargetType
from .flashcard import FlashcardDeck, Flashcard, FlashcardReview
from .self_study import UserCustomDeck, UserCustomCard, StudentMistake, StudentDailyGoal
from .pronunciation_word_list import PronunciationWordListItem, WordListSource
from .adaptive_quiz import (
    AdaptiveAssessmentAssignment,
    AdaptiveAssignmentStatus,
    AdaptiveQuizResponse,
    AdaptiveQuizSession,
    AdaptiveSessionPurpose,
    AdaptiveSessionStatus,
    AdaptiveStopReason,
)
from .pronunciation_practice_item import PronunciationPracticeItem
from .streak import StreakActivityType, StreakTier, UserDailyActivity, UserStreak
from .roadmap import (
    RoadmapEvent,
    RoadmapTemplate,
    RoadmapTemplateUnit,
    StudentRoadmap,
    StudentRoadmapUnit,
)
