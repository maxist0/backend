"""Every session factory builds sessions that carry the organization binding.

The binding itself (row-level security) is tested against PostgreSQL in
`tests/integration/modules/organizations/test_row_level_security.py`.
"""

from app.core.database import OrgBoundSession, create_session_factory


def test_the_session_factory_builds_org_bound_sessions() -> None:
    session = create_session_factory()()

    assert isinstance(session.sync_session, OrgBoundSession)
    assert session.info == {}
