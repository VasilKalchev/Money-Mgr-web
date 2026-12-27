"""Every edit to a user's MM database outside sync: adding, changing and
deleting transactions, adding, changing, moving and deleting accounts and
categories, and the app's bookmarks.

The pages' /api/ routes and the public /api/v1/ routes both go through here,
so the rules that keep the database the way the app expects live in one
place: WDATE and ZDATE written together, a transfer's two rows kept in step,
IN_ZMONEY and ZMONEY restated with the amount, categories from the right
tree, and the last-write time bumped. Callers name fields (note, amount,
...), never MM columns, so nothing outside this module picks the columns.

Each function takes a writable connection from the caller, who commits it
(app.write_db()). A refused edit raises EditError, and the caller then
discards the connection, so it writes nothing.
"""
import math
import re
import uuid
from datetime import datetime

from reads import round_money


class EditError(Exception):
    """An edit refused: a message for the user and the HTTP status to answer with."""

    def __init__(self, message, status=400):
        super().__init__(message)
        self.message, self.status = message, status


TRANSACTION_FIELDS = {"date", "time", "amount", "note", "description", "category", "account", "to_account",
                      "type", "entered_amount", "entered_currency", "to_amount"}
# Type changes allowed: they keep the row's shape (an adjustment stays an
# adjustment, a categorised row stays categorised).
TYPE_SWAPS = ({"0", "1"}, {"7", "8"})
ACCOUNT_FIELDS = {"name", "group", "order", "status"}
# ASSETS.ZDATA: 0 normal, 1 soft-deleted, 2 unknown, 3 hidden.
ACCOUNT_STATUSES = {"0", "1", "2", "3"}
CATEGORY_FIELDS = {"name", "order"}
# C_IS_DEL is '' or NULL on a live category, never 0 (docs/MM_DB_SCHEMA.md).
LIVE_CATEGORY = "IFNULL(NULLIF(C_IS_DEL, ''), 0) + 0 <> 1"
# No real amount comes near this, and far above it sums and rates overflow.
MAX_AMOUNT = 1e12
_NUMBER = re.compile(r"\s*[+-]?(\d+(\.\d*)?|\.\d+)([eE][+-]?\d+)?\s*", re.ASCII)
# What create_transaction() reads. uid: the caller's own, so a create sent
# twice is refused rather than added twice.
CREATE_FIELDS = {"type", "account", "amount", "date", "time", "category", "to_account", "to_amount", "note",
                 "description", "entered_amount", "entered_currency", "fee", "fee_category", "fee_note", "uid"}
# Leave the amount as it is (see _amount_columns).
_KEEP = object()


def _rows(con, sql, params=()):
    return con.execute(sql, params).fetchall()


def _now_ms():
    return int(datetime.now().timestamp() * 1000)


def _update(con, table, cols, key):
    """UPDATE the rows matching key ({column: value}). Column names come from
    this module, never the client."""
    con.execute(f"UPDATE {table} SET {', '.join(f'{c} = ?' for c in cols)} "
                f"WHERE {' AND '.join(f'{c} = ?' for c in key)}", [*cols.values(), *key.values()])


def _check_fields(changes, allowed):
    unknown = set(changes) - allowed
    if unknown:
        raise EditError(f"can't change: {', '.join(sorted(unknown))}")
    if not changes:
        raise EditError("nothing to change")


def _find(con, sql, uid):
    """The first row sql (one ? for a uid) returns, or None, also for a uid
    that isn't text."""
    rows = _rows(con, sql, (uid,)) if isinstance(uid, str) else []
    return rows[0] if rows else None


def _parse_datetime(date_str, time_str):
    """A "YYYY-MM-DD" date and optional "HH:MM[:SS]" time as a datetime."""
    time_str = time_str or "00:00:00"
    if not isinstance(date_str, str) or not isinstance(time_str, str):
        raise EditError("invalid date/time")
    if time_str.count(":") == 1:
        time_str += ":00"
    try:
        return datetime.strptime(f"{date_str} {time_str}", "%Y-%m-%d %H:%M:%S")
    except ValueError:
        raise EditError("invalid date/time")


def _check_category(con, uid, tree):
    """uid must be a live category in that tree (0 income, 1 expense)."""
    if not isinstance(uid, str) or not _rows(
            con, f"SELECT 1 FROM ZCATEGORY WHERE uid = ? AND TYPE = ? AND {LIVE_CATEGORY}", (uid, tree)):
        raise EditError("unknown category for this type")


def _amount_arg(value, name="amount", allow_zero=False):
    """A finite amount: more than 0, or 0 or more."""
    # float() alone also takes True and "1_000".
    if isinstance(value, bool) or (isinstance(value, str) and not _NUMBER.fullmatch(value)):
        raise EditError(f"invalid {name}")
    try:
        v = float(value)
    except (TypeError, ValueError, OverflowError):
        raise EditError(f"invalid {name}")
    if not math.isfinite(v) or abs(v) > MAX_AMOUNT:
        raise EditError(f"invalid {name}")
    if v < 0 or (v == 0 and not allow_zero):
        raise EditError(f"{name} must " + ("not be negative" if allow_zero else "be positive"))
    return v


def _text_arg(value, name):
    """Non-blank text, without surrounding spaces."""
    if not isinstance(value, str) or not value.strip():
        raise EditError(f"{name} must not be empty")
    return value.strip()


def _order_arg(value):
    """A display order (ORDERSEQ): a whole number, 0 or more."""
    if isinstance(value, str) and re.fullmatch(r"\s*\d{1,9}\s*", value, re.ASCII):
        return int(value)
    if isinstance(value, int) and not isinstance(value, bool) and 0 <= value < 10**9:
        return value
    raise EditError("order must be a whole number, 0 or more")


