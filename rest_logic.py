"""Standalone rests (temporary leave) logic for RestBot."""

from __future__ import annotations

import copy
import html
import re
import time
from datetime import datetime, timedelta, timezone

import config
from core import database as db_core
from ui_style import stylize

MONTHS = {
    "января": 1, "январь": 1,
    "февраля": 2, "февраль": 2,
    "марта": 3, "март": 3,
    "апреля": 4, "апрель": 4,
    "мая": 5, "май": 5,
    "июня": 6, "июнь": 6,
    "июля": 7, "июль": 7,
    "августа": 8, "август": 8,
    "сентября": 9, "сентябрь": 9,
    "октября": 10, "октябрь": 10,
    "ноября": 11, "ноябрь": 11,
    "декабря": 12, "декабрь": 12,
}

DURATION_PATTERN = (
    r"(?:\b(?:до\s+)?\d+\s*(?:дней|дня|день|д|часов|часа|час|ч|минут|мин|м)\b|"
    r"\b(?:до\s+)?\d{1,2}[\.\/]\d{1,2}(?:[\.\/]\d{2,4})?|"
    r"\b(?:до\s+)?\d{1,2}\s+(?:января|февраля|марта|апреля|мая|июня|июля|августа|сентября|октября|ноября|декабря|"
    r"январь|февраль|март|апрель|май|июнь|июль|август|сентябрь|октябрь|ноябрь|декабрь)|"
    r"на\s+неопредел[её]нный\s+срок|неопредел[её]нный\s+срок|бессрочно|без\s+срока|навсегда)"
)

INDEFINITE_MARKERS = (
    "на неопределённый срок",
    "на неопределенный срок",
    "неопределённый срок",
    "неопределенный срок",
    "бессрочно",
    "без срока",
    "навсегда",
)

TZ_LABELS = {
    0: "UTC+0",
    1: "UTC+1",
    2: "UTC+2 (Киев)",
    3: "UTC+3 (МСК)",
    4: "UTC+4",
    5: "UTC+5",
    6: "UTC+6",
    7: "UTC+7",
}

DEFAULT_CHAT_SETTINGS = {
    "max_days": None,
    "min_days": None,
    "remind_minutes": 60,
    "tz_offset_hours": 3,
    "digest_enabled": False,
    "digest_hour": 9,
    "last_digest_date": "",
    "self_requests_enabled": True,
    "request_cooldown_days": 0,
    "allow_indefinite_requests": False,
    "require_reason": False,
    "max_active_rests": None,
    "self_return_enabled": True,
    "notify_ping": True,
    "expire_notify": True,
    "show_issuer": True,
    "mention_notify": True,
    "mention_autodelete_sec": 60,
}

db: dict = {}


def default_data_factory() -> dict:
    return {
        "rests": {},
        "history": {},
        "settings": {},
        "users": {},
        "cooldowns": {},
        "bot_active": True,
    }


def normalize_loaded_data(data) -> dict:
    base = default_data_factory()
    if not isinstance(data, dict):
        return base
    for key in ("rests", "history", "settings", "users", "cooldowns"):
        val = data.get(key)
        base[key] = val if isinstance(val, dict) else {}
    base["bot_active"] = bool(data.get("bot_active", True))
    if isinstance(data.get("_meta"), dict):
        base["_meta"] = data["_meta"]
    return base


def init_db() -> dict:
    global db
    with db_core.db_lock:
        db = db_core.load_data(default_data_factory, normalize_loaded_data)
    return db


def mark_dirty() -> None:
    db_core.mark_dirty()


def save_db_now(force: bool = False) -> bool:
    with db_core.DB_SAVE_LOCK:
        with db_core.db_lock:
            if not force and not db_core.db_dirty:
                return True
            snapshot = copy.deepcopy(db)
            snapshot_version = db_core.db_version

        def _clear_if_version(ver):
            with db_core.db_lock:
                if db_core.db_version == ver:
                    db_core.db_dirty = False

        return db_core.save_snapshot(
            snapshot=snapshot,
            snapshot_version=snapshot_version,
            db_version_getter=lambda: db_core.db_version,
            db_dirty_setter=lambda v: setattr(db_core, "db_dirty", v),
            db_dirty_clear_if_version=_clear_if_version,
        )


def clean_tag(user_str: str | None) -> str:
    if not user_str:
        return "Пользователь"
    return str(user_str).strip().lstrip("@") or "Пользователь"


def format_user_name(user) -> str:
    if not user:
        return "Пользователь"
    first = getattr(user, "first_name", "") or ""
    last = getattr(user, "last_name", "") or ""
    username = getattr(user, "username", None)
    return f"{first} {last}".strip() or username or f"ID:{getattr(user, 'id', 0)}"


def _utf16_strip_span(text: str, offset: int, length: int) -> str:
    """Remove a Telegram entity span (measured in UTF-16 code units) from text."""
    if not text or length <= 0 or offset < 0:
        return text
    raw = text.encode("utf-16-le")
    start_b = min(len(raw), offset * 2)
    end_b = min(len(raw), (offset + length) * 2)
    return (raw[:start_b] + raw[end_b:]).decode("utf-16-le", errors="ignore")


