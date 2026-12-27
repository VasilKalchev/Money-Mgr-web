"""Auth, CSRF, proxy trust and the unsupported-schema guard."""
import ipaddress
import shutil

import pytest

import app as appmod
import dbstore
import mmbak
import users


@pytest.fixture
def anon(data_dir):
    users.create("alice", "correct horse")
    return appmod.app.test_client()


def test_anonymous_page_redirects_to_login(anon):
    r = anon.get("/editor/transactions")
    assert r.status_code == 302 and "/login" in r.headers["Location"]


def test_anonymous_api_gets_401_json(anon):
    r = anon.get("/api/transactions/uids")
    assert r.status_code == 401 and r.get_json()["ok"] is False


def test_no_users_redirects_to_first_account(data_dir):
    r = appmod.app.test_client().get("/editor/transactions")
    assert r.status_code == 302 and "/setup/account" in r.headers["Location"]


def test_healthz_is_public(anon):
    assert anon.get("/healthz").status_code == 200


def test_security_headers(client):
    r = client.get("/editor/transactions")
    assert "frame-ancestors 'none'" in r.headers["Content-Security-Policy"]
    assert r.headers["X-Frame-Options"] == "DENY"
    assert r.headers["Cache-Control"] == "no-store"


def test_session_version_mismatch_logs_out(client):
    users.set_password("alice", "brand new pass")
    r = client.get("/api/transactions/uids")
    assert r.status_code == 401


def test_removed_user_session_is_dead(client):
    users.create("bob", "longenough")
    users.set_admin("bob", True)
    users.remove("alice")
    assert client.get("/api/transactions/uids").status_code == 401


def test_removed_user_session_stays_dead_when_the_name_is_used_again(client):
    users.create("bob", "longenough")
    users.set_admin("bob", True)
    users.remove("alice")
    users.create("alice", "brand new pass")
    assert client.get("/api/transactions/uids").status_code == 401


def test_login_flow_and_throttling(anon):
    def attempt(pw):
        with anon.session_transaction() as s:
            s["csrf"] = "t"
        return anon.post("/login", data={"username": "alice", "password": pw, "csrf_token": "t"})

    assert attempt("wrong").status_code == 200  # the form again
    with anon.session_transaction() as s:
        assert "user" not in s
    r = attempt("correct horse")
    assert r.status_code == 302
    with anon.session_transaction() as s:
        assert s["user"] == "alice"


def test_lockout_blocks_even_correct_password(anon):
    with anon.session_transaction() as s:
        s["csrf"] = "t"
    for _ in range(users.MAX_FAILURES["user"]):
        anon.post("/login", data={"username": "alice", "password": "nope", "csrf_token": "t"})
    r = anon.post("/login", data={"username": "alice", "password": "correct horse", "csrf_token": "t"})
    assert r.status_code != 302
    with anon.session_transaction() as s:
        assert "user" not in s
    assert r.status_code == 429 and int(r.headers["Retry-After"]) > 0


def test_wrong_setup_codes_are_throttled(data_dir):
    c = appmod.app.test_client()
    with c.session_transaction() as s:
        s["csrf"] = "t"
    form = {"username": "alice", "password": "correct horse", "password2": "correct horse", "csrf_token": "t"}
    for _ in range(users.MAX_FAILURES["ip"]):
        assert c.post("/setup/account", data={**form, "setup_code": "nope"}).status_code == 200
    r = c.post("/setup/account", data={**form, "setup_code": users.setup_code()})
    assert r.status_code == 429 and not users.has_users()


def test_wrong_current_passwords_are_throttled(client):
    form = {"password": "brand new pass", "password2": "brand new pass", "csrf_token": "t"}
    for _ in range(users.MAX_FAILURES["user"]):
        client.post("/account/password", data={**form, "current": "nope"})
    client.post("/account/password", data={**form, "current": "correct horse"})
    assert users.verify("alice", "correct horse")
    assert users.locked_out("9.9.9.9", "alice") > 0  # the login is locked too


