"""Proves the db_session/client fixtures work once a real table is mapped to Base.

A throwaway model registered on `Base` forces `Base.metadata.create_all` to
actually emit DDL (not the zero-table no-op it was before Task 2). If the
fixture's transaction/DDL ordering were wrong, this test would fail at setup.
"""

from sqlalchemy import String, select
from sqlalchemy.orm import Mapped, mapped_column

from echo.db import Base


class HarnessThing(Base):
    __tablename__ = "harness_things"

    id: Mapped[int] = mapped_column(primary_key=True)
    name: Mapped[str] = mapped_column(String(50))


async def test_db_session_create_all_and_roundtrip(db_session):
    db_session.add(HarnessThing(name="hello"))
    await db_session.flush()

    rows = (await db_session.execute(select(HarnessThing))).scalars().all()
    assert len(rows) == 1
    assert rows[0].name == "hello"


async def test_db_session_commit_is_contained(db_session):
    # Commit inside the test; the fixture's outer transaction still rolls back
    # at teardown, and the per-test schema is dropped, so nothing leaks.
    db_session.add(HarnessThing(name="committed"))
    await db_session.commit()

    rows = (await db_session.execute(select(HarnessThing))).scalars().all()
    assert [r.name for r in rows] == ["committed"]
