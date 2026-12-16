"""The survey must describe structure and never print the data itself. Synthetic data only."""
import argparse
import inspect
import json
import sqlite3

import viber
from viberkit import config, survey
from viberkit.model import Model

# Values that must never appear in the output: names, numbers, ids, tokens,
# timestamps, paths and message text.
SECRETS = ["Alice Secret", "+15550001234", "C:\\Users\\secret", "hello secret",
           "1700000123456", "987654321", "4242", "secret.example", "15550009999"]

OLD = """
CREATE TABLE Contact (ContactID INTEGER, Name TEXT, Number TEXT, ClientName TEXT);
CREATE TABLE ChatInfo (ChatID INTEGER, Name TEXT);
CREATE TABLE ChatRelation (ChatID INTEGER, ContactID INTEGER);
CREATE TABLE Events (EventID INTEGER, TimeStamp INTEGER, Direction INTEGER, Type INTEGER,
                     ChatID INTEGER, ContactID INTEGER, Token INTEGER, Flag INTEGER);
CREATE TABLE Messages (EventID INTEGER, Type INTEGER, Body TEXT, PayloadPath TEXT,
                       Duration INTEGER, Info TEXT, ClientFlag INTEGER);
INSERT INTO Contact VALUES (7, 'Alice Secret', '+15550001234', NULL);
INSERT INTO ChatInfo VALUES (12, 'Alice Secret');
INSERT INTO ChatRelation VALUES (12, 7);
"""

NEW = """
CREATE TABLE Contact (ContactID INTEGER, Name TEXT, Number TEXT, ClientName TEXT);
CREATE TABLE ChatInfo (ChatID INTEGER, Name TEXT);
CREATE TABLE ChatRelation (ChatID INTEGER, ContactID INTEGER);
CREATE TABLE Events (EventID INTEGER, TimeStamp INTEGER, Direction INTEGER, Type INTEGER,
                     ChatID INTEGER, ContactID INTEGER, Token INTEGER, MessageType INTEGER,
                     Body TEXT, PayloadPath TEXT, ThumbnailPath TEXT, Duration INTEGER,
                     Info TEXT, PGIsLiked INTEGER, PGLikeCount INTEGER, SelfReaction TEXT,
                     MembersReactions TEXT, AdminsReactions TEXT, CallType INTEGER);
CREATE TABLE Reactions (ReactionID INTEGER, ChatID INTEGER, MessageToken INTEGER,
                        ContactID INTEGER, ReactionType TEXT, TimeStamp INTEGER);
INSERT INTO Contact VALUES (7, 'Alice Secret', '+15550001234', NULL);
INSERT INTO ChatInfo VALUES (12, 'Alice Secret');
INSERT INTO ChatRelation VALUES (12, 7);
"""

CALL_INFO = json.dumps({"call": {"video": True, "duration": 1700000123456, "type": 3,
                                 "peer": "+15550009999", "note": "hello secret"},
                        "members": {"987654321": 1, "secret.example": 2}})

EV = "INSERT INTO Events VALUES (?,?,?,?,?,?,?,?)"
MSG = "INSERT INTO Messages VALUES (?,?,?,?,?,?,?)"
NEW_EV = ("INSERT INTO Events (EventID, TimeStamp, Direction, Type, ChatID, ContactID, Token, "
          "MessageType, Body, Duration, Info, CallType) VALUES (?,?,?,?,?,?,?,?,?,?,?,?)")

OLD_ROWS = [
    (EV, (101, 1700000123456, 0, 1, 12, 7, 987654321, 4242)),            # a call event
    (EV, (102, 1700000123457, 1, 0, 12, 7, 987654322, 2)),
    (MSG, (102, 1, "hello secret", None, 0, None, 0)),                    # text
    (EV, (103, 1700000123458, 0, 0, 12, 7, 987654323, 0)),
    (MSG, (103, 72, None, None, 4242, CALL_INFO, 4352)),                  # unknown, no body
    (EV, (104, 1700000123459, 0, 0, 12, 7, 987654324, 0)),
    (MSG, (104, 11, None, "C:\\Users\\secret\\a.pdf", None, None, 0)),   # file
]


def _connect(script, rows, monkeypatch, db=":memory:"):
    monkeypatch.setattr(config, "self_number", lambda: None)
    con = sqlite3.connect(db)
    con.executescript(script)
    for sql, args in rows:
        con.execute(sql, args)
    return con


