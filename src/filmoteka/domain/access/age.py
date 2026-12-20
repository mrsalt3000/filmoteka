"""Age-rating rules for child accounts, shared by all content endpoints."""

from __future__ import annotations

from typing import Any

from sqlalchemy import false as sa_false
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


_UNCONFIGURED_CHILD_MAX_AGE = -1


def child_max_age(user: User | None) -> int | None:
    """Return max age for a child account, ``None`` for non-child users.

    A child with a missing or unknown age_group gets ``-1`` so all age rules
    fail closed instead of silently becoming unrestricted.
    """
    if user is None or user.role != "child":
        return None
    if not user.age_group:
        return _UNCONFIGURED_CHILD_MAX_AGE
    return AGE_GROUP_MAX.get(user.age_group, _UNCONFIGURED_CHILD_MAX_AGE)


def is_age_allowed(age_rating: str | None, user: User | None) -> bool:
    """Whether *user* may see content with *age_rating*.

    Non-child users are unrestricted. Child accounts are restricted by their
    age_group; unknown rating labels and misconfigured children are denied.
    """
    max_age = child_max_age(user)
    if max_age is None:
        return True
    if max_age < 0:
        return False
    if not age_rating:
        return True
    value = AGE_RATING_VALUES.get(age_rating)
    return value is not None and value <= max_age


def age_rating_clause(column: Any, user: User | None) -> Any | None:
    """Return a SQLAlchemy boolean clause filtering *column* for the user.

    Returns ``None`` when no restriction applies (adult/anonymous/dev), and
    a false clause for a misconfigured child (fail closed).
    """
    max_age = child_max_age(user)
    if max_age is None:
        return None
    if max_age < 0:
        return sa_false()
    allowed = [r for r, v in AGE_RATING_VALUES.items() if v <= max_age]
    return or_(column.is_(None), column.in_(allowed))
