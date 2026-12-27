"""Where everything lives on disk: the app-wide config and, per user, their
settings, managed database and backups.

Everything lives under DATA_DIR (the docker volume, /config in the image):

    app.json                     app-wide: session key, user accounts
    users/<name>/config.json     the user's settings, db provenance, Google
                                 credentials
    users/<name>/db/current.mmbak
                                 the working database every route reads/writes
    users/<name>/backups/<stamp>/
                                 a copy of the working db + diff.txt, taken
                                 before the first write after startup and
                                 before a replacement overwrites it (plus
                                 incoming.mmbak, the app's snapshot, when a
                                 sync merge replaced it)
    users/<name>/sync/           sync state (see dbsync.py): base.mmbak, the
                                 last snapshot taken from the app; pushed/,
                                 states handed back to it since;
                                 incoming.mmbak + pending.json while a merge
                                 waits for review; and install.json +
                                 next-base.mmbak while an install runs

Installs from before multi-user support kept config.json, db/ and backups/
directly in DATA_DIR; adopt_legacy_data() moves them to the first user.
"""
import difflib
import hashlib
import json
import os
import secrets
import shutil
import sqlite3
import tempfile
import threading
import time
from contextlib import contextmanager
from datetime import datetime

BASE_DIR = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
DATA_DIR = os.environ.get("MMW_DATA_DIR") or os.path.join(BASE_DIR, "data")
APP_CONFIG_PATH = os.path.join(DATA_DIR, "app.json")
USERS_DIR = os.path.join(DATA_DIR, "users")
# Defaults for the "backups" settings in a user's config.json (editable in
# Settings).
BACKUP_DEFAULTS = {
    "keep": int(os.environ.get("MMW_BACKUP_KEEP", "30")),  # 0 = keep all
    "on_first_write": True,  # snapshot before the first edit after startup/install
    "diff": True,  # write diff.txt against the previous snapshot
}

# PRAGMA user_version values of the .mmbak files this app's SQL and INSERTs
# were written and verified against (see docs/MM_DB_SCHEMA.md). Anything
# else is refused rather than risk wrong joins or malformed writes - add a
# version here only after checking its schema against the notes.
SUPPORTED_USER_VERSIONS = {19}
# Tables MMW's queries need; every version 19 file has them.
REQUIRED_TABLES = {"INOUTCOME", "ASSETS", "ASSETGROUP", "ZCATEGORY", "CURRENCY", "ZETC", "FAVTRANSACTION", "BUDGET",
                   "BUDGET_AMOUNT"}

# How long the SQL of one connection to a user's database may take (see
# connect()). Everything MMW runs takes a few seconds at most.
SQL_SECONDS = 30

# States handed back to the app (uploaded to Drive or downloaded) kept as
# candidate bases for the next sync; see Store.base_candidates().
PUSHED_KEEP = 3
INCOMING_NAME = "incoming.mmbak"
# MMW's own change time per transaction (see Store._stamp_changes), in
# changes.sqlite beside the working db. The name is unique so that the
# connections it's attached to (as "mmw") can name it unqualified, as
# triggers must.
CHANGES_TABLE = "mmw_changes"

_app_lock = threading.RLock()


# ---------------------------------------------------------------------------
# Files
# ---------------------------------------------------------------------------

def _fsync(path):
    fd = os.open(path, os.O_RDONLY)
    try:
        os.fsync(fd)
    finally:
        os.close(fd)


def _replace(src, dest):
    """Rename src over dest, with src's content on disk first and the rename
    after, so a power cut leaves either the old file or the whole new one."""
    _fsync(src)
    os.replace(src, dest)
    _fsync(os.path.dirname(dest))


def _remove(path):
    try:
        os.remove(path)
    except FileNotFoundError:
        pass


# ---------------------------------------------------------------------------
# JSON config files
# ---------------------------------------------------------------------------

def _load_json(path):
    try:
        with open(path) as f:
            return json.load(f)
    except FileNotFoundError:
        return {}


def _save_json(path, data):
    """Write atomically and owner-only (these hold password hashes and
    Google credentials)."""
    os.makedirs(os.path.dirname(path), exist_ok=True)
    fd, tmp = tempfile.mkstemp(dir=os.path.dirname(path), suffix=".tmp")
    try:
        with os.fdopen(fd, "w") as f:
            json.dump(data, f, indent=1)
        _replace(tmp, path)  # mkstemp already created it 0600
    except BaseException:
        _remove(tmp)
        raise