def _out(script, rows, monkeypatch):
    lines = []
    survey.survey(_connect(script, rows, monkeypatch), emit=lines.append)
    return "\n".join(lines)


def _old(monkeypatch, extra=()):
    return _out(OLD, OLD_ROWS + list(extra), monkeypatch)


def test_old_layout_sections(monkeypatch):
    out = _old(monkeypatch)
    assert "Events (4): EventID, TimeStamp, Direction, Type, ChatID, ContactID, Token, Flag" in out
    assert f"{survey.CALL}: 1" in out and f"{survey.PLACEHOLDER}: 1" in out
    assert f"{survey.MESSAGE}: 2" in out and f"{survey.NO_MESSAGE}: 0" in out
    assert "e.Type: 1=1" in out
    assert "Messages.Type=72  system: 1" in out and "Messages.Type=11  file: 1" in out
    assert "m.ClientFlag: >=1000=1  | bits set: 8=1  12=1" in out
    assert "call.video: bool:true=1" in out and "call.type: int:3=1" in out
    assert "call.duration: int(large)=1" in out and "call.peer: str=1" in out
    assert "members.<key>: int:1=1  int:2=1" in out


def test_joint_distribution_old_layout_has_no_calltype(monkeypatch):
    out = _old(monkeypatch)
    call = out.index(f"-- {survey.CALL}")
    placeholder = out.index(f"-- {survey.PLACEHOLDER}")
    assert ("Events.Type=1 Messages.Type=NULL Direction=0 CallType=n/a ClientFlag=NULL "
            "Duration=NULL Info=absent: 1") in out[call:placeholder]
    assert ("Events.Type=0 Messages.Type=72 Direction=0 CallType=n/a ClientFlag=>=1000 "
            "Duration=>0 Info=present: 1") in out[placeholder:]


def test_joint_distribution_new_layout_includes_calltype(monkeypatch):
    out = _out(NEW, [
        (NEW_EV, (1, 1700000123456, 0, 1, 12, 7, 987654321, None, None, 4242, CALL_INFO, 2)),
        (NEW_EV, (2, 1700000123457, 1, 0, 12, 7, 987654322, 1, "hello secret", 0, None, None)),
        (NEW_EV, (3, 1700000123458, 0, 0, 12, 7, 987654323, 72, None, 0, None, 5)),
        ("INSERT INTO Reactions VALUES (?,?,?,?,?,?)", (5, 12, 987654322, 7, "2", 1700000123458)),
    ], monkeypatch)
    call = out.index(f"-- {survey.CALL}")
    placeholder = out.index(f"-- {survey.PLACEHOLDER}")
    assert ("Events.Type=1 Messages.Type=NULL Direction=0 CallType=2 ClientFlag=n/a "
            "Duration=>0 Info=present: 1") in out[call:placeholder]
    assert ("Events.Type=0 Messages.Type=72 Direction=0 CallType=5 ClientFlag=n/a "
            "Duration=0 Info=absent: 1") in out[placeholder:]
    assert "e.CallType: 2=1" in out and "e.Duration: >0=1" in out
    assert "JSON in e.Info:" in out and "call.video: bool:true=1" in out
    assert "== 6. Reactions (1 rows): every column ==" in out
    assert "ReactionType: text=1" in out


def test_categories_follow_the_json_export(monkeypatch):
    edit = json.dumps({"edit": {"token": 987654322}})        # an edit of message 102
    reaction = json.dumps({"1on1reactions": {"reaction": 2}})
    out = _old(monkeypatch, [
        (EV, (105, 1700000123460, 0, 2, 12, 7, 987654325, 0)),            # no message, not a call
        (EV, (106, 1700000123461, 1, 0, 12, 7, 987654326, 0)),
        (MSG, (106, 1, "hello secret!", None, 0, edit, 256)),             # dropped edit history
        (EV, (107, 1700000123462, 0, 0, 12, 7, 987654327, 0)),
        (MSG, (107, 0, None, None, 0, reaction, 0)),                      # reaction record
    ])
    for cat, n in ((survey.CALL, 1), (survey.PLACEHOLDER, 1), (survey.MESSAGE, 2),
                   (survey.REACTION, 1), (survey.EDIT_HISTORY, 1), (survey.NO_MESSAGE, 1)):
        assert f"  {cat}: {n}\n" in out + "\n", cat
    no_msg = out.index(f"== 5. Every column: {survey.NO_MESSAGE} (1) ==")
    assert "e.Type: 2=1" in out[no_msg:]


