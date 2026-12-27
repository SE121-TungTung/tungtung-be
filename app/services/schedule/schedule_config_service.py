"""Service managing center-wide schedule operating hours and slot templates."""

from __future__ import annotations

import json
import logging
import threading
import time as time_mod
from datetime import time
from typing import Dict, List, Optional, Tuple
from uuid import UUID

from sqlalchemy.orm import Session

from app.models.audit_log import AuditAction, AuditLog
from app.models.user import User
from app.schemas.schedule.schedule_config import (
    ScheduleConfigHistoryItem,
    ScheduleOperatingConfig,
    ScheduleOperatingConfigUpdate,
    SlotTemplateItem,
    _parse_hhmm,
)
from app.services.system.audit_log_service import audit_service
from app.services.system.system_setting_service import system_setting_service

logger = logging.getLogger(__name__)

SCHEDULE_CONFIG_KEY = "schedule.operating_hours"
_CACHE_TTL_SECONDS = 60.0

DEFAULT_SCHEDULE_CONFIG = ScheduleOperatingConfig(version=1)


def _time_to_minutes(t: time) -> int:
    return t.hour * 60 + t.minute


class ScheduleConfigService:
    """Thread-safe cached access to center schedule operating hours in system_settings."""

    def __init__(self, cache_ttl_seconds: float = _CACHE_TTL_SECONDS) -> None:
        self._lock = threading.Lock()
        self._cache: Optional[ScheduleOperatingConfig] = None
        self._cache_expires_at: float = 0.0
        self._cache_ttl_seconds = cache_ttl_seconds

    def invalidate_cache(self) -> None:
        with self._lock:
            self._cache = None
            self._cache_expires_at = 0.0

    def get_config(
        self,
        db: Optional[Session] = None,
        *,
        bypass_cache: bool = False,
    ) -> ScheduleOperatingConfig:
        """Read current operating hours config, falling back to DEFAULT_SCHEDULE_CONFIG."""
        now = time_mod.monotonic()
        if not bypass_cache:
            with self._lock:
                if self._cache is not None and now < self._cache_expires_at:
                    return self._cache.model_copy(deep=True)

        if db is None:
            return DEFAULT_SCHEDULE_CONFIG.model_copy(deep=True)

        raw = system_setting_service.get_setting(db, SCHEDULE_CONFIG_KEY)
        if raw is not None and not isinstance(raw, str):
            # Guard against mocked DB sessions returning MagicMock/non-string objects
            return DEFAULT_SCHEDULE_CONFIG.model_copy(deep=True)
        if not raw:
            config = DEFAULT_SCHEDULE_CONFIG.model_copy(deep=True)
        else:
            try:
                parsed = json.loads(raw)
                config = ScheduleOperatingConfig.model_validate(parsed)
            except Exception as exc:
                logger.warning(
                    "Invalid JSON/schema in system_settings[%s], falling back to default: %s",
                    SCHEDULE_CONFIG_KEY,
                    exc,
                )
                config = DEFAULT_SCHEDULE_CONFIG.model_copy(deep=True)

        with self._lock:
            self._cache = config.model_copy(deep=True)
            self._cache_expires_at = time_mod.monotonic() + self._cache_ttl_seconds

        return config.model_copy(deep=True)

    def update_config(
        self,
        db: Session,
        payload: ScheduleOperatingConfigUpdate,
        actor_id: Optional[UUID] = None,
    ) -> ScheduleOperatingConfig:
        """Persist a new schedule operating hours config, bump version, audit log, and refresh cache."""
        old_config = self.get_config(db, bypass_cache=True)
        new_version = old_config.version + 1
        new_config = ScheduleOperatingConfig(
            version=new_version,
            **payload.model_dump(),
        )

        system_setting_service.set_setting(
            db,
            SCHEDULE_CONFIG_KEY,
            new_config.model_dump_json(),
            description="Cấu hình khung giờ học, khoảng nghỉ và mẫu ca dạy của trung tâm",
        )

        # audit_logs.record_id is UUID while system_settings.id is Integer -> always pass record_id=None
        audit_service.log(
            db=db,
            action=AuditAction.UPDATE,
            table_name="system_settings",
            record_id=None,
            user_id=actor_id,
            old_values={"setting_key": SCHEDULE_CONFIG_KEY, "value": old_config.model_dump()},
            new_values={"setting_key": SCHEDULE_CONFIG_KEY, "value": new_config.model_dump()},
        )
        db.commit()

        self.invalidate_cache()
        with self._lock:
            self._cache = new_config.model_copy(deep=True)
            self._cache_expires_at = time_mod.monotonic() + self._cache_ttl_seconds

        return new_config.model_copy(deep=True)

    def get_history(
        self,
        db: Session,
        limit: int = 20,
    ) -> List[ScheduleConfigHistoryItem]:
        """Return recent saved versions of schedule.operating_hours from audit_logs."""
        fetch_limit = max(limit * 4, 50)
        rows = (
            db.query(AuditLog, User.first_name, User.last_name, User.email)
            .outerjoin(User, AuditLog.user_id == User.id)
            .filter(
                AuditLog.table_name == "system_settings",
                AuditLog.action == AuditAction.UPDATE,
            )
            .order_by(AuditLog.timestamp.desc())
            .limit(fetch_limit)
            .all()
        )
        items: List[ScheduleConfigHistoryItem] = []
        for log, first_name, last_name, email in rows:
            new_vals = log.new_values if isinstance(log.new_values, dict) else {}
            if new_vals.get("setting_key") != SCHEDULE_CONFIG_KEY:
                continue
            raw_cfg = new_vals.get("value")
            if not isinstance(raw_cfg, dict):
                continue
            try:
                cfg = ScheduleOperatingConfig.model_validate(raw_cfg)
            except Exception:
                continue
            old_vals = log.old_values if isinstance(log.old_values, dict) else {}
            prev_cfg = old_vals.get("value") if isinstance(old_vals.get("value"), dict) else None
            prev_version = prev_cfg.get("version") if isinstance(prev_cfg, dict) else None
            actor_name = f"{last_name or ''} {first_name or ''}".strip() or email or None
            items.append(
                ScheduleConfigHistoryItem(
                    audit_id=log.id,
                    version=cfg.version,
                    previous_version=int(prev_version) if isinstance(prev_version, int) else None,
                    changed_at=log.timestamp,
                    actor_id=log.user_id,
                    actor_name=actor_name,
                    config=cfg,
                )
            )
            if len(items) >= limit:
                break
        return items

    def get_time_slots(self, db: Optional[Session] = None) -> List[SlotTemplateItem]:
        return list(self.get_config(db).slot_template)

    def get_slot_map(self, db: Optional[Session] = None) -> Dict[int, Tuple[int, int]]:
        slots = self.get_time_slots(db)
        return {
            s.slot_number: (_parse_hhmm(s.start_time), _parse_hhmm(s.end_time))
            for s in slots
        }

    def get_operating_hours_minutes(self, db: Optional[Session] = None) -> Tuple[int, int]:
        cfg = self.get_config(db)
        return (_parse_hhmm(cfg.open_time), _parse_hhmm(cfg.close_time))

    def get_break_windows_minutes(
        self, db: Optional[Session] = None
    ) -> List[Tuple[int, int]]:
        cfg = self.get_config(db)
        return [(_parse_hhmm(bw.start), _parse_hhmm(bw.end)) for bw in cfg.break_windows]

    def get_period_ranges_minutes(
        self, db: Optional[Session] = None
    ) -> Dict[str, Tuple[int, int]]:
        cfg = self.get_config(db)
        return {p.key: (_parse_hhmm(p.start), _parse_hhmm(p.end)) for p in cfg.periods}

    def time_range_to_slots(
        self,
        start_t: time,
        end_t: time,
        config: Optional[ScheduleOperatingConfig] = None,
        db: Optional[Session] = None,
    ) -> List[int]:
        """Return sorted slot_numbers overlapping [start_t, end_t)."""
        cfg = config if config is not None else self.get_config(db)
        start_min = _time_to_minutes(start_t)
        end_min = _time_to_minutes(end_t)
        if start_min >= end_min:
            return []
        matched: List[int] = []
        for s in cfg.slot_template:
            s_start = _parse_hhmm(s.start_time)
            s_end = _parse_hhmm(s.end_time)
            if s_start < end_min and start_min < s_end:
                matched.append(s.slot_number)
        return sorted(matched)


schedule_config_service = ScheduleConfigService()