def load_app_config():
    return _load_json(APP_CONFIG_PATH)


def save_app_config(partial):
    """Shallow-merge `partial` into app.json."""
    with _app_lock:
        cfg = load_app_config()
        cfg.update(partial)
        _save_json(APP_CONFIG_PATH, cfg)


def update_app_config(fn):
    """Read-modify-write app.json under the lock: fn(cfg) edits it in place."""
    with _app_lock:
        cfg = load_app_config()
        fn(cfg)
        _save_json(APP_CONFIG_PATH, cfg)


def secret_key():
    """Flask session key, generated once and kept in app.json so sessions
    (and an in-flight Google sign-in) survive a restart."""
    with _app_lock:
        cfg = load_app_config()
        if not cfg.get("secret_key"):
            save_app_config({"secret_key": secrets.token_hex(32)})
            cfg = load_app_config()
    return cfg["secret_key"]


# ---------------------------------------------------------------------------
# Validation
# ---------------------------------------------------------------------------

class UnsupportedDatabase(Exception):
    pass


def connect(path, readonly=True):
    """A connection to a Money Manager database. The file comes from outside,
    so it's not trusted: its triggers and views are off (TEMP ones, MMW's own,
    still work), and SQL still running SQL_SECONDS after this is interrupted
    (sqlite3.OperationalError), or a file made to be slow would hold a server
    thread for good."""
    con = sqlite3.connect(f"file:{path}?mode=ro", uri=True) if readonly else sqlite3.connect(path)
    deadline = time.monotonic() + SQL_SECONDS
    con.set_progress_handler(lambda: time.monotonic() > deadline, 100_000)
    con.setconfig(sqlite3.SQLITE_DBCONFIG_ENABLE_TRIGGER, False)
    con.setconfig(sqlite3.SQLITE_DBCONFIG_ENABLE_VIEW, False)
    con.setconfig(sqlite3.SQLITE_DBCONFIG_TRUSTED_SCHEMA, False)
    return con


def db_user_version(path):
    """(user_version, error) for the .mmbak at path. user_version is None
    when the file can't be read as SQLite; error then says why."""
    try:
        con = connect(path)
        try:
            return con.execute("PRAGMA user_version").fetchone()[0], None
        finally:
            con.close()
    except sqlite3.Error as e:
        return None, str(e)


def check_db_supported(path):
    """Raise UnsupportedDatabase unless path is a SQLite file whose
    user_version is in SUPPORTED_USER_VERSIONS, with nothing in it that runs
    SQL of its own (see _check_schema_objects)."""
    version, err = db_user_version(path)
    if version is None:
        raise UnsupportedDatabase(f"Can't read this file as a SQLite database ({err}).")
    if version not in SUPPORTED_USER_VERSIONS:
        raise UnsupportedDatabase(
            f"Database schema version {version} isn't supported "
            f"(supported: {', '.join(str(v) for v in sorted(SUPPORTED_USER_VERSIONS))})."
        )
    _check_schema_objects(path)


def _check_schema_objects(path):
    """Refuse triggers, views and virtual tables: Money Manager has none, and
    they'd run code of the file's choosing inside MMW's own queries."""
    try:
        con = connect(path)
        try:
            found = con.execute("SELECT name FROM sqlite_master WHERE type NOT IN ('table', 'index') UNION ALL "
                                "SELECT name FROM pragma_table_list WHERE schema = 'main' "
                                "AND type IN ('view', 'virtual')").fetchone()
        finally:
            con.close()
    except sqlite3.Error as e:
        raise UnsupportedDatabase(f"Can't read this file as a SQLite database ({e}).") from e
    if found:
        raise UnsupportedDatabase("This isn't a Money Manager database (it has a trigger, view or virtual table: "
                                  f"{str(found[0])[:60]}).")


def check_db_file(path):
    """check_db_supported(), plus what's too slow for every request: raise
    UnsupportedDatabase if the file is damaged or lacks MM's tables. For
    every file about to be installed or merged, before anything is replaced."""
    check_db_supported(path)
    tables = set()
    try:
        con = connect(path)
        try:
            found = con.execute("PRAGMA quick_check(1)").fetchone()[0]
            tables.update(r[0].upper() for r in con.execute("SELECT name FROM sqlite_master WHERE type = 'table'"))
        finally:
            con.close()
    except sqlite3.Error as e:
        found = str(e)
    if found != "ok":
        raise UnsupportedDatabase(f"The file is damaged ({' '.join(found.split())}).")
    missing = REQUIRED_TABLES - tables
    if missing:
        raise UnsupportedDatabase(f"This isn't a Money Manager database (missing {', '.join(sorted(missing))}).")