def _currency_uid(con, code):
    """A currency's uid from its ISO code (as transactions show it) or its uid."""
    if not isinstance(code, str) or not code:
        raise EditError("unknown currency")
    found = {r["uid"] for r in _rows(con, "SELECT uid FROM CURRENCY WHERE ISO = ? OR uid = ?", (code, code))}
    if len(found) != 1:
        raise EditError(f"{code} matches more than one currency; give its uid" if found else "unknown currency")
    return found.pop()


def _currency_rate(con, uid):
    """CURRENCY.RATE, the currency's rate to the main currency (1 if unknown)."""
    rows = _rows(con, "SELECT RATE FROM CURRENCY WHERE uid = ?", (uid,))
    try:
        return float(rows[0]["RATE"]) if rows else 1.0
    except (TypeError, ValueError):
        return 1.0


def _fmt_money(x, decimals):
    x = round_money(x, decimals)
    return str(int(x)) if decimals == 0 else str(x)


def _no_fee(fee):
    return fee is None or fee == "" or (fee == 0 and not isinstance(fee, bool))


def _main_decimals(con):
    rows = _rows(con, "SELECT DECIMAL_POINT FROM CURRENCY WHERE IS_MAIN_CURRENCY = 1 LIMIT 1")
    return _decimals(rows[0]["DECIMAL_POINT"]) if rows else 2


def _currency_decimals(con, uid):
    rows = _rows(con, "SELECT DECIMAL_POINT FROM CURRENCY WHERE uid = ?", (uid,))
    return _decimals(rows[0]["DECIMAL_POINT"]) if rows else 2


def _decimals(value):
    try:
        return int(value)
    except (TypeError, ValueError):
        return 2


def _zmoney(con, amount, rate):
    """amount * rate in the main currency, rounded to its decimals."""
    return round_money(amount * rate, _main_decimals(con))


def _convert(con, amount, rate, to_rate, to_currency_uid):
    """amount of a currency at rate, in the currency to_currency_uid at
    to_rate. Refused without both rates: 1:1 would be made up."""
    if not rate or not to_rate:
        raise EditError("there is no rate between these currencies; give the amount")
    return round_money(amount * rate / to_rate, _currency_decimals(con, to_currency_uid))


def _account_currency(con, account_uid):
    row = _find(con, "SELECT currencyUid FROM ASSETS WHERE uid = ?", account_uid)
    return row["currencyUid"] if row else None


def _amount_columns(con, uid, value, account_uid=None):
    """The columns to write to set a row's AMOUNT_ACCOUNT: it, plus IN_ZMONEY
    and ZMONEY restated to match. account_uid: the account the row is moving
    to, if it is, whose currency's rate ZMONEY then uses. value _KEEP keeps
    the amount, converted if the new account is in another currency.

    Within one currency IN_ZMONEY keeps the row's existing entered/account
    ratio (the app's own conversion, e.g. the BGN peg), so it scales with the
    new amount. When the account's currency changes the ratio means nothing:
    what was entered stays, unless it was the amount itself and a new one is
    given, or it's in the new currency. ZMONEY is the amount in the main
    currency: AMOUNT_ACCOUNT * the account currency's RATE.
    """
    rows = _rows(con, """
        SELECT i.AMOUNT_ACCOUNT, i.IN_ZMONEY, i.currencyUid, cu.DECIMAL_POINT AS tx_dec,
               old.currencyUid AS old_currency, oldcu.RATE AS old_rate,
               a.currencyUid AS new_currency, acu.RATE AS acct_rate
        FROM INOUTCOME i
        LEFT JOIN ASSETS old ON old.uid = i.assetUid
        LEFT JOIN CURRENCY oldcu ON oldcu.uid = old.currencyUid
        LEFT JOIN ASSETS a ON a.uid = IFNULL(?, i.assetUid)
        LEFT JOIN CURRENCY acu ON acu.uid = a.currencyUid
        LEFT JOIN CURRENCY cu ON cu.uid = i.currencyUid
        WHERE i.uid = ?""", (account_uid, uid))
    if not rows:
        raise EditError("not found", 404)
    r = rows[0]
    try:
        old = float(r["AMOUNT_ACCOUNT"])
        old_in = float(r["IN_ZMONEY"])
    except (TypeError, ValueError):
        old, old_in = 0.0, None
    tx_dec = r["tx_dec"] if r["tx_dec"] is not None else 2
    acct_rate = float(r["acct_rate"] or 1.0)
    moved = bool(r["old_currency"] and r["new_currency"] and r["old_currency"] != r["new_currency"])
    if value is not _KEEP:
        new = _amount_arg(value, allow_zero=True)
    elif moved:
        new = _convert(con, _amount_arg(r["AMOUNT_ACCOUNT"], allow_zero=True), float(r["old_rate"] or 0),
                       float(r["acct_rate"] or 0), r["new_currency"])
    else:
        new = _amount_arg(r["AMOUNT_ACCOUNT"], allow_zero=True)
    cols = {"AMOUNT_ACCOUNT": new, "ZMONEY": _fmt_money(new * acct_rate, _main_decimals(con))}
    if moved:
        if r["currencyUid"] == r["new_currency"] or (value is not _KEEP and r["currencyUid"] == r["old_currency"]):
            cols["currencyUid"] = r["new_currency"]
            cols["IN_ZMONEY"] = _fmt_money(new, _currency_decimals(con, r["new_currency"]))
    elif old_in is not None:
        cols["IN_ZMONEY"] = _fmt_money(old_in * new / old, tx_dec) if old else _fmt_money(new, tx_dec)
    return cols