def get_tracked_user(user_id: int | None) -> dict | None:
    if not user_id:
        return None
    with db_core.db_lock:
        rec = db.get("users", {}).get(str(int(user_id)))
        return dict(rec) if isinstance(rec, dict) else None


def make_link(user_name: str, user_id: int | None = None, ping: bool = True) -> str:
    tracked = get_tracked_user(user_id) if user_id else None
    stored_name = (tracked or {}).get("display_name")
    stored_username = (tracked or {}).get("username")
    name = clean_tag(stored_name or user_name)
    if ping and user_id:
        return f'<a href="tg://user?id={int(user_id)}">{html.escape(name)}</a>'
    if stored_username and stored_username.lower() != name.lower():
        return f"<b>{html.escape(name)}</b> (<code>@{html.escape(stored_username)}</code>)"
    return f"<b>{html.escape(name)}</b>"


def track_user(user) -> None:
    """Remember real Telegram user_id, username, display_name, and aliases; sync active rests."""
    if not user or not getattr(user, "id", None) or getattr(user, "is_bot", False):
        return
    uid = int(user.id)
    username = getattr(user, "username", None)
    display_name = format_user_name(user)

    with db_core.db_lock:
        users = db.setdefault("users", {})
        key = str(uid)
        existing = users.get(key) if isinstance(users.get(key), dict) else {}
        aliases = list(existing.get("aliases") or [])

        changed = False
        old_name = existing.get("display_name")
        old_user = existing.get("username")
        if old_name and old_name != display_name and old_name not in aliases:
            aliases.append(old_name)
            changed = True
        if old_user and old_user != username and old_user not in aliases:
            aliases.append(old_user)
            changed = True
        aliases = aliases[-6:]

        if old_name != display_name or old_user != username or not existing:
            users[key] = {
                "user_id": uid,
                "username": username,
                "display_name": display_name,
                "aliases": aliases,
            }
            changed = True

        # Sync active rest records: refresh name by user_id or bind unresolved @username rest
        uname_low = username.lower() if isinstance(username, str) and username else None
        for _chat_id, chat_rests in db.get("rests", {}).items():
            if not isinstance(chat_rests, dict):
                continue
            if key in chat_rests and isinstance(chat_rests[key], dict):
                if chat_rests[key].get("user_name") != display_name:
                    chat_rests[key]["user_name"] = display_name
                    changed = True
            elif uname_low:
                for r_key in list(chat_rests.keys()):
                    rec = chat_rests.get(r_key)
                    if not isinstance(rec, dict) or rec.get("user_id"):
                        continue
                    rec_clean = clean_tag(rec.get("user_name", r_key)).lower()
                    if rec_clean == uname_low or clean_tag(r_key).lower() == uname_low:
                        rec["user_id"] = uid
                        rec["user_name"] = display_name
                        chat_rests[key] = rec
                        if r_key != key:
                            del chat_rests[r_key]
                        changed = True
                        break

        if changed:
            mark_dirty()


def extract_entity_target(message) -> tuple[int | None, str | None, str]:
    """Extract first text_mention or tg:// text_link from message.entities -> (uid, real_name, text_without_span)."""
    text = getattr(message, "text", None) or ""
    entities = getattr(message, "entities", None) or []
    for ent in entities:
        etype = getattr(ent, "type", "")
        offset = int(getattr(ent, "offset", 0) or 0)
        length = int(getattr(ent, "length", 0) or 0)
        if etype == "text_mention":
            u = getattr(ent, "user", None)
            if u and getattr(u, "id", None):
                track_user(u)
                stripped = _utf16_strip_span(text, offset, length)
                return int(u.id), format_user_name(u), stripped
        elif etype == "text_link":
            url = getattr(ent, "url", "") or ""
            m_tg = re.search(r"tg://(?:openmessage\?user_id=|user\?id=)(\d+)", url)
            if m_tg:
                uid = int(m_tg.group(1))
                _, resolved_name = resolve_user_from_string(str(uid))
                stripped = _utf16_strip_span(text, offset, length)
                return uid, (resolved_name or f"ID:{uid}"), stripped
    return None, None, text


