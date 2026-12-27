"""Regressions for the smaller findings of the 2026-11 code review."""
import json
import logging
import os
import sqlite3
import stat

import pytest

import dbstore
import dbsync
import edits
import gdrive
import mmbak
import reads
import users
from test_api import api, db_path, row  # noqa: F401  (api is a fixture)
from test_merge import dbs, tx  # noqa: F401  (dbs is a fixture)

NEW = {"type": "expense", "account": "a1", "category": "c-fun", "amount": 5}


def add(api, **data):  # noqa: F811
    return api.post("transactions", {**NEW, **data})


def currency(code="cur-usd", account="a3", name="Cash 2"):
    mmbak.execute(db_path(), "INSERT INTO ASSETS (NIC_NAME, ORDERSEQ, ZDATA, uid, currencyUid, groupUid) "
                             "VALUES (?, 3, '0', ?, ?, 'g1')", (name, account, code))


# -- input -------------------------------------------------------------------------

def test_a_short_date_is_stored_in_full(api):  # noqa: F811
    r = add(api, date="2024-4-5")
    assert r.status_code == 201 and r.get_json()["transaction"]["date"] == "2024-04-05"


@pytest.mark.parametrize("amount", [True, "1_000", "1e999", 10**400, 1e13, "٣"])
def test_amounts_that_arent_plain_numbers_are_refused(api, amount):  # noqa: F811
    r = add(api, amount=amount)
    assert r.status_code == 400 and "amount" in r.get_json()["error"]


@pytest.mark.parametrize("url,body", [
    ("/api/app/accounts/a1", {"move": "1"}), ("/api/app/accounts/a1", {"move": True}),
    ("/api/app/categories/1/c-fun", {"move": [1]}), ("/api/app/accounts/a1", {"order": "²"}),
    ("/api/app/categories/1", {"name": "X", "parent": ["c-food"]}),
])
def test_wrong_json_types_are_refused(client, url, body):
    method = client.post if url.endswith("/1") else client.patch
    assert method(url, json=body, headers=client.csrf).status_code == 400


@pytest.mark.parametrize("path", [
    "transactions?offset=" + "9" * 30, "transactions?updated_since=" + "9" * 30, "balances?at=" + "9" * 30,
])
def test_huge_query_numbers_are_refused(api, path):  # noqa: F811
    assert api.get(path).status_code == 400


@pytest.mark.parametrize("url", [
    "/api/app/accounts/a1?from=0001-01-01&to=2024-01-01", "/api/app/total?month=9999-12",
    "/api/app/total?month=0001-01",
])
def test_dates_at_the_ends_of_time_are_refused(client, url):
    assert client.get(url).status_code == 400


def test_post_refuses_an_unknown_field(api):  # noqa: F811
    r = add(api, descripton="typo")
    assert r.status_code == 400 and "descripton" in r.get_json()["error"]


def test_a_create_with_its_own_uid_is_not_added_twice(api):  # noqa: F811
    uid = "0b7e6a52-2f0e-4c43-9a55-0d7f3a3c9d11"
    assert add(api, uid=uid).get_json()["transaction"]["uid"] == uid
    assert add(api, uid=uid).status_code == 409
    assert add(api, uid="nonsense").status_code == 400
    r = api.post("transactions/batch", {"operations": [{"op": "create", "transaction": {**NEW, "uid": uid}}]})
    assert r.status_code == 409


def test_patch_sets_and_removes_a_fee(api):  # noqa: F811
    t = api.post("transactions", {"type": "transfer", "account": "a1", "to_account": "a2",
                                  "amount": 9}).get_json()["transaction"]
    assert api.patch(f"transactions/{t['uid']}", {"fee_category": "c-fun"}).status_code == 400
    r = api.patch(f"transactions/{t['uid']}", {"fee": 2, "fee_category": "c-fun"})
    assert r.status_code == 200 and r.get_json()["mirror"]
    fees = "SELECT * FROM INOUTCOME WHERE txUidFee <> '' AND DO_TYPE = '1' AND IS_DEL = 0"
    assert mmbak.query(db_path(), fees)[0]["AMOUNT_ACCOUNT"] == 2
    assert api.patch(f"transactions/{t['uid']}", {"fee": 0}).status_code == 200
    assert mmbak.query(db_path(), fees) == []