# ---------------------------------------------------------------------------
# Transactions
# ---------------------------------------------------------------------------

def create_transaction(con, data):
    """Insert a transaction (two linked rows for a transfer) and return its
    uid. data: type (a DO_TYPE code), account, amount, date, and as the type
    needs, time, category, to_account, to_amount, note, description, and
    entered_amount with entered_currency. A transfer can carry a fee (an
    amount in the sending account's currency) with fee_category (expense
    tree) and fee_note: an expense on the sending account, tied to both legs
    by txUidFee as the app does."""
    do_type = data.get("type", "")
    if do_type not in ("0", "1", "3", "7", "8"):
        raise EditError("invalid type")

    account_uid = data.get("account", "")
    account = _find(con, "SELECT currencyUid FROM ASSETS WHERE uid = ?", account_uid)
    if not account:
        raise EditError("unknown account")
    currency_uid = account["currencyUid"]

    is_transfer = do_type == "3"
    to_account_uid = data.get("to_account", "") if is_transfer else ""
    if is_transfer:
        if not to_account_uid or to_account_uid == account_uid:
            raise EditError("pick two different accounts for a transfer")
        to_account = _find(con, "SELECT currencyUid FROM ASSETS WHERE uid = ?", to_account_uid)
        if not to_account:
            raise EditError("unknown destination account")
        to_currency_uid = to_account["currencyUid"]

    amount = _amount_arg(data.get("amount", ""))
    # What was typed in, when it differs from the amount in the account's
    # currency; without it, the amount itself.
    entered_amount, entered_currency_uid = amount, currency_uid
    if "entered_amount" in data or "entered_currency" in data:
        if not ("entered_amount" in data and "entered_currency" in data):
            raise EditError("give entered_amount and entered_currency together")
        entered_amount = _amount_arg(data["entered_amount"], "entered_amount")
        entered_currency_uid = _currency_uid(con, data["entered_currency"])
    if "to_amount" in data and not is_transfer:
        raise EditError("to_amount is only for transfers")
    fee = None
    if not _no_fee(data.get("fee")):
        if not is_transfer:
            raise EditError("a fee is only for transfers")
        fee = _amount_arg(data["fee"], "fee")
        _check_category(con, data.get("fee_category"), 1)
        if not isinstance(data.get("fee_note", ""), str):
            raise EditError("fee_note must be text")

    dt = _parse_datetime(data.get("date", ""), data.get("time", ""))
    # WDATE is compared as text, so always YYYY-MM-DD.
    date_str = dt.strftime("%Y-%m-%d")

    is_adjustment = do_type in ("7", "8")
    category_uid = "-4" if is_adjustment else ("" if is_transfer else data.get("category", ""))
    if not is_adjustment and not is_transfer:
        if not category_uid:
            raise EditError("category required")
        _check_category(con, category_uid, int(do_type))

    note = data.get("note", "") or ""
    if is_adjustment and not note:
        note = "Difference"
    description = data.get("description", "") or ""
    if not isinstance(note, str) or not isinstance(description, str):
        raise EditError("note and description must be text")

    rate = _currency_rate(con, currency_uid)
    now_ms = _now_ms()
    zdate = str(int(dt.timestamp() * 1000))
    uid = data.get("uid")
    if uid is None:
        uid = str(uuid.uuid4())
    else:
        try:
            canonical = str(uuid.UUID(uid))
        except (ValueError, TypeError, AttributeError):
            canonical = None
        if uid != canonical:
            raise EditError("uid must be a UUID in lower case")
        if _rows(con, "SELECT 1 FROM INOUTCOME WHERE uid = ?", (uid,)):
            raise EditError("there is already a transaction with this uid", 409)

    if is_transfer:
        to_rate = _currency_rate(con, to_currency_uid)
        if "to_amount" in data:
            to_amount = _amount_arg(data["to_amount"], "to_amount")
        else:
            # amount is in the source account's currency; convert to the
            # destination account's currency via each currency's rate to the
            # shared base currency.
            to_amount = (amount if to_currency_uid == currency_uid
                         else _convert(con, amount, rate, to_rate, to_currency_uid))
        mirror_uid = str(uuid.uuid4())
        tx_uid_trans = str(uuid.uuid4())
        fee_link = str(uuid.uuid4()) if fee else ""
        con.execute(
            """
            INSERT INTO INOUTCOME
                (uid, WDATE, ZDATE, DO_TYPE, ZCONTENT, ZDATA, AMOUNT_ACCOUNT, IN_ZMONEY, ZMONEY,
                 assetUid, toAssetUid, currencyUid, ctgUid, txUidTrans, txUidFee,
                 IS_DEL, CARDDIVIDMONTH, MARK, syncVersion, isSynced, UTIME)
            VALUES
                (?, ?, ?, '3', ?, ?, ?, ?, ?, ?, ?, ?, '', ?, ?, 0, '0', 0, 0, 0, ?),
                (?, ?, ?, '4', ?, ?, ?, ?, ?, ?, ?, ?, '', ?, ?, 0, '0', 0, 0, 0, ?)
            """,
            (uid, date_str, zdate, note, description, amount, entered_amount, _zmoney(con, amount, rate),
             account_uid, to_account_uid, entered_currency_uid, tx_uid_trans, fee_link, now_ms,
             mirror_uid, date_str, zdate, note, description, to_amount, to_amount, _zmoney(con, to_amount, to_rate),
             to_account_uid, account_uid, to_currency_uid, tx_uid_trans, fee_link, now_ms),
        )
        if fee:
            _insert_fee(con, fee_link, date_str, zdate, data.get("fee_note", "") or "", fee, rate,
                        account_uid, currency_uid, data["fee_category"], now_ms)
        return uid

    con.execute(
        """
        INSERT INTO INOUTCOME
            (uid, WDATE, ZDATE, DO_TYPE, ZCONTENT, ZDATA, AMOUNT_ACCOUNT, IN_ZMONEY, ZMONEY,
             assetUid, toAssetUid, currencyUid, ctgUid, txUidTrans, txUidFee,
             IS_DEL, CARDDIVIDMONTH, MARK, syncVersion, isSynced, UTIME)
        VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, '', ?, ?, '', '', 0, '0', 0, 0, 0, ?)
        """,
        (uid, date_str, zdate, do_type, note, description,
         amount, entered_amount, _zmoney(con, amount, rate),
         account_uid, entered_currency_uid, category_uid, now_ms),
    )
    return uid


