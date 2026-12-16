"""Structure-only survey of an export database (`python viber.py survey`).

Prints what the export holds without printing any of it, so the output can be
pasted into an issue or a chat safely. It shows only:

  - table and column names, and row counts;
  - for code-like integer columns: each value below 1000 with its count
    (values of 1000 and above are counted together, never printed);
  - for flag columns: how often each bit is set;
  - for duration columns, and for every column of an identifier-like name
    (…ID, Token, TimeStamp, Number, Name, Body, Path, …): only how many values
    are NULL, 0, above 0, below 0 or text;
  - for JSON columns (Info, …): each key path with the type of its value
    (the value only for booleans and integers below 1000). A key that looks
    like data (a long number, a phone number, a domain or address, any text
    with dots or spaces) is shown as <key>.

No text, name, number, contact or chat id, token, timestamp or path is ever
printed. The survey exists to find out which columns and Info keys describe
calls (see enrich.py), and works on both the pre-29.5 layout (a Messages
table) and the 29.5+ layout (message columns merged into Events).
"""
import json
import re
import sqlite3
from collections import Counter, defaultdict

from . import enrich
from .model import MESSAGE_COLS, Model, require_db

# Integers of this size or more are never printed (ids, timestamps, tokens).
CODE_LIMIT = 1000
# A column with more distinct small values than this is not a code column.
MAX_CODES = 32
# Column names that hold identifiers or content: their values are never listed.
OPAQUE_NAME = re.compile(
    r"(id$|token|time|stamp|date|sort|seq|number|phone|latitude|longitude|hash|guid|uuid|"
    r"key|name|body|path|subject|url|text|title|address|email|reactions?$|data$)", re.I)
FLAG_NAME = re.compile(r"flag", re.I)
DURATION_NAME = re.compile(r"duration", re.I)
# A JSON key that is fine to print: short letters, digits, _ or -, and not a long
# number. Anything else (a dot as in a domain or address, '+', '@', spaces) is data.
SAFE_KEY = re.compile(r"^(?!\d{4,}$)[A-Za-z0-9_\-]{1,40}$")
MAX_JSON_DEPTH = 6


def _is_int(value):
    return isinstance(value, int) and not isinstance(value, bool)


def code(value):
    """A value as it may be printed in a group key: a small integer, or a bucket."""
    if value is None:
        return "NULL"
    if _is_int(value):
        if -CODE_LIMIT < value < CODE_LIMIT:
            return str(value)
        return f">={CODE_LIMIT}" if value > 0 else f"<=-{CODE_LIMIT}"
    if isinstance(value, float):
        return "real"
    if isinstance(value, bytes):
        return "blob"
    return "text" if value != "" else "''"


def sign_bucket(value):
    """NULL / 0 / >0 / <0 / text / '' for a value whose size must not be printed."""
    if value is None:
        return "NULL"
    if _is_int(value) or isinstance(value, float):
        return "0" if value == 0 else (">0" if value > 0 else "<0")
    if isinstance(value, bytes):
        return "blob"
    return "text" if value != "" else "''"


def _counts(counter):
    def order(item):
        key = item[0]
        return (0, int(key)) if key.lstrip("-").isdigit() else (1, key)
    return "  ".join(f"{k}={n}" for k, n in sorted(counter.items(), key=order))


def profile_column(name, values):
    """One line describing a column's values without printing any of them."""
    if OPAQUE_NAME.search(name) or DURATION_NAME.search(name):
        return f"{name}: {_counts(Counter(sign_bucket(v) for v in values))}"
    small = Counter(code(v) for v in values)
    distinct = [k for k in small if k.lstrip("-").isdigit()]
    if len(distinct) > MAX_CODES:
        line = f"{name}: (more than {MAX_CODES} distinct values) " + \
               _counts(Counter(sign_bucket(v) for v in values))
    else:
        line = f"{name}: {_counts(small)}"
    if FLAG_NAME.search(name):
        bits = Counter()
        for v in values:
            if _is_int(v) and v > 0:
                bits.update(b for b in range(63) if v >> b & 1)
        if bits:
            line += "  | bits set: " + _counts(Counter({str(b): n for b, n in bits.items()}))
    return line


def _json_type(value):
    if value is None:
        return "null"
    if isinstance(value, bool):
        return f"bool:{str(value).lower()}"
    if _is_int(value):
        return f"int:{value}" if -CODE_LIMIT < value < CODE_LIMIT else "int(large)"
    if isinstance(value, float):
        return "float"
    if isinstance(value, str):
        return "str" if value else "str(empty)"
    if isinstance(value, list):
        return "list" if value else "list(empty)"
    return "object" if value else "object(empty)"


def _walk(value, path, out, depth=0):
    out[path or "<root>"][_json_type(value)] += 1
    if depth >= MAX_JSON_DEPTH:
        return
    if isinstance(value, dict):
        for key, sub in value.items():
            key = key if SAFE_KEY.match(str(key)) else "<key>"
            _walk(sub, f"{path}.{key}" if path else key, out, depth + 1)
    elif isinstance(value, list):
        for sub in value:
            _walk(sub, f"{path}[]", out, depth + 1)


def json_paths(raw_values):
    """{key path: Counter(type label)} over the JSON objects among raw_values,
    and the number of values that were present but not a JSON object."""
    out = defaultdict(Counter)
    other = 0
    for raw in raw_values:
        if raw in (None, ""):
            continue
        try:
            val = json.loads(raw)
        except (TypeError, ValueError):
            other += 1
            continue
        if not isinstance(val, dict):
            other += 1
            continue
        _walk(val, "", out)
    return out, other


