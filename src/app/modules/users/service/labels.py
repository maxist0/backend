"""Labels of the users module's entities, for references in other modules.

The audit search shows them instead of ids (`EntityKind.resolve`, ADR 0034).
"""

import uuid
from collections.abc import Mapping, Sequence

from sqlalchemy.ext.asyncio import AsyncSession

from app.core import EntityLabel
from app.modules.users import crud


def _uuids(ids: Sequence[str]) -> list[uuid.UUID]:
    """The ids that are UUIDs; any other string names no user."""
    parsed: list[uuid.UUID] = []
    for value in ids:
        try:
            parsed.append(uuid.UUID(value))
        except ValueError:
            continue
    return parsed


async def user_labels(
    db: AsyncSession, ids: Sequence[str]
) -> Mapping[str, EntityLabel]:
    """The display name, else the username, and the email of each user in `ids`.

    Args:
        db: The request's session.
        ids: User ids as strings.

    Returns:
        The label of each user found, by the id as given in canonical form.
    """
    rows = await crud.get_user_names(db, _uuids(ids))
    return {
        str(user_id): EntityLabel(display_name or username, description=email)
        for user_id, username, display_name, email in rows
    }
