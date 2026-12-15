"""Standalone RestBot entry point and Telegram handlers (v7 — Extended Settings & Smart Controls)."""

from __future__ import annotations

from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import html
import logging
import math
import os
import re
import signal
import threading
import time
import uuid

import telebot
from telebot.types import InlineKeyboardButton, InlineKeyboardMarkup

import config
from core import database as db_core
import rest_logic
from rest_logic import (
    add_to_history,
    apply_rest,
    check_request_cooldown,
    check_user_rest,
    clean_tag,
    days_label,
    extend_rest,
    extract_entity_target,
    extract_mentioned_users,
    get_tracked_user,
    format_duration_short,
    format_end_date,
    format_remaining,
    format_user_name,
    get_chat_settings,
    get_user_history,
    init_db,
    make_link,
    mark_dirty,
    parse_reason_update_command,
    parse_rest_command,
    parse_self_rest_request,
    remove_rest,
    reset_chat_settings,
    resolve_user_from_string,
    rest_manager_worker,
    save_db_now,
    sort_rests_items,
    track_user,
    tz_label,
    update_rest_reason,
)
from ui_style import stylize

LOG = logging.getLogger("restbot")
BOT_STARTED_AT = time.time()

_PENDING_LOCK = threading.Lock()
_PENDING_REST_DRAFTS: dict[str, dict] = {}
_PENDING_SELF_DRAFTS: dict[str, dict] = {}
_PENDING_SELF_REQUESTS: dict[str, dict] = {}
_PENDING_HIST_VIEWS: dict[str, dict] = {}
_MENTION_COOLDOWN: dict[tuple[str, str], float] = {}
MENTION_COOLDOWN_SECONDS = 300.0
HISTORY_PAGE_SIZE = 5


def _cleanup_pending(now_ts: float | None = None) -> None:
    now_ts = time.time() if now_ts is None else now_ts
    cutoff = now_ts - 3600.0
    with _PENDING_LOCK:
        for store in (_PENDING_REST_DRAFTS, _PENDING_SELF_DRAFTS, _PENDING_SELF_REQUESTS, _PENDING_HIST_VIEWS):
            stale = [k for k, v in store.items() if v.get("created_at", 0) < cutoff]
            for k in stale:
                store.pop(k, None)


def _configure_logging() -> None:
    level_name = os.environ.get("LOG_LEVEL", "INFO").upper().strip()
    level = getattr(logging, level_name, logging.INFO)
    logging.basicConfig(
        level=level,
        format="%(asctime)s | %(levelname)s | %(name)s | %(message)s",
        force=True,
    )


def _wait_for_single_instance(max_attempts: int = 60, delay: float = 5.0) -> bool:
    if not config.DATABASE_URL:
        return True
    for attempt in range(1, max_attempts + 1):
        try:
            if db_core.acquire_single_instance_lock():
                LOG.info("Neon singleton lock acquired.")
                return True
        except Exception:
            LOG.exception("Unexpected error while acquiring Neon singleton lock.")
        if attempt < max_attempts:
            LOG.warning(
                "Another RestBot instance is active; waiting %ss (%s/%s).",
                delay,
                attempt,
                max_attempts,
            )
            time.sleep(delay)
    LOG.error("Could not acquire Neon singleton lock after %s attempts.", max_attempts)
    return False


def _is_telegram_conflict(exc: BaseException) -> bool:
    code = getattr(exc, "error_code", None)
    if code == 409:
        return True
    result_json = getattr(exc, "result_json", None)
    if isinstance(result_json, dict) and result_json.get("error_code") == 409:
        return True
    msg = str(exc or "").lower()
    return "409" in msg and ("getupdates" in msg or "conflict" in msg or "terminated by other" in msg)


def _autosave_worker(stop_event: threading.Event) -> None:
    while not stop_event.is_set():
        stop_event.wait(config.AUTOSAVE_INTERVAL)
        if db_core.db_dirty:
            save_db_now(force=False)


