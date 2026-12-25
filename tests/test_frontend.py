"""The pages' own JavaScript, run in Node on a stand-in for the browser
(run_page.js): reading typed amounts, and what is sent to the server."""
import html
import json
import re
import shutil
import subprocess
from pathlib import Path

import pytest

import dbstore
import mmbak

pytestmark = pytest.mark.skipif(not shutil.which("node"), reason="needs Node.js")

HERE = Path(__file__).parent
STATIC = HERE.parent / "src" / "static"


def db_path():
    return dbstore.store_for("alice").db_path


def run_page(page, test, elements=None, answers=None):
    """Run a page's scripts, then the body of an async JS function `test`
    in their scope. Returns what it returns. elements, answers: see
    run_page.js."""
    scripts, elements = [], dict(elements or {})
    for attrs, body in re.findall(r"<script([^>]*)>(.*?)</script>", page, re.S):
        attrs = dict(re.findall(r'(\w+)="([^"]*)"', attrs))
        if "src" in attrs:
            scripts.append((STATIC / attrs["src"].removeprefix("/static/").split("?")[0]).read_text())
        elif attrs.get("type") == "application/json":
            elements["#" + attrs["id"]] = {"textContent": body}
        else:
            scripts.append(body)
    r = subprocess.run(["node", str(HERE / "run_page.js")], capture_output=True, text=True, timeout=30,
                       input=json.dumps({"scripts": scripts, "elements": elements, "answers": answers or {},
                                         "test": test}))
    assert r.returncode == 0, r.stderr
    return json.loads(r.stdout)


def parse(text, locale, decimals=2):
    return run_page('<script src="/static/amounts.js"></script>',
                    f"return parseAmount({json.dumps(text)}, {json.dumps(locale)}, {decimals});")


# -- typed amounts ---------------------------------------------------------------

@pytest.mark.parametrize("locale, text, value", [
    ("de-DE", "12,75", 12.75), ("de-DE", "1.234,75", 1234.75), ("de-DE", "1.234", 1234), ("de-DE", "1.34,50", 134.5),
    ("bg-BG", "12,75", 12.75), ("bg-BG", "12.75", 12.75), ("bg-BG", "12\u00a0345,60", 12345.6),
    ("fr-FR", "1\u202f234,56", 1234.56), ("fr-FR", "1 234,56", 1234.56), ("sv-SE", "\u221212,50", -12.5),
    ("en-US", "1,234.56", 1234.56), ("en-US", "1,234", 1234), ("en-US", ".5", 0.5),
    ("en-IN", "12,34,567", 1234567), ("ar-EG", "\u0661\u0662\u066b\u0667\u0665", 12.75),
])
def test_an_amount_is_read_in_the_format_it_is_shown_in(locale, text, value):
    assert parse(text, locale) == value


@pytest.mark.parametrize("locale, text", [
    ("de-DE", "12.75"), ("de-DE", "1,234.56"), ("de-DE", "0.123"), ("bg-BG", "1.234"), ("bg-BG", "1.234,56"),
    ("en-US", "12,75"), ("en-US", "1.234"), ("en-US", "0,123"), ("en-US", "1.234,56"), ("en-US", "12abc"),
    ("en-US", "1e5"), ("en-US", ""), ("en-US", "-"),
])
def test_an_unclear_amount_is_refused(locale, text):
    assert parse(text, locale) is None


def test_a_currency_with_more_decimals_takes_them():
    assert parse("1.234", "en-US", 3) == 1.234


# -- the editor ------------------------------------------------------------------

def edit_amount(client, locale, typed, uid="t1"):
    """Type an amount in uid's cell on the editor page: {staged, shown,
    alerts} afterwards."""
    dbstore.store_for("alice").save_config({"locale": locale})
    page = client.get("/editor/transactions").get_data(as_text=True)
    cell = re.search(r'<input type="text" inputmode="decimal"[^>]*?data-orig="([^"]*)" data-decimals="([^"]*)"[^>]*?'
                     rf'''onchange="(patchAmount\('/api/transactions/{uid}', this\))"''', page, re.S)
    orig, decimals, onchange = map(html.unescape, cell.groups())
    return run_page(page, f"""
        const cell = element({{ dataset: {{ orig: {json.dumps(orig)}, decimals: {json.dumps(decimals)} }} }});
        showAmount(cell, cell.dataset.orig);
        cell.value = {json.dumps(typed)};
        (function () {{ {onchange}; }}).call(cell);
        return {{ staged: getPending(), shown: cell.value, alerts }};""")


