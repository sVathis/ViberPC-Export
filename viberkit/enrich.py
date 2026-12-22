"""Message enrichment: turn a raw Messages row into a human/AI-friendly summary.

Pure helpers (no DB) shared by build_log.py and export_media.py.

Message Type codes (established from real data):
  0, 1        text
  2           image (photo)         -> PayloadPath / ThumbnailPath
  3           video                 -> PayloadPath (+ Duration)
  9           link/URL preview      -> Info.Title / Info.Description / Info.URL
  11          file                  -> PayloadPath
              voice note (PTT)      -> PayloadPath under a \\PTT\\ folder (.m4a)
  4           sticker               -> StickerID
  5           location              -> Info.locationInfo.address + Events lat/lon
  10          contact card          -> Info.Name / PhoneNumber / ViberNumber
  80          call                  -> Info.desktop_info (see call_details())
  other       system / rich / bot   -> Body when present, else a type tag
An Events row with no Messages row at all is a call too (Events.Type 1); see
describe_event(). Its Events columns say nothing more about it.

Call codes of a Type 80 row (Viber 29.5+ desktop; established by looking calls
up in Viber for desktop, one by one):
  Info.desktop_info.call_status
    9         incoming, answered on another of the owner's devices
    6         incoming, missed
    4         incoming, answered on this device; Duration (Events.Duration on
              29.5+) is the connected time in SECONDS (29 shows as 0:29)
    other     not established: nothing is said about direction or outcome
  Info.desktop_info.call_type
    1         video call
    0         audio call
    other     not established
Direction is 0 on every call row, and Info.desktop_info.initiator appears only
on recent rows (always false), so neither is used. Viber centres call bubbles,
so a call has no side (no `outgoing`). Type 72 rows are not established yet and
stay "[system message]".
"""
import json
import os
from collections import Counter

# Viber reaction id -> emoji (order matches the Viber reaction bar).
REACTION_EMOJI = {
    "1": "\U0001F44D",  # 👍 like
    "2": "❤️",  # ❤️ love
    "3": "\U0001F602",  # 😂 laugh
    "4": "\U0001F62E",  # 😮 wow
    "5": "\U0001F622",  # 😢 sad
    "6": "\U0001F621",  # 😡 angry
    "7": "\U0001F44E",  # 👎 dislike
}

MEDIA_KIND = {2: "image", 3: "video", 11: "file"}
TEXT_TYPES = {0, 1}

# Events.ContactLatitude/Longitude are degrees * 1e7 (integers).
LOCATION_SCALE = 1e7

# Messages.ClientFlag bit marking a technical edit-history record.
EDIT_HISTORY_FLAG = 256

# Extensions Viber uses for playable audio (voice notes are .m4a).
AUDIO_EXT = {".m4a", ".mp3", ".aac", ".ogg", ".opus", ".wav", ".amr"}

# Messages.Type of a call record; its codes are in Info.desktop_info (see the
# module docstring for how each was established).
CALL_MESSAGE_TYPE = 80
# call_status -> what it establishes about the call.
CALL_STATUS = {
    9: {"incoming": True, "answeredElsewhere": True},
    6: {"incoming": True, "missed": True},
    4: {"incoming": True},
}
# call_status of a call answered on this device: Duration is its connected time.
CALL_STATUS_CONNECTED = 4
# call_type -> video call or not.
CALL_VIDEO = {1: True, 0: False}


def is_voice(payload):
    """True for a Viber voice note (push-to-talk). These are stored as audio
    files inside a `PTT` download folder, so the folder is the reliable signal
    (a plain song shared as a file is audio too, but is not a voice note)."""
    if not payload:
        return False
    low = payload.replace("\\", "/").lower()
    return "/ptt/" in low and os.path.splitext(low)[1] in AUDIO_EXT


def parse_info(raw):
    """Info is a JSON string (or None). Return a dict, never raise."""
    if not raw:
        return {}
    try:
        val = json.loads(raw)
        return val if isinstance(val, dict) else {}
    except Exception:
        return {}


def _fmt_duration(millis):
    """Duration is stored in milliseconds. Render as m:ss."""
    try:
        seconds = int(millis) // 1000
    except (TypeError, ValueError):
        return None
    if seconds <= 0:
        return None
    return f"{seconds // 60}:{seconds % 60:02d}"


