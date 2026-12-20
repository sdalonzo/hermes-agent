"""``pre_session_prune``: the automatic retention sweep asks plugins which candidates to keep.

The sweep fails closed (a raising or timed-out callback, a dispatch error, or a malformed directive
keeps every candidate of that call) and the keep set removes rows from both the retention prune and
the stale open-empty reap.
"""

import time

import pytest

from persistence.sqlite.conversation._store.messages import append_message
from persistence.sqlite.conversation._store.sessions import create_session, end_session, get_session
from session_retention import run_auto_prune_and_vacuum
from tests.contracts._scopes import MEDIA_ROOT


@pytest.fixture
def store(backend, scope_a):
    return backend.open(scope_a)


@pytest.fixture
def db(store):
    """The store's StoreHolder, shared with its repositories."""
    return store.holder()


@pytest.fixture
def admin(backend, scope_a, store):
    return backend.open_store_admin(scope_a, read_only=False)


@pytest.fixture
def guard(monkeypatch):
    """Record every hook call; ``answer`` sets the results and whether a callback failed."""
    calls: list[tuple[str, dict]] = []
    answer = {"results": [], "failed": False}

    def fake_invoke_hook_checked(hook_name, **kwargs):
        calls.append((hook_name, kwargs))
        return list(answer["results"]), ([object()] if answer["failed"] else [])

    monkeypatch.setattr("hermes_cli.plugins.invoke_hook_checked", fake_invoke_hook_checked)
    # Tests that do not pass require_guard must not depend on the ambient profile config.
    monkeypatch.setattr("session_retention._config_requires_guard", lambda: False)
    return calls, answer


def _maintain(store, admin, **kwargs):
    return run_auto_prune_and_vacuum(
        store, admin, store_home=store.holder().db_path.parent, media_root=MEDIA_ROOT,
        min_interval_hours=0, **kwargs)


def _old_ended(db, sid: str, days_old: int = 100):
    """An ended session with a message, idle for *days_old* days."""
    create_session(db, session_id=sid, source="cli")
    append_message(db, sid, role="user", content="hello")
    end_session(db, sid, end_reason="done")
    old = time.time() - days_old * 86400
    db._conn.execute(
        "UPDATE sessions SET started_at = ?, ended_at = ?, last_activity_at = NULL WHERE id = ?",
        (old, old, sid),
    )
    db._conn.execute("UPDATE messages SET timestamp = ? WHERE session_id = ?", (old, sid))
    db._conn.commit()


def _old_open_empty(db, sid: str, days_old: int = 3):
    """An open, untitled, message-less cron row past the stale open-empty age floor."""
    create_session(db, session_id=sid, source="cron")
    old = time.time() - days_old * 86400
    db._conn.execute(
        "UPDATE sessions SET started_at = ?, last_activity_at = NULL WHERE id = ?", (old, sid))
    db._conn.commit()


def test_guard_keep_set_spares_named_candidates_and_prunes_the_rest(db, store, admin, guard):
    calls, answer = guard
    _old_ended(db, "mined")
    _old_ended(db, "unmined")
    _old_ended(db, "recent", days_old=1)
    answer["results"] = [{"action": "keep", "session_ids": ["unmined"]}]

    result = _maintain(store, admin, retention_days=45)

    assert result["pruned"] == 1
    assert get_session(db, "mined") is None
    assert get_session(db, "unmined") is not None
    assert get_session(db, "recent") is not None
    prune_calls = [kw for name, kw in calls if name == "pre_session_prune" and kw["reason"] == "prune"]
    assert len(prune_calls) == 1
    assert set(prune_calls[0]["session_ids"]) >= {"mined", "unmined"}
    assert "recent" not in prune_calls[0]["session_ids"]


def test_guard_unions_keep_sets_from_every_callback(db, store, admin, guard):
    _, answer = guard
    for sid in ("a", "b", "c"):
        _old_ended(db, sid)
    answer["results"] = [
        {"action": "keep", "session_ids": ["a"]},
        {"action": "keep", "session_ids": ["b"]},
    ]

    result = _maintain(store, admin, retention_days=45)

    assert result["pruned"] == 1
    assert get_session(db, "a") is not None
    assert get_session(db, "b") is not None
    assert get_session(db, "c") is None


def test_guard_failure_keeps_every_candidate(db, store, admin, guard):
    _, answer = guard
    _old_ended(db, "a")
    _old_ended(db, "b")
    _old_open_empty(db, "empty-open")
    answer["failed"] = True

    result = _maintain(store, admin, retention_days=45)

    assert result["pruned"] == 0
    assert result["reaped_open_empty"] == 0
    assert get_session(db, "a") is not None
    assert get_session(db, "b") is not None
    assert get_session(db, "empty-open") is not None