def _print_json(label, raw_values, emit):
    paths, other = json_paths(raw_values)
    if not paths and not other:
        return
    emit(f"  JSON in {label}:" + (f"  ({other} values that are not a JSON object)" if other else ""))
    for path in sorted(paths):
        emit(f"    {path}: {_counts(paths[path])}")


def _tables(con):
    return [r[0] for r in con.execute(
        "SELECT name FROM main.sqlite_master WHERE type='table' ORDER BY name")]


def _columns(con, table):
    return [r[1] for r in con.execute(f'PRAGMA main.table_info("{table}")')]


def _joined_rows(model):
    """Every Events row with its Messages row (if any), as dicts whose keys are
    prefixed "e." / "m."; on 29.5+ "m." is the compat view over Events."""
    ev = _columns(model.con, "Events")
    msg = [r[1] for r in model.con.execute("PRAGMA table_info(Messages)")]
    sel = [f'e."{c}" AS "e.{c}"' for c in ev] + [f'm."{c}" AS "m.{c}"' for c in msg]
    if not msg:
        sel.append('NULL AS "m.EventID"')
    join = "LEFT JOIN Messages m ON m.EventID=e.EventID" if msg else ""
    cur = model.con.execute(f"SELECT {','.join(sel)} FROM Events e {join}")
    return [dict(r) for r in cur]


def _message_row(row):
    """The plain dict enrich.describe() expects, from a prefixed joined row."""
    out = {c: row.get(f"m.{c}") for c in MESSAGE_COLS}
    if out["ClientFlag"] is None:
        out["ClientFlag"] = row.get("e.ClientFlag")
    out["lat"], out["lon"] = row.get("e.ContactLatitude"), row.get("e.ContactLongitude")
    return out


def _profile_rows(rows, emit):
    if not rows:
        emit("  (no rows)")
        return
    for col in rows[0]:
        emit("  " + profile_column(col, [r[col] for r in rows]))
    for col in rows[0]:
        if col.split(".")[-1] in ("Info", "Body") or any(
                isinstance(r[col], str) and r[col].lstrip().startswith("{") for r in rows[:500]):
            _print_json(col, [r[col] for r in rows], emit)


def survey(con, emit=print):
    """Print the survey of an open export database (a sqlite3 connection)."""
    emit("== 1. Tables (row count) and columns ==")
    for table in _tables(con):
        count = con.execute(f'SELECT count(*) FROM main."{table}"').fetchone()[0]
        emit(f"{table} ({count}): {', '.join(_columns(con, table))}")

    model = Model(con)
    rows = _joined_rows(model)
    has_msg = [r for r in rows if r["m.EventID"] is not None]
    no_msg = [r for r in rows if r["m.EventID"] is None]

    emit("")
    emit("== 2a. Events.Type by whether the event has a Messages row ==")
    cross = Counter((code(r.get("e.Type")), "message" if r["m.EventID"] is not None else "no message")
                    for r in rows)
    for (etype, has), n in sorted(cross.items()):
        emit(f"  Events.Type={etype}  {has}: {n}")

    emit("")
    emit(f"== 2b. Events rows with no Messages row ({len(no_msg)}): every column ==")
    _profile_rows([{k: v for k, v in r.items() if k.startswith("e.")} for r in no_msg], emit)

    kinds = Counter()
    placeholder = []
    for r in has_msg:
        desc = enrich.describe(_message_row(r))
        kinds[(code(r.get("m.Type")), desc["kind"])] += 1
        if desc["kind"] == "system" and desc["text"] == "[system message]":
            placeholder.append(r)

    emit("")
    emit("== 3a. Messages.Type by the kind enrich.describe() gives ==")
    for (mtype, kind), n in sorted(kinds.items()):
        emit(f"  Messages.Type={mtype}  {kind}: {n}")

    emit("")
    emit(f"== 3b. '[system message]' rows ({len(placeholder)}) grouped by "
         "Messages.Type, Events.Type, Direction, ClientFlag, Duration, Info ==")
    groups = Counter()
    for r in placeholder:
        flag = r.get("m.ClientFlag", r.get("e.ClientFlag"))
        info = r.get("m.Info") if r.get("m.Info") is not None else r.get("e.Info")
        groups[(code(r.get("m.Type")), code(r.get("e.Type")), code(r.get("e.Direction")),
                code(flag), sign_bucket(r.get("m.Duration")),
                "present" if info not in (None, "") else "absent")] += 1
    for (mtype, etype, direction, flag, dur, info), n in sorted(groups.items()):
        emit(f"  Messages.Type={mtype} Events.Type={etype} Direction={direction} "
             f"ClientFlag={flag} Duration={dur} Info={info}: {n}")

    emit("")
    emit(f"== 3c. '[system message]' rows ({len(placeholder)}): every column ==")
    _profile_rows(placeholder, emit)

    for table in _tables(con):
        if table in ("Contact", "ChatInfo", "ChatRelation", "Events", "Messages"):
            continue
        trows = [dict(r) for r in con.execute(f'SELECT * FROM main."{table}"')]
        emit("")
        emit(f"== 4. {table} ({len(trows)} rows): every column ==")
        _profile_rows(trows, emit)


def run(db=None):
    db = require_db(db)
    con = sqlite3.connect(f"file:{db}?mode=ro", uri=True)
    try:
        print("# viberpc-export survey: structure only (no text, names, numbers, ids,")
        print("# tokens, timestamps or paths). Safe to paste.")
        survey(con)
    finally:
        con.close()