def test_json_found_however_late_in_a_column():
    profile = survey.Profile()
    for _ in range(600):
        profile.add({"e.Extra": "plain"})
    profile.add({"e.Extra": json.dumps({"call": {"video": False}})})
    lines = []
    profile.emit(lines.append)
    assert "  JSON in e.Extra:" in lines and "    call.video: bool:false=1" in lines


def test_rows_are_streamed(monkeypatch):
    con = _connect(OLD, OLD_ROWS, monkeypatch)
    rows = survey._joined_rows(Model(con))  # pylint: disable=protected-access
    assert inspect.isgenerator(rows)
    assert next(rows)["e.EventID"] == 101


def test_run_reads_the_file_read_only(tmp_path, monkeypatch, capsys):
    path = tmp_path / "export db #1.db"                     # a space and '#' in the path
    _connect(OLD, OLD_ROWS, monkeypatch, db=str(path)).commit()
    before = path.read_bytes()
    survey.run(db=str(path))
    out = capsys.readouterr().out
    assert "Safe to paste" in out and f"{survey.CALL}: 1" in out
    assert path.read_bytes() == before
    assert sorted(p.name for p in tmp_path.iterdir()) == [path.name]


def test_nothing_private_is_printed(monkeypatch):
    out = _old(monkeypatch)
    for secret in SECRETS:
        assert secret not in out, secret
    # contact id 7 and chat id 12 are small integers, but id columns show only buckets
    id_lines = [ln for ln in out.splitlines() if "ContactID:" in ln or "ChatID:" in ln]
    assert id_lines
    for line in id_lines:
        assert "7=" not in line and "12=" not in line, line
        assert ">0=" in line, line


# ---- survey --calls: one line per call-like record, codes only -----------------------

CALLS_INFO = json.dumps({"desktop_info": {"call_status": 9, "call_type": 1, "initiator": False,
                                          "hasForwardIndication": False, "peer": "+15550009999"}})
NEW_CALLS = ("INSERT INTO Events (EventID, TimeStamp, Direction, Type, ChatID, ContactID, Token, "
             "MessageType, Body, Duration, Info, CallType, MessageStatus, MessageFlag) "
             "VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?)")
NEW_STATUS = ("ALTER TABLE Events ADD COLUMN MessageStatus INTEGER",
              "ALTER TABLE Events ADD COLUMN MessageFlag INTEGER")


def _calls_out(script, rows, monkeypatch, alter=(), details=False):
    con = _connect(script, [], monkeypatch)
    for sql in alter:
        con.execute(sql)
    for sql, args in rows:
        con.execute(sql, args)
    lines = []
    survey.calls(con, emit=lines.append, details=details)
    return lines


def test_calls_new_layout_all_fields_and_call_events(monkeypatch):
    lines = _calls_out(NEW, [
        (NEW_CALLS, (3, 1700000300000, 1, 0, 12, 7, 987654323, 72, None, 5000, None, None, 129, 4096)),
        (NEW_CALLS, (1, 1700000100000, 0, 0, 12, 7, 987654321, 80, None, 0, CALLS_INFO, 2, None, 0)),
        (NEW_CALLS, (2, 1700000200000, 1, 1, 12, 7, 987654322, None, None, 65000, None, 3, None, None)),
        (NEW_CALLS, (4, 1700000400000, 1, 0, 12, 7, 987654324, 1, "hello secret", 0, None, None, 2, 0)),
    ], monkeypatch, alter=NEW_STATUS)
    assert lines == [
        f"#1 {Model.fmt(1700000100000)}  message Events.Type=0 MessageType=80 Direction=0 CallType=2 "
        "info.call_status=9 info.call_type=1 info.initiator=false MessageStatus=NULL "
        "MessageFlag=0 (bits -) ClientFlag=n/a Duration=0",
        f"#2 {Model.fmt(1700000200000)}  call-event Events.Type=1 MessageType=NULL Direction=1 CallType=3 "
        "info.call_status=- info.call_type=- info.initiator=- MessageStatus=NULL "
        "MessageFlag=NULL ClientFlag=n/a Duration=65000",
        f"#3 {Model.fmt(1700000300000)}  message Events.Type=0 MessageType=72 Direction=1 CallType=NULL "
        "info.call_status=- info.call_type=- info.initiator=- MessageStatus=129 "
        "MessageFlag=4096 (bits 12) ClientFlag=n/a Duration=5000",
    ]