def _reaction_emoji(rid):
    """Map a reaction id to its emoji. Viber 29.5+ may store the emoji itself
    (any emoji, not just the 6 bar reactions); '' / '0' / None mean removed."""
    rid = "" if rid is None else str(rid).strip()
    if rid in REACTION_EMOJI:
        return REACTION_EMOJI[rid]
    if not rid or rid.isdigit():
        return None
    return rid


def describe(row):
    """Summarize one message row (a plain dict).

    Returns a dict:
      kind       : text | image | video | voice | file | link | sticker |
                   reaction | post | system | location | contact | call
      text       : one-line human summary (already includes filename/caption)
      caption    : optional text that accompanied a media item ('' if none)
      media_path : original on-disk path for media, or ''
      thumb_path : original thumbnail path, or ''
      url        : link URL for link messages, or ''
    """
    mtype = row.get("Type")
    body = (row.get("Body") or "").strip()
    info = parse_info(row.get("Info"))
    sticker = row.get("StickerID")
    payload = (row.get("PayloadPath") or "").strip()
    thumb = (row.get("ThumbnailPath") or "").strip()

    if mtype == CALL_MESSAGE_TYPE:
        return {"kind": "call", "text": call_text(call_details(row)), "caption": "",
                "media_path": "", "thumb_path": "", "url": ""}

    if sticker and str(sticker) not in ("0", ""):
        return {"kind": "sticker", "text": f"[Sticker #{sticker}]",
                "caption": body, "media_path": "", "thumb_path": thumb, "url": ""}

    if mtype == 9:
        url = (info.get("URL") or body).strip()
        title = (info.get("Title") or "").strip()
        summary = f"[Link] {url}"
        if title:
            summary += f" — {title}"
        return {"kind": "link", "text": summary, "caption": "",
                "media_path": "", "thumb_path": thumb, "url": url}

    loc = location(row)
    if loc is not None:
        text = "[Location]" + (f" {loc['address']}" if loc.get("address") else "")
        return {"kind": "location", "text": text, "caption": "",
                "media_path": "", "thumb_path": "", "url": ""}

    card = contact_card(row)
    if card is not None:
        who = " ".join(p for p in (card.get("name"), card.get("number")) if p)
        return {"kind": "contact", "text": f"[Contact card] {who}".rstrip(),
                "caption": "", "media_path": "", "thumb_path": "", "url": ""}

    if payload or mtype in MEDIA_KIND:
        kind = MEDIA_KIND.get(mtype, "file")
        # A voice note that was never downloaded has no path to recognise it by,
        # but still carries Info.audio_ptt.
        if kind == "file" and (is_voice(payload) or isinstance(info.get("audio_ptt"), dict)):
            kind = "voice"
        dur = _fmt_duration(row.get("Duration"))
        if kind == "voice":
            # The on-disk name is an opaque hash; show a clean voice tag instead.
            tag = "[Voice message" + (f" {dur}" if dur else "") + "]"
            if not payload:
                tag = "[Voice message] (missing on disk)"
        else:
            name = os.path.basename(payload) if payload else "(not downloaded)"
            label = {"image": "Image", "video": "Video", "file": "File"}[kind]
            tag = f"[{label}" + (f" {dur}" if dur else "") + f": {name}]"
            if not payload:
                tag += " (thumbnail only)" if thumb else " (missing on disk)"
        text = f"{tag} {body}".strip() if body else tag
        return {"kind": kind, "text": text, "caption": body,
                "media_path": payload, "thumb_path": thumb, "url": ""}

    # Type=0 rows carry a message token as "body" - they are 1:1 reaction /
    # receipt records, not real text. Render them as the reaction, not a number.
    one_on_one = info.get("1on1reactions")
    if isinstance(one_on_one, dict):
        rid = one_on_one.get("reaction") or one_on_one.get("reaction_v1")
        emoji = _reaction_emoji(rid)
        text = f"[reacted {emoji}]" if emoji else "[reaction removed]"
        return {"kind": "reaction", "text": text, "caption": "",
                "media_path": "", "thumb_path": "", "url": ""}
    if mtype == 0 and body.isdigit() and len(body) >= 16:
        return {"kind": "reaction", "text": "[reaction]", "caption": "",
                "media_path": "", "thumb_path": "", "url": ""}

    pin = info.get("pin")
    if isinstance(pin, dict):
        ptext = (pin.get("text") or "").strip()
        if pin.get("action") == "create":
            label = f'\U0001F4CC pinned a message: "{ptext[:60]}"' if ptext else "\U0001F4CC pinned a message"
        else:
            label = "\U0001F4CC unpinned a message"
        return {"kind": "system", "text": label, "caption": "",
                "media_path": "", "thumb_path": "", "url": ""}

    if body:
        return {"kind": "text", "text": body, "caption": "",
                "media_path": "", "thumb_path": "", "url": ""}

    subject = (row.get("Subject") or "").strip()
    if subject:
        return {"kind": "post", "text": subject, "caption": "",
                "media_path": "", "thumb_path": "", "url": ""}

    return {"kind": "system", "text": "[system message]", "caption": "",
            "media_path": "", "thumb_path": "", "url": ""}