@pytest.mark.parametrize("locale, typed, amount", [
    ("de-DE", "12,75", 12.75), ("de-DE", "1.234,75", 1234.75), ("bg-BG", "12,75", 12.75),
    ("fr-FR", "1\u202f234,56", 1234.56), ("en-US", "1,234.56", 1234.56),
])
def test_editor_saves_the_amount_typed(client, locale, typed, amount):
    d = edit_amount(client, locale, typed)
    assert d["alerts"] == [] and d["shown"].replace("\u00a0", " ") == typed.replace("\u00a0", " ")
    [change] = d["staged"]
    r = client.patch(change["url"], json=change["payload"], headers=client.csrf)
    assert r.status_code == 200
    [row] = mmbak.query(db_path(), "SELECT AMOUNT_ACCOUNT, IN_ZMONEY FROM INOUTCOME WHERE uid = 't1'")
    assert (row["AMOUNT_ACCOUNT"], float(row["IN_ZMONEY"])) == (amount, amount)


@pytest.mark.parametrize("typed", ["12.75", "abc", "0,00", "-5,00", ""])
def test_editor_refuses_an_unclear_amount(client, typed):
    d = edit_amount(client, "de-DE", typed)
    assert d["staged"] == [] and len(d["alerts"]) == 1 and d["shown"] == "10,00"


def test_editor_stages_nothing_for_the_amount_already_there(client):
    mmbak.execute(db_path(), "UPDATE INOUTCOME SET AMOUNT_ACCOUNT = 10.0049 WHERE uid = 't1'")
    assert edit_amount(client, "de-DE", "10")["staged"] == []


@pytest.mark.parametrize("typed, sent", [("12,75", [12.75]), ("12.75", [])])
def test_editor_add_form_reads_the_amount_the_same_way(client, typed, sent):
    dbstore.store_for("alice").save_config({"locale": "de-DE"})
    page = client.get("/editor/transactions").get_data(as_text=True)
    assert run_page(page, """
        await submitAddTx({ preventDefault() {} });
        return sent.map(r => r.body.amount);""", {
        "#add-type": {"value": "1"}, "#add-account": {"value": "a1"}, "#add-sub": {"value": "c-food"},
        "#add-date": {"value": "2024-04-01"}, "#add-time": {"value": "10:00:00"}, "#add-amount": {"value": typed},
    }) == sent


# -- the app ---------------------------------------------------------------------

def run_app(client, test, locale="en-US", answers=()):
    """run_page() on the app, whose GETs of these paths get the server's
    real answers."""
    dbstore.store_for("alice").save_config({"locale": locale})
    known = {"/api/app/days": {"ok": True, "days": []}}
    for url in ("/api/app/meta", "/api/db-status", "/api/app/suggestions", *answers):
        known[url.split("?")[0]] = {"ok": True, **client.get(url).get_json()}
    return run_page(client.get("/").get_data(as_text=True), test, answers=known)


def write(client, request):
    """Send the server what a page sent (an item of `sent`)."""
    r = client.open(request["url"], method=request["method"], json=request["body"], headers=client.csrf)
    assert r.status_code == 200, r.get_data(as_text=True)
    return r.get_json()


def balance(client, uid):
    return client.get(f"/api/app/accounts/{uid}?from=1970-01-01&to=2999-12-31&sums=1").get_json()["closing"]


def modify_balance(client, locale, typed):
    """What the app sends when `typed` is saved as Bank's balance, and the
    number the dialog starts with."""
    d = run_app(client, f"""
        page = {{ kind: 'manage', uid: 'a2' }};
        let offered;
        dialog = async (title, [field]) => {{ offered = field.value; return {{ balance: {json.dumps(typed)} }}; }};
        await modifyBalance();
        return {{ sent, offered, toast: $('#toast').textContent }};""", locale,
        ["/api/app/accounts/a2?from=1970-01-01&to=2999-12-31&sums=1"])
    return d


@pytest.mark.parametrize("locale, typed, value", [
    ("en-US", "1,234.56", 1234.56), ("de-DE", "1.234,56", 1234.56), ("de-DE", "12,5", 12.5), ("bg-BG", "-3,20", -3.2),
])
def test_modify_balance_sets_the_balance_typed(client, locale, typed, value):
    [request] = modify_balance(client, locale, typed)["sent"]
    write(client, request)
    assert balance(client, "a2") == value


@pytest.mark.parametrize("locale, typed", [("en-US", "1.234,56"), ("de-DE", "1,234.56"), ("en-US", "12abc"), ("en-US", "")])
def test_modify_balance_refuses_an_unclear_number(client, locale, typed):
    d = modify_balance(client, locale, typed)
    assert d["sent"] == [] and "Can't read" in d["toast"]


def test_modify_balance_starts_with_the_balance_in_the_same_format(client):
    offered = modify_balance(client, "de-DE", "1")["offered"]
    assert offered == "993,00"
    assert modify_balance(client, "de-DE", offered)["sent"] == []
