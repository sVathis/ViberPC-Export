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

Every event is put in the category the JSON export (build_json) gives it:
a call, a "[system message]" placeholder, another message, a reaction
record, an edit-history record that is left out, or an event without a
message row that is left out. The database is read row by row; only counts
are kept in memory.
"""
import json
import re
import sqlite3
from collections import Counter, defaultdict
from pathlib import Path

from . import build_json, enrich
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

# Event categories, in the order they are printed: what build_json does with the event.
CALL = "call (exported as kind call)"
PLACEHOLDER = "system-message placeholder (exported as kind system, '[system message]')"
MESSAGE = "other message (exported)"
REACTION = "reaction record (exported in reactionEvents)"
EDIT_HISTORY = "edit-history record (left out)"
NO_MESSAGE = "event without a message row, not a call (left out)"
CATEGORIES = (CALL, PLACEHOLDER, MESSAGE, REACTION, EDIT_HISTORY, NO_MESSAGE)
# Categories whose every column is profiled (the ones that may hold calls).
PROFILED = (CALL, PLACEHOLDER, NO_MESSAGE)
# The fields of the joint distribution: a label and the column it is read from.
JOINT_FIELDS = ("Events.Type", "Messages.Type", "Direction", "CallType", "ClientFlag",
                "Duration", "Info")
# Message types `survey --calls` lists. The survey of a real 29.5+ database found
# these two among the '[system message]' rows. Type 80 is a call, and the codes
# established so far are in enrich.py; type 72 is not established yet. The
# listing exists to find out more, by looking the records up in Viber.
CALL_LISTING_TYPES = (72, 80)


def _is_int(value):
    return isinstance(value, int) and not isinstance(value, bool)


def _is_code(key):
    return key.lstrip("-").isdigit()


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
        return (0, int(key)) if _is_code(key) else (1, key)
    return "  ".join(f"{k}={n}" for k, n in sorted(counter.items(), key=order))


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


class ColumnStats:
    """Running counts for one column: buckets, small codes, flag bits, JSON key paths."""

    def __init__(self, name):
        self.name = name
        self.opaque = bool(OPAQUE_NAME.search(name) or DURATION_NAME.search(name))
        self.flag = bool(FLAG_NAME.search(name))
        self.buckets, self.codes, self.bits = Counter(), Counter(), Counter()
        self.json = defaultdict(Counter)
        self.not_object = 0

    def add(self, value):
        self.buckets[sign_bucket(value)] += 1
        self.codes[code(value)] += 1
        if self.flag and _is_int(value) and value > 0:
            self.bits.update(str(b) for b in range(value.bit_length()) if value >> b & 1)
        # Every value that may be JSON is looked at, however late in the table.
        if isinstance(value, str) and value.lstrip().startswith(("{", "[")):
            try:
                parsed = json.loads(value)
            except ValueError:
                return
            if isinstance(parsed, dict):
                _walk(parsed, "", self.json)
            else:
                self.not_object += 1

    def line(self):
        """One line describing the column's values without printing any of them."""
        if self.opaque:
            out = f"{self.name}: {_counts(self.buckets)}"
        elif sum(1 for k in self.codes if _is_code(k)) > MAX_CODES:
            out = f"{self.name}: (more than {MAX_CODES} distinct values) {_counts(self.buckets)}"
        else:
            out = f"{self.name}: {_counts(self.codes)}"
        if self.bits:
            out += "  | bits set: " + _counts(self.bits)
        return out

    def json_lines(self):
        if not self.json:
            return []
        head = f"JSON in {self.name}:"
        if self.not_object:
            head += f"  ({self.not_object} JSON values that are not an object)"
        return [head] + [f"  {path}: {_counts(self.json[path])}" for path in sorted(self.json)]


class Profile:
    """ColumnStats for every column of a stream of rows (dicts)."""

    def __init__(self):
        self.rows = 0
        self.columns = {}

    def add(self, row):
        self.rows += 1
        for name, value in row.items():
            if name not in self.columns:
                self.columns[name] = ColumnStats(name)
            self.columns[name].add(value)

    def emit(self, emit, indent="  "):
        if not self.rows:
            emit(f"{indent}(no rows)")
            return
        for stats in self.columns.values():
            emit(indent + stats.line())
        for stats in self.columns.values():
            for line in stats.json_lines():
                emit(indent + line)


