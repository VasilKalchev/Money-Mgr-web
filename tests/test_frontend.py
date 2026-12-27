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


def add_in_editor(client, typed, test):
    """run_page() on the editor in German, with the add form filled in."""
    dbstore.store_for("alice").save_config({"locale": "de-DE"})
    page = client.get("/editor/transactions").get_data(as_text=True)
    return run_page(page, "const submit = () => submitAddTx({ preventDefault() {} });" + test, {
        "#add-type": {"value": "1"}, "#add-account": {"value": "a1"}, "#add-sub": {"value": "c-food"},
        "#add-date": {"value": "2024-04-01"}, "#add-time": {"value": "10:00:00"}, "#add-amount": {"value": typed},
    })


@pytest.mark.parametrize("typed, sent", [("12,75", [12.75]), ("12.75", [])])
def test_editor_add_form_reads_the_amount_the_same_way(client, typed, sent):
    assert add_in_editor(client, typed, "await submit(); return sent.map(r => r.body.amount);") == sent


def test_editor_adds_once_on_a_double_click(client):
    assert add_in_editor(client, "5", """
        let answer;
        answerWrites = new Promise(resolve => { answer = resolve; });
        const first = submit();
        await submit();
        answer();
        await first;
        // The page is reloading.
        await submit();
        return sent.length;""") == 1


def test_editor_can_add_again_after_a_failure(client):
    d = add_in_editor(client, "5", """
        answerWrites = Promise.reject(new Error('offline'));
        await submit();
        answerWrites = null;
        await submit();
        return { sent: sent.length, alerts };""")
    assert d["sent"] == 2 and len(d["alerts"]) == 1


def test_editor_pickers_show_names_as_text(client):
    evil = "</option></select><img src=x onerror=alert(1)>"
    for table, col in (("ASSETS", "NIC_NAME"), ("ZCATEGORY", "NAME")):
        mmbak.execute(db_path(), f"UPDATE {table} SET {col} = ?", (evil,))
    # uids are free text in an uploaded file too.
    mmbak.execute(db_path(), "UPDATE ZCATEGORY SET uid = ? WHERE uid = 'c-food-out'", ('"><img src=y>',))
    page = client.get("/editor/transactions").get_data(as_text=True)
    boxes = run_page(page, """
        const root = find('#bulk-cat-root'), sub = element();
        root.selectedOptions = [{ dataset: { type: '1' } }];
        const boxes = [];
        for (const field of ['assetUid', 'ctgUid']) {
          find('#bulk-field').value = field;
          onBulkFieldChange();
          boxes.push(field === 'assetUid' ? find('#bulk-value-widgets').innerHTML : root.innerHTML);
        }
        populateSubSelect(sub, 1, 'c-food', null);
        find('#add-type').value = '1';
        populateAddCategory();
        return [...boxes, sub.innerHTML, find('#add-root').innerHTML];""", {"#add-type": {"value": "1"}})
    assert len(boxes) == 4
    for box in boxes:
        assert "<img" not in box and "&lt;img src=x" in box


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


# -- editing a transfer in the app -----------------------------------------------

def add_transfer(client, to_account="a2", **extra):
    """A transfer of 100 EUR from Wallet: (its sending row's uid, its
    receiving one's)."""
    r = client.post("/api/app/transactions", headers=client.csrf, json={
        "type": "3", "account": "a1", "to_account": to_account, "amount": 100, "date": "2024-04-02", "time": "09:00",
        **extra})
    uid = r.get_json()["uid"]
    [other] = mmbak.query(db_path(), "SELECT uid FROM INOUTCOME WHERE uid <> ? AND txUidTrans = "
                                     "(SELECT txUidTrans FROM INOUTCOME WHERE uid = ?)", (uid, uid))
    return uid, other["uid"]


def edit_transfer(client, uid, edits):
    """Open a transaction in the app's form, change it with JS `edits`, save
    it and carry out what was sent: {shown, sent}."""
    d = run_app(client, f"""
        await openForm('edit', [{json.dumps(uid)}]);
        const shown = {{ html: String($('#form').innerHTML), sent: padText('amount'),
          received: showsReceived() ? padText('to_amount') : null }};
        {edits}
        await save(false);
        return {{ shown, sent }};""", answers=[f"/api/app/transactions/{uid}"])
    for request in d["sent"]:
        write(client, request)
    return d


def amounts(uids):
    rows = {r["uid"]: r["AMOUNT_ACCOUNT"] for r in mmbak.query(db_path(), "SELECT uid, AMOUNT_ACCOUNT FROM INOUTCOME")}
    return tuple(rows[u] for u in uids)


opened_from = pytest.mark.parametrize("row", [0, 1], ids=["sending", "receiving"])


@opened_from
@pytest.mark.parametrize("edits, expected", [
    ("F.note = 'rent';", (100, 111.11)),
    ("F.amount = '120';", (120, 111.11)),
    ("F.to_amount = '110.50';", (100, 110.5)),
    ("F.amount = '120'; F.to_amount = '133.20';", (120, 133.2)),
])
def test_edit_a_transfer_across_currencies(client, row, edits, expected):
    uids = add_transfer(client)
    assert amounts(uids) == (100, 111.11)
    d = edit_transfer(client, uids[row], edits)
    assert (d["shown"]["sent"], d["shown"]["received"]) == ("€ 100.00", "US$ 111.11")
    assert "Received" in d["shown"]["html"] and len(d["sent"]) == 1
    assert amounts(uids) == expected