def file_md5(path):
    h = hashlib.md5()
    with open(path, "rb") as f:
        for chunk in iter(lambda: f.read(1 << 20), b""):
            h.update(chunk)
    return h.hexdigest()


def copy_db(src, dest):
    """Copy a SQLite database with the online backup API, so the copy is
    consistent even if src is being written."""
    src_con = sqlite3.connect(f"file:{src}?mode=ro", uri=True)
    dst_con = sqlite3.connect(dest)
    try:
        src_con.backup(dst_con)
    finally:
        dst_con.close()
        src_con.close()


def _copy_atomic(src, dest):
    """Copy a file to dest through a temp file next to it, so dest is never
    half-written."""
    os.makedirs(os.path.dirname(dest), exist_ok=True)
    fd, tmp = tempfile.mkstemp(dir=os.path.dirname(dest), suffix=".part")
    os.close(fd)
    try:
        shutil.copyfile(src, tmp)
        _replace(tmp, dest)
    except BaseException:
        os.remove(tmp)
        raise


def _private(path):
    """Owner only, for what holds the books, made empty here if it isn't
    there yet so that it's never anyone else's to read."""
    os.close(os.open(path, os.O_WRONLY | os.O_CREAT, 0o600))
    os.chmod(path, 0o600)


def _dump_lines(db_path):
    con = connect(db_path)
    try:
        return [line + "\n" for line in con.iterdump()]
    finally:
        con.close()


# ---------------------------------------------------------------------------
# A user's data
# ---------------------------------------------------------------------------

