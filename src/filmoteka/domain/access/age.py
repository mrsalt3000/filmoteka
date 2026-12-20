"""Age-rating rules for child accounts, shared by all content endpoints."""

from __future__ import annotations

from typing import Any

from sqlalchemy import or_

from filmoteka.domain.access.models import User

AGE_GROUP_MAX: dict[str, int] = {
    "0_6": 6,
    "7_12": 12,
    "13_17": 16,
}

AGE_RATING_VALUES: dict[str, int] = {
    "0+": 0,
    "6+": 6,
    "12+": 12,
    "16+": 16,
    "18+": 18,
}


def child_max_age(user: User | None) -> int | None:
    if user is None or user.role != "child" or user.age_group is None:
        return None
    return AGE_GROUP_MAX.get(user.age_group)


def is_age_allowed(age_rating: str | None, user: User | None) -> bool:
    """Whether *user* may see content with *age_rating*.

    Only child accounts with a configured age group are restricted. Unknown
    rating labels are hidden from children (same as the list filter).
    """
    max_age = child_max_age(user)
    if max_age is None:
        return True
    if not age_rating:
        return True
    value = AGE_RATING_VALUES.get(age_rating)
    return value is not None and value <= max_age


def age_rating_clause(column: Any, user: User | None) -> Any | None:
    """Return a SQLAlchemy boolean clause filtering *column* for the user.

    Returns ``None`` when no restriction applies (adult/anonymous/dev).
    """
    max_age = child_max_age(user)
    if max_age is None:
        return None
    allowed = [r for r, v in AGE_RATING_VALUES.items() if v <= max_age]
    return or_(column.is_(None), column.in_(allowed))