def _insert_fee(con, link, date_str, zdate, note, fee, rate, account_uid, currency_uid, category_uid, now_ms):
    """A transfer's fee row: an expense on the sending account, tied to the
    legs by link (txUidFee). The app stamps it a millisecond after them."""
    con.execute(
        """
        INSERT INTO INOUTCOME
            (uid, WDATE, ZDATE, DO_TYPE, ZCONTENT, ZDATA, AMOUNT_ACCOUNT, IN_ZMONEY, ZMONEY,
             assetUid, toAssetUid, currencyUid, ctgUid, txUidTrans, txUidFee,
             IS_DEL, CARDDIVIDMONTH, MARK, syncVersion, isSynced, UTIME)
        VALUES (?, ?, ?, '1', ?, '', ?, ?, ?, ?, '', ?, ?, '', ?, 0, '0', 0, 0, 0, ?)
        """,
        (str(uuid.uuid4()), date_str, str(int(zdate) + 1), note, fee, fee, _zmoney(con, fee, rate),
         account_uid, currency_uid, category_uid, link, now_ms),
    )


def set_transfer_fee(con, uid, fee, category=None):
    """Give the transfer uid (either row) a fee of fee in the sending
    account's currency, change the one it has, or with fee 0, None or ''
    remove it. category: the fee's expense category, which a new fee needs
    and an existing one keeps if it isn't given."""
    row = _find(con, "SELECT DO_TYPE, WDATE, ZDATE, assetUid, toAssetUid, txUidTrans, txUidFee "
                     "FROM INOUTCOME WHERE uid = ? AND IFNULL(IS_DEL, 0) = 0", uid)
    if not row:
        raise EditError("not found", 404)
    if row["DO_TYPE"] not in ("3", "4"):
        raise EditError("a fee is only for transfers")
    remove = _no_fee(fee)
    if not remove:
        fee = _amount_arg(fee, "fee")
        if category is not None:
            _check_category(con, category, 1)
    link = row["txUidFee"] or ""
    legs = [r["uid"] for r in _rows(con, "SELECT uid FROM INOUTCOME WHERE txUidTrans = ? AND DO_TYPE IN ('3', '4')",
                                    (row["txUidTrans"],))] if row["txUidTrans"] else [uid]
    fees = _rows(con, "SELECT uid FROM INOUTCOME WHERE txUidFee = ? AND DO_TYPE = '1' AND IS_DEL = 0",
                 (link,)) if link else []
    now = _now_ms()
    marks = ",".join("?" for _ in legs)
    if remove:
        if fees:
            con.execute(f"UPDATE INOUTCOME SET IS_DEL = 1, UTIME = ? WHERE uid IN ({','.join('?' for _ in fees)})",
                        [now, *(f["uid"] for f in fees)])
        if link:
            # A transfer without a fee has no link, as the app writes it.
            con.execute(f"UPDATE INOUTCOME SET txUidFee = '', UTIME = ? WHERE uid IN ({marks})", [now, *legs])
        return
    if fees:
        cols = _amount_columns(con, fees[0]["uid"], fee)
        if category is not None:
            cols["ctgUid"] = category
        _update(con, "INOUTCOME", {**cols, "UTIME": now}, {"uid": fees[0]["uid"]})
        return
    if category is None:
        raise EditError("a fee needs a category")
    sender = row["assetUid"] if row["DO_TYPE"] == "3" else row["toAssetUid"]
    account = _find(con, "SELECT currencyUid FROM ASSETS WHERE uid = ?", sender)
    if not account:
        raise EditError("unknown account")
    if not link:
        link = str(uuid.uuid4())
        con.execute(f"UPDATE INOUTCOME SET txUidFee = ?, UTIME = ? WHERE uid IN ({marks})", [link, now, *legs])
    _insert_fee(con, link, row["WDATE"], row["ZDATE"], "", fee, _currency_rate(con, account["currencyUid"]),
                sender, account["currencyUid"], category, now)


