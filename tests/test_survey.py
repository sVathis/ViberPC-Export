"""The survey must describe structure and never print the data itself. Synthetic data only."""
import json
import sqlite3

from viberkit import config, survey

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


def _out(script, rows, monkeypatch):
    monkeypatch.setattr(config, "self_number", lambda: None)
    con = sqlite3.connect(":memory:")
    con.executescript(script)
    for sql, args in rows:
        con.execute(sql, args)
    lines = []
    survey.survey(con, emit=lines.append)
    return "\n".join(lines)


def _old(monkeypatch):
    ev = "INSERT INTO Events VALUES (?,?,?,?,?,?,?,?)"
    msg = "INSERT INTO Messages VALUES (?,?,?,?,?,?,?)"
    return _out(OLD, [
        (ev, (101, 1700000123456, 0, 1, 12, 7, 987654321, 4242)),            # a call event
        (ev, (102, 1700000123457, 1, 0, 12, 7, 987654322, 2)),
        (msg, (102, 1, "hello secret", None, 0, None, 0)),                    # text
        (ev, (103, 1700000123458, 0, 0, 12, 7, 987654323, 0)),
        (msg, (103, 72, None, None, 4242, CALL_INFO, 4352)),                  # unknown, no body
        (ev, (104, 1700000123459, 0, 0, 12, 7, 987654324, 0)),
        (msg, (104, 11, None, "C:\\Users\\secret\\a.pdf", None, None, 0)),   # file
    ], monkeypatch)


def test_old_layout_sections(monkeypatch):
    out = _old(monkeypatch)
    assert "Events (4): EventID, TimeStamp, Direction, Type, ChatID, ContactID, Token, Flag" in out
    assert "Events.Type=1  no message: 1" in out
    assert "e.Type: 1=1" in out
    assert "Messages.Type=72  system: 1" in out and "Messages.Type=11  file: 1" in out
    assert ("Messages.Type=72 Events.Type=0 Direction=0 ClientFlag=>=1000 Duration=>0 "
            "Info=present: 1") in out
    assert "m.ClientFlag: >=1000=1  | bits set: 8=1  12=1" in out
    assert "call.video: bool:true=1" in out and "call.type: int:3=1" in out
    assert "call.duration: int(large)=1" in out and "call.peer: str=1" in out
    assert "members.<key>: int:1=1  int:2=1" in out


def test_new_layout_with_calltype_and_reactions(monkeypatch):
    ins = "INSERT INTO Events (EventID, TimeStamp, Direction, Type, ChatID, ContactID, Token, " \
          "MessageType, Body, Duration, Info, CallType) VALUES (?,?,?,?,?,?,?,?,?,?,?,?)"
    out = _out(NEW, [
        (ins, (1, 1700000123456, 0, 1, 12, 7, 987654321, None, None, 4242, CALL_INFO, 2)),
        (ins, (2, 1700000123457, 1, 0, 12, 7, 987654322, 1, "hello secret", 0, None, None)),
        ("INSERT INTO Reactions VALUES (?,?,?,?,?,?)", (5, 12, 987654322, 7, "2", 1700000123458)),
    ], monkeypatch)
    assert "Events.Type=1  no message: 1" in out and "Events.Type=0  message: 1" in out
    assert "e.CallType: 2=1" in out and "e.Duration: >0=1" in out
    assert "JSON in e.Info:" in out and "call.video: bool:true=1" in out
    assert "== 4. Reactions (1 rows): every column ==" in out
    assert "ReactionType: text=1" in out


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