def create_bot() -> telebot.TeleBot:
    bot = telebot.TeleBot(config.BOT_TOKEN, threaded=True, num_threads=4)

    def reply_html(message, text: str, reply_markup=None):
        return bot.reply_to(message, stylize(text), reply_markup=reply_markup, parse_mode="HTML")

    def send_html(chat_id: int, text: str, reply_markup=None):
        return bot.send_message(chat_id, stylize(text), reply_markup=reply_markup, parse_mode="HTML")

    def edit_html(chat_id: int, message_id: int, text: str, reply_markup=None):
        try:
            bot.edit_message_text(
                stylize(text),
                chat_id=chat_id,
                message_id=message_id,
                reply_markup=reply_markup,
                parse_mode="HTML",
            )
        except Exception:
            pass

    def _schedule_delete(chat_id: int, message_id: int, delay_sec: int) -> None:
        if delay_sec <= 0:
            return

        def _do_delete():
            try:
                bot.delete_message(chat_id, message_id)
            except Exception:
                pass

        timer = threading.Timer(float(delay_sec), _do_delete)
        timer.daemon = True
        timer.start()

    def log_event(event_type: str, text: str) -> None:
        if not config.LOG_CHANNEL_ID:
            return
        try:
            send_html(
                config.LOG_CHANNEL_ID,
                f"📌 <b>{html.escape(event_type)}</b>\n<blockquote>{text}</blockquote>",
            )
        except Exception:
            pass

    def is_admin(chat_id: int, user_id: int) -> bool:
        if chat_id > 0:
            return config.ADMIN_ID == 0 or user_id == config.ADMIN_ID
        if config.ADMIN_ID and user_id == config.ADMIN_ID:
            return True
        try:
            member = bot.get_chat_member(chat_id, user_id)
            return getattr(member, "status", "") in ("creator", "administrator")
        except Exception:
            return False

    def enrich_user_from_chat(chat_id: int, user_id: int | None, fallback_name: str | None = None) -> str:
        """Fetch real Telegram profile name via get_chat_member if not yet tracked (or only ID:...)."""
        if not user_id:
            return fallback_name or "Пользователь"
        tracked = get_tracked_user(user_id)
        if tracked and tracked.get("display_name") and not str(tracked["display_name"]).startswith("ID:"):
            return tracked["display_name"]
        try:
            member = bot.get_chat_member(chat_id, int(user_id))
            u = getattr(member, "user", None)
            if u and getattr(u, "id", None):
                track_user(u)
                return format_user_name(u)
        except Exception:
            pass
        return fallback_name or f"ID:{user_id}"

    def resolve_target_from_message(message, raw_arg: str = "") -> tuple[int | None, str | None]:
        """Resolve target user via reply -> text_mention/text_link -> tg:// -> string/alias lookup."""
        chat_id = message.chat.id
        reply = getattr(message, "reply_to_message", None)
        if reply and getattr(reply, "from_user", None):
            u = reply.from_user
            track_user(u)
            return int(u.id), format_user_name(u)

        ent_uid, ent_name, _stripped = extract_entity_target(message)
        if ent_uid is not None:
            real_name = enrich_user_from_chat(chat_id, ent_uid, ent_name)
            return ent_uid, real_name

        arg = (raw_arg or "").strip()
        if not arg:
            return None, None

        m_tg = re.search(r"tg://(?:openmessage\?user_id=|user\?id=)(\d+)", arg)
        if m_tg:
            uid = int(m_tg.group(1))
            return uid, enrich_user_from_chat(chat_id, uid)

        uid, uname = resolve_user_from_string(arg)
        if uid is not None:
            uname = enrich_user_from_chat(chat_id, uid, uname)
        return uid, uname

    def render_help_view(tab: str = "user") -> tuple[str, InlineKeyboardMarkup]:
        if tab == "admin":
            text = (
                "🛡 <b>Команды для администраторов</b>\n"
                "<blockquote>"
                "• <code>+рест @user 3 дня | причина</code> — выдать рест сразу\n"
                "• <code>+рест @user | причина</code> — кнопки выбора срока или продления\n"
                "• <code>рест причина @user текст</code> — сменить причину без сброса таймера\n"
                "• <code>-рест @user</code> — досрочно снять рест\n"
                "• <code>/rest_settings</code> или <code>настройки рестов</code> — настройки чата\n"
                "• <code>/ping</code> — статус и аптайм бота"
                "</blockquote>\n"
                "💡 <i>Команды +рест, -рест и рест причина также работают ответом на сообщение.</i>"
            )
        else:
            text = (
                "👤 <b>Команды для участников</b>\n"
                "<blockquote>"
                "• <code>ресты</code> или <code>рест</code> — кто сейчас в ресте и сколько осталось\n"
                "• <code>мой рест</code> или <code>/myrest</code> — твой рест, история и кнопка «Я вернулся»\n"
                "• <code>хочу в рест</code> — выбрать срок кнопками и отправить заявку админам\n"
                "• <code>хочу в рест 3 дня | причина</code> — отправить заявку сразу\n"
                "• <code>кто ты</code> / <code>кто ты @user</code> — проверить, в ресте ли участник\n"
                "• <code>история</code> или <code>/history</code> — история рестов"
                "</blockquote>"
            )
        kb = InlineKeyboardMarkup()
        kb.row(
            InlineKeyboardButton(
                "• 👤 Участникам •" if tab == "user" else "👤 Участникам",
                callback_data="help_tab_user",
            ),
            InlineKeyboardButton(
                "• 🛡 Админам •" if tab == "admin" else "🛡 Админам",
                callback_data="help_tab_admin",
            ),
        )
        return text, kb

    def render_settings_markup(chat_id: int, user_id: int, page: int = 1) -> tuple[str, InlineKeyboardMarkup]:
        sett = get_chat_settings(chat_id)
        max_days = sett.get("max_days")
        min_days = sett.get("min_days")
        remind_mins = int(sett.get("remind_minutes", 60) or 0)
        tz_off = int(sett.get("tz_offset_hours", 3) or 0)
        digest_on = bool(sett.get("digest_enabled", False))
        digest_h = int(sett.get("digest_hour", 9) or 9)

        req_on = bool(sett.get("self_requests_enabled", True))
        cd_days = int(sett.get("request_cooldown_days", 0) or 0)
        inf_req_on = bool(sett.get("allow_indefinite_requests", False))
        req_reason_on = bool(sett.get("require_reason", False))
        max_active = sett.get("max_active_rests")
        self_ret_on = bool(sett.get("self_return_enabled", True))

        ping_on = bool(sett.get("notify_ping", True))
        expire_on = bool(sett.get("expire_notify", True))
        issuer_on = bool(sett.get("show_issuer", True))
        mention_on = bool(sett.get("mention_notify", True))
        autodel_s = int(sett.get("mention_autodelete_sec", 60) or 0)

        max_text = f"{max_days} дн." if max_days is not None else "Без лимита"
        min_text = f"{min_days} дн." if min_days is not None else "Без лимита"
        remind_text = f"{remind_mins} мин." if remind_mins > 0 else "Выкл"
        tz_text = tz_label(tz_off)
        digest_text = f"{digest_h:02d}:00" if digest_on else "Выкл"
        cd_text = f"{cd_days} дн." if cd_days > 0 else "Выкл"
        max_act_text = f"{max_active} чел." if max_active is not None else "Без лимита"
        autodel_text = f"{autodel_s} сек." if autodel_s > 0 else "Выкл"

        kb = InlineKeyboardMarkup(row_width=1)
        if page == 1:
            text = (
                "⚙️ <b>Настройки рестов · 1/3 (Сроки и время)</b>\n\n"
                f"⏱ <b>Макс. срок:</b> <code>{max_text}</code>\n"
                "<blockquote>Ограничивает максимальную длину одного реста.</blockquote>\n\n"
                f"⏳ <b>Мин. срок:</b> <code>{min_text}</code>\n"
                "<blockquote>Минимальный срок реста (не даёт брать рест короче лимита).</blockquote>\n\n"
                f"🔔 <b>Напоминание до конца:</b> <code>{remind_text}</code>\n"
                "<blockquote>За сколько минут предупреждать в чат об окончании реста.</blockquote>\n\n"
                f"🌍 <b>Часовой пояс:</b> <code>{tz_text}</code>\n"
                "<blockquote>По этому времени считаются даты окончания и утренняя сводка.</blockquote>\n\n"
                f"☀️ <b>Утренняя сводка:</b> <code>{digest_text}</code>\n"
                "<blockquote>Тихий список всех отдыхающих раз в день (молчит, если никого нет).</blockquote>"
            )
            kb.add(
                InlineKeyboardButton(f"⏱ Макс. срок: {max_text}", callback_data=f"set_max:{user_id}"),
                InlineKeyboardButton(f"⏳ Мин. срок: {min_text}", callback_data=f"set_min:{user_id}"),
                InlineKeyboardButton(f"🔔 Напоминание: {remind_text}", callback_data=f"set_remind:{user_id}"),
                InlineKeyboardButton(f"🌍 Часовой пояс: {tz_text}", callback_data=f"set_tz:{user_id}"),
                InlineKeyboardButton(f"☀️ Утренняя сводка: {digest_text}", callback_data=f"set_digest:{user_id}"),
            )
            kb.row(
                InlineKeyboardButton("➡️ Заявки (2/3)", callback_data=f"set_page2:{user_id}"),
                InlineKeyboardButton("✖️ Закрыть", callback_data=f"set_close:{user_id}"),
            )
        elif page == 2:
            text = (
                "⚙️ <b>Настройки рестов · 2/3 (Заявки и лимиты)</b>\n\n"
                f"📩 <b>Заявки «хочу в рест»:</b> <code>{'Вкл' if req_on else 'Выкл'}</code>\n"
                "<blockquote>Разрешает участникам самим просить рест с одобрением админа.</blockquote>\n\n"
                f"⏳ <b>Кулдаун заявок:</b> <code>{cd_text}</code>\n"
                "<blockquote>Пауза между рестами для заявок участников (админов не ограничивает).</blockquote>\n\n"
                f"♾ <b>Бессрочный в заявках:</b> <code>{'Вкл' if inf_req_on else 'Выкл'}</code>\n"
                "<blockquote>Можно ли просить бессрочный рест через «хочу в рест».</blockquote>\n\n"
                f"📝 <b>Обязательная причина:</b> <code>{'Вкл' if req_reason_on else 'Выкл'}</code>\n"
                "<blockquote>Требовать указание причины при подаче заявки «хочу в рест».</blockquote>\n\n"
                f"📋 <b>Лимит одновременно в ресте:</b> <code>{max_act_text}</code>\n"
                "<blockquote>Сколько человек могут быть в ресте сразу (блокирует новые заявки).</blockquote>\n\n"
                f"🚶 <b>Кнопка «Я вернулся»:</b> <code>{'Вкл' if self_ret_on else 'Выкл'}</code>\n"
                "<blockquote>Разрешает участнику самому досрочно снять свой рест.</blockquote>"
            )
            kb.add(
                InlineKeyboardButton(f"📩 Заявки участников: {'Вкл' if req_on else 'Выкл'}", callback_data=f"set_req:{user_id}"),
                InlineKeyboardButton(f"⏳ Кулдаун заявок: {cd_text}", callback_data=f"set_cd:{user_id}"),
                InlineKeyboardButton(f"♾ Бессрочный в заявках: {'Вкл' if inf_req_on else 'Выкл'}", callback_data=f"set_infreq:{user_id}"),
                InlineKeyboardButton(f"📝 Обязательная причина: {'Вкл' if req_reason_on else 'Выкл'}", callback_data=f"set_reqreason:{user_id}"),
                InlineKeyboardButton(f"📋 Лимит в ресте: {max_act_text}", callback_data=f"set_maxact:{user_id}"),
                InlineKeyboardButton(f"🚶 Кнопка «Я вернулся»: {'Вкл' if self_ret_on else 'Выкл'}", callback_data=f"set_selfret:{user_id}"),
            )
            kb.row(
                InlineKeyboardButton("⬅️ Сроки (1/3)", callback_data=f"set_page1:{user_id}"),
                InlineKeyboardButton("➡️ Уведомления (3/3)", callback_data=f"set_page3:{user_id}"),
            )
            kb.add(InlineKeyboardButton("✖️ Закрыть", callback_data=f"set_close:{user_id}"))
        else:
            text = (
                "⚙️ <b>Настройки рестов · 3/3 (Вид и уведомления)</b>\n\n"
                f"🔔 <b>Пинг при выдаче/снятии:</b> <code>{'Вкл' if ping_on else 'Выкл'}</code>\n"
                "<blockquote>Тегать ли участника ссылкой с уведомлением при изменении его реста.</blockquote>\n\n"
                f"⏰ <b>Сообщать об автоснятии:</b> <code>{'Вкл' if expire_on else 'Выкл'}</code>\n"
                "<blockquote>Отправлять ли в чат сообщение, когда срок реста истёк по таймеру.</blockquote>\n\n"
                f"🛡 <b>Показывать «Выдал»:</b> <code>{'Вкл' if issuer_on else 'Выкл'}</code>\n"
                "<blockquote>Показывать ли в списках и карточках имя админа, выдавшего рест.</blockquote>\n\n"
                f"💬 <b>Подсказка при теге:</b> <code>{'Вкл' if mention_on else 'Выкл'}</code>\n"
                "<blockquote>Бот подсказывает, если тегнули или ответили человеку в ресте.</blockquote>\n\n"
                f"🧹 <b>Автоудаление подсказок:</b> <code>{autodel_text}</code>\n"
                "<blockquote>Через сколько секунд подсказка сама удаляется из чата.</blockquote>"
            )
            kb.add(
                InlineKeyboardButton(f"🔔 Пинг при выдаче/снятии: {'Вкл' if ping_on else 'Выкл'}", callback_data=f"set_ping:{user_id}"),
                InlineKeyboardButton(f"⏰ Сообщать об автоснятии: {'Вкл' if expire_on else 'Выкл'}", callback_data=f"set_expire:{user_id}"),
                InlineKeyboardButton(f"🛡 Показывать «Выдал»: {'Вкл' if issuer_on else 'Выкл'}", callback_data=f"set_issuer:{user_id}"),
                InlineKeyboardButton(f"💬 Подсказка при теге: {'Вкл' if mention_on else 'Выкл'}", callback_data=f"set_mention:{user_id}"),
                InlineKeyboardButton(f"🧹 Автоудаление подсказок: {autodel_text}", callback_data=f"set_autodel:{user_id}"),
                InlineKeyboardButton("🔄 Сбросить по умолчанию", callback_data=f"set_reset_ask:{user_id}"),
            )
            kb.row(
                InlineKeyboardButton("⬅️ Заявки (2/3)", callback_data=f"set_page2:{user_id}"),
                InlineKeyboardButton("✖️ Закрыть", callback_data=f"set_close:{user_id}"),
            )
        return text, kb

    def render_rests_list_view(chat_id: int, viewer_id: int) -> tuple[str, InlineKeyboardMarkup | None]:
        chat_rests = rest_logic.db.get("rests", {}).get(str(chat_id), {})
        if not chat_rests:
            return "🌴 В данный момент никто не находится в ресте. 😸", None

        now_ts = time.time()
        show_issuer = bool(get_chat_settings(chat_id).get("show_issuer", True))
        ordered = sort_rests_items(chat_rests)
        items = []
        for r_key, info in ordered:
            u_name = info.get("user_name", r_key)
            u_id = info.get("user_id")
            rem = format_remaining(info.get("end_time"), now_ts=now_ts, chat_id=chat_id)
            reason = html.escape(str(info.get("reason", "Не указана")))
            issued_by = info.get("issued_by") if show_issuer else None
            issuer_part = f" · 🛡 {html.escape(str(issued_by))}" if issued_by else ""
            items.append(
                f"• {make_link(u_name, u_id, ping=False)} — {html.escape(rem)}\n"
                f"  📝 <i>{reason}</i>{issuer_part}"
            )

        body = "\n\n".join(items)
        tag = "<blockquote expandable>" if len(ordered) > 5 else "<blockquote>"
        resp = f"📋 <b>Активные ресты ({len(ordered)})</b> 😺\n{tag}{body}</blockquote>"

        markup = InlineKeyboardMarkup()
        buttons = [InlineKeyboardButton("🔄 Обновить", callback_data=f"rest_refresh:{viewer_id}")]
        if is_admin(chat_id, viewer_id):
            buttons.append(InlineKeyboardButton("🗑 Снять рест", callback_data=f"rest_remove_menu:{viewer_id}"))
        markup.row(*buttons)
        return resp, markup

    def render_history_page(view: dict, token: str) -> tuple[str, InlineKeyboardMarkup | None]:
        entries = get_user_history(view["chat_id"], view["target_name"], user_id=view.get("target_id"))
        clean_u = clean_tag(view["target_name"])
        if not entries:
            kb = None
            if view.get("back_to_myrest"):
                kb = InlineKeyboardMarkup()
                kb.add(InlineKeyboardButton("🔙 К моему ресту", callback_data=f"myrest_keep:{view['target_id']}"))
            return f"📜 История рестов для <b>{html.escape(clean_u)}</b> в этом чате пуста! 😿", kb

        reversed_entries = list(reversed(entries))
        total = len(reversed_entries)
        total_pages = max(1, math.ceil(total / HISTORY_PAGE_SIZE))
        page = max(0, min(int(view.get("page", 0)), total_pages - 1))
        view["page"] = page

        start = page * HISTORY_PAGE_SIZE
        chunk = reversed_entries[start : start + HISTORY_PAGE_SIZE]

        blocks = []
        for idx, item in enumerate(chunk, start + 1):
            by_str = f" · 🛡 {html.escape(str(item['by']))}" if item.get("by") else ""
            blocks.append(
                f"<b>{idx}. {html.escape(str(item.get('action', 'Рест')))}</b> · <code>{html.escape(str(item.get('date', '—')))}</code>\n"
                f"⏱ <code>{html.escape(str(item.get('duration', '—')))}</code> · "
                f"📝 <i>{html.escape(str(item.get('reason', 'Не указана')))}</i>{by_str}"
            )
        body = "\n\n".join(blocks)
        resp = (
            f"📜 <b>История рестов: {make_link(clean_u, view.get('target_id'), ping=False)}</b> ({total})\n"
            f"<blockquote>{body}</blockquote>"
        )

        kb = InlineKeyboardMarkup()
        nav = []
        if total_pages > 1:
            if page > 0:
                nav.append(InlineKeyboardButton("◀️", callback_data=f"hist_prev_{token}"))
            nav.append(InlineKeyboardButton(f"{page + 1}/{total_pages}", callback_data=f"hist_noop_{token}"))
            if page + 1 < total_pages:
                nav.append(InlineKeyboardButton("▶️", callback_data=f"hist_next_{token}"))
            kb.row(*nav)
        if view.get("back_to_myrest") and view.get("target_id"):
            kb.row(InlineKeyboardButton("🔙 К моему ресту", callback_data=f"myrest_keep:{view['target_id']}"))
        return resp, (kb if kb.keyboard else None)

    def render_draft_view(draft: dict, token: str) -> tuple[str, InlineKeyboardMarkup]:
        u_link = make_link(draft["target_name"], draft["target_id"], ping=False)
        reason_html = html.escape(str(draft["reason"]))
        chat_id = draft["chat_id"]
        if draft["indefinite"]:
            dur_label = "♾ Бессрочно"
            until_hint = ""
        else:
            dur_label = f"📅 {days_label(draft['days'])}"
            until_hint = f" ({html.escape(format_end_date(time.time() + draft['days'] * 86400, chat_id=chat_id))})"

        header = "🌴 <b>Выдача реста</b>"
        extra = ""
        if draft.get("already_in_rest"):
            header = "🔄 <b>Участник уже в ресте</b>"
            extra = f"\n⏳ <b>Сейчас:</b> {html.escape(draft['current_remaining'])}"

        text = (
            f"{header}\n"
            f"<blockquote>"
            f"👤 <b>Участник:</b> {u_link}{extra}\n"
            f"📝 <b>Причина:</b> {reason_html}\n"
            f"⏱ <b>Выбрано:</b> <b>{dur_label}</b>{until_hint}"
            f"</blockquote>"
        )

        kb = InlineKeyboardMarkup()
        kb.row(
            InlineKeyboardButton("➖ 1 день", callback_data=f"rd_dec_{token}"),
            InlineKeyboardButton(dur_label, callback_data=f"rd_noop_{token}"),
            InlineKeyboardButton("➕ 1 день", callback_data=f"rd_inc_{token}"),
        )
        kb.row(
            InlineKeyboardButton("1 дн.", callback_data=f"rd_set1_{token}"),
            InlineKeyboardButton("3 дн.", callback_data=f"rd_set3_{token}"),
            InlineKeyboardButton("7 дн.", callback_data=f"rd_set7_{token}"),
            InlineKeyboardButton("14 дн.", callback_data=f"rd_set14_{token}"),
            InlineKeyboardButton("♾", callback_data=f"rd_inf_{token}"),
        )
        if draft.get("already_in_rest") and not draft.get("current_indefinite"):
            kb.row(
                InlineKeyboardButton("➕ Продлить +1 дн.", callback_data=f"rd_ext1_{token}"),
                InlineKeyboardButton("➕ Продлить +3 дн.", callback_data=f"rd_ext3_{token}"),
            )
        kb.row(
            InlineKeyboardButton("✅ Выдать рест", callback_data=f"rd_ok_{token}"),
            InlineKeyboardButton("❌ Отмена", callback_data=f"rd_cancel_{token}"),
        )
        return text, kb

    def render_self_draft_view(draft: dict, token: str) -> tuple[str, InlineKeyboardMarkup]:
        u_link = make_link(draft["user_name"], draft["user_id"], ping=False)
        reason_html = html.escape(str(draft["reason"]))
        chat_id = draft["chat_id"]
        sett = get_chat_settings(chat_id)
        allow_inf = bool(sett.get("allow_indefinite_requests", False))
        if draft["indefinite"]:
            dur_label = "♾ Бессрочно"
            until_hint = ""
        else:
            dur_label = f"📅 {days_label(draft['days'])}"
            until_hint = f" ({html.escape(format_end_date(time.time() + draft['days'] * 86400, chat_id=chat_id))})"

        text = (
            "📩 <b>Выбор срока для заявки</b>\n"
            "<blockquote>"
            f"👤 <b>Участник:</b> {u_link}\n"
            f"📝 <b>Причина:</b> {reason_html}\n"
            f"⏱ <b>Срок:</b> <b>{dur_label}</b>{until_hint}"
            "</blockquote>"
        )
        kb = InlineKeyboardMarkup()
        kb.row(
            InlineKeyboardButton("➖ 1 день", callback_data=f"srd_dec_{token}"),
            InlineKeyboardButton(dur_label, callback_data=f"srd_noop_{token}"),
            InlineKeyboardButton("➕ 1 день", callback_data=f"srd_inc_{token}"),
        )
        presets = [
            InlineKeyboardButton("1 дн.", callback_data=f"srd_set1_{token}"),
            InlineKeyboardButton("3 дн.", callback_data=f"srd_set3_{token}"),
            InlineKeyboardButton("7 дн.", callback_data=f"srd_set7_{token}"),
            InlineKeyboardButton("14 дн.", callback_data=f"srd_set14_{token}"),
        ]
        if allow_inf:
            presets.append(InlineKeyboardButton("♾", callback_data=f"srd_inf_{token}"))
        kb.row(*presets)
        kb.row(
            InlineKeyboardButton("📩 Отправить админам", callback_data=f"srd_send_{token}"),
            InlineKeyboardButton("❌ Отмена", callback_data=f"srd_cancel_{token}"),
        )
        return text, kb

    def render_admin_approval_card(req: dict, token: str) -> tuple[str, InlineKeyboardMarkup]:
        u_link = make_link(req["user_name"], req["user_id"], ping=False)
        text = (
            "📩 <b>Заявка на рест</b>\n"
            "<blockquote>"
            f"👤 <b>Участник:</b> {u_link}\n"
            f"⏱ <b>Срок:</b> {html.escape(str(req['duration']))}\n"
            f"📝 <b>Причина:</b> {html.escape(str(req['reason']))}"
            "</blockquote>"
        )
        kb = InlineKeyboardMarkup()
        kb.row(
            InlineKeyboardButton("✅ Одобрить", callback_data=f"rreq_ok_{token}"),
            InlineKeyboardButton("❌ Отклонить", callback_data=f"rreq_deny_{token}"),
        )
        kb.row(InlineKeyboardButton("🚫 Отменить свою заявку", callback_data=f"rreq_cancel_{token}"))
        return text, kb

    def render_my_rest_view(chat_id: int, user_id: int, rest_info: dict) -> tuple[str, InlineKeyboardMarkup]:
        u_name = rest_info.get("user_name", "Пользователь")
        u_link = make_link(u_name, user_id, ping=False)
        rem_text = format_remaining(rest_info.get("end_time"), chat_id=chat_id)
        reason_html = html.escape(str(rest_info.get("reason", "Не указана")))
        show_issuer = bool(get_chat_settings(chat_id).get("show_issuer", True))
        issued_by = rest_info.get("issued_by") if show_issuer else None
        issuer_line = f"\n🛡 <b>Выдал:</b> {html.escape(str(issued_by))}" if issued_by else ""
        text = (
            f"🌴 <b>Твой рест · {u_link}</b>\n"
            "<blockquote>"
            f"⏱ <b>Когда закончится:</b> {html.escape(rem_text)}\n"
            f"📝 <b>Причина:</b> {reason_html}{issuer_line}"
            "</blockquote>"
        )
        kb = InlineKeyboardMarkup()
        btns = []
        if get_chat_settings(chat_id).get("self_return_enabled", True):
            btns.append(InlineKeyboardButton("🚶 Я вернулся", callback_data=f"myrest_back:{user_id}"))
        btns.append(InlineKeyboardButton("📜 Моя история", callback_data=f"myrest_hist:{user_id}"))
        kb.row(*btns)
        return text, kb

    def _notify_if_mentioned_in_rest(message) -> None:
        chat_id = message.chat.id
        if chat_id > 0:
            return
        sett = get_chat_settings(chat_id)
        if not sett.get("mention_notify", True):
            return

        str_chat = str(chat_id)
        chat_rests = rest_logic.db.get("rests", {}).get(str_chat, {})
        if not chat_rests:
            return

        candidates = extract_mentioned_users(message)

        if not candidates:
            return

        now_ts = time.time()
        autodel_sec = int(sett.get("mention_autodelete_sec", 60) or 0)
        seen_keys = set()
        for cand_uid, cand_name in candidates:
            in_rest, rest_info, r_key = check_user_rest(chat_rests, user_id=cand_uid, user_name=cand_name)
            if not in_rest or not rest_info or r_key in seen_keys:
                continue
            seen_keys.add(r_key)

            cd_key = (str_chat, r_key)
            if now_ts - _MENTION_COOLDOWN.get(cd_key, 0.0) < MENTION_COOLDOWN_SECONDS:
                continue
            _MENTION_COOLDOWN[cd_key] = now_ts

            disp_name = rest_info.get("user_name", cand_name or r_key)
            u_link = make_link(disp_name, rest_info.get("user_id") or cand_uid, ping=False)
            rem_text = format_remaining(rest_info.get("end_time"), now_ts=now_ts, chat_id=chat_id)
            reason_html = html.escape(str(rest_info.get("reason", "Не указана")))
            try:
                sent = reply_html(
                    message,
                    f"🌴 {u_link} сейчас в ресте\n"
                    f"<blockquote>⏱ {html.escape(rem_text)}\n📝 <i>{reason_html}</i></blockquote>",
                )
                if autodel_sec > 0 and sent:
                    _schedule_delete(chat_id, sent.message_id, autodel_sec)
            except Exception:
                pass
            break

    @bot.my_chat_member_handler()
    def handle_bot_added(update):
        try:
            chat = update.chat
            if getattr(chat, "type", "") not in ("group", "supergroup"):
                return
            old_status = getattr(update.old_chat_member, "status", "")
            new_status = getattr(update.new_chat_member, "status", "")
            if old_status in ("left", "kicked") and new_status in ("member", "administrator"):
                send_html(
                    chat.id,
                    "🌴 <b>Привет! Я бот для учёта рестов.</b> 😺\n"
                    "<blockquote>"
                    "1. Выдайте мне права <b>администратора</b> (для проверки прав и автоудаления подсказок).\n"
                    "2. Настройте часовой пояс, лимиты и функции командой <code>/rest_settings</code>.\n"
                    "3. Список всех команд: <code>/help</code>."
                    "</blockquote>",
                )
        except Exception:
            pass

    @bot.message_handler(commands=["start", "help"])
    def cmd_help(message):
        track_user(message.from_user)
        text, kb = render_help_view("user")
        reply_html(message, text, reply_markup=kb)

    @bot.message_handler(commands=["ping"])
    def cmd_ping(message):
        track_user(message.from_user)
        chat_id = message.chat.id
        uptime = format_duration_short(time.time() - BOT_STARTED_AT)
        active_cnt = len(rest_logic.db.get("rests", {}).get(str(chat_id), {}))
        sett = get_chat_settings(chat_id)
        tz_str = tz_label(int(sett.get("tz_offset_hours", 3) or 0))
        db_mode = "Neon PG" if config.DATABASE_URL else "Local JSON"
        table = (
            f"Аптайм  │ {uptime}\n"
            f"Рестов  │ {active_cnt}\n"
            f"Пояс    │ {tz_str}\n"
            f"База    │ {db_mode}"
        )
        reply_html(
            message,
            f"🏓 <b>Бот в сети!</b>\n<pre>{html.escape(table)}</pre>\n💾 <i>Все модули работают штатно.</i>",
        )

    @bot.message_handler(commands=["myrest"])
    def cmd_myrest(message):
        track_user(message.from_user)
        _handle_my_rest(message)

    @bot.message_handler(commands=["history"])
    def cmd_history(message):
        track_user(message.from_user)
        _handle_history(message, "/history")

    @bot.message_handler(commands=["rest_settings"])
    def cmd_settings(message):
        track_user(message.from_user)
        if not is_admin(message.chat.id, message.from_user.id):
            reply_html(message, "❌ Настройки доступны только администраторам чата.")
            return
        text, kb = render_settings_markup(message.chat.id, message.from_user.id, page=1)
        reply_html(message, text, reply_markup=kb)

    def _handle_my_rest(message):
        chat_id = message.chat.id
        user_id = message.from_user.id
        u_name = format_user_name(message.from_user)
        chat_rests = rest_logic.db.get("rests", {}).get(str(chat_id), {})
        in_rest, rest_info, _ = check_user_rest(
            chat_rests,
            user_id=user_id,
            user_name=u_name,
            username=getattr(message.from_user, "username", None),
        )
        if not in_rest or not rest_info:
            kb = InlineKeyboardMarkup()
            kb.add(InlineKeyboardButton("📜 Моя история", callback_data=f"myrest_hist:{user_id}"))
            reply_html(message, "✅ Ты сейчас не находишься в ресте! 😸", reply_markup=kb)
            return
        text, kb = render_my_rest_view(chat_id, user_id, rest_info)
        reply_html(message, text, reply_markup=kb)

    def _handle_history(message, prefix: str):
        chat_id = message.chat.id
        target_user = None
        target_user_id = None

        raw_arg = re.sub(rf"^{re.escape(prefix)}\s*", "", message.text or "", flags=re.IGNORECASE).strip()
        target_user_id, target_user = resolve_target_from_message(message, raw_arg)
        if not target_user and not target_user_id:
            target_user = format_user_name(message.from_user)
            target_user_id = message.from_user.id

        _cleanup_pending()
        token = uuid.uuid4().hex[:10]
        view = {
            "chat_id": chat_id,
            "target_name": target_user,
            "target_id": target_user_id,
            "page": 0,
            "back_to_myrest": False,
            "created_at": time.time(),
        }
        with _PENDING_LOCK:
            _PENDING_HIST_VIEWS[token] = view
        text, kb = render_history_page(view, token)
        reply_html(message, text, reply_markup=kb)

    @bot.callback_query_handler(func=lambda call: True)
    def handle_callbacks(call):
        track_user(call.from_user)
        data = call.data or ""
        chat_id = call.message.chat.id
        user_id = call.from_user.id
        actor_name = format_user_name(call.from_user)

        # 0. Вкладки /help
        if data in ("help_tab_user", "help_tab_admin"):
            tab = "admin" if data == "help_tab_admin" else "user"
            text, kb = render_help_view(tab)
            edit_html(chat_id, call.message.message_id, text, reply_markup=kb)
            bot.answer_callback_query(call.id)
            return

        # 0.5. Пагинация истории
        if data.startswith("hist_"):
            _cleanup_pending()
            parts = data.split("_", 2)
            if len(parts) != 3:
                return
            action, token = parts[1], parts[2]
            if action == "noop":
                bot.answer_callback_query(call.id)
                return
            with _PENDING_LOCK:
                view = _PENDING_HIST_VIEWS.get(token)
            if not view:
                bot.answer_callback_query(call.id, "⏳ Список устарел, вызови команду «история» снова.", show_alert=True)
                return
            if action == "prev":
                view["page"] = max(0, int(view.get("page", 0)) - 1)
            elif action == "next":
                view["page"] = int(view.get("page", 0)) + 1
            text, kb = render_history_page(view, token)
            edit_html(chat_id, call.message.message_id, text, reply_markup=kb)
            bot.answer_callback_query(call.id)
            return

        # 1. Конструктор срока для админа (+рест)
        if data.startswith("rd_"):
            _cleanup_pending()
            parts = data.split("_", 2)
            if len(parts) != 3:
                return
            action, token = parts[1], parts[2]
            with _PENDING_LOCK:
                draft = _PENDING_REST_DRAFTS.get(token)
            if not draft:
                bot.answer_callback_query(call.id, "⏳ Выбор срока устарел, вызови +рест снова.", show_alert=True)
                return
            if user_id != draft["admin_id"]:
                bot.answer_callback_query(call.id, "❌ Нажимать может только админ, вызвавший команду!", show_alert=True)
                return

            if action == "noop":
                bot.answer_callback_query(call.id)
                return

            if action == "cancel":
                with _PENDING_LOCK:
                    _PENDING_REST_DRAFTS.pop(token, None)
                edit_html(chat_id, call.message.message_id, "❌ Выдача реста отменена.")
                bot.answer_callback_query(call.id, "Отменено")
                return

            if action in ("ext1", "ext3"):
                add_d = 1 if action == "ext1" else 3
                ok, info, _status = extend_rest(
                    chat_id,
                    add_days=add_d,
                    user_id=draft["target_id"],
                    user_name=draft["target_name"],
                    by_admin=actor_name,
                )
                with _PENDING_LOCK:
                    _PENDING_REST_DRAFTS.pop(token, None)
                if not ok:
                    bot.answer_callback_query(call.id, "❌ Не удалось продлить рест.", show_alert=True)
                    return
                should_ping = bool(get_chat_settings(chat_id).get("notify_ping", True))
                u_link = make_link(draft["target_name"], draft["target_id"], ping=should_ping)
                rem_str = format_remaining(info.get("end_time"), chat_id=chat_id)
                log_event("РЕСТ ПРОДЛЁН", f"Чат: <code>{chat_id}</code>\nАдмин: {html.escape(actor_name)}\nПользователь: {u_link}\n+{days_label(add_d)}")
                edit_html(
                    chat_id,
                    call.message.message_id,
                    f"✅ Рест для {u_link} продлён на <b>{days_label(add_d)}</b>!\n"
                    f"<blockquote>⏱ {html.escape(rem_str)}</blockquote>",
                )
                bot.answer_callback_query(call.id, f"✅ Продлено на {days_label(add_d)}")
                return

            if action == "ok":
                dur_str = "на неопределённый срок" if draft["indefinite"] else days_label(draft["days"])
                ok, display_dur, end_ts = apply_rest(
                    chat_id,
                    draft["target_name"],
                    dur_str,
                    draft["reason"],
                    draft["target_id"],
                    issued_by=actor_name,
                )
                with _PENDING_LOCK:
                    _PENDING_REST_DRAFTS.pop(token, None)
                if not ok:
                    bot.answer_callback_query(call.id, "❌ Ошибка при выдаче реста.", show_alert=True)
                    return
                should_ping = bool(get_chat_settings(chat_id).get("notify_ping", True))
                u_link = make_link(draft["target_name"], draft["target_id"], ping=should_ping)
                until_str = format_end_date(end_ts, chat_id=chat_id)
                log_event(
                    "РЕСТ ВЫДАН",
                    f"Чат: <code>{chat_id}</code>\nАдмин: {html.escape(actor_name)}\n"
                    f"Пользователь: {make_link(draft['target_name'], draft['target_id'], ping=False)}\n"
                    f"Срок: <b>{html.escape(str(display_dur))}</b> ({html.escape(until_str)})\n"
                    f"Причина: {html.escape(str(draft['reason']))}",
                )
                edit_html(
                    chat_id,
                    call.message.message_id,
                    f"✅ Рест для {u_link} выдан! 😺\n"
                    f"<blockquote>⏱ <b>{html.escape(str(display_dur))}</b> ({html.escape(until_str)})\n"
                    f"📝 <i>{html.escape(str(draft['reason']))}</i></blockquote>",
                )
                bot.answer_callback_query(call.id, "✅ Рест выдан!")
                return

            sett = get_chat_settings(chat_id)
            max_days = sett.get("max_days")
            min_days = int(sett.get("min_days") or 1)
            if action == "inc":
                draft["indefinite"] = False
                new_d = draft["days"] + 1
                if max_days is not None and new_d > int(max_days):
                    bot.answer_callback_query(call.id, f"⚠️ Лимит чата: не более {max_days} дн.", show_alert=True)
                    return
                draft["days"] = new_d
            elif action == "dec":
                draft["indefinite"] = False
                new_d = draft["days"] - 1
                if new_d < min_days:
                    bot.answer_callback_query(call.id, f"⚠️ Мин. срок в чате: {min_days} дн.", show_alert=True)
                    return
                draft["days"] = max(1, new_d)
            elif action in ("set1", "set3", "set7", "set14"):
                val = int(action[3:])
                val = max(min_days, val)
                if max_days is not None:
                    val = min(val, int(max_days))
                draft["indefinite"] = False
                draft["days"] = val
            elif action == "inf":
                draft["indefinite"] = True

            text, kb = render_draft_view(draft, token)
            edit_html(chat_id, call.message.message_id, text, reply_markup=kb)
            bot.answer_callback_query(call.id)
            return

        # 2. Конструктор срока для участника (хочу в рест без цифр)
        if data.startswith("srd_"):
            _cleanup_pending()
            parts = data.split("_", 2)
            if len(parts) != 3:
                return
            action, token = parts[1], parts[2]
            with _PENDING_LOCK:
                draft = _PENDING_SELF_DRAFTS.get(token)
            if not draft:
                bot.answer_callback_query(call.id, "⏳ Выбор срока устарел, напиши «хочу в рест» снова.", show_alert=True)
                return
            if user_id != draft["user_id"]:
                bot.answer_callback_query(call.id, "❌ Выбирать срок может только автор заявки!", show_alert=True)
                return

            if action == "noop":
                bot.answer_callback_query(call.id)
                return

            if action == "cancel":
                with _PENDING_LOCK:
                    _PENDING_SELF_DRAFTS.pop(token, None)
                edit_html(chat_id, call.message.message_id, "❌ Заявка на рест отменена.")
                bot.answer_callback_query(call.id, "Отменено")
                return

            if action == "send":
                dur_str = "на неопределённый срок" if draft["indefinite"] else days_label(draft["days"])
                req_token = uuid.uuid4().hex[:10]
                req = {
                    "chat_id": chat_id,
                    "user_id": draft["user_id"],
                    "user_name": draft["user_name"],
                    "duration": dur_str,
                    "reason": draft["reason"],
                    "created_at": time.time(),
                }
                with _PENDING_LOCK:
                    _PENDING_SELF_DRAFTS.pop(token, None)
                    _PENDING_SELF_REQUESTS[req_token] = req
                text_card, kb_card = render_admin_approval_card(req, req_token)
                edit_html(chat_id, call.message.message_id, text_card, reply_markup=kb_card)
                bot.answer_callback_query(call.id, "📩 Заявка отправлена админам!")
                return

            sett = get_chat_settings(chat_id)
            max_days = sett.get("max_days")
            min_days = int(sett.get("min_days") or 1)
            if action == "inc":
                draft["indefinite"] = False
                new_d = draft["days"] + 1
                if max_days is not None and new_d > int(max_days):
                    bot.answer_callback_query(call.id, f"⚠️ Лимит чата: не более {max_days} дн.", show_alert=True)
                    return
                draft["days"] = new_d
            elif action == "dec":
                draft["indefinite"] = False
                new_d = draft["days"] - 1
                if new_d < min_days:
                    bot.answer_callback_query(call.id, f"⚠️ Мин. срок в чате: {min_days} дн.", show_alert=True)
                    return
                draft["days"] = max(1, new_d)
            elif action in ("set1", "set3", "set7", "set14"):
                val = int(action[3:])
                val = max(min_days, val)
                if max_days is not None:
                    val = min(val, int(max_days))
                draft["indefinite"] = False
                draft["days"] = val
            elif action == "inf":
                if not sett.get("allow_indefinite_requests", False):
                    bot.answer_callback_query(call.id, "❌ Бессрочный рест в заявках отключён админами.", show_alert=True)
                    return
                draft["indefinite"] = True

            text, kb = render_self_draft_view(draft, token)
            edit_html(chat_id, call.message.message_id, text, reply_markup=kb)
            bot.answer_callback_query(call.id)
            return

        # 3. Заявка на рест (одобрение/отклонение админом или отмена автором)
        if data.startswith("rreq_"):
            _cleanup_pending()
            parts = data.split("_", 2)
            if len(parts) != 3:
                return
            action, token = parts[1], parts[2]
            with _PENDING_LOCK:
                req = _PENDING_SELF_REQUESTS.get(token)
            if not req:
                bot.answer_callback_query(call.id, "⏳ Заявка уже обработана или устарела.", show_alert=True)
                return

            if action == "cancel":
                if user_id != req["user_id"]:
                    bot.answer_callback_query(call.id, "❌ Отменить свою заявку может только её автор!", show_alert=True)
                    return
                with _PENDING_LOCK:
                    _PENDING_SELF_REQUESTS.pop(token, None)
                u_link = make_link(req["user_name"], req["user_id"], ping=False)
                edit_html(chat_id, call.message.message_id, f"🚫 {u_link} отменил(а) свою заявку на рест.")
                bot.answer_callback_query(call.id, "Заявка отменена")
                return

            if not is_admin(chat_id, user_id):
                bot.answer_callback_query(call.id, "❌ Одобрить или отклонить может только админ!", show_alert=True)
                return

            with _PENDING_LOCK:
                req = _PENDING_SELF_REQUESTS.pop(token, None)
            if not req:
                bot.answer_callback_query(call.id, "⏳ Заявка уже обработана.", show_alert=True)
                return

            sett_req = get_chat_settings(chat_id)
            should_ping = bool(sett_req.get("notify_ping", True))
            u_link = make_link(req["user_name"], req["user_id"], ping=should_ping)
            if action == "deny":
                edit_html(
                    chat_id,
                    call.message.message_id,
                    f"❌ Заявка на рест от {u_link} отклонена (🛡 {html.escape(actor_name)}).",
                )
                bot.answer_callback_query(call.id, "Заявка отклонена")
                return

            max_act = sett_req.get("max_active_rests")
            cur_act_cnt = len(rest_logic.db.get("rests", {}).get(str(chat_id), {}))
            if max_act is not None and cur_act_cnt >= int(max_act):
                bot.answer_callback_query(call.id, f"⚠️ Достигнут лимит чата: одновременно в ресте макс. {max_act} чел.", show_alert=True)
                return
            ok, display_dur, end_ts = apply_rest(
                chat_id,
                req["user_name"],
                req["duration"],
                req["reason"],
                req["user_id"],
                issued_by=actor_name,
            )
            if not ok:
                bot.answer_callback_query(call.id, "❌ Некорректный срок (дата уже прошла).", show_alert=True)
                return
            until_str = format_end_date(end_ts, chat_id=chat_id)
            log_event(
                "РЕСТ ОДОБРЕН",
                f"Чат: <code>{chat_id}</code>\nАдмин: {html.escape(actor_name)}\n"
                f"Пользователь: {make_link(req['user_name'], req['user_id'], ping=False)}\n"
                f"Срок: <b>{html.escape(str(display_dur))}</b> ({html.escape(until_str)})\n"
                f"Причина: {html.escape(str(req['reason']))}",
            )
            edit_html(
                chat_id,
                call.message.message_id,
                f"✅ Заявка одобрена (🛡 {html.escape(actor_name)})! 😺\n"
                f"<blockquote>👤 {u_link}\n"
                f"⏱ <b>{html.escape(str(display_dur))}</b> ({html.escape(until_str)})\n"
                f"📝 <i>{html.escape(str(req['reason']))}</i></blockquote>",
            )
            bot.answer_callback_query(call.id, "✅ Рест выдан!")
            return

        if ":" not in data:
            return
        action_data, owner_id_str = data.rsplit(":", 1)

        # 4. Мой рест: "Я вернулся" и "Моя история"
        if action_data == "myrest_hist":
            if str(user_id) != owner_id_str:
                bot.answer_callback_query(call.id, "❌ Это кнопка другого участника!", show_alert=True)
                return
            _cleanup_pending()
            token = uuid.uuid4().hex[:10]
            view = {
                "chat_id": chat_id,
                "target_name": actor_name,
                "target_id": user_id,
                "page": 0,
                "back_to_myrest": True,
                "created_at": time.time(),
            }
            with _PENDING_LOCK:
                _PENDING_HIST_VIEWS[token] = view
            text, kb = render_history_page(view, token)
            edit_html(chat_id, call.message.message_id, text, reply_markup=kb)
            bot.answer_callback_query(call.id)
            return

        if action_data == "myrest_back":
            if str(user_id) != owner_id_str:
                bot.answer_callback_query(call.id, "❌ Это кнопка другого участника!", show_alert=True)
                return
            if not get_chat_settings(chat_id).get("self_return_enabled", True):
                bot.answer_callback_query(call.id, "❌ Самостоятельное снятие реста отключено админами.", show_alert=True)
                return
            kb = InlineKeyboardMarkup()
            kb.row(
                InlineKeyboardButton("✅ Да, снять рест", callback_data=f"myrest_confirm:{user_id}"),
                InlineKeyboardButton("❌ Нет, оставить", callback_data=f"myrest_keep:{user_id}"),
            )
            edit_html(
                chat_id,
                call.message.message_id,
                "🤔 <b>Точно хочешь досрочно снять с себя рест?</b>",
                reply_markup=kb,
            )
            bot.answer_callback_query(call.id)
            return

        if action_data == "myrest_keep":
            if str(user_id) != owner_id_str:
                bot.answer_callback_query(call.id, "❌ Это кнопка другого участника!", show_alert=True)
                return
            chat_rests = rest_logic.db.get("rests", {}).get(str(chat_id), {})
            in_rest, rest_info, _ = check_user_rest(
                chat_rests,
                user_id=user_id,
                user_name=actor_name,
                username=getattr(call.from_user, "username", None),
            )
            if not in_rest or not rest_info:
                edit_html(chat_id, call.message.message_id, "✅ Ты сейчас не находишься в ресте. 😸")
                bot.answer_callback_query(call.id)
                return
            text, kb = render_my_rest_view(chat_id, user_id, rest_info)
            edit_html(chat_id, call.message.message_id, text, reply_markup=kb)
            bot.answer_callback_query(call.id)
            return

        if action_data == "myrest_confirm":
            if str(user_id) != owner_id_str:
                bot.answer_callback_query(call.id, "❌ Это кнопка другого участника!", show_alert=True)
                return
            if not get_chat_settings(chat_id).get("self_return_enabled", True):
                bot.answer_callback_query(call.id, "❌ Самостоятельное снятие реста отключено админами.", show_alert=True)
                return
            ok, disp_name, resolved_uid = remove_rest(
                chat_id,
                user_id=user_id,
                user_name=actor_name,
                reason="Вернулся досрочно",
                action_type="Снят рест (самостоятельно)",
                by_admin=actor_name,
            )
            if not ok:
                bot.answer_callback_query(call.id, "❌ Рест уже снят.", show_alert=True)
                return
            u_link = make_link(disp_name, resolved_uid, ping=False)
            log_event("РЕСТ СНЯТ (САМ)", f"Чат: <code>{chat_id}</code>\nПользователь: {u_link}")
            edit_html(
                chat_id,
                call.message.message_id,
                f"🎉 С возвращением, {u_link}! Рест с тебя успешно снят. 😺",
            )
            bot.answer_callback_query(call.id, "✅ Рест снят!")
            return

        # 5. Список рестов: обновить / снять
        if action_data == "rest_refresh":
            text, kb = render_rests_list_view(chat_id, user_id)
            edit_html(chat_id, call.message.message_id, text, reply_markup=kb)
            bot.answer_callback_query(call.id, "🔄 Обновлено")
            return

        if action_data == "rest_remove_menu":
            if not is_admin(chat_id, user_id):
                bot.answer_callback_query(call.id, "❌ Только для администраторов чата!", show_alert=True)
                return
            chat_rests = rest_logic.db.get("rests", {}).get(str(chat_id), {})
            if not chat_rests:
                bot.answer_callback_query(call.id, "🌴 В ресте никого нет!", show_alert=True)
                return
            markup = InlineKeyboardMarkup(row_width=1)
            for r_key, info in sort_rests_items(chat_rests):
                u_name = info.get("user_name", r_key)
                markup.add(InlineKeyboardButton(f"❌ Снять: {u_name}", callback_data=f"del_rest_user_{r_key}:{user_id}"))
            markup.add(InlineKeyboardButton("🔙 Назад", callback_data=f"rest_cancel_menu:{user_id}"))
            edit_html(
                chat_id,
                call.message.message_id,
                "🗑 <b>Выберите пользователя для снятия с реста:</b> 😺",
                reply_markup=markup,
            )
            bot.answer_callback_query(call.id)
            return

        if action_data.startswith("del_rest_user_"):
            if not is_admin(chat_id, user_id):
                bot.answer_callback_query(call.id, "❌ Только для администраторов чата!", show_alert=True)
                return
            target_r_key = action_data.replace("del_rest_user_", "", 1)
            str_chat = str(chat_id)
            with db_core.db_lock:
                chat_rests = rest_logic.db.get("rests", {}).get(str_chat, {})
                info = chat_rests.pop(target_r_key, None)
            if info:
                u_name = info.get("user_name", target_r_key)
                t_uid = info.get("user_id")
                add_to_history(
                    str_chat,
                    u_name,
                    "Снят",
                    "Досрочно по кнопке админом",
                    t_uid,
                    "Снят рест (кнопка)",
                    by_admin=actor_name,
                )
                mark_dirty()
                should_ping = bool(get_chat_settings(chat_id).get("notify_ping", True))
                u_link = make_link(u_name, t_uid, ping=should_ping)
                log_event("РЕСТ СНЯТ (КНОПКА)", f"Чат: <code>{chat_id}</code>\nАдмин: {html.escape(actor_name)}\nПользователь: {u_link}")
                bot.answer_callback_query(call.id, f"✅ Рест с {u_name} снят!")
                edit_html(
                    chat_id,
                    call.message.message_id,
                    f"🗑 Рест с {u_link} успешно снят (🛡 {html.escape(actor_name)})! 😺",
                )
            else:
                bot.answer_callback_query(call.id, "❌ Пользователь уже не в ресте!", show_alert=True)
            return

        if action_data == "rest_cancel_menu":
            text, kb = render_rests_list_view(chat_id, user_id)
            edit_html(chat_id, call.message.message_id, text, reply_markup=kb)
            bot.answer_callback_query(call.id)
            return

        # 6. Панель настроек (/rest_settings — страницы 1, 2, сброс и закрытие)
        if action_data.startswith("set_"):
            if not is_admin(chat_id, user_id):
                bot.answer_callback_query(call.id, "❌ Только для администраторов чата!", show_alert=True)
                return

            if action_data == "set_close":
                try:
                    bot.delete_message(chat_id, call.message.message_id)
                except Exception:
                    edit_html(chat_id, call.message.message_id, "⚙️ Меню настроек закрыто.")
                bot.answer_callback_query(call.id, "Закрыто")
                return

            if action_data == "set_reset_ask":
                kb = InlineKeyboardMarkup()
                kb.row(
                    InlineKeyboardButton("✅ Да, сбросить", callback_data=f"set_reset_ok:{user_id}"),
                    InlineKeyboardButton("❌ Отмена", callback_data=f"set_page2:{user_id}"),
                )
                edit_html(
                    chat_id,
                    call.message.message_id,
                    "🔄 <b>Сбросить все настройки рестов этого чата к стандартным?</b>",
                    reply_markup=kb,
                )
                bot.answer_callback_query(call.id)
                return

            if action_data == "set_reset_ok":
                reset_chat_settings(chat_id)
                text, kb = render_settings_markup(chat_id, user_id, page=1)
                edit_html(chat_id, call.message.message_id, text, reply_markup=kb)
                bot.answer_callback_query(call.id, "🔄 Настройки сброшены")
                return

            sett = get_chat_settings(chat_id)
            page = 1

            if action_data == "set_page1":
                page = 1
            elif action_data == "set_page2":
                page = 2
            elif action_data == "set_page3":
                page = 3
            elif action_data == "set_max":
                opts = [None, 7, 14, 30]
                cur = sett.get("max_days")
                sett["max_days"] = opts[(opts.index(cur) + 1) % len(opts)] if cur in opts else None
                page = 1
            elif action_data == "set_min":
                opts = [None, 1, 2, 3]
                cur = sett.get("min_days")
                sett["min_days"] = opts[(opts.index(cur) + 1) % len(opts)] if cur in opts else 1
                page = 1
            elif action_data == "set_remind":
                opts = [0, 15, 30, 60, 120]
                cur = int(sett.get("remind_minutes", 60) or 0)
                sett["remind_minutes"] = opts[(opts.index(cur) + 1) % len(opts)] if cur in opts else 60
                page = 1
            elif action_data == "set_tz":
                opts = [0, 1, 2, 3, 4, 5, 6, 7]
                cur = int(sett.get("tz_offset_hours", 3) or 0)
                sett["tz_offset_hours"] = opts[(opts.index(cur) + 1) % len(opts)] if cur in opts else 2
                page = 1
            elif action_data == "set_digest":
                hours = [8, 9, 10, 12]
                if not sett.get("digest_enabled", False):
                    sett["digest_enabled"] = True
                    sett["digest_hour"] = 9
                else:
                    cur_h = int(sett.get("digest_hour", 9) or 9)
                    if cur_h in hours and hours.index(cur_h) + 1 < len(hours):
                        sett["digest_hour"] = hours[hours.index(cur_h) + 1]
                    else:
                        sett["digest_enabled"] = False
                page = 1
            elif action_data == "set_req":
                sett["self_requests_enabled"] = not bool(sett.get("self_requests_enabled", True))
                page = 2
            elif action_data == "set_cd":
                opts = [0, 3, 7, 14, 30]
                cur = int(sett.get("request_cooldown_days", 0) or 0)
                sett["request_cooldown_days"] = opts[(opts.index(cur) + 1) % len(opts)] if cur in opts else 7
                page = 2
            elif action_data == "set_infreq":
                sett["allow_indefinite_requests"] = not bool(sett.get("allow_indefinite_requests", False))
                page = 2
            elif action_data == "set_reqreason":
                sett["require_reason"] = not bool(sett.get("require_reason", False))
                page = 2
            elif action_data == "set_maxact":
                opts = [None, 3, 5, 10]
                cur = sett.get("max_active_rests")
                sett["max_active_rests"] = opts[(opts.index(cur) + 1) % len(opts)] if cur in opts else 3
                page = 2
            elif action_data == "set_selfret":
                sett["self_return_enabled"] = not bool(sett.get("self_return_enabled", True))
                page = 2
            elif action_data == "set_ping":
                sett["notify_ping"] = not bool(sett.get("notify_ping", True))
                page = 3
            elif action_data == "set_expire":
                sett["expire_notify"] = not bool(sett.get("expire_notify", True))
                page = 3
            elif action_data == "set_issuer":
                sett["show_issuer"] = not bool(sett.get("show_issuer", True))
                page = 3
            elif action_data == "set_mention":
                sett["mention_notify"] = not bool(sett.get("mention_notify", True))
                page = 3
            elif action_data == "set_autodel":
                opts = [0, 30, 60, 120]
                cur = int(sett.get("mention_autodelete_sec", 60) or 0)
                sett["mention_autodelete_sec"] = opts[(opts.index(cur) + 1) % len(opts)] if cur in opts else 60
                page = 3
            else:
                return

            mark_dirty()
            text, kb = render_settings_markup(chat_id, user_id, page=page)
            edit_html(chat_id, call.message.message_id, text, reply_markup=kb)
            bot.answer_callback_query(call.id, "✅ Обновлено")

    @bot.message_handler(
        content_types=[
            "photo", "sticker", "video", "voice", "document", "audio",
            "animation", "video_note", "new_chat_members", "left_chat_member",
        ]
    )
    def handle_non_text_activity(message):
        track_user(getattr(message, "from_user", None))
        reply = getattr(message, "reply_to_message", None)
        if reply and getattr(reply, "from_user", None):
            track_user(reply.from_user)
        for member in getattr(message, "new_chat_members", None) or []:
            track_user(member)
        if getattr(message, "left_chat_member", None):
            track_user(message.left_chat_member)
        _notify_if_mentioned_in_rest(message)

    @bot.message_handler(content_types=["text"])
    def handle_text(message):
        track_user(message.from_user)
        if getattr(message, "reply_to_message", None) and getattr(message.reply_to_message, "from_user", None):
            track_user(message.reply_to_message.from_user)
        text = (message.text or "").strip()
        text_lower = text.lower()
        chat_id = message.chat.id
        str_chat = str(chat_id)
        user_id = message.from_user.id
        actor_name = format_user_name(message.from_user)

        if text_lower.startswith("+рест"):
            if not is_admin(chat_id, user_id):
                return
            target_name, target_id, duration_text, reason, has_explicit_dur = parse_rest_command(message)
            if target_id is not None:
                target_name = enrich_user_from_chat(chat_id, target_id, target_name)
            if not target_name:
                reply_html(
                    message,
                    "💡 Укажите участника или ответьте на его сообщение:\n"
                    "<blockquote><code>+рест @username</code>\n<code>+рест @username 3 дня | причина</code></blockquote>",
                )
                return

            chat_rests = rest_logic.db.get("rests", {}).get(str_chat, {})
            in_rest, cur_info, _ = check_user_rest(chat_rests, user_id=target_id, user_name=target_name)

            if has_explicit_dur and duration_text and not in_rest:
                ok, display_dur, end_ts = apply_rest(
                    chat_id,
                    target_name,
                    duration_text,
                    reason,
                    target_id,
                    issued_by=actor_name,
                )
                if not ok:
                    reply_html(message, "❌ Указанная дата уже прошла. Рест с прошедшей датой не создаётся.")
                    return
                should_ping = bool(get_chat_settings(chat_id).get("notify_ping", True))
                user_link = make_link(target_name, target_id, ping=should_ping)
                until_str = format_end_date(end_ts, chat_id=chat_id)
                log_event(
                    "РЕСТ ВЫДАН",
                    f"Чат: <code>{chat_id}</code>\nАдмин: {html.escape(actor_name)}\n"
                    f"Пользователь: {make_link(target_name, target_id, ping=False)}\n"
                    f"Срок: <b>{html.escape(str(display_dur))}</b> ({html.escape(until_str)})\n"
                    f"Причина: {html.escape(str(reason))}",
                )
                reply_html(
                    message,
                    f"✅ Рест для {user_link} выдан! 😺\n"
                    f"<blockquote>⏱ <b>{html.escape(str(display_dur))}</b> ({html.escape(until_str)})\n"
                    f"📝 <i>{html.escape(str(reason))}</i></blockquote>",
                )
                return

            token = uuid.uuid4().hex[:10]
            sett_chat = get_chat_settings(chat_id)
            min_days = int(sett_chat.get("min_days") or 1)
            default_days = max(1, min_days)
            max_days = sett_chat.get("max_days")
            if max_days is not None:
                default_days = min(default_days, int(max_days))
            draft = {
                "chat_id": chat_id,
                "admin_id": user_id,
                "target_name": target_name,
                "target_id": target_id,
                "reason": reason,
                "days": default_days,
                "indefinite": False,
                "already_in_rest": bool(in_rest and cur_info),
                "current_remaining": format_remaining(cur_info.get("end_time"), chat_id=chat_id) if cur_info else "",
                "current_indefinite": bool(cur_info and cur_info.get("end_time") is None),
                "created_at": time.time(),
            }
            with _PENDING_LOCK:
                _PENDING_REST_DRAFTS[token] = draft
            msg_text, kb = render_draft_view(draft, token)
            reply_html(message, msg_text, reply_markup=kb)
            return

        if text_lower.startswith("рест причина"):
            if not is_admin(chat_id, user_id):
                return
            target_name, target_id, new_reason = parse_reason_update_command(message)
            if target_id is not None:
                target_name = enrich_user_from_chat(chat_id, target_id, target_name)
            if not target_name or not new_reason:
                reply_html(
                    message,
                    "💡 Пример:\n<blockquote><code>рест причина @user учёба</code>\n(или ответом на сообщение)</blockquote>",
                )
                return
            ok, disp_name, resolved_uid = update_rest_reason(
                chat_id,
                new_reason,
                user_id=target_id,
                user_name=target_name,
                by_admin=actor_name,
            )
            if ok:
                u_link = make_link(disp_name, resolved_uid, ping=False)
                reply_html(
                    message,
                    f"✏️ Причина реста для {u_link} обновлена\n"
                    f"<blockquote>📝 <i>{html.escape(new_reason)}</i> (таймер сохранён)</blockquote>",
                )
            else:
                reply_html(message, "❌ Активный рест для этого участника не найден. 😿")
            return

        if text_lower.startswith("-рест"):
            if not is_admin(chat_id, user_id):
                return
            target_id, target_name = resolve_target_from_message(message, text[5:].strip())

            ok, display_name, resolved_uid = remove_rest(
                chat_id,
                user_id=target_id,
                user_name=target_name,
                by_admin=actor_name,
            )
            if ok:
                should_ping = bool(get_chat_settings(chat_id).get("notify_ping", True))
                u_link = make_link(display_name, resolved_uid, ping=should_ping)
                log_event("РЕСТ СНЯТ", f"Чат: <code>{chat_id}</code>\nАдмин: {html.escape(actor_name)}\nПользователь: {u_link}")
                reply_html(message, f"🗑 Рест с {u_link} успешно снят. 😺")
            else:
                reply_html(message, "❌ Рест для указанного пользователя не найден. 😿")
            return

        if text_lower in ("ресты", "рест"):
            resp, markup = render_rests_list_view(chat_id, user_id)
            reply_html(message, resp, reply_markup=markup)
            return

        if text_lower in ("мой рест", "мойрест"):
            _handle_my_rest(message)
            return

        if re.match(r"^(?:хочу\s+в\s+рест|прошу\s+рест|запрос\s+реста)\b", text_lower):
            sett = get_chat_settings(chat_id)
            if not sett.get("self_requests_enabled", True):
                reply_html(message, "❌ Заявки на рест в этом чате отключены администраторами.")
                return

            chat_rests_now = rest_logic.db.get("rests", {}).get(str_chat, {})
            already_in, cur_rest, _ = check_user_rest(
                chat_rests_now,
                user_id=user_id,
                user_name=actor_name,
                username=getattr(message.from_user, "username", None),
            )
            if already_in and cur_rest:
                rem_now = format_remaining(cur_rest.get("end_time"), chat_id=chat_id)
                reply_html(
                    message,
                    f"🌴 Ты уже находишься в ресте! 😺\n"
                    f"<blockquote>⏱ {html.escape(rem_now)}\nПосмотреть детали: <code>мой рест</code></blockquote>",
                )
                return

            max_act = sett.get("max_active_rests")
            if max_act is not None and len(chat_rests_now) >= int(max_act):
                reply_html(
                    message,
                    f"⚠️ Сейчас в ресте уже <b>{len(chat_rests_now)}/{int(max_act)}</b> участников — достигнут лимит чата.",
                )
                return

            allowed, rem_sec = check_request_cooldown(chat_id, user_id)
            if not allowed:
                reply_html(
                    message,
                    f"⏳ Ты недавно уже брал рест.\n"
                    f"<blockquote>Новую заявку можно подать через <b>{format_duration_short(rem_sec)}</b>.</blockquote>",
                )
                return

            dur_opt, reason, has_dur = parse_self_rest_request(message)
            if sett.get("require_reason", False) and (not reason or reason == "Не указана"):
                reply_html(
                    message,
                    "📝 В этом чате нужно обязательно указать причину реста.\n"
                    "<blockquote>Пример: <code>хочу в рест 3 дня | учёба</code> или <code>хочу в рест сессия</code></blockquote>",
                )
                return

            if has_dur and dur_opt:
                is_inf = any(m in dur_opt.lower() for m in rest_logic.INDEFINITE_MARKERS)
                if is_inf and not sett.get("allow_indefinite_requests", False):
                    reply_html(message, "❌ Бессрочный рест нельзя запросить через заявку — укажи конкретный срок.")
                    return
                token = uuid.uuid4().hex[:10]
                req = {
                    "chat_id": chat_id,
                    "user_id": user_id,
                    "user_name": actor_name,
                    "duration": dur_opt,
                    "reason": reason,
                    "created_at": time.time(),
                }
                with _PENDING_LOCK:
                    _PENDING_SELF_REQUESTS[token] = req
                text_card, kb_card = render_admin_approval_card(req, token)
                reply_html(message, text_card, reply_markup=kb_card)
                return

            token = uuid.uuid4().hex[:10]
            min_days = int(sett.get("min_days") or 1)
            default_days = max(1, min_days)
            max_days = sett.get("max_days")
            if max_days is not None:
                default_days = min(default_days, int(max_days))
            draft = {
                "chat_id": chat_id,
                "user_id": user_id,
                "user_name": actor_name,
                "reason": reason,
                "days": default_days,
                "indefinite": False,
                "created_at": time.time(),
            }
            with _PENDING_LOCK:
                _PENDING_SELF_DRAFTS[token] = draft
            msg_text, kb = render_self_draft_view(draft, token)
            reply_html(message, msg_text, reply_markup=kb)
            return

        who_match = re.match(r"^(?:кто\s+ты)(?:\s+(.+))?$", text_lower)
        if who_match:
            target_query = (who_match.group(1) or "").strip()
            target_found_id, target_found_name = resolve_target_from_message(message, target_query)
            if not target_found_id and not target_found_name:
                target_found_name = actor_name
                target_found_id = user_id

            in_rest, rest_info, _ = check_user_rest(
                rest_logic.db.get("rests", {}).get(str_chat, {}),
                user_id=target_found_id,
                user_name=target_found_name,
            )
            if in_rest and rest_info:
                display_name = rest_info.get("user_name", target_found_name or "Пользователь")
                user_link = make_link(display_name, target_found_id or rest_info.get("user_id"), ping=False)
                rem_text = format_remaining(rest_info.get("end_time"), chat_id=chat_id)
                show_issuer = bool(get_chat_settings(chat_id).get("show_issuer", True))
                issued_by = rest_info.get("issued_by") if show_issuer else None
                issuer_line = f"\n🛡 <b>Выдал:</b> {html.escape(str(issued_by))}" if issued_by else ""
                reply_html(
                    message,
                    f"🌴 <b>{user_link} находится в ресте</b> 😺\n"
                    f"<blockquote>"
                    f"⏱ <b>Осталось:</b> {html.escape(rem_text)}\n"
                    f"📝 <b>Причина:</b> {html.escape(str(rest_info.get('reason', 'Не указана')))}{issuer_line}"
                    f"</blockquote>",
                )
            else:
                display_name = target_found_name or "Пользователь"
                user_link = make_link(display_name, target_found_id, ping=False)
                reply_html(message, f"✅ Пользователь {user_link} сейчас не находится в ресте! 😸")
            return

        if text_lower == "история" or text_lower.startswith("история "):
            _handle_history(message, "история")
            return

        if text_lower in ("настройки рестов", "настройки реста"):
            if not is_admin(chat_id, user_id):
                return
            text_msg, kb = render_settings_markup(chat_id, user_id, page=1)
            reply_html(message, text_msg, reply_markup=kb)
            return

        _notify_if_mentioned_in_rest(message)

    return bot


