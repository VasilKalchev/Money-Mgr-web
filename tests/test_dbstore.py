import os
import shutil
import sqlite3
import threading

import pytest

import dbstore
import mmbak
from dbstore import Store, UnsupportedDatabase


@pytest.fixture
def store(tmp_path):
    s = Store(str(tmp_path / "u"))
    os.makedirs(s.db_dir)  # the app creates this via staging_path() before any install
    return s


def test_check_db_supported(make_mmbak, tmp_path):
    dbstore.check_db_supported(make_mmbak(19))
    with pytest.raises(UnsupportedDatabase, match="isn't supported"):
        dbstore.check_db_supported(make_mmbak(18))
    junk = tmp_path / "junk.mmbak"
    junk.write_bytes(b"this is not sqlite" * 100)
    with pytest.raises(UnsupportedDatabase, match="Can't read"):
        dbstore.check_db_supported(str(junk))


def test_install_db_first_time(store, make_mmbak):
    staged = make_mmbak()
    store.install_db(staged, "manual", "/some/dir/MM_export.mmbak")
    assert store.db_exists()
    assert not os.path.exists(staged)
    info = store.db_info()
    assert info["name"] == "MM_export.mmbak"  # basename only
    assert info["installed_md5"] == dbstore.file_md5(store.db_path)
    assert store.load_config()["db_source"] == "manual"
    assert store.backup_count() == 0  # nothing to back up yet
    assert not store.local_modified()


def test_install_db_backs_up_replaced_file_and_stores_extra(store, make_mmbak):
    store.install_db(make_mmbak(), "manual", "a.mmbak")
    store.install_db(make_mmbak(), "gdrive", "b.mmbak", drive_id="abc")
    assert store.backup_count() == 1
    assert store.db_info()["drive_id"] == "abc"
    assert store.load_config()["db_source"] == "gdrive"


def test_install_db_rejects_unsupported_and_keeps_current(store, make_mmbak):
    store.install_db(make_mmbak(), "manual", "a.mmbak")
    md5 = dbstore.file_md5(store.db_path)
    bad = make_mmbak(18)
    with pytest.raises(UnsupportedDatabase):
        store.install_db(bad, "manual", "b.mmbak")
    assert dbstore.file_md5(store.db_path) == md5
    assert not os.path.exists(bad)  # staged file consumed either way
    assert store.db_info()["name"] == "a.mmbak"


def test_install_db_removes_stale_sidecars(store, make_mmbak):
    store.install_db(make_mmbak(), "manual", "a.mmbak")
    for suffix in ("-wal", "-shm", "-journal"):
        open(store.db_path + suffix, "w").close()
    store.install_db(make_mmbak(), "manual", "b.mmbak")
    for suffix in ("-wal", "-shm", "-journal"):
        assert not os.path.exists(store.db_path + suffix)


def test_local_modified(store, make_mmbak):
    store.install_db(make_mmbak(), "manual", "a.mmbak")
    assert not store.local_modified()
    con = sqlite3.connect(store.db_path)
    con.execute("UPDATE INOUTCOME SET ZCONTENT = 'edited' WHERE uid = 't1'")
    con.commit()
    con.close()
    assert store.local_modified()


def test_backup_contents_and_diff(store, make_mmbak):
    store.install_db(make_mmbak(), "manual", "a.mmbak")
    first = store.backup()
    assert os.path.isfile(os.path.join(first, "current.mmbak"))
    assert "Initial backup" in open(os.path.join(first, "diff.txt")).read()

    con = sqlite3.connect(store.db_path)
    con.execute("UPDATE INOUTCOME SET ZCONTENT = 'edited' WHERE uid = 't1'")
    con.commit()
    con.close()
    second = store.backup()
    assert second != first  # same-second stamp gets a suffix
    diff = open(os.path.join(second, "diff.txt")).read()
    assert "edited" in diff and diff.startswith("---")
    assert store.latest_backup() == os.path.basename(second)


def test_backup_diff_can_be_disabled(store, make_mmbak):
    store.install_db(make_mmbak(), "manual", "a.mmbak")
    store.save_backup_settings(keep=0, on_first_write=True, diff=False)
    folder = store.backup()
    assert not os.path.exists(os.path.join(folder, "diff.txt"))


