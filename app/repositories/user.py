from typing import Optional, List
from sqlalchemy.orm import Session
from sqlalchemy import and_, or_, func
from app.repositories.base import BaseRepository
from app.models.user import User, UserRole, UserStatus
from app.core.search import build_multi_token_ilike_filter
from app.core.security import get_password_hash, verify_password

from app.services.academic.enrollment_service import class_enrollment_service

from fastapi import HTTPException, status

class UserRepository(BaseRepository[User]):
    def __init__(self):
        super().__init__(User)
    
    def get_by_email(self, db: Session, email: str) -> Optional[User]:
        """Find an active (non-deleted) user by case-insensitive email."""
        normalized = (email or "").strip().lower()
        if not normalized:
            return None
        return (
            db.query(User)
            .filter(
                func.lower(User.email) == normalized,
                User.deleted_at.is_(None),
            )
            .first()
        )

    def get_by_supabase_uid(self, db: Session, supabase_uid: str) -> Optional[User]:
        """Find an active (non-deleted) user by Supabase user ID."""
        cleaned_uid = (supabase_uid or "").strip()
        if not cleaned_uid:
            return None
        return (
            db.query(User)
            .filter(
                User.supabase_uid == cleaned_uid,
                User.deleted_at.is_(None),
            )
            .first()
        )
    
    def create_user(self, db: Session, user_data: dict, default_class_id=None) -> User:
        try:
            # Hash password before creating
            if "password" in user_data:
                user_data["password_hash"] = get_password_hash(user_data.pop("password"))
            
            db_user = User(**user_data)
            
            db.add(db_user)
            db.flush()
            db.refresh(db_user)
            if user_data.get("role") == UserRole.STUDENT:
                if default_class_id is not None:
                    class_enrollment_service.create_auto_for_new_student(
                        db=db,
                        student_id=db_user.id,
                        default_class_id=default_class_id)
            return db_user
        except Exception as e:
            db.rollback()
            raise e
    
    def authenticate(self, db: Session, email: str, password: str) -> Optional[User]:
        user = self.get_by_email(db, email)
        if not user or not user.password_hash or not verify_password(password, user.password_hash):
            return None
        return user
    
    def update_password(self, db: Session, user: User, new_password: str) -> User:
        user.password_hash = get_password_hash(new_password)
        user.must_change_password = False
        user.is_first_login = False
        return user
    
    def get_users_by_role(self, db: Session, role: UserRole, skip: int = 0, limit: int = 100) -> List[User]:
        return (
            db.query(User)
            .filter(User.role == role, User.deleted_at.is_(None))
            .offset(skip)
            .limit(limit)
            .all()
        )
    
    def search_users(self, db: Session, query: str, skip: int = 0, limit: int = 100) -> List[User]:
        search_filter = build_multi_token_ilike_filter(
            query,
            [User.first_name, User.last_name, User.email, User.phone],
        )
        q = db.query(User).filter(User.deleted_at.is_(None))
        if search_filter is not None:
            q = q.filter(search_filter)
        return q.offset(skip).limit(limit).all()

# Initialize repository instance
user_repository = UserRepository()