def _tables(con):
    return [r[0] for r in con.execute(
        "SELECT name FROM main.sqlite_master WHERE type='table' ORDER BY name")]


def _columns(con, table):
    return [r[1] for r in con.execute(f'PRAGMA main.table_info("{table}")')]


def _dropped_edit_history(model):
    """EventIDs of the edit-history records build_json leaves out (same rules)."""
    token_ids = build_json.token_index(dict(r) for r in model.events(include_empty=True))
    history = {}
    for r in model.events(include_empty=True):
        tok = enrich.edit_history_token(dict(r))
        if tok:
            history[r["EventID"]] = tok
    redirect, _ = build_json.edit_redirects(history, token_ids)
    return set(redirect)


def _joined_rows(model):
    """Stream every Events row with its Messages row (if any) as dicts whose keys
    are prefixed "e." / "m."; on 29.5+ "m." is the compat view over Events."""
    ev = _columns(model.con, "Events")
    msg = [r[1] for r in model.con.execute("PRAGMA table_info(Messages)")]
    sel = [f'e."{c}" AS "e.{c}"' for c in ev] + [f'm."{c}" AS "m.{c}"' for c in msg]
    if not msg:
        sel.append('NULL AS "m.EventID"')
    join = "LEFT JOIN Messages m ON m.EventID=e.EventID" if msg else ""
    for r in model.con.execute(f"SELECT {','.join(sel)} FROM Events e {join}"):
        yield dict(r)


def _pick(row, name):
    """(available, value) of a column that may be in Messages or Events."""
    keys = [k for k in (f"m.{name}", f"e.{name}") if k in row]
    for key in keys:
        if row[key] is not None:
            return True, row[key]
    return bool(keys), None


def _message_row(row):
    """The plain dict enrich.describe() expects, from a prefixed joined row."""
    out = {c: _pick(row, c)[1] if c == "ClientFlag" else row.get(f"m.{c}") for c in MESSAGE_COLS}
    out["lat"], out["lon"] = row.get("e.ContactLatitude"), row.get("e.ContactLongitude")
    return out


def categorize(row, dropped):
    """(category, describe() kind or None) of a prefixed joined row, as build_json sees it."""
    if row["m.EventID"] is None:
        etype = row.get("e.Type")
        return (CALL if etype in build_json.CALL_EVENT_TYPES else NO_MESSAGE), None
    if row["e.EventID"] in dropped:
        return EDIT_HISTORY, None
    desc = enrich.describe(_message_row(row))
    if desc["kind"] == "reaction":
        return REACTION, desc["kind"]
    if desc["kind"] == "call":                  # a call message (enrich.CALL_MESSAGE_TYPE)
        return CALL, desc["kind"]
    if desc["kind"] == "system" and desc["text"] == "[system message]":
        return PLACEHOLDER, desc["kind"]
    return MESSAGE, desc["kind"]


def joint_key(row):
    """The joint distribution's group key of a row; n/a for a column the layout lacks."""
    values = {"Events.Type": (True, row.get("e.Type")),
              "Messages.Type": (True, row.get("m.Type")),
              "Direction": (True, row.get("e.Direction"))}
    for name in ("CallType", "ClientFlag", "Duration", "Info"):
        values[name] = _pick(row, name)
    key = []
    for label in JOINT_FIELDS:
        available, value = values[label]
        if not available:
            key.append("n/a")
        elif label == "Duration":
            key.append(sign_bucket(value))
        elif label == "Info":
            key.append("present" if value not in (None, "") else "absent")
        else:
            key.append(code(value))
    return tuple(key)


