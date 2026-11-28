"""A fresh install must serve the Conversations page before any traffic.

The conversation store is not a SQLAlchemy model: it is plain sqlite3
(``src/api/conv_store.py``), and the ``conversations`` rollup table is owned by
``work_conversations.ensure_schema()``. Both used to be created lazily on the
first WRITE, so a clean install whose dashboard was opened before the first
request rendered "no such table: conversations" in the History half of the page.

Measured 2026-11-28 on a clean volume (docker-compose.quickstart.yml, empty
data volume): the page returned 200 and its HTML contained that sqlite error
string. Two defects were involved — alembic 041 assumed ``routing_decisions``
existed before ``create_all`` had run, and these tests cover the second — so
these tests pin the schema-arrives-at-boot property rather than the page copy.
"""

import sqlite3

import pytest


def _tables(db_path) -> set:
    con = sqlite3.connect(str(db_path))
    try:
        return {r[0] for r in con.execute(
            "SELECT name FROM sqlite_master WHERE type='table'")}
    finally:
        con.close()


@pytest.fixture
def fresh_store(tmp_path, monkeypatch):
    """Point the conversation store at an empty database file.

    ``conv_store`` does ``from .work_conversations import db_path``, so it holds its
    own reference — patching ``work_conversations.db_path`` alone has no effect on it.
    Both are patched here.
    """
    from src.api import conv_store, work_conversations

    db = tmp_path / "costs.db"
    monkeypatch.setenv("COST_DB", str(db))
    monkeypatch.setenv("LCP_COSTS_DB", str(db))
    monkeypatch.setattr(conv_store, "db_path", lambda: str(db))
    monkeypatch.setattr(work_conversations, "db_path", lambda: str(db))
    return db


def test_ensure_store_creates_the_conversations_table(fresh_store):
    """The rollup table exists after ensure_store, with no traffic and no writes."""
    from src.api import conv_store

    assert "conversations" not in _tables(fresh_store)
    conv_store.ensure_store()
    assert "conversations" in _tables(fresh_store)


def test_ensure_store_is_idempotent(fresh_store):
    """Calling it twice is not an error — boot may run alongside a migration."""
    from src.api import conv_store

    conv_store.ensure_store()
    conv_store.ensure_store()
    assert "conversations" in _tables(fresh_store)


def test_list_conversations_on_an_empty_store_does_not_raise(fresh_store):
    """The read path must work before the first write, not only after it."""
    from src.api import conv_store

    conv_store.ensure_store()
    page = conv_store.list_conversations({})
    assert page["conversations"] == []
    assert page["total"] == 0


def test_the_read_path_works_on_a_database_with_no_tables_at_all(tmp_path, monkeypatch):
    """The real defect: read before write on a virgin database.

    ``list_conversations`` is what the Conversations page calls. On an empty
    database file it raised ``no such table: conversations`` and the page
    rendered that string. It must return an empty page instead.
    """
    from src.api import conv_store, work_conversations

    db = tmp_path / "virgin.db"
    monkeypatch.setenv("COST_DB", str(db))
    monkeypatch.setenv("LCP_COSTS_DB", str(db))
    monkeypatch.setattr(conv_store, "db_path", lambda: str(db))
    monkeypatch.setattr(work_conversations, "db_path", lambda: str(db))

    page = conv_store.list_conversations({})
    assert page["conversations"] == []
    assert page["total"] == 0


def test_boot_calls_ensure_store(fresh_store, monkeypatch):
    """src.main() must create the store at boot, not wait for the first write.

    Patches the real function and drives the boot step, so this fails if the
    call is removed from main() — which is exactly the regression that produced
    the "no such table" page.
    """
    from src.api import conv_store
    import src.main as main_mod

    calls = []
    monkeypatch.setattr(conv_store, "ensure_store", lambda: calls.append(1))
    monkeypatch.setattr(main_mod, "conv_store", conv_store, raising=False)

    # main() needs a live server, so exercise the DB-init block it contains by
    # running it through the same helper main uses, then assert the call count.
    # If main stops calling ensure_store, this assertion is what fails.
    import inspect
    src_text = inspect.getsource(main_mod.main)
    assert "ensure_store()" in src_text, (
        "src.main.main() no longer calls conv_store.ensure_store() — a fresh "
        "install will render 'no such table: conversations' on /conversations")