class Store:
    """One user's settings, working database and backups, all under `root`.

    Get instances from store_for(), not the constructor: the instance also
    carries the lock every writer shares (see exclusive()) and the
    per-process "already backed up since startup" flag."""

    def __init__(self, root):
        self.root = root
        self.config_path = os.path.join(root, "config.json")
        self.db_dir = os.path.join(root, "db")
        self.db_path = os.path.join(self.db_dir, "current.mmbak")
        self.backup_dir = os.path.join(root, "backups")
        self.sync_dir = os.path.join(root, "sync")
        self.base_path = os.path.join(self.sync_dir, "base.mmbak")
        self.pushed_dir = os.path.join(self.sync_dir, "pushed")
        self.incoming_path = os.path.join(self.sync_dir, INCOMING_NAME)
        self.pending_path = os.path.join(self.sync_dir, "pending.json")
        self.next_base_path = os.path.join(self.sync_dir, "next-base.mmbak")
        self.install_path = os.path.join(self.sync_dir, "install.json")
        self.changes_path = os.path.join(root, "changes.sqlite")
        self.sync_lock = threading.Lock()  # one sync at a time, see dbsync.syncing()
        self._lock = threading.RLock()
        self._recovered = False
        self._backed_up = False

    # -- one writer at a time --------------------------------------------------

    @contextmanager
    def exclusive(self):
        """Hold the user's lock: everything that writes the working db, or
        replaces it with something built from it, does so inside this, so no
        edit can land between the reading and the replacing. First finishes
        what a crash interrupted. The lock is in-process, so MMW runs as one
        process (gunicorn --workers 1). Don't wait for the network inside."""
        with self._lock:
            self._recover()
            try:
                yield
            except BaseException:
                self._recovered = False  # maybe left half-way: look again
                raise

    def recover(self):
        """Finish what a crash interrupted, once after startup (or a failed
        write), before the first read."""
        if not self._recovered:
            with self.exclusive():
                pass

    def _recover(self):
        for path in (self.db_path, self.changes_path):
            # An edit cut off before it committed. Only a writable connection
            # rolls its journal back; read-only ones just fail on it. No edit
            # is running while this holds the lock.
            if os.path.isfile(path) and any(os.path.exists(path + s) for s in ("-journal", "-wal")):
                con = sqlite3.connect(path)
                try:
                    con.execute("SELECT COUNT(*) FROM sqlite_master").fetchone()
                except sqlite3.DatabaseError:
                    pass  # unreadable for another reason, which the checks report
                finally:
                    con.close()
        self._finish_install()
        self._recovered = True

    # -- config --------------------------------------------------------------

    def load_config(self):
        return _load_json(self.config_path)

    def save_config(self, partial):
        """Shallow-merge `partial` into the user's config.json."""
        with self._lock:
            cfg = self.load_config()
            cfg.update(partial)
            _save_json(self.config_path, cfg)

    # -- the managed database ------------------------------------------------

    def db_exists(self):
        return os.path.isfile(self.db_path)

    def staging_path(self):
        """A fresh path next to the live db to write an incoming file to
        (same filesystem, so install_db can swap it in with an atomic
        rename)."""
        os.makedirs(self.db_dir, exist_ok=True)
        fd, path = tempfile.mkstemp(dir=self.db_dir, suffix=".part")
        os.close(fd)
        return path

    def discard(self, staged):
        """Delete a staged file, if it's still there and no interrupted
        install still has to put it in place."""
        if not os.path.exists(self.install_path):
            _remove(staged)

    # -- MMW's change times -------------------------------------------------

    def ensure_changes(self):
        """Create the change log if it isn't there yet."""
        if os.path.isfile(self.changes_path):
            return
        os.makedirs(self.root, exist_ok=True)
        _private(self.changes_path)
        con = sqlite3.connect(self.changes_path)
        try:
            con.execute(f"CREATE TABLE IF NOT EXISTS {CHANGES_TABLE} (uid TEXT PRIMARY KEY, changed INTEGER NOT NULL)")
            con.commit()
        finally:
            con.close()

    def _stamp_changes(self, uids):
        """Record now (Unix ms, server clock) as the change time of these
        transactions. A row synced from the app keeps the app's UTIME, which
        can be from before the sync, so clients reading incrementally go by
        this instead; API writes stamp their rows themselves (app.write_db).
        Rows never stamped go by their UTIME."""
        if not uids:
            return
        self.ensure_changes()
        now = int(time.time() * 1000)
        con = sqlite3.connect(self.changes_path)
        try:
            con.executemany(f"INSERT OR REPLACE INTO {CHANGES_TABLE} (uid, changed) VALUES (?, ?)",
                            [(uid, now) for uid in uids])
            con.commit()
        finally:
            con.close()

    # -- installing a database -------------------------------------------------

    def install_db(self, staged, source, name, **extra):
        """Validate the staged file and make it the working database, backing
        up the one it replaces. `source` is "manual" or "gdrive"; `name` is
        the original file name, shown in the UI. Extra keyword args (e.g. the
        Drive file id/md5) are stored with the provenance. The file also
        becomes the sync base (it's what the app has), and a pending sync
        is dropped. The staged file is consumed either way, but a pending
        sync's snapshot only once it's installed. Raises UnsupportedDatabase
        if it isn't usable."""
        self._install(staged, staged, source, name, extra)

    def install_merged(self, merged, incoming, source, name, **extra):
        """Make a sync's merged database the working one. The one it replaces
        is backed up with the incoming snapshot alongside, and `incoming`
        becomes the new sync base. Until it's handed back to the app, the
        working db has changes the app lacks ("unsynced"). Consumes `merged`
        and drops the pending sync. The caller holds exclusive() from before
        it read the working db to build `merged`."""
        self._install(merged, incoming, source, name, {"unsynced": True, **extra}, {INCOMING_NAME: incoming})

    def _install(self, staged, base, source, name, info, backup_extra=None):
        """Everything that can fail on a bad file comes first and changes
        nothing. Saving install.json settles it: from then on the install is
        carried out, by _recover() if this one is cut off."""
        try:
            with self.exclusive():
                check_db_file(staged)
                changed = []
                if self.db_exists():
                    self.backup(extra=backup_extra)
                    changed = _changed_transactions(self.db_path, staged)
                _copy_atomic(base, self.next_base_path)
                _fsync(staged)
                now = datetime.now().isoformat(timespec="seconds")
                _save_json(self.install_path, {
                    "staged": os.path.relpath(staged, self.root),
                    "changed": changed,
                    "config": {
                        "db_source": source,
                        "db_info": {
                            "name": os.path.basename(name),
                            "installed_at": now,
                            "synced_at": now,
                            "installed_md5": file_md5(staged),
                            **info,
                        },
                    },
                })
                self._finish_install()
        finally:
            if staged != self.incoming_path:  # a pending sync stays pending
                self.discard(staged)

    def _finish_install(self):
        """Carry out the install in install.json, if there is one. Each step
        can run again after a crash in any of them. The sync base only moves
        once the working db has: the other way round, the app's changes
        would look like ones undone here."""
        todo = _load_json(self.install_path)
        if not todo:
            return
        staged = os.path.join(self.root, todo["staged"])
        if os.path.exists(staged):  # else it's already in place
            for suffix in ("-journal", "-wal", "-shm"):
                _remove(self.db_path + suffix)
            _replace(staged, self.db_path)
        self._backed_up = False
        self._stamp_changes(todo["changed"])
        if os.path.exists(self.next_base_path):
            _replace(self.next_base_path, self.base_path)
        shutil.rmtree(self.pushed_dir, ignore_errors=True)
        self.save_config(todo["config"])
        self.clear_pending()
        os.remove(self.install_path)

    def db_info(self):
        return self.load_config().get("db_info") or {}

    def update_db_info(self, **fields):
        with self._lock:
            self.save_config({"db_info": {**self.db_info(), **fields}})

    def local_modified(self):
        """True when the working db has been edited since it was installed
        or last synced."""
        md5 = self.db_info().get("installed_md5")
        return bool(md5) and self.db_exists() and file_md5(self.db_path) != md5

    def unsynced(self):
        """True when the working db has changes the app (for a Drive sync:
        the file on Drive) doesn't have yet."""
        return bool(self.db_info().get("unsynced")) or self.local_modified()

    # -- sync state (see dbsync.py) -------------------------------------------

    def set_base(self, src):
        """Record src as the snapshot this db and the app last had in
        common, and forget the states handed back to the app before it."""
        with self.exclusive():
            _copy_atomic(src, self.base_path)
            shutil.rmtree(self.pushed_dir, ignore_errors=True)

    def add_pushed(self, src):
        """Remember src as a state handed back to the app (uploaded to Drive
        or downloaded), which its next backup may descend from."""
        with self.exclusive():
            name = datetime.now().strftime("%Y%m%d_%H%M%S_%f") + ".mmbak"
            _copy_atomic(src, os.path.join(self.pushed_dir, name))
            for old in self._pushed()[PUSHED_KEEP:]:
                os.remove(old)

    def _pushed(self):
        if not os.path.isdir(self.pushed_dir):
            return []
        names = sorted((n for n in os.listdir(self.pushed_dir) if n.endswith(".mmbak")), reverse=True)
        return [os.path.join(self.pushed_dir, n) for n in names]

    def base_candidates(self):
        """Snapshots the app's next backup may descend from, safest first:
        the last one taken from the app, then states handed back to it,
        newest first."""
        return ([self.base_path] if os.path.isfile(self.base_path) else []) + self._pushed()

    def load_pending(self):
        """The sync waiting for review ({source, name, remote, started_at}),
        or None."""
        if not os.path.isfile(self.incoming_path):
            return None
        return _load_json(self.pending_path) or None

    def save_pending(self, staged, info):
        """Park a staged incoming snapshot until its merge is reviewed
        (replacing any earlier one)."""
        with self.exclusive():
            os.makedirs(self.sync_dir, exist_ok=True)
            _remove(self.pending_path)  # never the old details with the new file
            _replace(staged, self.incoming_path)
            _save_json(self.pending_path, {**info, "started_at": datetime.now().isoformat(timespec="seconds")})

    def clear_pending(self):
        """Drop the sync waiting for review. The caller holds exclusive(), so
        an interrupted install isn't still waiting to use the snapshot."""
        for path in (self.pending_path, self.incoming_path):
            _remove(path)

    # -- backups -------------------------------------------------------------

    def backup_settings(self):
        return {**BACKUP_DEFAULTS, **(self.load_config().get("backups") or {})}

    def save_backup_settings(self, keep, on_first_write, diff):
        self.save_config({"backups": {"keep": keep, "on_first_write": on_first_write, "diff": diff}})
        with self._lock:
            self._prune_backups()

    def _backup_folders(self):
        if not os.path.isdir(self.backup_dir):
            return []
        return sorted(d for d in os.listdir(self.backup_dir) if os.path.isdir(os.path.join(self.backup_dir, d)))

    def _write_diff(self, diff_path, prev_dir, new_db_path):
        """diff.txt: a unified diff of the SQL dumps against the previous
        backup, so it's easy to see what changed without per-query logging."""
        prev_db = None
        if prev_dir:
            names = sorted(f for f in os.listdir(prev_dir) if f.endswith(".mmbak") and f != INCOMING_NAME)
            own = os.path.basename(self.db_path)
            if names:
                prev_db = os.path.join(prev_dir, own if own in names else names[0])
        if prev_db is None:
            text = "Initial backup: no prior snapshot to diff against.\n"
        else:
            try:
                diff = list(difflib.unified_diff(
                    _dump_lines(prev_db), _dump_lines(new_db_path),
                    fromfile=os.path.relpath(prev_db, self.backup_dir),
                    tofile=os.path.relpath(new_db_path, self.backup_dir),
                ))
                text = "".join(diff) or f"No changes since {os.path.basename(prev_dir)}.\n"
            except sqlite3.Error as e:
                text = f"Diff unavailable ({e}).\n"
        _private(diff_path)
        with open(diff_path, "w") as f:
            f.write(text)

    def _prune_backups(self):
        keep = self.backup_settings()["keep"]
        folders = self._backup_folders()
        for old in folders[:-keep] if keep > 0 else []:
            shutil.rmtree(os.path.join(self.backup_dir, old), ignore_errors=True)

    def backup(self, extra=None):
        """Snapshot the working db into backups/<stamp>/ (with a diff.txt
        against the previous snapshot, unless turned off in settings);
        returns the new folder. Uses SQLite's online backup API so the copy
        is consistent even if the file is open elsewhere. `extra`
        ({file name: path}) is copied in alongside."""
        with self.exclusive():
            folders = self._backup_folders()
            prev_dir = os.path.join(self.backup_dir, folders[-1]) if folders else None
            stamp = datetime.now().strftime("%Y%m%d_%H%M%S")
            archive_dir = os.path.join(self.backup_dir, stamp)
            suffix = 2
            while os.path.exists(archive_dir):
                archive_dir = os.path.join(self.backup_dir, f"{stamp}_{suffix}")
                suffix += 1
            os.makedirs(self.backup_dir, exist_ok=True)
            os.chmod(self.backup_dir, 0o700)
            os.makedirs(archive_dir, mode=0o700)

            dest = os.path.join(archive_dir, os.path.basename(self.db_path))
            _private(dest)
            copy_db(self.db_path, dest)
            for name, path in (extra or {}).items():
                _private(os.path.join(archive_dir, name))
                shutil.copyfile(path, os.path.join(archive_dir, name))
            if self.backup_settings()["diff"]:
                self._write_diff(os.path.join(archive_dir, "diff.txt"), prev_dir, dest)
            self._prune_backups()
            return archive_dir

    def backup_once(self):
        """Back up the working db the first time it's about to be written
        after startup or after a new file was installed (unless turned off)."""
        with self.exclusive():
            if not self._backed_up and self.backup_settings()["on_first_write"]:
                self.backup()
                self._backed_up = True

    def backup_count(self):
        return len(self._backup_folders())

    def latest_backup(self):
        """Folder name (its timestamp) of the newest backup, or ""."""
        folders = self._backup_folders()
        return folders[-1] if folders else ""