def survey(con, emit=print):
    """Print the survey of an open export database (a sqlite3 connection)."""
    emit("== 1. Tables (row count) and columns ==")
    for table in _tables(con):
        count = con.execute(f'SELECT count(*) FROM main."{table}"').fetchone()[0]
        emit(f"{table} ({count}): {', '.join(_columns(con, table))}")

    model = Model(con)
    dropped = _dropped_edit_history(model)
    totals, joint, kinds = Counter(), Counter(), Counter()
    profiles = {cat: Profile() for cat in PROFILED}
    for row in _joined_rows(model):
        cat, kind = categorize(row, dropped)
        totals[cat] += 1
        joint[(cat,) + joint_key(row)] += 1
        if kind is not None:
            kinds[(code(row.get("m.Type")), kind)] += 1
        if cat in profiles:
            # an event without a message row has nothing in the m. columns
            prefix = ("e.",) if row["m.EventID"] is None else ("e.", "m.")
            profiles[cat].add({k: v for k, v in row.items() if k.startswith(prefix)})

    emit("")
    emit("== 2. Events by what the JSON export does with them ==")
    for cat in CATEGORIES:
        emit(f"  {cat}: {totals[cat]}")

    emit("")
    emit("== 3. Joint distribution, by category: " + " ".join(JOINT_FIELDS) +
         " (n/a = no such column) ==")
    for cat in CATEGORIES:
        groups = sorted((key[1:], n) for key, n in joint.items() if key[0] == cat)
        if not groups:
            continue
        emit(f"  -- {cat}")
        for key, n in groups:
            emit("    " + " ".join(f"{label}={v}" for label, v in zip(JOINT_FIELDS, key)) + f": {n}")

    emit("")
    emit("== 4. Messages.Type by the kind enrich.describe() gives ==")
    for (mtype, kind), n in sorted(kinds.items()):
        emit(f"  Messages.Type={mtype}  {kind}: {n}")

    for cat in PROFILED:
        emit("")
        emit(f"== 5. Every column: {cat} ({profiles[cat].rows}) ==")
        profiles[cat].emit(emit)

    for table in _tables(con):
        if table in ("Contact", "ChatInfo", "ChatRelation", "Events", "Messages"):
            continue
        profile = Profile()
        for r in con.execute(f'SELECT * FROM main."{table}"'):
            profile.add(dict(r))
        emit("")
        emit(f"== 6. {table} ({profile.rows} rows): every column ==")
        profile.emit(emit)


def _expr(have, name, aliases=("m", "e")):
    """SQL for a column that may be in Messages (m) and/or Events (e): the first
    non-NULL of those that exist (COALESCE, as _pick() does), or None when no
    candidate column exists (printed as n/a, unlike a NULL value)."""
    found = [f'{a}."{name}"' for a in aliases if name in have[a]]
    if not found:
        return None
    return found[0] if len(found) == 1 else f"COALESCE({', '.join(found)})"


def _info_value(info, key):
    """An Info code for the listing: the integer or true/false itself, '-' when
    absent, or only the type of anything else (text is never printed)."""
    sub = info.get("desktop_info")
    if isinstance(sub, dict) and key in sub:
        value = sub[key]
    elif key in info:
        value = info[key]
    else:
        return "-"
    if isinstance(value, bool):
        return str(value).lower()
    if _is_int(value):
        return str(value)
    return _json_type(value).split(":")[0]


def _value(value):
    """A column value for the listing: a number as it is, else NULL / a type."""
    if value is None:
        return "NULL"
    if _is_int(value) or isinstance(value, float):
        return str(value)
    return code(value)          # text / '' / blob: never the content


def _flag(value):
    """A flag value with its set bits: "4352 (bits 8,12)", "0 (bits -)"."""
    if not _is_int(value) or value < 0:
        return _value(value)
    bits = ",".join(str(b) for b in range(value.bit_length()) if value >> b & 1)
    return f"{value} (bits {bits or '-'})"


# Fields of each listing line: label, column name, where it may be, how it is shown.
LISTING_FIELDS = (
    ("Events.Type", "Type", ("e",), _value),
    ("MessageType", None, (), _value),           # Messages.Type / Events.MessageType
    ("Direction", "Direction", ("e",), _value),
    ("CallType", "CallType", ("m", "e"), _value),
    ("MessageStatus", "MessageStatus", ("m", "e"), _value),
    ("MessageFlag", "MessageFlag", ("m", "e"), _flag),
    ("ClientFlag", "ClientFlag", ("m", "e"), _flag),
    ("Duration", "Duration", ("m", "e"), _value),
)
INFO_KEYS = ("call_status", "call_type", "initiator")


