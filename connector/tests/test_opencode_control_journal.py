"""Upgrade and size tests for the real isolated control store."""

import sqlite3
from contextlib import closing

import pytest

from connector.core.json_kv import JsonKeyValueStore
from connector.runtime_protocol import RuntimeConflictError
from connector.runtimes.opencode.control_store import (
    KEY,
    ControlStorageError,
    ControlStore,
    digest,
)


def test_stale_first_writer_cannot_overwrite_an_existing_database_marker(tmp_path):
    kv = JsonKeyValueStore(tmp_path / "kv.json")
    a, b = ControlStore(kv, "test"), ControlStore(kv, "test")
    a.bind("g", "ses_x", "aa1")
    original = kv.get(KEY)
    with pytest.raises(ControlStorageError):
        b.bind("g", "ses_y", "aa2")
    assert kv.get(KEY) == original
    assert ControlStore(kv, "test").native_for("g", "aa1") == "ses_x"


def legacy(count):
    b = {
        "generation": "g",
        "native": "ses_x",
        "aa": "aa1",
        "origin": "created",
        "head": None,
        "busy": None,
        "created": 1,
        "confirmed": True,
        "released": True,
        "takeover": False,
        "frozen": False,
    }
    key = digest(["g", "ses_x"])
    operations = {}
    for i in range(count):
        msg = f"msg_{i}"
        operations[digest([key, msg])] = {
            "binding": key,
            "id": msg,
            "fingerprint": digest(i),
            "kind": "queue",
            "status": "prepared" if i == 0 else "observed",
            "clientId": f"c{i}",
        }
    return {
        "version": 1,
        "owner": "test",
        "bindings": {key: b},
        "operations": operations,
    }


def test_migrate_full_v1_log_then_write_across_limit_and_restart(tmp_path):
    kv = JsonKeyValueStore(tmp_path / "kv.json")
    kv.set(KEY, legacy(4096))
    control = ControlStore(kv, "test")
    assert control.binding("g", "ses_x")["released"]
    for i in range(4096, 4102):
        saved, fresh = control.prepare(
            "g", "ses_x", f"msg_{i}", digest(i), "queue", f"c{i}"
        )
        assert fresh and saved["status"] == "prepared"
    assert kv.path.stat().st_size < 1024
    restart = ControlStore(kv, "test")
    assert restart.native_for("g", "aa1") == "ses_x"
    for i, status in [(0, "prepared"), (4000, "observed"), (4101, "prepared")]:
        saved, fresh = restart.prepare(
            "g", "ses_x", f"msg_{i}", digest(i), "queue", f"c{i}"
        )
        assert not fresh and saved["status"] == status
    with pytest.raises(RuntimeConflictError):
        restart.prepare("g", "ses_x", "msg_0", digest("different"), "queue", "c0")


def test_crash_after_sql_commit_before_kv_confirm_is_recoverable(tmp_path, monkeypatch):
    kv = JsonKeyValueStore(tmp_path / "kv.json")
    kv.set(KEY, legacy(2))
    write = kv.set

    def fail_marker(key, value):
        if "migrating" not in value:
            raise OSError("synthetic")
        write(key, value)

    with monkeypatch.context() as patch:
        patch.setattr(kv, "set", fail_marker)
        with pytest.raises(ControlStorageError):
            ControlStore(kv, "test")
    restored = ControlStore(kv, "test")
    assert restored.operation("g", "ses_x", "msg_0")["status"] == "prepared"
    assert restored.operation("g", "ses_x", "msg_1")["status"] == "observed"
    assert "migrating" not in kv.get(KEY)
    with pytest.raises(ControlStorageError):
        ControlStore(kv, "other")
    restored.path.rename(tmp_path / "removed.sqlite")
    with pytest.raises(ControlStorageError):
        ControlStore(kv, "test")
    assert not restored.path.exists()


def test_compaction_keeps_choice_and_message_id_without_preparation_rows(tmp_path):
    kv = JsonKeyValueStore(tmp_path / "kv.json")
    control = ControlStore(kv, "test")
    control.bind("g", "ses_x", "aa")
    choice = digest({"agent": "plan"})
    for prefix in ("options-", "input-", "selection-agent-", "selection-model-"):
        control.prepare("g", "ses_x", prefix + "msg_x", choice, "options")
    control.prepare("g", "ses_x", "msg_x", digest(0), "queue", "cid", choices=choice)
    with closing(sqlite3.connect(control.path)) as db:
        assert db.execute("SELECT count(*) FROM ops").fetchone()[0] == 1
    restart = ControlStore(kv, "test")
    assert restart.client_id("g", "ses_x", "msg_x") == "cid"
    with pytest.raises(RuntimeConflictError):
        restart.prepare(
            "g", "ses_x", "msg_x", digest(0), "queue", "cid", choices=digest({})
        )