# -- errors and limits -------------------------------------------------------------

def test_a_crash_under_api_is_answered_in_json(api, monkeypatch):  # noqa: F811
    from app import app
    monkeypatch.setitem(app.config, "PROPAGATE_EXCEPTIONS", False)
    monkeypatch.setattr(reads, "get_currencies", lambda con: 1 / 0)
    r = api.get("currencies")
    assert r.status_code == 500 and r.get_json()["ok"] is False


def test_a_huge_api_body_is_refused_in_json(api):  # noqa: F811
    r = api.post("transactions", {**NEW, "note": "x" * (9 * 1024 * 1024)})
    assert r.status_code == 413 and r.get_json()["ok"] is False


def test_nothing_reads_between_a_change_time_and_its_commit(client):
    from app import app, write_db
    with app.test_request_context():
        from flask import g
        g.user = "alice"
        with write_db() as con:
            edits.update_transaction(con, "t1", {"note": "x"})
            other = sqlite3.connect(db_path(), timeout=0)
            with pytest.raises(sqlite3.OperationalError, match="locked"):
                other.execute("SELECT COUNT(*) FROM INOUTCOME")
            other.close()


# -- currencies --------------------------------------------------------------------

def test_moving_to_another_currency_converts_the_amount(api):  # noqa: F811
    api.patch("transactions/t1", {"account": "a2"})  # 10 EUR at 0.9
    assert (row("t1")["AMOUNT_ACCOUNT"], row("t1")["currencyUid"]) == (11.11, "cur-eur")
    api.patch("transactions/t1", {"account": "a1"})
    assert row("t1")["AMOUNT_ACCOUNT"] == 10


def test_a_given_amount_in_the_new_currency_is_what_was_entered(api):  # noqa: F811
    api.patch("transactions/t1", {"account": "a2", "amount": 12})
    r = row("t1")
    assert (r["AMOUNT_ACCOUNT"], r["currencyUid"], float(r["IN_ZMONEY"])) == (12, "cur-usd", 12)


def test_a_transfer_that_becomes_one_currency_keeps_one_amount(api):  # noqa: F811
    currency("cur-usd")
    t = api.post("transactions", {"type": "transfer", "account": "a1", "to_account": "a2", "amount": 9,
                                  "to_amount": 10.5}).get_json()
    got = api.patch(f"transactions/{t['transaction']['uid']}", {"account": "a3"}).get_json()
    assert got["transaction"]["amount"] == got["mirror"]["amount"] == 10.5


def test_a_transfer_is_converted_to_the_currencys_decimals(api):  # noqa: F811
    mmbak.execute(db_path(), "UPDATE CURRENCY SET DECIMAL_POINT = 0, RATE = 0.007 WHERE uid = 'cur-usd'")
    body = {"type": "transfer", "account": "a1", "to_account": "a2", "amount": 1}
    assert api.post("transactions", body).get_json()["mirror"]["amount"] == 143
    mmbak.execute(db_path(), "UPDATE CURRENCY SET RATE = 0 WHERE uid = 'cur-usd'")
    assert api.post("transactions", body).status_code == 400


@pytest.mark.parametrize("x,expected", [(0.125, 0.13), (-0.125, -0.13), (2.675, 2.67), (1.0, 1.0)])
def test_money_is_rounded_as_sqlite_does(x, expected):
    assert reads.round_money(x, 2) == expected == sqlite3.connect(":memory:").execute(
        "SELECT ROUND(?, 2)", (x,)).fetchone()[0]


# -- categories and grouping -------------------------------------------------------

def both_trees():
    """c-fun also as an income category, with one income row."""
    mmbak.execute(db_path(), "INSERT INTO ZCATEGORY (C_IS_DEL, NAME, ORDERSEQ, TYPE, STATUS, uid) "
                             "VALUES (0, 'Gifts', 2, 0, 0, 'c-fun')")
    mmbak.add_tx(db_path(), "gift", do_type="0", ctg="c-fun", amount=50)