def update_transaction(con, uid, changes):
    """Change any of TRANSACTION_FIELDS in one go (type as a DO_TYPE code).
    account is the row's own (assetUid), to_account the other side of a
    transfer (toAssetUid), and only income and expense rows have a category.
    Changing either row of a transfer carries the date, time, note,
    description and accounts over to the other row (the amount: see
    _transfer_mirror_changes), and the transfer's fee follows its date and
    sending account. Returns the other row's uid, or None if the row
    isn't part of a transfer."""
    _check_fields(changes, TRANSACTION_FIELDS)
    rows = _rows(con, "SELECT DO_TYPE, WDATE, ZDATE, AMOUNT_ACCOUNT, assetUid, toAssetUid, txUidTrans, txUidFee "
                      "FROM INOUTCOME WHERE uid = ?", (uid,))
    if not rows:
        raise EditError("not found", 404)
    row = rows[0]
    do_type = row["DO_TYPE"]
    is_transfer = do_type in ("3", "4")
    cols = {}
    if "type" in changes:
        new_type = changes["type"]
        if new_type != do_type:
            if not isinstance(new_type, str) or {do_type, new_type} not in TYPE_SWAPS:
                raise EditError("type can only change between income and expense, "
                                "or between balance_increase and balance_decrease")
            if new_type in ("0", "1") and "category" not in changes:
                raise EditError("changing between income and expense needs a category from the new tree")
            cols["DO_TYPE"] = do_type = new_type
    for key, col in (("note", "ZCONTENT"), ("description", "ZDATA")):
        if key in changes:
            if not isinstance(changes[key], str):
                raise EditError(f"{key} must be text")
            cols[col] = changes[key]
    if "category" in changes:
        if do_type not in ("0", "1"):
            raise EditError("only income and expense transactions have a category")
        _check_category(con, changes["category"], int(do_type))
        cols["ctgUid"] = changes["category"]
    if "to_account" in changes and not is_transfer:
        raise EditError("to_account is only for transfers")
    for key, col in (("account", "assetUid"), ("to_account", "toAssetUid")):
        if key in changes:
            if not _find(con, "SELECT 1 FROM ASSETS WHERE uid = ?", changes[key]):
                raise EditError(f"unknown {key.replace('_', ' ')}")
            cols[col] = changes[key]
    if is_transfer and cols.get("assetUid", row["assetUid"]) == cols.get("toAssetUid", row["toAssetUid"]):
        raise EditError("pick two different accounts for a transfer")
    if "to_amount" in changes and do_type != "3":
        raise EditError("to_amount is for the sending row of a transfer" if do_type == "4"
                        else "to_amount is only for transfers")
    if "date" in changes or "time" in changes:
        try:
            old_time = datetime.fromtimestamp(int(row["ZDATE"]) / 1000).strftime("%H:%M:%S")
        except (TypeError, ValueError):
            old_time = ""
        dt = _parse_datetime(changes.get("date", row["WDATE"]), changes.get("time", old_time))
        cols["WDATE"], cols["ZDATE"] = dt.strftime("%Y-%m-%d"), str(int(dt.timestamp() * 1000))
    if "amount" in changes or "account" in changes:
        # A new account can mean a new currency, so the amount is restated too.
        value = changes.get("amount", _KEEP)
        if value is _KEEP and is_transfer and "to_account" not in changes:
            value = _other_leg_amount(con, uid, row, cols.get("assetUid"))
        cols.update(_amount_columns(con, uid, value, changes.get("account")))
    # Given entered values are written as they are, not rescaled with the amount.
    if "entered_amount" in changes:
        cols["IN_ZMONEY"] = _amount_arg(changes["entered_amount"], "entered_amount", allow_zero=True)
    if "entered_currency" in changes:
        cols["currencyUid"] = _currency_uid(con, changes["entered_currency"])

    mirror_uid, mirror_cols = (_transfer_mirror_changes(con, uid, row, changes, cols) if is_transfer
                               else (None, {}))
    updates = [(uid, cols), (mirror_uid, mirror_cols)]
    sender = cols.get("assetUid") if do_type == "3" else cols.get("toAssetUid") if do_type == "4" else None
    if row["txUidFee"] and (sender or "ZDATE" in cols):
        # The fee is an expense on the sending account a millisecond after
        # the transfer, so it moves with both.
        for fee in _rows(con, "SELECT uid, AMOUNT_ACCOUNT FROM INOUTCOME "
                              "WHERE txUidFee = ? AND DO_TYPE = '1' AND IFNULL(IS_DEL, 0) = 0", (row["txUidFee"],)):
            fee_cols = {"assetUid": sender, **_amount_columns(con, fee["uid"], _KEEP, sender)} if sender else {}
            if "ZDATE" in cols:
                fee_cols.update(WDATE=cols["WDATE"], ZDATE=str(int(cols["ZDATE"]) + 1))
            updates.append((fee["uid"], fee_cols))
    now = _now_ms()
    for u, c in updates:
        if u and c:
            _update(con, "INOUTCOME", {**c, "UTIME": now}, {"uid": u})
    return mirror_uid


def _other_leg_amount(con, uid, row, account_uid):
    """For a transfer row moving to account_uid: the other row's amount if the
    move puts both in one currency, as such a transfer's amounts are the same;
    else _KEEP."""
    if not account_uid:
        return _KEEP
    currency = _account_currency(con, account_uid)
    if currency == _account_currency(con, row["assetUid"]):
        return _KEEP
    other = _rows(con, "SELECT AMOUNT_ACCOUNT, assetUid FROM INOUTCOME "
                       "WHERE txUidTrans = ? AND uid <> ? AND DO_TYPE IN ('3', '4')",
                  (row["txUidTrans"], uid)) if row["txUidTrans"] else []
    if len(other) != 1 or _account_currency(con, other[0]["assetUid"]) != currency:
        return _KEEP
    return other[0]["AMOUNT_ACCOUNT"]


