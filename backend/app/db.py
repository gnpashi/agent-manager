import os
from collections.abc import Iterator

from sqlalchemy import create_engine, event
from sqlalchemy.orm import DeclarativeBase, Session, sessionmaker

from .settings import get_settings


class Base(DeclarativeBase):
    pass


_engine = None
_SessionLocal: sessionmaker | None = None


def init_engine(url: str | None = None):
    global _engine, _SessionLocal
    url = url or get_settings().database_url
    if url.startswith("sqlite:///"):
        path = url.removeprefix("sqlite:///")
        if path and path != ":memory:":
            os.makedirs(os.path.dirname(os.path.abspath(path)), exist_ok=True)
    _engine = create_engine(url, connect_args={"check_same_thread": False})

    if url.startswith("sqlite"):

        @event.listens_for(_engine, "connect")
        def _fk_on(dbapi_conn, _):
            dbapi_conn.execute("PRAGMA foreign_keys=ON")
            # Two processes (admin app and user portal) share this file.
            dbapi_conn.execute("PRAGMA busy_timeout=5000")
            if ":memory:" not in url:
                dbapi_conn.execute("PRAGMA journal_mode=WAL")

    _SessionLocal = sessionmaker(bind=_engine, expire_on_commit=False)
    from . import models  # noqa: F401  (register tables)

    Base.metadata.create_all(_engine)
    _migrate_owners()
    # create_all adds indexes only with new tables; add newer ones to old databases.
    for table in Base.metadata.sorted_tables:
        for index in table.indexes:
            index.create(_engine, checkfirst=True)
    return _engine


def session_factory() -> sessionmaker:
    if _SessionLocal is None:
        init_engine()
    return _SessionLocal


def get_db() -> Iterator[Session]:
    db = session_factory()()
    try:
        yield db
    finally:
        db.close()


def _migrate_owners() -> None:
    """One agent per user (users.agent_id) became several (agent_owners)."""
    from sqlalchemy import select

    from .models import AgentOwner, User

    db = _SessionLocal()
    try:
        for u in db.scalars(select(User).where(User.agent_id.is_not(None))):
            if db.get(AgentOwner, u.agent_id) is None:
                db.add(AgentOwner(agent_id=u.agent_id, user_id=u.id))
            u.agent_id = None
        db.commit()
    finally:
        db.close()