def test_category_totals_keep_the_trees_apart(client):
    both_trees()
    con = sqlite3.connect(db_path())
    con.row_factory = sqlite3.Row
    totals = reads.get_category_totals(con)
    con.close()
    assert [t[2] for t in totals[("c-fun", 0)]] == [1]
    assert [t[2] for t in totals[("c-fun", 1)]] == [1]
    html = client.get("/editor/categories").get_data(as_text=True)
    assert 'data-raw="50' in html


def test_category_filter_can_name_the_tree(api, client):  # noqa: F811
    both_trees()

    def found(value):
        return {t["uid"] for t in api.get(f"transactions?category={value}").get_json()["transactions"]}

    assert found("c-fun") == {"gift", "t4"}
    assert found("0:c-fun") == {"gift"}
    assert found("1:c-fun") == {"t4"}
    assert found("1:c-food") == {"t1", "t2"}
    html = client.get("/editor/transactions?category=0:c-fun").get_data(as_text=True)
    assert 'value="0:c-fun" checked' in html and 'value="1:c-fun" checked' not in html


def test_groups_arent_split_by_another_accounts_row(client):
    for uid, account, t in (("g1", "a1", 0), ("g2", "a2", 1000), ("g3", "a1", 2000)):
        mmbak.add_tx(db_path(), uid, wdate="2030-01-01", asset=account, zdate=1893456000000 + t)
    con = sqlite3.connect(db_path())
    con.row_factory = sqlite3.Row
    where = lambda exclude=None: ("i.WDATE = '2030-01-01'", [])  # noqa: E731
    assert reads.group_stats(con, {"build_where": where})["groups"] == 2
    con.close()


# -- merge -------------------------------------------------------------------------

def test_amount_and_account_changed_apart_are_one_conflict(dbs):  # noqa: F811
    mmbak.execute(dbs.local, "UPDATE INOUTCOME SET assetUid = 'a2' WHERE uid = 't1'")
    mmbak.execute(dbs.remote, "UPDATE INOUTCOME SET AMOUNT_ACCOUNT = 12, IN_ZMONEY = '12' WHERE uid = 't1'")
    (conflict,) = dbs.plan().conflicts
    assert {f[0] for f in conflict.fields} >= {"assetUid", "AMOUNT_ACCOUNT"}


def test_transfer_legs_decided_apart_are_refused(dbs):  # noqa: F811
    for path in (dbs.base, dbs.local, dbs.remote):
        mmbak.execute(path, "UPDATE ASSETS SET currencyUid = 'cur-eur'")
        for uid, do_type, a, b in (("x3", "3", "a1", "a2"), ("x4", "4", "a2", "a1")):
            mmbak.add_tx(path, uid, do_type=do_type, asset=a, amount=10, toAssetUid=b, txUidTrans="tr", ctg="")
    for path, amount in ((dbs.local, 11), (dbs.remote, 12)):
        mmbak.execute(path, "UPDATE INOUTCOME SET AMOUNT_ACCOUNT = ? WHERE txUidTrans = 'tr'", (amount,))
    plan = dbs.plan()
    first, second = sorted(plan.conflicts, key=lambda c: c.key)
    mixed = plan.resolve({first.id: "local", second.id: "remote"})
    assert [p[0] for p in plan.problems(mixed)] == ["transfer_mismatch"]
    assert plan.problems(plan.resolve({first.id: "remote", second.id: "remote"})) == []


# -- accounts, sessions and Google -------------------------------------------------

def test_the_proxy_cant_claim_the_first_account(data_dir, monkeypatch):
    import app as app_module
    monkeypatch.setattr(app_module, "AUTH_HEADER", "Remote-User")
    monkeypatch.setattr(app_module, "TRUSTED_PROXIES", [app_module.ipaddress.ip_network("127.0.0.1/32")])
    r = app_module.app.test_client().get("/", headers={"Remote-User": "mallory"})
    assert r.status_code == 302 and "/setup/account" in r.location and not users.has_users()