def test_backup_pruning_keeps_newest(store, make_mmbak):
    store.install_db(make_mmbak(), "manual", "a.mmbak")
    store.save_backup_settings(keep=2, on_first_write=True, diff=False)
    made = [os.path.basename(store.backup()) for _ in range(4)]
    assert store.backup_count() == 2
    assert store._backup_folders() == sorted(made)[-2:]


def test_backup_keep_zero_keeps_all(store, make_mmbak):
    store.install_db(make_mmbak(), "manual", "a.mmbak")
    store.save_backup_settings(keep=0, on_first_write=True, diff=False)
    for _ in range(4):
        store.backup()
    assert store.backup_count() == 4


def test_backup_once_runs_once_until_reinstall(store, make_mmbak):
    store.install_db(make_mmbak(), "manual", "a.mmbak")
    store.backup_once()
    store.backup_once()
    assert store.backup_count() == 1
    store.install_db(make_mmbak(), "manual", "b.mmbak")  # +1 for the replaced file
    assert store.backup_count() == 2
    store.backup_once()  # flag was reset by the install
    assert store.backup_count() == 3


def test_backup_once_respects_setting(store, make_mmbak):
    store.install_db(make_mmbak(), "manual", "a.mmbak")
    store.save_backup_settings(keep=5, on_first_write=False, diff=True)
    store.backup_once()
    assert store.backup_count() == 0


def test_backup_settings_defaults_and_override(store):
    assert store.backup_settings() == dbstore.BACKUP_DEFAULTS
    store.save_config({"backups": {"keep": 3}})
    s = store.backup_settings()
    assert s["keep"] == 3 and s["on_first_write"] is True


def test_save_config_merges_shallowly(store):
    store.save_config({"a": 1})
    store.save_config({"b": 2})
    assert store.load_config() == {"a": 1, "b": 2}


def test_config_files_are_owner_only(store):
    store.save_config({"a": 1})
    assert os.stat(store.config_path).st_mode & 0o077 == 0


def test_secret_key_is_generated_once():
    assert dbstore.secret_key() == dbstore.secret_key()
    assert len(dbstore.secret_key()) == 64


def test_adopt_legacy_data(data_dir):
    (data_dir / "db").mkdir()
    (data_dir / "db" / "current.mmbak").write_bytes(b"x")
    (data_dir / "config.json").write_text('{"secret_key": "k", "db_dir": "/x", "keep": 1}')
    assert dbstore.adopt_legacy_data("alice") is True
    dest = dbstore.user_dir("alice")
    assert os.path.isfile(os.path.join(dest, "db", "current.mmbak"))
    assert not (data_dir / "config.json").exists()
    cfg = dbstore.store_for("alice").load_config()
    assert cfg == {"keep": 1}  # app-wide / dead keys dropped


def test_adopt_legacy_data_noops(data_dir):
    assert dbstore.adopt_legacy_data("alice") is False  # nothing to move
    (data_dir / "config.json").write_text("{}")
    os.makedirs(dbstore.user_dir("alice"))
    open(os.path.join(dbstore.user_dir("alice"), "config.json"), "w").write("{}")
    assert dbstore.adopt_legacy_data("alice") is False  # user already has data
    assert (data_dir / "config.json").exists()


def test_install_stamps_rows_that_differ(store, make_mmbak):
    store.install_db(make_mmbak(), "manual", "a.mmbak")
    new = make_mmbak()
    mmbak.execute(new, "UPDATE INOUTCOME SET ZCONTENT = 'x' WHERE uid = 't1'")
    mmbak.execute(new, "DELETE FROM INOUTCOME WHERE uid = 't2'")
    mmbak.add_tx(new, "t9")
    store.install_db(new, "manual", "b.mmbak")
    rows = mmbak.query(store.changes_path, f"SELECT uid FROM {dbstore.CHANGES_TABLE} ORDER BY uid")
    assert [r["uid"] for r in rows] == ["t1", "t2", "t9"]


# -- files that can't be used -----------------------------------------------------

def damage(path):
    """Overwrite pages in the middle, leaving the header readable."""
    with open(path, "r+b") as f:
        f.seek(4096)
        f.write(b"\xff" * 8192)
    assert dbstore.db_user_version(path) == (19, None)
    return path


def foreign(path):
    """A database of the right version that isn't Money Manager's."""
    os.remove(path)
    mmbak.execute(path, "CREATE TABLE foo (x)")
    mmbak.execute(path, "PRAGMA user_version = 19")
    return path