def _transfer_mirror_changes(con, uid, row, changes, cols):
    """(the other row's uid, its columns to write) for a change to one row of
    a transfer: the same date, time, note and description, this row's
    accounts the other way round, and its amount from to_amount, or the same
    amount when both accounts share a currency. Across currencies a new
    amount leaves the other row's alone, so changing both rows gives each
    the amount asked for. (None, {}) if the other row is missing."""
    link = row["txUidTrans"]
    other = _rows(con, "SELECT uid, assetUid, AMOUNT_ACCOUNT FROM INOUTCOME "
                       "WHERE txUidTrans = ? AND uid <> ? AND DO_TYPE IN ('3', '4')", (link, uid)) if link else []
    if len(other) != 1:
        return None, {}
    other_uid = other[0]["uid"]
    out = {c: cols[c] for c in ("WDATE", "ZDATE", "ZCONTENT", "ZDATA") if c in cols}
    if "assetUid" in cols:
        out["toAssetUid"] = cols["assetUid"]
    other_account = cols.get("toAssetUid")
    if other_account:
        out["assetUid"] = other_account
    same_currency = _rows(con, "SELECT (SELECT currencyUid FROM ASSETS WHERE uid = ?) = "
                               "(SELECT currencyUid FROM ASSETS WHERE uid = ?) AS same",
                          (cols.get("assetUid", row["assetUid"]), other_account or other[0]["assetUid"]))[0]["same"]
    if "to_amount" in changes:
        amount = _amount_arg(changes["to_amount"], "to_amount", allow_zero=True)
    elif "amount" in changes and same_currency:
        amount = cols["AMOUNT_ACCOUNT"]
    elif other_account:
        # Its amount stays, converted to its new account's currency. If that
        # is this row's currency now, it's this row's amount.
        moved = _account_currency(con, other_account) != _account_currency(con, other[0]["assetUid"])
        amount = cols.get("AMOUNT_ACCOUNT", row["AMOUNT_ACCOUNT"]) if moved and same_currency else _KEEP
    else:
        return other_uid, out
    out.update(_amount_columns(con, other_uid, amount, other_account))
    return other_uid, out


def _linked_uids(con, uid):
    """uid plus every row tied to it by txUidTrans/txUidFee (a transfer's
    two legs and its fee): the merge treats them as one transaction."""
    uids, links = {uid}, set()
    while True:
        marks = ",".join("?" for _ in uids)
        rows = _rows(con, f"SELECT uid, txUidTrans, txUidFee FROM INOUTCOME WHERE uid IN ({marks})", list(uids))
        new_links = {r[c] for r in rows for c in ("txUidTrans", "txUidFee") if r[c]} - links
        if not new_links:
            return uids
        links |= new_links
        marks = ",".join("?" for _ in links)
        uids |= {r["uid"] for r in _rows(
            con, f"SELECT uid FROM INOUTCOME WHERE txUidTrans IN ({marks}) OR txUidFee IN ({marks})",
            list(links) * 2)}


def delete_transaction(con, uid):
    """Soft-delete (IS_DEL = 1), like the app: the row stays, and sync
    carries the deletion over. A transfer goes with its other leg and fee.
    Returns every uid deleted."""
    if not _rows(con, "SELECT 1 FROM INOUTCOME WHERE uid = ?", (uid,)):
        raise EditError("not found", 404)
    uids = sorted(_linked_uids(con, uid))
    marks = ",".join("?" for _ in uids)
    con.execute(f"UPDATE INOUTCOME SET IS_DEL = 1, UTIME = ? WHERE uid IN ({marks})", [_now_ms(), *uids])
    return uids


# ---------------------------------------------------------------------------
# Accounts and categories
# ---------------------------------------------------------------------------

# Column values the app writes into a new row it creates; _insert() fills in
# the ones the table has, since the app reads '' where SQLite would put NULL.
ACCOUNT_DEFAULTS = {
    "CARD_ACCOUNT_ID": "", "CARD_ACCOUNT_NAME": "", "CARD_DAY_FIN": "1", "CARD_DAY_PAY": "1", "GROUP_ID": "",
    "TYPE": "", "ZDATA": "0", "ZDATA1": "", "ZDATA2": "0", "AMOUNT": "", "APP_PACKAGE": "", "APP_NAME": "",
    "SMS_TEL": "", "SMS_STRING": "", "A_SYNC_CHECK": "", "CARD_USAGE_HURDLE_TYPE": 1,
    "CARD_USAGE_HURDLE_AMOUNT": 0.0, "A_UID": "", "CURRENCY_ID": "", "IS_TRANS_EXPENSE": 0, "IS_CARD_AUTO_PAY": 0,
    "cardAssetUid": "", "syncTime": "", "syncVersion": "", "isSynced": 0,
}
CATEGORY_DEFAULTS = {"C_IS_DEL": "", "C_SYNC_CHECK": "", "C_UID": "", "PID": "", "pUid": "", "syncTime": "",
                     "syncVersion": "", "isSynced": 0}
BOOKMARK_DEFAULTS = {
    "FAV_UID": "", "SYNC_CHECK": "", "IS_DEL": 0, "MARK": 0, "ACCOUNT_ID": "", "TO_ACCOUNT_ID": "", "CATEGORY_ID": "",
    "SUBCATEGORY_ID": "", "CURRENCY_SUB": "", "CURRENCY_ID": "", "MEMO": "", "PAYEE": "", "toAssetUid": "",
    "categoryUid": "", "subcategoryUid": "", "syncTime": "", "syncVersion": "", "ctgUid": "", "isSynced": 0,
}


def _insert(con, table, values, defaults):
    """INSERT a row of values over defaults, leaving out columns the table
    doesn't have."""
    have = {r[1] for r in con.execute(f"PRAGMA table_info({table})")}
    row = {k: v for k, v in {**defaults, **values}.items() if k in have}
    con.execute(f"INSERT INTO {table} ({', '.join(row)}) VALUES ({', '.join('?' for _ in row)})", list(row.values()))