def test_the_google_callback_needs_the_state(client, monkeypatch):
    asked = []
    monkeypatch.setattr(gdrive, "exchange_code", lambda *a: asked.append(a))
    with client.session_transaction() as s:
        s.update(gdrive_state="expected", gdrive_redirect_uri="http://localhost/cb")
    client.get("/setup/gdrive/callback?code=theirs")
    assert asked == []


def test_a_link_cant_mark_the_database_as_downloaded(client):
    assert client.get("/db/download").status_code == 405


def test_log_out_everywhere_ends_other_sessions(client):
    with client.session_transaction() as s:
        copied = dict(s)
    client.post("/account/logout-everywhere", headers=client.csrf)
    with client.session_transaction() as s:
        s.clear()
        s.update(copied)
    assert client.get("/api/app/meta").status_code == 401


def test_a_passwordless_account_costs_the_same_to_guess(data_dir, monkeypatch):
    users.create("boss", "correct horse")
    users.create("proxied", None)
    hashed = []
    monkeypatch.setattr(users, "check_password_hash", lambda h, p: hashed.append(h) or False)
    users.verify("proxied", "x")
    assert hashed == [users._DUMMY_HASH]


def test_removing_a_user_drops_their_google_key(client):
    users.create("bob", "correct horse")
    dbstore.store_for("bob").save_config({"gdrive": {"refresh_token": "secret"}})
    users.remove("bob")
    removed = os.path.join(dbstore.USERS_DIR, ".removed")
    (name,) = os.listdir(removed)
    assert dbstore.Store(os.path.join(removed, name)).load_config()["gdrive"] == {}


def test_backups_and_the_change_log_are_private(client):
    store = dbstore.store_for("alice")
    old = os.umask(0o022)
    try:
        store.ensure_changes()
        folder = store.backup()
    finally:
        os.umask(old)
    paths = [store.changes_path] + [os.path.join(folder, n) for n in os.listdir(folder)]
    assert {stat.S_IMODE(os.stat(p).st_mode) for p in paths} == {0o600}


def test_failed_logins_are_logged_without_the_password(client, caplog):
    from app import app
    with caplog.at_level(logging.INFO, logger="mmw"):
        c = app.test_client()
        with c.session_transaction() as s:
            s["csrf"] = "t"
        c.post("/login", data={"username": "alice", "password": "hunter22", "csrf_token": "t"})
        c.post("/login", data={"username": "hunter33", "password": "x", "csrf_token": "t"})
    assert "failed login: user 'alice'" in caplog.text and "an unknown user" in caplog.text
    assert "hunter" not in caplog.text


# -- Google Drive failures ---------------------------------------------------------

class Reply:
    status_code = 200
    headers = {"content-type": "application/json"}

    def __init__(self, body=None):
        self.body = body

    def json(self):
        if self.body is None:
            raise ValueError("not JSON")
        return self.body

    def iter_content(self, size):
        yield b"part"
        raise gdrive.requests.exceptions.ChunkedEncodingError("cut off")

    def close(self):
        pass


def test_a_download_cut_off_is_a_drive_error(client, monkeypatch, tmp_path):
    monkeypatch.setattr(gdrive, "_get", lambda *a, **kw: Reply())
    with pytest.raises(gdrive.GDriveError):
        gdrive.download(dbstore.store_for("alice"), {"id": "f"}, str(tmp_path / "x"))


@pytest.mark.parametrize("body", [None, {"expires_in": 3600}])
def test_a_broken_token_reply_is_a_drive_error(client, monkeypatch, body):
    monkeypatch.setattr(gdrive.requests, "post", lambda *a, **kw: Reply(body))
    with pytest.raises(gdrive.GDriveError):
        gdrive._token_request(dbstore.store_for("alice"), {})


@pytest.mark.parametrize("keep,saved", [("5", 5), ("", 30), ("x", 30), ("-1", 30), ("1001", 30)])
def test_backup_settings_route(client, keep, saved):
    client.post("/settings/backups", data={"keep": keep, "csrf_token": "t"})
    assert dbstore.store_for("alice").backup_settings()["keep"] == saved
