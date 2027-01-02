"""Shared SQLAlchemy search filter helpers."""

from __future__ import annotations

from typing import Any, Optional, Sequence

from sqlalchemy import and_, or_


def build_multi_token_ilike_filter(
    search: Optional[str],
    columns: Sequence[Any],
):
    """Build a case-insensitive AND-across-tokens / OR-across-columns filter.

    Each whitespace-separated token must match at least one column, so multi-word
    full names match regardless of word order (e.g. "Nam Trần Đức" or "Trần Đức Nam")
    and repeated whitespace is ignored.
    """
    tokens = [tok for tok in (search or "").strip().split() if tok]
    if not tokens or not columns:
        return None
    return and_(
        *[
            or_(*[col.ilike(f"%{tok}%") for col in columns])
            for tok in tokens
        ]
    )