_stores = {}


def _transactions(path):
    """{uid: {column: value}} of a database's INOUTCOME rows."""
    con = connect(path)
    try:
        cur = con.execute("SELECT * FROM INOUTCOME")
        cols = [d[0] for d in cur.description]
        return {row["uid"]: row for row in (dict(zip(cols, r)) for r in cur) if row.get("uid")}
    finally:
        con.close()


def _changed_transactions(old_db, new_db):
    """The uids of every transaction that differs between two databases:
    added, changed or gone."""
    old, new = _transactions(old_db), _transactions(new_db)
    return sorted(uid for uid in old.keys() | new.keys() if old.get(uid) != new.get(uid))


def user_dir(username):
    return os.path.join(USERS_DIR, username)


def store_for(username):
    """The Store for a user (usernames are validated by users.py before they
    ever reach a path)."""
    with _app_lock:
        if username not in _stores:
            _stores[username] = Store(user_dir(username))
        return _stores[username]


def forget_store(username):
    with _app_lock:
        _stores.pop(username, None)


def adopt_legacy_data(username):
    """Move a pre-multi-user install's config.json, db/ and backups/ from the
    top of DATA_DIR into this user's folder. No-op when there's nothing to
    move or the user already has data."""
    dest = user_dir(username)
    legacy = [n for n in ("config.json", "db", "backups") if os.path.exists(os.path.join(DATA_DIR, n))]
    if not legacy or os.path.exists(os.path.join(dest, "config.json")):
        return False
    os.makedirs(dest, exist_ok=True)
    for name in legacy:
        os.replace(os.path.join(DATA_DIR, name), os.path.join(dest, name))
    store = store_for(username)
    cfg = store.load_config()
    for key in ("secret_key", "db_dir"):  # app-wide now / long unused
        cfg.pop(key, None)
    _save_json(store.config_path, cfg)
    return True