def _move(con, table, rows, uid, by, key, stamp):
    """Move uid by one place among rows (dicts with uid and ORDERSEQ, in
    display order) and number them 0, 1, 2, ... in their new order. key:
    {column: value} to add to each row's WHERE; stamp: its last-write column."""
    order = [r["uid"] for r in rows]
    if uid not in order:
        raise EditError("not found", 404)
    i = order.index(uid)
    if type(by) is not int or by not in (-1, 1):
        raise EditError("move must be -1 or 1")
    j = i + by
    if not 0 <= j < len(order):
        return
    order[i], order[j] = order[j], order[i]
    now = _now_ms()
    current = {r["uid"]: r["ORDERSEQ"] for r in rows}
    for n, u in enumerate(order):
        if current[u] != n:
            _update(con, table, {"ORDERSEQ": n, stamp: now}, {"uid": u, **key})


def create_account(con, data):
    """Add an account: name, group (an ASSETGROUP uid) and currency (uid or
    ISO code, default the main one), last in its group. Returns its uid."""
    name = _text_arg(data.get("name"), "name")
    group = data.get("group")
    if not _find(con, "SELECT 1 FROM ASSETGROUP WHERE uid = ?", group):
        raise EditError("unknown group")
    code = data.get("currency") or (_rows(con, "SELECT uid FROM CURRENCY ORDER BY IS_MAIN_CURRENCY DESC LIMIT 1")
                                    or [{"uid": ""}])[0]["uid"]
    currency = _currency_uid(con, code)
    last = _rows(con, "SELECT MAX(ORDERSEQ) AS n FROM ASSETS WHERE groupUid = ?", (group,))[0]["n"]
    uid = str(uuid.uuid4())
    _insert(con, "ASSETS", {"uid": uid, "NIC_NAME": name, "groupUid": group, "currencyUid": currency,
                            "ORDERSEQ": (last if last is not None else -1) + 1, "A_UTIME": _now_ms()},
            ACCOUNT_DEFAULTS)
    return uid


def move_account(con, uid, by):
    """Move an account one place up (-1) or down (1) within its group."""
    row = _find(con, "SELECT groupUid FROM ASSETS WHERE uid = ?", uid)
    if not row:
        raise EditError("not found", 404)
    rows = _rows(con, "SELECT uid, ORDERSEQ FROM ASSETS WHERE groupUid = ? AND IFNULL(ZDATA, '0') <> '1' "
                      "ORDER BY ORDERSEQ, NIC_NAME", (row["groupUid"],))
    _move(con, "ASSETS", rows, uid, by, {}, "A_UTIME")

def update_account(con, uid, changes):
    """Change any of ACCOUNT_FIELDS of an account: name, group (an
    ASSETGROUP uid), order (ORDERSEQ, within its group) and status (one of
    ACCOUNT_STATUSES)."""
    _check_fields(changes, ACCOUNT_FIELDS)
    if not _rows(con, "SELECT 1 FROM ASSETS WHERE uid = ?", (uid,)):
        raise EditError("not found", 404)
    cols = {}
    if "name" in changes:
        cols["NIC_NAME"] = _text_arg(changes["name"], "name")
    if "group" in changes:
        if not _find(con, "SELECT 1 FROM ASSETGROUP WHERE uid = ?", changes["group"]):
            raise EditError("unknown group")
        cols["groupUid"] = changes["group"]
    if "order" in changes:
        cols["ORDERSEQ"] = _order_arg(changes["order"])
    if "status" in changes:
        status = changes["status"]
        if isinstance(status, int) and not isinstance(status, bool):
            status = str(status)
        if status not in ACCOUNT_STATUSES:
            raise EditError(f"status must be one of {', '.join(sorted(ACCOUNT_STATUSES))}")
        cols["ZDATA"] = status
    _update(con, "ASSETS", {**cols, "A_UTIME": _now_ms()}, {"uid": uid})


def _siblings(con, tree, status, parent):
    sql = f"SELECT uid, ORDERSEQ FROM ZCATEGORY WHERE TYPE = ? AND STATUS = ? AND {LIVE_CATEGORY}"
    params = [tree, status]
    if status != 0:
        sql += " AND pUid = ?"
        params.append(parent)
    return _rows(con, sql + " ORDER BY ORDERSEQ", params)


def create_category(con, tree, data):
    """Add a category to a tree (0 income, 1 expense): name, unique among its
    siblings, and parent (a root's uid) for a child, last among its
    siblings. Returns its uid."""
    if tree not in (0, 1):
        raise EditError("tree must be 0 (income) or 1 (expense)")
    name = _text_arg(data.get("name"), "name")
    parent = data.get("parent") or ""
    if not isinstance(parent, str):
        raise EditError("unknown parent category")
    if parent and not _rows(con, f"SELECT 1 FROM ZCATEGORY WHERE uid = ? AND TYPE = ? AND STATUS = 0 "
                                 f"AND {LIVE_CATEGORY}", (parent, tree)):
        raise EditError("unknown parent category")
    status = 2 if parent else 0
    siblings = _siblings(con, tree, status, parent)
    if _rows(con, f"SELECT 1 FROM ZCATEGORY WHERE TYPE = ? AND STATUS = ? AND NAME = ? AND {LIVE_CATEGORY}"
                  + (" AND pUid = ?" if parent else ""), [tree, status, name] + ([parent] if parent else [])):
        raise EditError(f"there is already a category called {name} here")
    uid = str(uuid.uuid4())
    last = max((r["ORDERSEQ"] or 0 for r in siblings), default=-1)
    _insert(con, "ZCATEGORY", {"uid": uid, "NAME": name, "TYPE": tree, "STATUS": status, "pUid": parent,
                               "ORDERSEQ": last + 1, "C_UTIME": _now_ms()}, CATEGORY_DEFAULTS)
    return uid