def test_calls_old_layout(monkeypatch):
    lines = _calls_out(OLD, OLD_ROWS + [
        (EV, (110, 1700000400000, 0, 0, 12, 7, 987654330, 0)),
        (MSG, (110, 80, None, None, None, json.dumps({"call_status": "x", "call_type": 4242}), 0)),
    ], monkeypatch)
    assert lines == [
        f"#1 {Model.fmt(1700000123456)}  call-event Events.Type=1 MessageType=NULL Direction=0 "  # 101
        "CallType=n/a info.call_status=- info.call_type=- info.initiator=- MessageStatus=n/a "
        "MessageFlag=n/a ClientFlag=NULL Duration=NULL",
        f"#2 {Model.fmt(1700000123458)}  message Events.Type=0 MessageType=72 Direction=0 "     # 103
        "CallType=n/a info.call_status=- info.call_type=- info.initiator=- MessageStatus=n/a "
        "MessageFlag=n/a ClientFlag=4352 (bits 8,12) Duration=4242",
        f"#3 {Model.fmt(1700000400000)}  message Events.Type=0 MessageType=80 Direction=0 "
        "CallType=n/a info.call_status=str info.call_type=4242 info.initiator=- MessageStatus=n/a "
        "MessageFlag=n/a ClientFlag=0 (bits -) Duration=NULL",
    ]


def test_calls_take_the_first_non_null_of_messages_and_events(monkeypatch):
    ins = ("INSERT INTO Events (EventID, TimeStamp, Direction, Type, ChatID, ContactID, Token, Flag, "
           "Info, Duration) VALUES (?,?,?,?,?,?,?,?,?,?)")
    other = json.dumps({"desktop_info": {"call_status": 6}})
    lines = _calls_out(OLD, [
        (ins, (1, 1700000100000, 0, 0, 12, 7, 1, 0, CALLS_INFO, 7000)),   # Messages.Info/Duration NULL
        (MSG, (1, 80, None, None, None, None, 0)),
        (ins, (2, 1700000200000, 0, 0, 12, 7, 2, 0, CALLS_INFO, 7000)),   # Messages values win
        (MSG, (2, 80, None, None, 3000, other, 0)),
    ], monkeypatch, alter=("ALTER TABLE Events ADD COLUMN Info TEXT",
                           "ALTER TABLE Events ADD COLUMN Duration INTEGER"))
    assert "info.call_status=9 " in lines[0] and lines[0].endswith("Duration=7000")
    assert "info.call_status=6 " in lines[1] and lines[1].endswith("Duration=3000")


def test_calls_details(monkeypatch):
    lines = _calls_out(NEW, [
        (NEW_CALLS, (1, 1700000100000, 0, 0, 12, 7, 987654321, 80, None, 0, CALLS_INFO, 2, None, 0)),
    ], monkeypatch, alter=NEW_STATUS, details=True)
    assert lines[0].endswith('Duration=0 | EventID=1 ChatID=12 ts=1700000100000 '
                             'chat="Alice Secret (+15550001234)"')


def test_calls_print_no_private_data_without_details(monkeypatch):
    out = "\n".join(_calls_out(NEW, [
        (NEW_CALLS, (1, 1700000123456, 0, 0, 12, 7, 987654321, 80, "hello secret", 5000, CALLS_INFO,
                     2, None, 0)),
    ], monkeypatch, alter=NEW_STATUS))
    for secret in SECRETS:
        assert secret not in out, secret
    assert "EventID" not in out and "ChatID" not in out


def test_calls_empty_and_run_header(tmp_path, monkeypatch, capsys):
    path = tmp_path / "export.db"
    no_calls = [r for r in OLD_ROWS if r[1][0] not in (101, 103)]      # drop the call and the type 72
    _connect(OLD, no_calls, monkeypatch, db=str(path)).commit()
    survey.run(db=str(path), list_calls=True, details=True)
    out = capsys.readouterr().out
    assert "do NOT paste" in out and "ids and chat names" in out and "(no call-like records)" in out


def test_details_needs_calls():
    try:
        viber.cmd_survey(argparse.Namespace(db=None, calls=False, details=True))
    except SystemExit as exc:
        assert "--details" in str(exc)
    else:
        raise AssertionError("--details without --calls must stop")