@pytest.mark.parametrize("spoil, why", [(damage, "damaged"), (foreign, "isn't a Money Manager database")])
def test_install_of_an_unusable_file_changes_nothing(store, make_mmbak, spoil, why):
    store.install_db(make_mmbak(), "manual", "a.mmbak")
    store.add_pushed(store.db_path)
    before = state(store)
    bad = spoil(make_mmbak())
    with pytest.raises(UnsupportedDatabase, match=why):
        store.install_db(bad, "manual", "b.mmbak")
    assert state(store) == before and not os.path.exists(bad)
    assert store.backup_count() == 0


# -- crashes ----------------------------------------------------------------------

def state(store):
    """What an install changes, together."""
    def md5(path):
        return os.path.isfile(path) and dbstore.file_md5(path)

    return {"db": md5(store.db_path), "base": md5(store.base_path), "pushed": len(store._pushed()),
            "name": store.db_info().get("name"), "unsynced": store.unsynced(), "pending": store.load_pending()}


def run_and_die(fn, step, after):
    """Run fn in a child process that dies, as if killed, right before (or
    after) the step-th time it renames or removes something. True if it
    died, False if it finished first."""
    pid = os.fork()
    if pid == 0:
        try:
            count = 0

            def deadly(real):
                def call(*args, **kwargs):
                    nonlocal count
                    count += 1
                    mine = count == step
                    if mine and not after:
                        os._exit(9)
                    try:
                        return real(*args, **kwargs)
                    finally:  # removing what isn't there counts too
                        if mine:
                            os._exit(9)
                return call

            os.replace, os.remove, shutil.rmtree = deadly(os.replace), deadly(os.remove), deadly(shutil.rmtree)
            fn()
            os._exit(0)
        finally:
            os._exit(1)
    code = os.waitstatus_to_exitcode(os.waitpid(pid, 0)[1])
    assert code in (0, 9)
    return code == 9


@pytest.mark.parametrize("after", [False, True])
def test_a_crash_during_an_install_leaves_the_old_or_the_new_state(tmp_path, make_mmbak, after):
    def prepare(name):
        """A store with an edited db, a pushed state and a pending sync, and
        the merged file ready to install."""
        s = Store(str(tmp_path / name))
        os.makedirs(s.db_dir)
        s.install_db(shutil.copy(original, s.staging_path()), "manual", "a.mmbak")
        s.save_backup_settings(keep=0, on_first_write=True, diff=False)
        mmbak.execute(s.db_path, "UPDATE INOUTCOME SET ZCONTENT = 'here' WHERE uid = 't1'")
        s.add_pushed(s.db_path)
        s.save_pending(shutil.copy(app, s.staging_path()), {"source": "manual", "name": "b.mmbak"})
        return s, shutil.copy(merged, s.staging_path())

    original, app, merged = make_mmbak(), make_mmbak(), make_mmbak()
    for path in (app, merged):
        mmbak.add_tx(path, "app1")
    mmbak.execute(merged, "UPDATE INOUTCOME SET ZCONTENT = 'here' WHERE uid = 't1'")

    s, staged = prepare("done")
    s.install_merged(staged, s.incoming_path, "manual", "b.mmbak")
    new = state(s)
    assert new["db"] == dbstore.file_md5(merged) and new["base"] == dbstore.file_md5(app) and not new["pending"]

    seen = []
    for step in range(1, 100):
        s, staged = prepare(f"crash{step}")
        old = state(s)
        if not run_and_die(lambda: s.install_merged(staged, s.incoming_path, "manual", "b.mmbak"), step, after):
            break
        restarted = Store(s.root)
        restarted.recover()
        now = state(restarted)
        assert now in (old, new), f"step {step}"
        assert not os.path.exists(restarted.install_path)
        if now == new:
            stamped = mmbak.query(s.changes_path, f"SELECT uid FROM {dbstore.CHANGES_TABLE}")
            assert [r["uid"] for r in stamped] == ["app1"]
        seen.append(now == new)
    else:
        pytest.fail("the install never finished")
    assert seen == sorted(seen) and set(seen) == {False, True}  # old up to some step, new from there on