@pytest.mark.parametrize("target, ok", [
    ("/editor/transactions", True),
    ("//evil.com", False),
    ("https://evil.com", False),
    ("/\\evil.com", False),
    ("/\t/evil.com", False),  # browsers drop tabs and newlines
    ("/\n/evil.com", False),
    ("/\r//evil.com", False),
    ("", False),
    (None, False),
])
def test_safe_next(target, ok):
    with appmod.app.test_request_context():
        assert (appmod._safe_next(target) == target) is ok


@pytest.mark.parametrize("sneaky", ["/%09/evil.com", "/%0A/evil.com"])
def test_login_link_cannot_lead_to_another_site(client, sneaky):
    r = client.get(f"/login?next={sneaky}")
    assert r.status_code == 302 and r.headers["Location"] == "/"


# -- CSRF ----------------------------------------------------------------------

def test_post_without_token_rejected(client):
    r = client.post("/db/backup")
    assert r.status_code == 302  # flashed and redirected back
    assert dbstore.store_for("alice").backup_count() == 0


def test_post_with_wrong_token_rejected(client):
    r = client.post("/db/backup", headers={"X-CSRF-Token": "wrong"})
    assert r.status_code == 302
    assert dbstore.store_for("alice").backup_count() == 0


def test_post_with_header_or_field_token_accepted(client):
    client.post("/db/backup", headers=client.csrf)
    client.post("/db/backup", data={"csrf_token": "t"})
    assert dbstore.store_for("alice").backup_count() == 2


def test_api_csrf_failure_is_json_400(client):
    r = client.patch("/api/transactions/t1", json={})
    assert r.status_code == 400 and r.get_json()["ok"] is False


# -- client_ip and the trusted proxy -------------------------------------------

def ip_for(monkeypatch, remote, xff=None, trusted=("10.0.0.0/8",)):
    monkeypatch.setattr(appmod, "TRUSTED_PROXIES", [ipaddress.ip_network(t) for t in trusted])
    headers = {"X-Forwarded-For": xff} if xff else {}
    with appmod.app.test_request_context(environ_base={"REMOTE_ADDR": remote}, headers=headers):
        return appmod.client_ip()


def test_client_ip_ignores_xff_from_untrusted_peer(monkeypatch):
    assert ip_for(monkeypatch, "203.0.113.5", xff="1.2.3.4") == "203.0.113.5"


def test_client_ip_uses_xff_from_trusted_proxy(monkeypatch):
    assert ip_for(monkeypatch, "10.0.0.2", xff="198.51.100.7") == "198.51.100.7"


def test_client_ip_takes_nearest_untrusted_hop_not_forged_left(monkeypatch):
    # client forged "6.6.6.6"; our proxy appended the real peer, an inner proxy appended itself
    assert ip_for(monkeypatch, "10.0.0.2", xff="6.6.6.6, 198.51.100.7, 10.0.0.9") == "198.51.100.7"


def test_client_ip_falls_back_to_peer(monkeypatch):
    assert ip_for(monkeypatch, "10.0.0.2") == "10.0.0.2"
    assert ip_for(monkeypatch, "10.0.0.2", xff="10.0.0.3") == "10.0.0.2"


def test_no_trusted_proxies_means_none_trusted(monkeypatch):
    assert ip_for(monkeypatch, "10.0.0.2", xff="1.2.3.4", trusted=()) == "10.0.0.2"


def test_proxy_header_auth(data_dir, monkeypatch):
    users.create("alice", "correct horse")
    monkeypatch.setattr(appmod, "AUTH_HEADER", "X-Remote-User")
    monkeypatch.setattr(appmod, "TRUSTED_PROXIES", [ipaddress.ip_network("127.0.0.0/8")])
    c = appmod.app.test_client()
    # test client peer is 127.0.0.1: trusted, so the header is honored and creates the account
    r = c.get("/api/transactions/uids", headers={"X-Remote-User": "Newbie"})
    assert r.status_code == 409  # logged in, with no database yet
    with c.session_transaction() as s:
        assert "user" not in s  # the header alone, no session made from it
    assert c.get("/api/v1/status", headers={"X-Remote-User": "Newbie"}).get_json()["user"] == "newbie"
    assert users.get("newbie")["password_hash"] == ""
    # an untrusted peer cannot use the header
    r = c.get("/api/transactions/uids", headers={"X-Remote-User": "alice"},
              environ_overrides={"REMOTE_ADDR": "203.0.113.5"})
    assert r.status_code == 401
    # an invalid name is refused outright
    r = c.get("/", headers={"X-Remote-User": "bad name!"})
    assert r.status_code == 403