def describe_event(row):
    """Summarize an Events row that has no Messages row (message columns NULL).

    Events.Type 1 is a call. The Events table carries no duration, direction
    or video flag for it, so only the kind is known. Same shape as describe().
    """
    if row.get("etype") == 1:
        return {"kind": "call", "text": "[Call]", "caption": "",
                "media_path": "", "thumb_path": "", "url": ""}
    return {"kind": "system", "text": "[system message]", "caption": "",
            "media_path": "", "thumb_path": "", "url": ""}


def _small_int(value):
    return value if isinstance(value, int) and not isinstance(value, bool) else None


def call_details(row):
    """What a call message (Type 80) establishes about the call, or None for any
    other row (including a call event without a Messages row).

    Returns a dict with only the established keys, in this order: incoming,
    video, missed, answeredElsewhere, durationMs (connected time; Viber stores
    it in seconds). An empty dict means a call with no established details.
    """
    if row.get("Type") != CALL_MESSAGE_TYPE:
        return None
    desktop = parse_info(row.get("Info")).get("desktop_info")
    desktop = desktop if isinstance(desktop, dict) else {}
    status = _small_int(desktop.get("call_status"))
    known = CALL_STATUS.get(status, {})
    out = {}
    if known.get("incoming"):
        out["incoming"] = True
    video = CALL_VIDEO.get(_small_int(desktop.get("call_type")))
    if video is not None:
        out["video"] = video
    for key in ("missed", "answeredElsewhere"):
        if known.get(key):
            out[key] = True
    if status == CALL_STATUS_CONNECTED:
        try:
            seconds = int(row.get("Duration") or 0)
        except (TypeError, ValueError):
            seconds = 0
        if seconds > 0:
            out["durationMs"] = seconds * 1000
    return out


def call_text(details):
    """One-line summary of a call for the log / HTML views, from call_details()."""
    details = details or {}
    video = details.get("video")
    parts = ["Video call" if video else "Audio call" if video is False else "Call"]
    if details.get("incoming"):
        parts.append("incoming")
    if details.get("missed"):
        parts.append("missed")
    if details.get("answeredElsewhere"):
        parts.append("answered on another device")
    dur = _fmt_duration(details.get("durationMs"))
    if dur:
        parts.append(dur)
    return "[" + ", ".join(parts) + "]"


def media_duration_ms(row):
    """Duration of a video / voice note in milliseconds, or None.

    Videos use Messages.Duration; voice notes leave it at 0 and keep the
    length (also ms) in Info.audio_ptt.duration.
    """
    try:
        dur = int(row.get("Duration") or 0)
    except (TypeError, ValueError):
        dur = 0
    if dur <= 0:
        ptt = parse_info(row.get("Info")).get("audio_ptt")
        try:
            dur = int(ptt.get("duration") or 0) if isinstance(ptt, dict) else 0
        except (TypeError, ValueError):
            dur = 0
    return dur if dur > 0 else None


def file_name(row):
    """Original file name of a media/file message ('' when unknown).

    Prefers Info.fileInfo.FileName; falls back to the last segment of the
    stored path (Viber paths are Windows paths, so split on both separators).
    """
    info = parse_info(row.get("Info"))
    file_info = info.get("fileInfo")
    if isinstance(file_info, dict) and file_info.get("FileName"):
        return str(file_info["FileName"]).strip()
    payload = (row.get("PayloadPath") or "").strip()
    return payload.replace("\\", "/").rsplit("/", 1)[-1] if payload else ""


def reaction_record(row):
    """Details of a reaction record (a row describe() classes as kind "reaction").

    Returns {"reaction": "<id>"} for a reaction, {"removed": True} when the
    reaction was taken back, and {} when the row does not say (an old-style
    record that is only a message token).
    """
    one_on_one = parse_info(row.get("Info")).get("1on1reactions")
    if not isinstance(one_on_one, dict):
        return {}
    rid = one_on_one.get("reaction") or one_on_one.get("reaction_v1")
    return {"reaction": str(rid)} if rid else {"removed": True}


