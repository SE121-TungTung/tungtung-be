"""Lead service helpers (batch user resolution without N+1 queries)."""

from typing import Dict, List, Optional
import uuid

from sqlalchemy import func
from sqlalchemy.orm import Session

from app.models.lead import Lead
from app.models.user import User


def resolve_lead_user_ids(
    db: Session, leads: List[Lead]
) -> Dict[uuid.UUID, Optional[uuid.UUID]]:
    """Batch-resolve user_id for leads lacking lead.user_id via a single case-insensitive IN query."""
    missing_emails = list(
        {
            lead.email.strip().lower()
            for lead in leads
            if not getattr(lead, "user_id", None) and getattr(lead, "email", None)
        }
    )

    email_to_user_id: Dict[str, uuid.UUID] = {}
    if missing_emails:
        rows = (
            db.query(func.lower(User.email), User.id)
            .filter(
                func.lower(User.email).in_(missing_emails),
                User.deleted_at.is_(None),
            )
            .all()
        )
        email_to_user_id = {email_lower: uid for email_lower, uid in rows}

    return {
        lead.id: (
            lead.user_id
            or email_to_user_id.get((lead.email or "").strip().lower())
        )
        for lead in leads
    }