# -- unsupported schema ----------------------------------------------------------

def test_unsupported_version_is_409(client, monkeypatch):
    monkeypatch.setattr(dbstore, "SUPPORTED_USER_VERSIONS", {99})
    r = client.get("/api/transactions/uids")
    assert r.status_code == 409
    r = client.get("/editor/transactions")
    assert r.status_code == 409


def test_no_database_redirects_to_setup(data_dir):
    users.create("bob", "longenough")
    c = appmod.app.test_client()
    with c.session_transaction() as s:
        s.update(user="bob", ver=users.get("bob")["session_version"], csrf="t")
    assert "/setup" in c.get("/editor/transactions").headers["Location"]
    assert c.get("/api/transactions/uids").status_code == 409


# -- version -------------------------------------------------------------------

def test_every_page_header_shows_the_version(client):
    import app as appmod
    for url in ("/editor/transactions", "/settings"):
        assert f'class="muted app-version" title="Version">{appmod.VERSION}<' in client.get(url).get_data(as_text=True)


def test_version_falls_back_to_pyproject_for_a_local_run(monkeypatch):
    import app as appmod
    monkeypatch.delenv("MMW_VERSION", raising=False)
    assert appmod._app_version().endswith("-dev") and appmod._app_version()[0].isdigit()
    monkeypatch.setenv("MMW_VERSION", "dev")
    assert appmod._app_version().endswith("-dev")
    monkeypatch.setenv("MMW_VERSION", "v2.3.4")
    assert appmod._app_version() == "v2.3.4"


# -- user management is for admins only -------------------------------------------

def logged_in(name):
    """A client with a session for an existing user."""
    c = appmod.app.test_client()
    with c.session_transaction() as s:
        s.update(user=name, ver=users.get(name)["session_version"], csrf="t")
    c.csrf = {"X-CSRF-Token": "t"}
    return c


def me(c):
    """Who the client's session is logged in as, or None."""
    if c.get("/api/app/meta").status_code == 401:
        return None
    with c.session_transaction() as s:
        return s["user"]


def flashed(c):
    with c.session_transaction() as s:
        return " ".join(m for _, m in s.pop("_flashes", []))


# Every change the two /users routes can make.
ADMIN_POSTS = [
    ("/users", {"username": "mallory", "password": "longenough", "admin": "1"}),
    ("/users/alice/password", {"password": "taken over now"}),
    ("/users/alice/admin", {"admin": "0"}),
    ("/users/alice/remove", {}),
    ("/users/bob/admin", {"admin": "1"}),
]


@pytest.mark.parametrize("path, form", [("/users", None)] + ADMIN_POSTS)
def test_user_management_is_refused_to_a_non_admin(client, path, form):
    users.create("bob", "longenough")
    bob = logged_in("bob")
    before = users.all_users()
    r = bob.get(path) if form is None else bob.post(path, data=form, headers=bob.csrf)
    assert r.status_code == 403
    assert users.all_users() == before


@pytest.mark.parametrize("path, form", ADMIN_POSTS)
def test_user_management_is_refused_to_a_proxy_user_who_is_not_admin(client, monkeypatch, path, form):
    monkeypatch.setattr(appmod, "AUTH_HEADER", "X-Remote-User")
    monkeypatch.setattr(appmod, "TRUSTED_PROXIES", [ipaddress.ip_network("127.0.0.0/8")])
    users.create("bob", "longenough")
    c = appmod.app.test_client()
    with c.session_transaction() as s:
        s["csrf"] = "t"
    before = users.all_users()
    r = c.post(path, data=form, headers={"X-CSRF-Token": "t", "X-Remote-User": "bob"})
    assert r.status_code == 403
    assert users.all_users() == before


@pytest.mark.parametrize("path, form", ADMIN_POSTS)
def test_user_management_needs_a_login_and_the_csrf_token(client, path, form):
    users.create("bob", "longenough")
    before = users.all_users()
    assert appmod.app.test_client().post(path, data=form).status_code != 200
    assert client.post(path, data=form).status_code == 302  # no token: sent back with an error
    assert users.all_users() == before