def extract_mentioned_users(message) -> list[tuple[int | None, str]]:
    """Collect all mentioned users (reply, text_mention, text_link, @username, tg:// link)."""
    candidates: list[tuple[int | None, str]] = []
    sender_id = getattr(getattr(message, "from_user", None), "id", None)

    reply = getattr(message, "reply_to_message", None)
    if reply and getattr(reply, "from_user", None) and not getattr(reply.from_user, "is_bot", False):
        ru = reply.from_user
        track_user(ru)
        if ru.id != sender_id:
            candidates.append((ru.id, format_user_name(ru)))

    for ent in getattr(message, "entities", None) or []:
        etype = getattr(ent, "type", "")
        if etype == "text_mention":
            u = getattr(ent, "user", None)
            if u and getattr(u, "id", None) and not getattr(u, "is_bot", False):
                track_user(u)
                if u.id != sender_id:
                    candidates.append((int(u.id), format_user_name(u)))
        elif etype == "text_link":
            url = getattr(ent, "url", "") or ""
            m_tg = re.search(r"tg://(?:openmessage\?user_id=|user\?id=)(\d+)", url)
            if m_tg:
                uid = int(m_tg.group(1))
                if uid != sender_id:
                    _, uname = resolve_user_from_string(str(uid))
                    candidates.append((uid, uname))

    text = getattr(message, "text", None) or getattr(message, "caption", None) or ""
    for tag in re.findall(r"@([a-zA-Z0-9_]{3,32})", text):
        uid, uname = resolve_user_from_string(tag)
        if uid != sender_id:
            candidates.append((uid, uname or tag))

    for m_id in re.findall(r"tg://(?:openmessage\?user_id=|user\?id=)(\d+)", text):
        uid = int(m_id)
        if uid != sender_id:
            _, uname = resolve_user_from_string(str(uid))
            candidates.append((uid, uname))

    return candidates


def resolve_user_from_string(query: str) -> tuple[int | None, str]:
    clean_q = (query or "").replace("@", "").strip().lower()
    if not clean_q:
        return None, ""

    with db_core.db_lock:
        user_items = list(db.get("users", {}).items())

    # 1. Exact current @username
    for _key, value in user_items:
        if not isinstance(value, dict):
            continue
        username = value.get("username")
        if isinstance(username, str) and username.lower() == clean_q and value.get("user_id"):
            return int(value["user_id"]), value.get("display_name") or query.replace("@", "").strip()

    # 2. Exact numeric user_id
    for _key, value in user_items:
        if not isinstance(value, dict):
            continue
        uid = value.get("user_id")
        if uid and str(uid) == clean_q:
            return int(uid), value.get("display_name") or f"ID:{uid}"

    # 3. Exact display_name
    display_matches = []
    for _key, value in user_items:
        if not isinstance(value, dict):
            continue
        display_name = str(value.get("display_name", "") or "").lower()
        if display_name == clean_q or clean_tag(display_name).lower() == clean_q:
            display_matches.append((value.get("user_id"), value.get("display_name")))
    if len(display_matches) == 1:
        uid, dname = display_matches[0]
        return (int(uid) if uid else None), (dname or query.replace("@", "").strip())

    # 4. Exact previous alias (old username or old display_name)
    alias_matches = []
    for _key, value in user_items:
        if not isinstance(value, dict):
            continue
        aliases = [str(a).lower().lstrip("@") for a in (value.get("aliases") or []) if a]
        if clean_q in aliases:
            alias_matches.append((value.get("user_id"), value.get("display_name")))
    if len(alias_matches) == 1:
        uid, dname = alias_matches[0]
        return (int(uid) if uid else None), (dname or query.replace("@", "").strip())

    # 5. Unique first-name / prefix match (min 2 chars)
    if len(clean_q) >= 2:
        prefix_matches = []
        for _key, value in user_items:
            if not isinstance(value, dict):
                continue
            dname_raw = str(value.get("display_name", "") or "")
            dname_low = dname_raw.lower()
            first_word = dname_low.split()[0] if dname_low.split() else ""
            if first_word == clean_q or dname_low.startswith(clean_q):
                prefix_matches.append((value.get("user_id"), dname_raw))
        if len(prefix_matches) == 1:
            uid, dname = prefix_matches[0]
            return (int(uid) if uid else None), (dname or query.replace("@", "").strip())

    if clean_q.isdigit() and len(clean_q) >= 5:
        return int(clean_q), f"ID:{clean_q}"

    return None, query.replace("@", "").strip()


def get_chat_settings(chat_id: int | str) -> dict:
    str_chat = str(chat_id)
    with db_core.db_lock:
        settings = db.setdefault("settings", {})
        sett = settings.get(str_chat)
        if not isinstance(sett, dict):
            sett = dict(DEFAULT_CHAT_SETTINGS)
            settings[str_chat] = sett
            mark_dirty()
        else:
            changed = False
            for k, v in DEFAULT_CHAT_SETTINGS.items():
                if k not in sett:
                    sett[k] = v
                    changed = True
            if changed:
                mark_dirty()
        return sett


def reset_chat_settings(chat_id: int | str) -> dict:
    str_chat = str(chat_id)
    with db_core.db_lock:
        fresh = dict(DEFAULT_CHAT_SETTINGS)
        db.setdefault("settings", {})[str_chat] = fresh
        mark_dirty()
        return fresh


def get_chat_tz(chat_id=None) -> timezone:
    if chat_id is None:
        return config.MSK_TZ
    offset = int(get_chat_settings(chat_id).get("tz_offset_hours", 3) or 0)
    return timezone(timedelta(hours=offset))


def now_in_chat(chat_id=None) -> datetime:
    return datetime.now(get_chat_tz(chat_id))


def tz_label(offset_hours: int) -> str:
    return TZ_LABELS.get(int(offset_hours), f"UTC{int(offset_hours):+d}")