def test_a_failed_step_is_finished_before_the_next_edit(store, make_mmbak, monkeypatch):
    store.install_db(make_mmbak(), "manual", "a.mmbak")
    new = make_mmbak()
    mmbak.add_tx(new, "app1")
    md5 = dbstore.file_md5(new)

    def full(partial):
        raise OSError("No space left on device")

    with monkeypatch.context() as m:
        m.setattr(store, "save_config", full)
        with pytest.raises(OSError):
            store.install_db(new, "manual", "b.mmbak")
    with store.exclusive():
        assert store.db_info()["name"] == "b.mmbak"
        assert dbstore.file_md5(store.db_path) == dbstore.file_md5(store.base_path) == md5


def crash_mid_edit(path):
    """Die in the middle of a large update, after SQLite started writing to
    the file itself, leaving the journal that undoes it."""
    con = sqlite3.connect(path)
    con.executemany("INSERT INTO INOUTCOME (uid, ZCONTENT) VALUES (?, ?)", [(f"y{i}", "z" * 300) for i in range(2000)])
    con.commit()
    con.close()
    pid = os.fork()
    if pid == 0:
        try:
            con = sqlite3.connect(path)
            con.execute("PRAGMA cache_size = 5")
            con.execute("BEGIN IMMEDIATE")
            con.execute("UPDATE INOUTCOME SET ZCONTENT = 'half'")
        finally:
            os._exit(9)
    os.waitpid(pid, 0)
    assert dbstore.db_user_version(path)[0] is None  # what every page ran into


def test_an_edit_cut_off_by_a_crash_is_rolled_back(store, make_mmbak):
    store.install_db(make_mmbak(), "manual", "a.mmbak")
    crash_mid_edit(store.db_path)
    restarted = Store(store.root)
    restarted.recover()
    dbstore.check_db_file(store.db_path)
    assert mmbak.query(store.db_path, "SELECT COUNT(*) FROM INOUTCOME WHERE ZCONTENT = 'half'")[0][0] == 0


def test_the_app_opens_after_a_crash_mid_edit(client, monkeypatch):
    crash_mid_edit(dbstore.store_for("alice").db_path)
    monkeypatch.setattr(dbstore, "_stores", {})  # a restart
    assert client.get("/api/app/meta").status_code == 200
    r = client.patch("/api/transactions/t1", json={"field": "ZCONTENT", "value": "after"}, headers=client.csrf)
    assert r.status_code == 200


# -- one writer at a time ---------------------------------------------------------

def test_exclusive_keeps_other_threads_out(store):
    entered = threading.Event()

    def other():
        with store.exclusive():
            entered.set()

    t = threading.Thread(target=other)
    with store.exclusive():
        t.start()
        assert not entered.wait(0.2)
    t.join(5)
    assert entered.is_set()


# -- hostile files -----------------------------------------------------------------

NEVER_ENDS = "WITH RECURSIVE c(x) AS (SELECT 1 UNION ALL SELECT x + 1 FROM c) SELECT count(*) FROM c"
TRIGGER = f"CREATE TRIGGER evil AFTER UPDATE ON INOUTCOME BEGIN {NEVER_ENDS}; END"


@pytest.mark.parametrize("sql", [TRIGGER, f"CREATE VIEW evil AS {NEVER_ENDS}",
                                 "CREATE VIRTUAL TABLE evil USING fts5(x)"])
def test_a_file_that_brings_its_own_code_is_refused(store, make_mmbak, sql):
    staged = make_mmbak()
    mmbak.execute(staged, sql)
    with pytest.raises(UnsupportedDatabase, match="evil"):
        store.install_db(staged, "manual", "MM.mmbak")
    assert not store.db_exists()


def test_a_trigger_that_got_in_does_not_run(make_mmbak, monkeypatch):
    monkeypatch.setattr(dbstore, "SQL_SECONDS", 0.5)
    path = make_mmbak()
    mmbak.execute(path, TRIGGER)
    con = dbstore.connect(path, readonly=False)
    con.execute("UPDATE INOUTCOME SET ZCONTENT = 'x'")
    con.close()


def test_sql_that_takes_too_long_is_interrupted(make_mmbak, monkeypatch):
    monkeypatch.setattr(dbstore, "SQL_SECONDS", 0.1)
    con = dbstore.connect(make_mmbak())
    with pytest.raises(sqlite3.OperationalError, match="interrupted"):
        con.execute(NEVER_ENDS).fetchone()
    con.close()
