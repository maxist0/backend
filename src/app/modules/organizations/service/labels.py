"""Labels of the organizations module's entities, for references in other modules.

Only organizations have one: roles and groups sit behind row-level security
per organization, so a batch across organizations cannot read their names
(ADR 0034).
"""

import uuid
from collections.abc import Mapping, Sequence

from sqlalchemy.ext.asyncio import AsyncSession

from app.core import EntityLabel
from app.modules.organizations import crud


def _uuids(ids: Sequence[str]) -> list[uuid.UUID]:
    """The ids that are UUIDs; any other string names no organization."""
    parsed: list[uuid.UUID] = []
    for value in ids:
        try:
            parsed.append(uuid.UUID(value))
        except ValueError:
            continue
    return parsed


async def organization_labels(
    db: AsyncSession, ids: Sequence[str]
) -> Mapping[str, EntityLabel]:
    """The name of each existing organization in `ids`.

    Args:
        db: The request's session.
        ids: Organization ids as strings.

    Returns:
        The label of each organization found, by its id in canonical form.
    """
    found = await crud.get_organizations(db, _uuids(ids))
    return {str(org_id): EntityLabel(org.name) for org_id, org in found.items()}