def check_user_rest(chat_rests: dict, user_id=None, user_name=None, username=None):
    if not chat_rests:
        return False, None, None

    u_id_str = str(user_id) if user_id else None
    name_candidates = []
    if user_name:
        name_candidates.append(user_name.strip().lower())
    if username:
        name_candidates.append(username.strip().lstrip("@").lower())

    for r_key, r_info in list(chat_rests.items()):
        rec_uid = str(r_info.get("user_id", "")) if r_info.get("user_id") else None
        rec_name = r_info.get("user_name", r_key).strip().lower()

        if u_id_str and (rec_uid == u_id_str or r_key == u_id_str):
            return True, r_info, r_key

        for cand in name_candidates:
            if rec_name == cand or r_key.lower() == cand:
                return True, r_info, r_key
            if clean_tag(rec_name).lower() == clean_tag(cand).lower():
                return True, r_info, r_key

    return False, None, None


def sort_rests_items(chat_rests: dict) -> list[tuple[str, dict]]:
    """Sort active rests by soonest end_time first; indefinite rests last."""
    def _sort_key(item):
        r_key, info = item
        end_time = info.get("end_time")
        if end_time is None:
            return (1, float("inf"), str(info.get("user_name", r_key)).lower())
        return (0, float(end_time), str(info.get("user_name", r_key)).lower())

    return sorted(chat_rests.items(), key=_sort_key)


def format_end_date(end_time: float | None, chat_id=None) -> str:
    if end_time is None:
        return "♾ бессрочно"
    return "до " + datetime.fromtimestamp(end_time, tz=get_chat_tz(chat_id)).strftime("%d.%m %H:%M")