def calls(con, emit=print, details=False):
    """List every call-like record in order, one line each: an index, the local
    date and time, which kind of record it is, and its codes.

    Two kinds are listed: messages of a type in CALL_LISTING_TYPES ("message"),
    and the events the JSON export already exports as calls - Events.Type in
    build_json.CALL_EVENT_TYPES with no message row ("call-event"), useful to
    compare against. Codes are shown exactly (flags with their set bits,
    durations as stored); Events.CallType and Info.desktop_info.call_type are
    separate columns. No text, name, number, id, token or path is printed;
    with details, each line also gets the EventID, ChatID, the conversation's
    name and the millisecond timestamp, to find the record in Viber, the
    database or a viewer. For the owner to read locally: it is not for pasting.
    """
    ev = {r[1] for r in con.execute("PRAGMA main.table_info(Events)")}
    msg = {r[1] for r in con.execute("PRAGMA main.table_info(Messages)")}
    have = {"e": ev, "m": msg}
    if msg:      # pre-29.5: message columns in a Messages table
        source, mtype, has_msg = ("Events e LEFT JOIN main.Messages m ON m.EventID=e.EventID",
                                  "m.Type", "m.EventID IS NOT NULL")
    elif "MessageType" in ev:
        source, mtype, has_msg = "Events e", "e.MessageType", "e.MessageType IS NOT NULL"
    else:
        source, mtype, has_msg = "Events e", None, "0"
    model = Model(con) if details else None

    exprs = {label: (mtype if column is None else _expr(have, column, aliases))
             for label, column, aliases, _ in LISTING_FIELDS}
    info = _expr(have, "Info")
    where = []
    if mtype:
        where.append(f"({has_msg} AND {mtype} IN ({','.join(map(str, CALL_LISTING_TYPES))}))")
    if exprs["Events.Type"]:
        call_types = ",".join(map(str, build_json.CALL_EVENT_TYPES))
        where.append(f"(NOT ({has_msg}) AND {exprs['Events.Type']} IN ({call_types}))")
    if not where:
        emit("(no message type and no event type column)")
        return
    select = [f"CASE WHEN {has_msg} THEN 'message' ELSE 'call-event' END", "e.TimeStamp",
              "e.EventID", "e.ChatID", "e.ContactID", info or "NULL"]
    select += [e or "NULL" for e in exprs.values()]
    order = "e.TimeStamp, e.SortOrder, e.EventID" if "SortOrder" in ev else "e.TimeStamp, e.EventID"
    query = f"SELECT {', '.join(select)} FROM {source} WHERE {' OR '.join(where)} ORDER BY {order}"

    n = 0
    for n, row in enumerate(con.execute(query), 1):
        kind, ts, event_id, chat, contact, raw_info, *values = row
        parsed = enrich.parse_info(raw_info)
        parts = [f"#{n} {Model.fmt(ts)}  {kind}"]
        for (label, _, _, fmt), value in zip(LISTING_FIELDS, values):
            parts.append(f"{label}={'n/a' if exprs[label] is None else fmt(value)}")
            if label == "CallType":       # the Info codes, next to (not merged with) CallType
                parts += [f"info.{key}={_info_value(parsed, key) if info else 'n/a'}"
                          for key in INFO_KEYS]
        if details:
            name = model.resolve(chat, contact, values[2])[1]
            parts.append(f"| EventID={event_id} ChatID={chat} ts={ts} chat={json.dumps(name, ensure_ascii=False)}")
        emit(" ".join(parts))
    if not n:
        emit("(no call-like records)")


def run(db=None, list_calls=False, details=False):
    db = require_db(db)
    con = sqlite3.connect(Path(db).resolve().as_uri() + "?mode=ro", uri=True)
    try:
        if list_calls:
            print("# viberpc-export survey --calls: dates and times of your calls, with their codes"
                  + (" and, with --details, ids and chat names." if details else "."))
            print("# Read it locally to look the calls up in Viber; do NOT paste it anywhere.")
            calls(con, details=details)
        else:
            print("# viberpc-export survey: structure only (no text, names, numbers, ids,")
            print("# tokens, timestamps or paths). Safe to paste.")
            survey(con)
    finally:
        con.close()