def test_an_api_token_cannot_manage_users(client):
    token = users.create_token("alice", "script", write=True)
    before = users.all_users()["alice"]["password_hash"]
    c = appmod.app.test_client()
    c.post("/users/alice/password", data={"password": "taken over now"},
           headers={"Authorization": f"Bearer {token}"})
    assert users.get("alice")["password_hash"] == before


def test_admin_manages_other_users(client):
    assert client.get("/users").status_code == 200
    client.post("/users", data={"username": "Bob", "password": "longenough"}, headers=client.csrf)
    assert users.get("bob") and not users.get("bob").get("admin")
    client.post("/users", data={"username": "bob", "password": "longenough"}, headers=client.csrf)
    assert "already exists" in flashed(client)
    bob = logged_in("bob")

    client.post("/users/bob/password", data={"password": "a new password"}, headers=client.csrf)
    assert users.verify("bob", "a new password") and me(bob) is None
    assert me(client) == "alice"

    client.post("/users/bob/admin", data={"admin": "1"}, headers=client.csrf)
    assert users.get("bob")["admin"]
    client.post("/users/bob/admin", data={"admin": "0"}, headers=client.csrf)
    assert not users.get("bob")["admin"]

    client.post("/users/bob/remove", headers=client.csrf)
    assert users.get("bob") is None


@pytest.mark.parametrize("action, message", [
    ("admin", "your own admin rights"),
    ("remove", "can't remove yourself"),
])
def test_admin_cannot_demote_or_remove_themselves(client, action, message):
    users.create("bob", "longenough", admin=True)  # so it isn't the last-admin rule that refuses
    client.post(f"/users/alice/{action}", data={"admin": "0"}, headers=client.csrf)
    assert message in flashed(client)
    assert users.get("alice")["admin"]


def test_resetting_your_own_password_keeps_your_session_only(client):
    other = logged_in("alice")
    client.post("/users/alice/password", data={"password": "a new password"}, headers=client.csrf)
    assert me(client) == "alice" and me(other) is None


@pytest.mark.parametrize("path", ["/users/nobody/remove", "/users/alice/promote"])
def test_unknown_user_or_action_is_404(client, path):
    assert client.post(path, headers=client.csrf).status_code == 404


# -- one user never sees or changes another's data --------------------------------

@pytest.fixture
def bob(client, make_mmbak):
    """A second user with a database of their own: alice's plus one marked
    row, and with another note on t1."""
    users.create("bob", "longenough")
    store = dbstore.store_for("bob")
    staged = store.staging_path()
    shutil.copy(make_mmbak(), staged)
    mmbak.add_tx(staged, "bob-only", note="bob's secret")
    mmbak.execute(staged, "UPDATE INOUTCOME SET ZCONTENT = 'bob lunch' WHERE uid = 't1'")
    store.install_db(staged, "manual", "bob.mmbak")
    return logged_in("bob")


def md5(name):
    return dbstore.file_md5(dbstore.store_for(name).db_path)


def bearer(name):
    return {"Authorization": f"Bearer {users.create_token(name, 'script', write=True)}"}


def test_each_session_reads_its_own_database(client, bob):
    days = "/api/app/days?from=2024-01-01&to=2024-12-31"
    # alice, bob, alice again: nothing may stick from the request before
    for c, own in ((client, False), (bob, True), (client, False)):
        text = c.get(days).get_data(as_text=True)
        assert ("bob's secret" in text) is own and ("bob lunch" in text) is own
        assert ("bob-only" in c.get("/api/transactions/uids").get_data(as_text=True)) is own
    exported = dbstore.DATA_DIR + "/download.mmbak"
    with open(exported, "wb") as f:
        f.write(bob.post("/db/download", headers=bob.csrf).data)
    assert mmbak.query(exported, "SELECT 1 FROM INOUTCOME WHERE uid = 'bob-only'")


def test_each_token_reads_its_own_database(client, bob):
    api = appmod.app.test_client()
    alice_auth, bob_auth = bearer("alice"), bearer("bob")
    for auth, own in ((alice_auth, False), (bob_auth, True), (alice_auth, False)):
        text = api.get("/api/v1/transactions", headers=auth).get_data(as_text=True)
        assert ("bob's secret" in text) is own
        assert api.get("/api/v1/transactions/bob-only", headers=auth).status_code == (200 if own else 404)