@opened_from
def test_edit_a_transfer_in_one_currency(client, row):
    mmbak.execute(db_path(), "UPDATE ASSETS SET currencyUid = 'cur-eur'")
    uids = add_transfer(client)
    d = edit_transfer(client, uids[row], "F.amount = '120';")
    assert (d["shown"]["sent"], d["shown"]["received"]) == ("€ 100.00", None)
    assert amounts(uids) == (120, 120)


@opened_from
def test_a_transfer_that_lost_money_on_the_way_keeps_both_amounts(client, row):
    mmbak.execute(db_path(), "UPDATE ASSETS SET currencyUid = 'cur-eur'")
    uids = add_transfer(client, to_amount=98)
    assert edit_transfer(client, uids[row], "F.amount = '120';")["shown"]["received"] == "€ 98.00"
    assert amounts(uids) == (120, 98)


@opened_from
def test_edit_the_accounts_of_a_transfer(client, row):
    mmbak.execute(db_path(), "INSERT INTO ASSETS (NIC_NAME, uid, currencyUid, groupUid) "
                             "VALUES ('Card', 'a3', 'cur-usd', 'g1')")
    uids = add_transfer(client)
    edit_transfer(client, uids[row], "F.to_account = 'a3';")
    assert amounts(uids) == (100, 111.11)
    assert [(r["assetUid"], r["toAssetUid"]) for u in uids for r in mmbak.query(
        db_path(), "SELECT assetUid, toAssetUid FROM INOUTCOME WHERE uid = ?", (u,))] == [("a1", "a3"), ("a3", "a1")]


@opened_from
def test_copying_a_transfer_takes_the_sent_amount(client, row):
    uids = add_transfer(client)
    copied = run_app(client, f"""
        await openForm('edit', [{json.dumps(uids[row])}]);
        replaceRoute = () => {{}};
        copy();
        return pendingCopy;""", answers=[f"/api/app/transactions/{uids[row]}"])
    assert (copied["account"], copied["to_account"], copied["amount"], copied["cur"]) == ("a1", "a2", "100.00", None)


def test_a_receiving_row_without_its_sending_one_shows_its_own_currency(client):
    uid, other = add_transfer(client)
    mmbak.execute(db_path(), "DELETE FROM INOUTCOME WHERE uid = ?", (uid,))
    d = edit_transfer(client, other, "F.amount = '120';")
    assert (d["shown"]["sent"], d["shown"]["received"]) == ("US$ 111.11", None)
    assert amounts([other]) == (120,)


def test_a_received_amount_must_be_more_than_nothing(client):
    uid, _ = add_transfer(client)
    assert edit_transfer(client, uid, "F.to_amount = '5-10';")["sent"] == []


# -- one save at a time ----------------------------------------------------------

FILL = """
    await openForm('add', []);
    Object.assign(F, { account: 'a1', category: 'c-food', amount: '5' });
    let answer;
    answerWrites = new Promise(resolve => { answer = resolve; });
    let left = 0;
    history.back = () => { left += 1; };
"""


@pytest.mark.parametrize("button", ["save", "continue"])
def test_a_double_tap_adds_once(client, button):
    d = run_app(client, FILL + f"""
        const first = ACTIONS.{button}();
        await ACTIONS.{button}();
        await ACTIONS.save();
        answer();
        await first;
        // Until the form has closed.
        await ACTIONS.{button}();
        return {{ sent: sent.length, left }};""")
    assert d == {"sent": 1, "left": 1 if button == "save" else 0}


def test_a_failed_save_can_be_tried_again(client):
    assert run_app(client, FILL + """
        const ok = fetch;
        fetch = async () => { throw new Error('offline'); };
        await ACTIONS.save();
        fetch = ok;
        answer();
        await ACTIONS.save();
        return { sent: sent.length, left };""") == {"sent": 1, "left": 1}


def test_a_form_left_while_saving_leaves_the_next_one_alone(client):
    assert run_app(client, FILL + """
        const first = ACTIONS.save();
        await openForm('add', []);
        F.amount = '7';
        F.hash = location.hash = '#/add';
        answer();
        await first;
        return { left, amount: F.amount, saved: !!F.saved };""") == {"left": 0, "amount": "7", "saved": False}


def test_a_trailing_operator_doesnt_clear_the_amount(client):
    assert run_app(client, "return [evalAmount('120+'), evalAmount('5-2-'), Number.isNaN(evalAmount('-'))];") \
        == [120, 3, True]


def test_a_form_is_kept_through_a_logout_for_the_same_user_only(client):
    got = run_app(client, """
        location.hash = '#/add';
        F = { mode: 'add', hash: '#/add', blank: true, amount: '12', category: '', note: '', description: '',
              to_account: '', fee: '' };
        keepForm();
        const mine = keptForm();
        keepForm();
        CFG.user = 'bob';
        return [mine.amount, keptForm()];""")
    assert got == ["12", None]


def test_the_editor_defines_what_it_calls_while_loading_first(client):
    page = client.get("/editor/transactions").get_data(as_text=True)
    assert page.index("function escapeHtml(") < page.index("populateSubSelect(subSelect,")