def move_category(con, uid, tree, by):
    """Move a category one place up (-1) or down (1) among its siblings."""
    row = _rows(con, "SELECT STATUS, pUid FROM ZCATEGORY WHERE uid = ? AND TYPE = ?", (uid, tree))
    if not row:
        raise EditError("not found", 404)
    _move(con, "ZCATEGORY", _siblings(con, tree, row[0]["STATUS"], row[0]["pUid"]), uid, by, {"TYPE": tree},
          "C_UTIME")


def delete_category(con, uid, tree):
    """Delete a category as the app does: mark it deleted (C_IS_DEL), so it
    stays for anything that still names it. Refused while it has live
    transactions, live children or a budget."""
    row = _rows(con, f"SELECT STATUS FROM ZCATEGORY WHERE uid = ? AND TYPE = ? AND {LIVE_CATEGORY}", (uid, tree))
    if not row:
        raise EditError("not found", 404)
    if _rows(con, f"SELECT 1 FROM ZCATEGORY WHERE TYPE = ? AND STATUS = 2 AND pUid = ? AND {LIVE_CATEGORY}",
             (tree, uid)):
        raise EditError("delete or move its subcategories first")
    types = ("0",) if tree == 0 else ("1",)
    if _rows(con, f"SELECT 1 FROM INOUTCOME WHERE ctgUid = ? AND IS_DEL = 0 AND DO_TYPE IN ({','.join('?' * len(types))})",
             (uid, *types)):
        raise EditError("it has transactions; move them to another category first")
    if _rows(con, "SELECT 1 FROM BUDGET WHERE targetUid = ? AND IFNULL(IS_DEL, 0) = 0", (uid,)):
        raise EditError("it has a budget; remove that in Money Manager first")
    _update(con, "ZCATEGORY", {"C_IS_DEL": 1, "C_UTIME": _now_ms()}, {"uid": uid, "TYPE": tree})


def create_bookmark(con, data):
    """Save a transaction to enter again (the app's Bookmarks): type (0, 1
    or 3), account, to_account, category, amount with currency (uid or ISO),
    note and description, all but the type optional. Returns its uid."""
    do_type = data.get("type")
    if do_type not in ("0", "1", "3"):
        raise EditError("invalid type")
    values = {"uid": str(uuid.uuid4()), "DO_TYPE": int(do_type), "USETIME": _now_ms()}
    for key, col in (("account", "assetUid"), ("to_account", "toAssetUid")):
        if data.get(key):
            if not _find(con, "SELECT 1 FROM ASSETS WHERE uid = ?", data[key]):
                raise EditError(f"unknown {key}")
            values[col] = data[key]
    if data.get("category"):
        _check_category(con, data["category"], int(do_type == "1"))
        values["ctgUid"] = data["category"]
    if data.get("amount") not in (None, ""):
        values["AMOUNT_SUB"] = _amount_arg(data["amount"], allow_zero=True)
        values["currencyUid"] = _currency_uid(con, data.get("currency"))
    for key, col in (("note", "PAYEE"), ("description", "MEMO")):
        if not isinstance(data.get(key, ""), str):
            raise EditError(f"{key} must be text")
        values[col] = data.get(key, "")
    last = _rows(con, "SELECT MAX(ORDERSEQ) AS n FROM FAVTRANSACTION")[0]["n"]
    values["ORDERSEQ"] = (last if last is not None else -1) + 1
    _insert(con, "FAVTRANSACTION", values, BOOKMARK_DEFAULTS)
    return values["uid"]


def delete_bookmark(con, uid):
    if not _find(con, "SELECT 1 FROM FAVTRANSACTION WHERE uid = ? AND IFNULL(IS_DEL, 0) = 0", uid):
        raise EditError("not found", 404)
    _update(con, "FAVTRANSACTION", {"IS_DEL": 1, "USETIME": _now_ms()}, {"uid": uid})


def update_category(con, uid, tree, changes):
    """Change any of CATEGORY_FIELDS of a category in one tree (0 income,
    1 expense; the same uid can be in both): name, unique among its live
    siblings as the app needs, and order (ORDERSEQ, among its siblings)."""
    _check_fields(changes, CATEGORY_FIELDS)
    rows = _rows(con, "SELECT STATUS, pUid FROM ZCATEGORY WHERE uid = ? AND TYPE = ?", (uid, tree))
    if not rows:
        raise EditError("not found", 404)
    cat = rows[0]
    cols = {}
    if "name" in changes:
        name = _text_arg(changes["name"], "name")
        # Roots (STATUS 0) are siblings of each other; children (2) of the
        # others under the same parent.
        sql = f"""SELECT 1 FROM ZCATEGORY WHERE TYPE = ? AND STATUS = ? AND NAME = ? AND uid <> ?
                  AND {LIVE_CATEGORY}"""
        params = [tree, cat["STATUS"], name, uid]
        if cat["STATUS"] != 0:
            sql += " AND pUid = ?"
            params.append(cat["pUid"])
        if _rows(con, sql, params):
            raise EditError(f"there is already a category called {name} here")
        cols["NAME"] = name
    if "order" in changes:
        cols["ORDERSEQ"] = _order_arg(changes["order"])
    _update(con, "ZCATEGORY", {**cols, "C_UTIME": _now_ms()}, {"uid": uid, "TYPE": tree})