def test_a_token_wins_over_another_users_session(client, bob):
    r = client.get("/api/v1/transactions", headers=bearer("bob"))  # alice's cookie, bob's token
    assert "bob's secret" in r.get_data(as_text=True)


def test_writes_stay_in_the_writers_database(client, bob):
    alice_md5 = md5("alice")
    api, auth = appmod.app.test_client(), bearer("bob")
    r = bob.patch("/api/transactions/t1", json={"field": "ZCONTENT", "value": "by session"}, headers=bob.csrf)
    assert r.status_code == 200
    assert api.patch("/api/v1/transactions/t2", json={"note": "by token"}, headers=auth).status_code == 200
    assert api.delete("/api/v1/transactions/t3", headers=auth).status_code == 200
    assert md5("alice") == alice_md5
    notes = dict(mmbak.query(dbstore.store_for("bob").db_path, "SELECT uid, ZCONTENT FROM INOUTCOME"))
    assert (notes["t1"], notes["t2"]) == ("by session", "by token")

    bob_md5 = md5("bob")
    assert client.delete("/api/v1/transactions/bob-only", headers=bearer("alice")).status_code == 404
    assert md5("bob") == bob_md5 and md5("alice") == alice_md5


def test_each_proxy_user_reads_their_own_database(client, bob, monkeypatch):
    monkeypatch.setattr(appmod, "AUTH_HEADER", "X-Remote-User")
    monkeypatch.setattr(appmod, "TRUSTED_PROXIES", [ipaddress.ip_network("127.0.0.0/8")])
    c = appmod.app.test_client()
    for name, own in (("alice", False), ("bob", True)):
        r = c.get("/api/v1/transactions", headers={"X-Remote-User": name})
        assert r.status_code == 200
        assert ("bob's secret" in r.get_data(as_text=True)) is own


# -- logout, password change, first account ---------------------------------------

def test_logout_ends_this_session(client):
    assert client.post("/logout", headers=client.csrf).location.endswith("/login")
    assert client.get("/api/app/meta").status_code == 401
    with client.session_transaction() as s:
        assert "user" not in s


def test_logout_needs_the_csrf_token(client):
    client.post("/logout")
    assert me(client) == "alice"


def test_password_change_keeps_this_session_and_ends_the_others(client):
    other = logged_in("alice")
    client.post("/account/password", headers=client.csrf,
                data={"current": "correct horse", "password": "a new password", "password2": "a new password"})
    assert "Password changed" in flashed(client)
    assert me(client) == "alice" and me(other) is None
    assert users.verify("alice", "a new password") and not users.verify("alice", "correct horse")


@pytest.mark.parametrize("new, again, message", [
    ("a new password", "another password", "don't match"),
    ("short", "short", "at least"),
])
def test_refused_password_change_changes_nothing(client, new, again, message):
    before = users.get("alice")
    client.post("/account/password", headers=client.csrf,
                data={"current": "correct horse", "password": new, "password2": again})
    assert message in flashed(client)
    assert users.get("alice") == before and me(client) == "alice"


def test_login_page_sends_a_logged_in_user_on(client):
    assert client.get("/login?next=/editor/transactions").location == "/editor/transactions"


def test_setup_code_creates_one_admin_and_logs_them_in(data_dir):
    c = appmod.app.test_client()
    c.get("/setup/account")
    with c.session_transaction() as s:
        token = s["csrf"]
    form = {"csrf_token": token, "username": "Boss", "password": "longenough", "password2": "longenough",
            "setup_code": users.setup_code()}

    c.post("/setup/account", data={**form, "password2": "different1"})
    assert not users.has_users()

    assert c.post("/setup/account", data=form).status_code == 302
    assert list(users.all_users()) == ["boss"] and users.get("boss")["admin"]
    assert "setup_code" not in dbstore.load_app_config()
    with c.session_transaction() as s:
        assert s["user"] == "boss" and s["ver"] == users.get("boss")["session_version"]
    # the page is closed once an account exists
    assert c.get("/setup/account").location.endswith("/login")