def _start_health_server() -> None:
    """Serve a minimal HTTP 200 endpoint when running as a Web Service (PORT set)."""
    raw_port = os.environ.get("PORT", "").strip()
    if not raw_port:
        return
    try:
        port = int(raw_port)
    except ValueError:
        return

    class _HealthHandler(BaseHTTPRequestHandler):
        def do_GET(self):
            self.send_response(200)
            self.send_header("Content-Type", "text/plain; charset=utf-8")
            self.end_headers()
            self.wfile.write(b"OK")

        def log_message(self, format, *args):
            return

    try:
        server = ThreadingHTTPServer(("0.0.0.0", port), _HealthHandler)
        threading.Thread(target=server.serve_forever, daemon=True).start()
        LOG.info("Healthcheck HTTP server listening on port %s.", port)
    except Exception:
        LOG.exception("Could not start healthcheck HTTP server on port %s.", port)


def main() -> None:
    _configure_logging()
    _start_health_server()
    for problem in config.validate():
        LOG.warning("[CONFIG] %s", problem)

    if not config.BOT_TOKEN:
        LOG.error("[STARTUP] BOT_TOKEN is missing; bot startup aborted.")
        raise SystemExit(1)

    if not config.DATABASE_URL and not config.ALLOW_JSON_BOOTSTRAP:
        LOG.error("[STARTUP] DATABASE_URL is missing and ALLOW_JSON_BOOTSTRAP is disabled.")
        raise SystemExit(1)

    if not _wait_for_single_instance():
        raise SystemExit(1)

    stop_event = threading.Event()

    def _request_shutdown(signum, _frame):
        LOG.info("Shutdown signal %s received; stopping RestBot cleanly.", signum)
        stop_event.set()

    for _sig_name in ("SIGTERM", "SIGINT"):
        _sig = getattr(signal, _sig_name, None)
        if _sig is not None:
            signal.signal(_sig, _request_shutdown)

    try:
        init_db()
        bot = create_bot()

        try:
            bot.remove_webhook()
        except Exception:
            LOG.exception("Could not clear Telegram webhook; continuing to polling.")

        threading.Thread(target=_autosave_worker, args=(stop_event,), daemon=True).start()
        threading.Thread(target=rest_manager_worker, args=(bot, stop_event), daemon=True).start()

        LOG.info("Starting RestBot polling...")
        while not stop_event.is_set():
            if config.DATABASE_URL and not db_core.single_instance_lock_is_alive():
                LOG.error("Neon singleton lock lost; stopping polling.")
                break
            try:
                bot.infinity_polling(
                    timeout=config.POLLING_TIMEOUT,
                    long_polling_timeout=config.POLLING_TIMEOUT,
                    skip_pending=False,
                )
            except KeyboardInterrupt:
                break
            except Exception as exc:
                if _is_telegram_conflict(exc):
                    LOG.error("Telegram 409 Conflict; another instance is running.")
                    stop_event.set()
                    time.sleep(30.0)
                    raise SystemExit(2)
                LOG.exception("Polling error; retrying in 5s.")
                stop_event.wait(5.0)
    finally:
        stop_event.set()
        save_db_now(force=True)
        db_core.release_single_instance_lock()
        LOG.info("RestBot shutdown complete.")


if __name__ == "__main__":
    main()