def format_remaining(end_time: float | None, now_ts: float | None = None, chat_id=None) -> str:
    """Format remaining rest duration and end date in chat timezone."""
    if end_time is None:
        return "♾ бессрочно"
    now_ts = time.time() if now_ts is None else now_ts
    remaining = max(0, int(end_time - now_ts))
    end_dt = datetime.fromtimestamp(end_time, tz=get_chat_tz(chat_id)).strftime("%d.%m %H:%M")

    days, rem = divmod(remaining, 86400)
    hours, rem = divmod(rem, 3600)
    minutes = max(1, rem // 60) if (days == 0 and hours == 0 and remaining > 0) else (rem // 60)

    parts = []
    if days:
        parts.append(f"{days} д.")
    if hours:
        parts.append(f"{hours} ч.")
    if not days and minutes:
        parts.append(f"{minutes} мин.")
    if not parts:
        parts.append("меньше минуты")
    return f"осталось {' '.join(parts)} (до {end_dt})"


def format_duration_short(seconds: float) -> str:
    sec = max(0, int(seconds))
    days, rem = divmod(sec, 86400)
    hours, rem = divmod(rem, 3600)
    minutes = max(1, rem // 60) if (days == 0 and hours == 0 and sec > 0) else (rem // 60)
    parts = []
    if days:
        parts.append(f"{days} д.")
    if hours:
        parts.append(f"{hours} ч.")
    if not days and minutes:
        parts.append(f"{minutes} мин.")
    return " ".join(parts) or "меньше минуты"


def days_label(days: int) -> str:
    if days % 10 == 1 and days % 100 != 11:
        return f"{days} день"
    if days % 10 in (2, 3, 4) and days % 100 not in (12, 13, 14):
        return f"{days} дня"
    return f"{days} дней"


def _split_duration_and_reason(text_body: str) -> tuple[str | None, str, bool]:
    if "|" in text_body:
        parts = [p.strip() for p in text_body.split("|") if p.strip()]
        first = parts[0] if parts else ""
        d_match = re.search(DURATION_PATTERN, first, re.IGNORECASE)
        if d_match:
            reason = " | ".join(parts[1:]) if len(parts) > 1 else "Не указана"
            return first, reason, True
        reason = " | ".join(parts) if parts else "Не указана"
        return None, reason, False

    d_match = re.search(DURATION_PATTERN, text_body, re.IGNORECASE)
    if d_match:
        duration = d_match.group(0)
        reason = text_body.replace(duration, "", 1).strip() or "Не указана"
        return duration, reason, True

    return None, text_body or "Не указана", False


def parse_rest_command(message, prefix_pattern: str = r"^\+рест\s*"):
    """Parse rest command -> (target_name, target_id, duration_or_none, reason, has_explicit_duration)."""
    text = message.text.strip() if getattr(message, "text", None) else ""
    body = re.sub(prefix_pattern, "", text, flags=re.IGNORECASE).strip()

    if getattr(message, "reply_to_message", None) and message.reply_to_message.from_user:
        u = message.reply_to_message.from_user
        track_user(u)
        target_name = format_user_name(u)
        duration, reason, has_dur = _split_duration_and_reason(body)
        return target_name, u.id, duration, reason, has_dur

    ent_uid, ent_name, stripped_text = extract_entity_target(message)
    if ent_uid is not None:
        clean_body = re.sub(prefix_pattern, "", stripped_text.strip(), flags=re.IGNORECASE).strip()
        duration, reason, has_dur = _split_duration_and_reason(clean_body)
        return ent_name or f"ID:{ent_uid}", ent_uid, duration, reason, has_dur

    m_tg = re.search(r"tg://(?:openmessage\?user_id=|user\?id=)(\d+)", body)
    if m_tg:
        target_id = int(m_tg.group(1))
        _, target_name = resolve_user_from_string(str(target_id))
        clean_body = body.replace(m_tg.group(0), "", 1).strip()
        duration, reason, has_dur = _split_duration_and_reason(clean_body)
        return target_name or f"ID:{target_id}", target_id, duration, reason, has_dur

    m_tag = re.search(r"@([a-zA-Z0-9_]{3,32})", body)
    if m_tag:
        raw_tag = m_tag.group(1)
        uid, uname = resolve_user_from_string(raw_tag)
        target_name = uname or raw_tag
        clean_body = body.replace(m_tag.group(0), "", 1).strip()
        duration, reason, has_dur = _split_duration_and_reason(clean_body)
        return target_name, uid, duration, reason, has_dur

    if "|" in body:
        parts = [p.strip() for p in body.split("|") if p.strip()]
        if len(parts) >= 3:
            if re.search(DURATION_PATTERN, parts[0], re.IGNORECASE):
                target_raw, duration, reason = parts[-1], parts[0], " | ".join(parts[1:-1])
            else:
                target_raw, duration, reason = parts[0], parts[1], " | ".join(parts[2:])
            uid, uname = resolve_user_from_string(target_raw)
            return uname or target_raw, uid, duration, reason, True
        if len(parts) == 2:
            d0 = re.search(DURATION_PATTERN, parts[0], re.IGNORECASE)
            if d0:
                duration = d0.group(0)
                target_raw = parts[0].replace(duration, "", 1).strip()
                reason = parts[1]
                if not target_raw:
                    target_raw = parts[1]
                    reason = "Не указана"
                uid, uname = resolve_user_from_string(target_raw)
                return uname or target_raw, uid, duration, reason, True
            target_raw = parts[0]
            d1 = re.search(DURATION_PATTERN, parts[1], re.IGNORECASE)
            if d1:
                duration = d1.group(0)
                reason = parts[1].replace(duration, "", 1).strip() or "Не указана"
                uid, uname = resolve_user_from_string(target_raw)
                return uname or target_raw, uid, duration, reason, True
            uid, uname = resolve_user_from_string(target_raw)
            return uname or target_raw, uid, None, parts[1] or "Не указана", False

    d_match = re.search(DURATION_PATTERN, body, re.IGNORECASE)
    if d_match:
        duration = d_match.group(0)
        target_raw = body.replace(duration, "", 1).strip()
        uid, uname = resolve_user_from_string(target_raw)
        return uname or target_raw, uid, duration, "Не указана", True

    uid, uname = resolve_user_from_string(body)
    return uname or body, uid, None, "Не указана", False


def parse_self_rest_request(message):
    """Parse self-request -> (duration_or_none, reason, has_explicit_duration)."""
    text = message.text.strip() if getattr(message, "text", None) else ""
    body = re.sub(
        r"^(?:хочу\s+в\s+рест|прошу\s+рест|запрос\s+реста)\s*",
        "",
        text,
        flags=re.IGNORECASE,
    ).strip()
    return _split_duration_and_reason(body)


def parse_reason_update_command(message):
    """Parse 'рест причина @user новая причина' or reply 'рест причина новая причина'."""
    text = message.text.strip() if getattr(message, "text", None) else ""
    body = re.sub(r"^рест\s+причина\s*", "", text, flags=re.IGNORECASE).strip()

    if getattr(message, "reply_to_message", None) and message.reply_to_message.from_user:
        u = message.reply_to_message.from_user
        track_user(u)
        return format_user_name(u), u.id, body

    ent_uid, ent_name, stripped_text = extract_entity_target(message)
    if ent_uid is not None:
        new_reason = re.sub(r"^рест\s+причина\s*", "", stripped_text.strip(), flags=re.IGNORECASE).strip().lstrip("|").strip()
        return ent_name or f"ID:{ent_uid}", ent_uid, new_reason

    m_tg = re.search(r"tg://(?:openmessage\?user_id=|user\?id=)(\d+)", body)
    if m_tg:
        target_id = int(m_tg.group(1))
        _, target_name = resolve_user_from_string(str(target_id))
        new_reason = body.replace(m_tg.group(0), "", 1).strip().lstrip("|").strip()
        return target_name or f"ID:{target_id}", target_id, new_reason

    m_tag = re.search(r"@([a-zA-Z0-9_]{3,32})", body)
    if m_tag:
        raw_tag = m_tag.group(1)
        uid, uname = resolve_user_from_string(raw_tag)
        new_reason = body.replace(m_tag.group(0), "", 1).strip().lstrip("|").strip()
        return uname or raw_tag, uid, new_reason

    if "|" in body:
        parts = [p.strip() for p in body.split("|", 1)]
        uid, uname = resolve_user_from_string(parts[0])
        return uname or parts[0], uid, (parts[1] if len(parts) > 1 else "")

    tokens = body.split(None, 1)
    if len(tokens) == 2:
        uid, uname = resolve_user_from_string(tokens[0])
        return uname or tokens[0], uid, tokens[1].strip()
    return None, None, ""


def parse_duration_to_seconds(duration_str: str, chat_id=None):
    duration_str = (duration_str or "").lower().strip()
    duration_str = re.sub(r"^до\s+", "", duration_str)

    if any(marker in duration_str for marker in INDEFINITE_MARKERS):
        return None

    match_rel = re.search(r"(\d+)\s*(дней|дня|день|д|часов|часа|час|ч|минут|мин|м)\b", duration_str)
    if match_rel:
        val = int(match_rel.group(1))
        unit = match_rel.group(2)
        if unit in ("д", "день", "дня", "дней"):
            sec = val * 86400
        elif unit in ("ч", "час", "часа", "часов"):
            sec = val * 3600
        elif unit in ("м", "мин", "минут"):
            sec = val * 60
        else:
            sec = 0

        if chat_id is not None:
            sett = get_chat_settings(chat_id)
            min_days = sett.get("min_days")
            if min_days is not None:
                min_sec = int(min_days) * 86400
                if sec < min_sec:
                    sec = min_sec
            max_days = sett.get("max_days")
            if max_days is not None:
                max_sec = int(max_days) * 86400
                if sec > max_sec:
                    sec = max_sec
        return sec

    chat_tz = get_chat_tz(chat_id)
    now = datetime.now(chat_tz)

    match_date = re.search(r"(\d{1,2})[\.\/](\d{1,2})(?:[\.\/](\d{2,4}))?", duration_str)
    if match_date:
        day = int(match_date.group(1))
        month = int(match_date.group(2))
        year = int(match_date.group(3)) if match_date.group(3) else now.year
        if year < 100:
            year += 2000
        try:
            target_dt = datetime(year, month, day, 23, 59, 59, tzinfo=chat_tz)
            if target_dt < now and not match_date.group(3):
                target_dt = datetime(year + 1, month, day, 23, 59, 59, tzinfo=chat_tz)
            diff = (target_dt - now).total_seconds()
            if diff <= 0 and match_date.group(3):
                return -1
            return max(diff, 0)
        except ValueError:
            pass

    match_words = re.search(r"(\d{1,2})\s+([а-яё]+)", duration_str)
    if match_words:
        day = int(match_words.group(1))
        month_str = match_words.group(2)
        if month_str in MONTHS:
            month = MONTHS[month_str]
            year = now.year
            try:
                target_dt = datetime(year, month, day, 23, 59, 59, tzinfo=chat_tz)
                if target_dt < now:
                    target_dt = datetime(year + 1, month, day, 23, 59, 59, tzinfo=chat_tz)
                diff = (target_dt - now).total_seconds()
                return max(diff, 0)
            except ValueError:
                pass

    return 259200  # 3 дня по умолчанию


def check_request_cooldown(chat_id, user_id, now_ts: float | None = None) -> tuple[bool, float]:
    """Return (allowed, remaining_seconds) based on chat request_cooldown_days."""
    sett = get_chat_settings(chat_id)
    cd_days = int(sett.get("request_cooldown_days", 0) or 0)
    if cd_days <= 0 or not user_id:
        return True, 0.0
    now_ts = time.time() if now_ts is None else now_ts
    with db_core.db_lock:
        last_ts = db.get("cooldowns", {}).get(str(chat_id), {}).get(str(user_id), 0.0)
    elapsed = now_ts - float(last_ts or 0.0)
    required = cd_days * 86400
    if elapsed < required:
        return False, required - elapsed
    return True, 0.0


def add_to_history(
    chat_str: str,
    user: str,
    duration_text: str,
    reason: str,
    user_id=None,
    action_type="Выдан рест",
    by_admin: str | None = None,
):
    with db_core.db_lock:
        history = db.setdefault("history", {})
        chat_hist = history.setdefault(chat_str, {})
        clean_user = clean_tag(user)
        entries = chat_hist.setdefault(clean_user, [])
        entry = {
            "date": now_in_chat(chat_str).strftime("%Y-%m-%d %H:%M"),
            "action": action_type,
            "duration": duration_text,
            "reason": reason,
            "user_id": user_id,
        }
        if by_admin:
            entry["by"] = clean_tag(by_admin)
        entries.append(entry)
        mark_dirty()


def get_user_history(chat_id, user_name: str, user_id=None) -> list[dict]:
    """Retrieve all history entries for a user in this chat (matching by name or user_id)."""
    str_chat = str(chat_id)
    clean_u = clean_tag(user_name)
    with db_core.db_lock:
        chat_hist = db.get("history", {}).get(str_chat, {})
        direct = chat_hist.get(clean_u)
        if direct:
            return list(direct)
        if user_id is not None:
            for _uname, entries in chat_hist.items():
                if any(e.get("user_id") == user_id for e in entries):
                    return list(entries)
    return []


def apply_rest(
    chat_id,
    user_name: str,
    duration_text: str,
    reason: str = "Не указана",
    target_user_id=None,
    issued_by: str | None = None,
):
    """Apply rest and return (ok, display_duration, end_time)."""
    str_chat = str(chat_id)
    clean_user = clean_tag(user_name)
    seconds = parse_duration_to_seconds(duration_text, chat_id)
    if seconds == -1:
        return False, None, None

    is_indefinite = any(marker in duration_text.lower() for marker in INDEFINITE_MARKERS)
    end_time = (time.time() + seconds) if seconds is not None else None
    display_duration = "на неопределённый срок" if is_indefinite else duration_text
    rest_key = str(target_user_id) if target_user_id else clean_user
    issuer_clean = clean_tag(issued_by) if issued_by else None

    with db_core.db_lock:
        rests = db.setdefault("rests", {})
        chat_rests = rests.setdefault(str_chat, {})
        record = {
            "duration": display_duration,
            "reason": reason,
            "end_time": end_time,
            "user_id": target_user_id,
            "user_name": clean_user,
        }
        if issuer_clean:
            record["issued_by"] = issuer_clean
        chat_rests[rest_key] = record
        add_to_history(
            str_chat,
            clean_user,
            display_duration,
            reason,
            target_user_id,
            "Выдан рест",
            by_admin=issuer_clean,
        )
        if target_user_id:
            db.setdefault("cooldowns", {}).setdefault(str_chat, {})[str(target_user_id)] = time.time()
        mark_dirty()

    return True, display_duration, end_time


def update_rest_reason(chat_id, new_reason: str, user_id=None, user_name=None, by_admin: str | None = None):
    """Update reason of an active rest without resetting its end_time."""
    str_chat = str(chat_id)
    clean_reason = (new_reason or "").strip() or "Не указана"
    with db_core.db_lock:
        chat_rests = db.get("rests", {}).get(str_chat, {})
        in_rest, rest_info, found_key = check_user_rest(chat_rests, user_id=user_id, user_name=user_name)
        if not in_rest or not found_key:
            return False, None, None
        rest_info["reason"] = clean_reason
        display_name = rest_info.get("user_name", user_name or found_key)
        resolved_uid = user_id or rest_info.get("user_id")
        add_to_history(
            str_chat,
            display_name,
            rest_info.get("duration", "—"),
            clean_reason,
            resolved_uid,
            "Изменена причина",
            by_admin=by_admin,
        )
        mark_dirty()
    return True, display_name, resolved_uid


def extend_rest(chat_id, add_days: int, user_id=None, user_name=None, by_admin: str | None = None):
    """Extend an active timed rest by add_days (respecting max_days)."""
    str_chat = str(chat_id)
    with db_core.db_lock:
        chat_rests = db.get("rests", {}).get(str_chat, {})
        in_rest, rest_info, found_key = check_user_rest(chat_rests, user_id=user_id, user_name=user_name)
        if not in_rest or not found_key:
            return False, None, "not_found"
        if rest_info.get("end_time") is None:
            return False, rest_info, "indefinite"

        now_ts = time.time()
        base_ts = max(now_ts, float(rest_info["end_time"]))
        new_end = base_ts + add_days * 86400

        max_days = get_chat_settings(chat_id).get("max_days")
        if max_days is not None:
            cap_end = now_ts + int(max_days) * 86400
            if new_end > cap_end:
                new_end = cap_end

        rest_info["end_time"] = new_end
        rest_info["duration"] = f"+{days_label(add_days)} (продлён)"
        display_name = rest_info.get("user_name", user_name or found_key)
        resolved_uid = user_id or rest_info.get("user_id")
        add_to_history(
            str_chat,
            display_name,
            f"+{days_label(add_days)}",
            "Продление реста",
            resolved_uid,
            "Продлён рест",
            by_admin=by_admin,
        )
        mark_dirty()
    return True, rest_info, "ok"


def remove_rest(
    chat_id,
    user_id=None,
    user_name=None,
    reason="Досрочно администратором",
    action_type="Снят рест (вручную)",
    by_admin: str | None = None,
):
    str_chat = str(chat_id)
    with db_core.db_lock:
        chat_rests = db.get("rests", {}).get(str_chat, {})
        in_rest, rest_info, found_key = check_user_rest(chat_rests, user_id=user_id, user_name=user_name)
        if not in_rest or not found_key:
            return False, None, None
        display_name = rest_info.get("user_name", user_name or found_key)
        resolved_uid = user_id or rest_info.get("user_id")
        del chat_rests[found_key]
        add_to_history(
            str_chat,
            display_name,
            "Снят",
            reason,
            resolved_uid,
            action_type,
            by_admin=by_admin,
        )
        mark_dirty()
    return True, display_name, resolved_uid


def build_daily_digest_text(chat_id, rests_dict: dict, now_ts: float | None = None) -> str | None:
    if not rests_dict:
        return None
    now_ts = time.time() if now_ts is None else now_ts
    chat_tz = get_chat_tz(chat_id)
    today_date = datetime.fromtimestamp(now_ts, tz=chat_tz).date()

    ordered = sort_rests_items(rests_dict)
    items = []
    for r_key, info in ordered:
        u_name = info.get("user_name", r_key)
        u_id = info.get("user_id")
        end_time = info.get("end_time")
        rem = format_remaining(end_time, now_ts=now_ts, chat_id=chat_id)
        badge = ""
        if end_time is not None:
            end_date = datetime.fromtimestamp(end_time, tz=chat_tz).date()
            if end_date == today_date:
                badge = " 🔔 <i>заканчивается сегодня</i>"
        items.append(
            f"• {make_link(u_name, u_id, ping=False)} — {html.escape(rem)}{badge}\n"
            f"  📝 <i>{html.escape(str(info.get('reason', 'Не указана')))}</i>"
        )
    body = "\n\n".join(items)
    tag = "<blockquote expandable>" if len(ordered) > 5 else "<blockquote>"
    return stylize(f"☀️ <b>Утренняя сводка рестов ({len(ordered)})</b>\n{tag}{body}</blockquote>")


def rest_manager_worker(bot, stop_event, log_fn=None):
    notified_reminders = set()
    while not stop_event.is_set():
        stop_event.wait(10.0)
        if stop_event.is_set():
            break
        if not db.get("bot_active", True):
            continue

        expired_notifications = []
        reminder_notifications = []
        digest_messages = []

        try:
            now_ts = time.time()
            with db_core.db_lock:
                rests_map = db.get("rests", {})
                for str_chat_id, rests_dict in list(rests_map.items()):
                    chat_id = int(str_chat_id)
                    sett = get_chat_settings(chat_id)
                    remind_sec = int(sett.get("remind_minutes", 60) or 0) * 60

                    for r_key, info in list(rests_dict.items()):
                        end_time = info.get("end_time")
                        if not end_time:
                            continue

                        remaining = end_time - now_ts
                        target_user_id = info.get("user_id")
                        u_name = info.get("user_name", r_key)
                        remind_id = f"{str_chat_id}_{r_key}_{int(end_time)}"

                        if remaining <= 0:
                            del rests_dict[r_key]
                            add_to_history(
                                str_chat_id,
                                u_name,
                                "Истек",
                                "Снятие по таймеру",
                                target_user_id,
                                "Снят рест (авто)",
                            )
                            mark_dirty()
                            expired_notifications.append((chat_id, u_name, target_user_id, bool(sett.get("expire_notify", True)), bool(sett.get("notify_ping", True))))
                            continue

                        if remind_sec > 0 and 0 < remaining <= remind_sec and remind_id not in notified_reminders:
                            notified_reminders.add(remind_id)
                            mins = max(1, int(remind_sec / 60))
                            reminder_notifications.append((chat_id, u_name, target_user_id, mins, bool(sett.get("notify_ping", True))))

                    if sett.get("digest_enabled", False) and rests_dict:
                        chat_now = datetime.fromtimestamp(now_ts, tz=get_chat_tz(chat_id))
                        today_str = chat_now.strftime("%Y-%m-%d")
                        target_hour = int(sett.get("digest_hour", 9) or 9)
                        if chat_now.hour == target_hour and sett.get("last_digest_date") != today_str:
                            sett["last_digest_date"] = today_str
                            mark_dirty()
                            digest_text = build_daily_digest_text(chat_id, dict(rests_dict), now_ts=now_ts)
                            if digest_text:
                                digest_messages.append((chat_id, digest_text))
        except Exception as exc:
            print(f"[REST WORKER ERROR] {exc}")

        for chat_id, u_name, target_user_id, should_notify, should_ping in expired_notifications:
            u_link = make_link(u_name, target_user_id, ping=should_ping)
            if log_fn:
                log_fn("РЕСТ СНЯТ (АВТО)", f"Чат: <code>{chat_id}</code>\nПользователь: {u_link}")
            if should_notify:
                try:
                    bot.send_message(
                        chat_id,
                        stylize(f"⏰ <b>Время реста для {u_link} истекло!</b>\n<blockquote>Рест автоматически снят. 😺</blockquote>"),
                        parse_mode="HTML",
                    )
                except Exception:
                    pass

        for chat_id, u_name, target_user_id, mins, should_ping in reminder_notifications:
            u_link = make_link(u_name, target_user_id, ping=should_ping)
            try:
                bot.send_message(
                    chat_id,
                    stylize(f"🔔 <b>Напоминание</b>\n<blockquote>Рест у {u_link} закончится через <b>{mins} мин.</b> 😺</blockquote>"),
                    parse_mode="HTML",
                )
            except Exception:
                pass

        for chat_id, digest_text in digest_messages:
            try:
                bot.send_message(
                    chat_id,
                    digest_text,
                    parse_mode="HTML",
                    disable_notification=True,
                )
            except Exception:
                pass