@pytest.mark.parametrize("bad", [
    {"action": "delete"},
    {"action": "keep"},
    {"action": "keep", "session_ids": "a"},
    {"action": "keep", "session_ids": [1]},
    "keep",
    {"action": "block", "message": "no"},
])
def test_guard_malformed_directive_keeps_every_candidate(db, store, admin, guard, bad):
    _, answer = guard
    _old_ended(db, "a")
    answer["results"] = [bad]

    result = _maintain(store, admin, retention_days=45)

    assert result["pruned"] == 0
    assert get_session(db, "a") is not None


def test_stale_open_empty_reap_honours_the_guard_keep_set(db, store, admin, guard):
    calls, answer = guard
    _old_open_empty(db, "empty-keep")
    _old_open_empty(db, "empty-drop")
    answer["results"] = [{"action": "keep", "session_ids": ["empty-keep"]}]

    result = _maintain(store, admin, retention_days=45)

    assert result["reaped_open_empty"] == 1
    assert get_session(db, "empty-keep") is not None
    assert get_session(db, "empty-drop") is None
    stale_calls = [kw for name, kw in calls if name == "pre_session_prune" and kw["reason"] == "stale_open_empty"]
    assert len(stale_calls) == 1
    assert {"empty-keep", "empty-drop"} <= set(stale_calls[0]["session_ids"])


def test_no_candidates_fires_no_guard_hook(db, store, admin, guard):
    calls, _answer = guard
    create_session(db, session_id="new", source="cli")

    result = _maintain(store, admin, retention_days=45)

    assert result["pruned"] == 0
    assert not [name for name, _ in calls if name == "pre_session_prune"]


def test_require_guard_skips_the_sweep_when_no_guard_is_loaded(db, store, admin, guard, monkeypatch):
    calls, answer = guard
    _old_ended(db, "a")
    _old_open_empty(db, "empty-open")
    monkeypatch.setattr("hermes_cli.plugins.has_hook", lambda hook_name: False)

    result = _maintain(store, admin, retention_days=45, require_guard=True)

    assert result["skipped"] is True
    assert result["guard_unavailable"] is True
    assert result["pruned"] == 0 and result["reaped_open_empty"] == 0
    assert get_session(db, "a") is not None
    assert get_session(db, "empty-open") is not None
    assert calls == []
    assert answer["results"] == []


def test_require_guard_proceeds_when_a_guard_is_loaded(db, store, admin, guard, monkeypatch):
    calls, answer = guard
    _old_ended(db, "a")
    _old_ended(db, "unmined")
    answer["results"] = [{"action": "keep", "session_ids": ["unmined"]}]
    monkeypatch.setattr("hermes_cli.plugins.has_hook", lambda hook_name: hook_name == "pre_session_prune")

    result = _maintain(store, admin, retention_days=45, require_guard=True)

    assert not result.get("guard_unavailable")
    assert result["pruned"] == 1
    assert get_session(db, "a") is None
    assert get_session(db, "unmined") is not None
    assert [name for name, _ in calls] == ["pre_session_prune"]


def test_require_guard_is_read_from_profile_config_when_not_passed(db, store, admin, guard, monkeypatch):
    calls, _answer = guard
    _old_ended(db, "a")
    _old_open_empty(db, "empty-open")
    monkeypatch.setattr("session_retention._config_requires_guard", lambda: True)
    monkeypatch.setattr("hermes_cli.plugins.has_hook", lambda hook_name: False)

    result = _maintain(store, admin, retention_days=45)

    assert result["skipped"] is True and result["guard_unavailable"] is True
    assert get_session(db, "a") is not None
    assert get_session(db, "empty-open") is not None
    assert calls == []


@pytest.mark.parametrize(("cfg", "expected"), [
    ({"sessions": {"auto_prune_require_guard": True}}, True),
    ({"sessions": {"auto_prune_require_guard": False}}, False),
    ({"sessions": {}}, False),
    ({}, False),
])
def test_config_requires_guard_parses_the_sessions_key(monkeypatch, cfg, expected):
    import session_retention

    monkeypatch.setattr("hermes_cli.config.load_config_readonly", lambda: cfg)
    assert session_retention._config_requires_guard() is expected


def test_config_requires_guard_fails_closed_on_unreadable_config(monkeypatch):
    import session_retention

    def _boom():
        raise OSError("config unreadable")

    monkeypatch.setattr("hermes_cli.config.load_config_readonly", _boom)
    assert session_retention._config_requires_guard() is True