def edit_history_token(row):
    """Token of the edited message when this row is a technical edit-history
    record, else None.

    Such records have Messages.ClientFlag bit 256 set and carry Info.edit.token
    (visible edited messages carry Info.edit.editedWithToken instead). The token
    is the Events.Token of the message that was edited - the record itself when
    that message has no row of its own.
    """
    try:
        flag = int(row.get("ClientFlag") or 0)
    except (TypeError, ValueError):
        return None
    if not flag & EDIT_HISTORY_FLAG:
        return None
    edit = parse_info(row.get("Info")).get("edit")
    token = edit.get("token") if isinstance(edit, dict) else None
    return token if isinstance(token, int) and not isinstance(token, bool) and token > 0 else None


def forwarded(row):
    """True when the message was forwarded (Info.generalFwdInfo)."""
    return isinstance(parse_info(row.get("Info")).get("generalFwdInfo"), dict)


def location(row):
    """Location of a location message, or None for any other message.

    Returns a dict with optional keys lat / lon (degrees) and address. The
    coordinates live in the Events columns (joined in by Model.events as
    lat / lon, degrees * 1e7), the address in Info.locationInfo.
    """
    loc_info = parse_info(row.get("Info")).get("locationInfo")
    if row.get("Type") != 5 and not isinstance(loc_info, dict):
        return None
    out = {}
    try:
        lat = float(row.get("lat")) / LOCATION_SCALE
        lon = float(row.get("lon")) / LOCATION_SCALE
    except (TypeError, ValueError):
        lat = lon = 0.0
    if (lat or lon) and abs(lat) <= 90 and abs(lon) <= 180:
        out["lat"], out["lon"] = round(lat, 7), round(lon, 7)
    address = (loc_info.get("address") or "").strip() if isinstance(loc_info, dict) else ""
    if address:
        out["address"] = address
    return out


def contact_card(row):
    """Shared contact of a contact-card message (Type 10), or None.

    Returns a dict with optional keys name and number (PhoneNumber, else
    ViberNumber).
    """
    if row.get("Type") != 10:
        return None
    info = parse_info(row.get("Info"))
    name = (info.get("Name") or "").strip()
    number = (info.get("PhoneNumber") or info.get("ViberNumber") or "").strip()
    out = {}
    if name:
        out["name"] = name
    if number:
        out["number"] = number
    return out


def context(row):
    """Reply/quote and edit context for a message.

    Returns {"reply_to": <quoted text or ''>, "reply_token": <int or None>,
    "edited": <bool>}. reply_token is Info.quote.token, which equals the
    Events.Token of the quoted event (build_json maps it to an EventID).
    """
    info = parse_info(row.get("Info"))
    quote = info.get("quote")
    reply_to = ""
    reply_token = None
    if isinstance(quote, dict):
        reply_to = (quote.get("text") or "").strip()
        token = quote.get("token")
        if isinstance(token, int) and not isinstance(token, bool) and token > 0:
            reply_token = token
    return {"reply_to": reply_to, "reply_token": reply_token,
            "edited": "edit" in info}


def reactions(row):
    """Aggregate reactions/likes on a message.

    Returns (summary_str, detail_dict). summary_str is '' when there are none.
    """
    others = Counter()
    for col in ("MembersReactions", "AdminsReactions"):
        raw = row.get(col)
        if not raw:
            continue
        try:
            for rid, cnt in json.loads(raw).items():
                others[str(rid)] += int(cnt)
        except Exception:
            pass

    parts = []
    if others:
        parts.append(" ".join(
            f"{_reaction_emoji(rid) or '#' + rid}×{cnt}"
            for rid, cnt in sorted(others.items(), key=lambda kv: -kv[1])))

    self_reaction = (row.get("SelfReaction") or "").strip()
    self_like = ""
    if self_reaction:
        parts.append(f"you:{self_reaction}")
    elif row.get("PGIsLiked"):
        self_like = REACTION_EMOJI.get(str(row.get("PGIsLiked")), REACTION_EMOJI["1"])
        parts.append(f"you:{self_like}")

    like_count = row.get("PGLikeCount") or 0
    if not others and like_count:
        parts.append(f"{REACTION_EMOJI['1']}×{like_count}")

    summary = "  ".join(p for p in parts if p)
    detail = {"others": dict(others), "self": self_reaction,
              "self_like": self_like, "like_count": like_count}
    return summary, detail
