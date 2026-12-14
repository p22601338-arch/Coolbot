"""Standalone RestBot entry point and Telegram handlers (v4)."""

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
            bot.send_message(
                config.LOG_CHANNEL_ID,
                f"📌 <b>{html.escape(event_type)}</b>\n{text}",
                parse_mode="HTML",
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

    def render_help_view(tab: str = "user") -> tuple[str, InlineKeyboardMarkup]:
        if tab == "admin":
            text = (
                "🛡 <b>КОМАНДЫ ДЛЯ АДМИНИСТРАТОРОВ</b>\n"
                "━━━━━━━━━━━━━━━━━━━━\n"
                "• <code>+рест @user 3 дня | причина</code> — выдать рест сразу\n"
                "• <code>+рест @user | причина</code> — открыть кнопки выбора срока (или продления)\n"
                "• <code>рест причина @user текст</code> — сменить причину без сброса таймера\n"
                "• <code>-рест @user</code> — досрочно снять рест (можно ответом)\n"
                "• <code>/rest_settings</code> или <code>настройки рестов</code> — настройки чата\n"
                "• <code>/ping</code> — проверить статус и аптайм бота\n\n"
                "<i>💡 Все команды +рест / -рест / рест причина работают и ответом на сообщение участника.</i>"
            )
        else:
            text = (
                "👤 <b>КОМАНДЫ ДЛЯ УЧАСТНИКОВ</b>\n"
                "━━━━━━━━━━━━━━━━━━━━\n"
                "• <code>ресты</code> или <code>рест</code> — кто сейчас в ресте и сколько осталось\n"
                "• <code>мой рест</code> или <code>/myrest</code> — твой рест, история и кнопка «Я вернулся»\n"
                "• <code>хочу в рест</code> — выбрать срок кнопками и отправить заявку админам\n"
                "• <code>хочу в рест 3 дня | причина</code> — отправить заявку сразу\n"
                "• <code>кто ты</code> / <code>кто ты @user</code> — проверить, в ресте ли участник\n"
                "• <code>история</code> или <code>/history</code> — история рестов"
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
        remind_mins = int(sett.get("remind_minutes", 60) or 0)
        tz_off = int(sett.get("tz_offset_hours", 3) or 0)
        digest_on = bool(sett.get("digest_enabled", False))
        digest_h = int(sett.get("digest_hour", 9) or 9)
        req_on = bool(sett.get("self_requests_enabled", True))
        cd_days = int(sett.get("request_cooldown_days", 0) or 0)
        inf_req_on = bool(sett.get("allow_indefinite_requests", False))
        self_ret_on = bool(sett.get("self_return_enabled", True))
        mention_on = bool(sett.get("mention_notify", True))
        autodel_s = int(sett.get("mention_autodelete_sec", 60) or 0)

        max_text = f"{max_days} дн." if max_days is not None else "Без лимита"
        remind_text = f"{remind_mins} мин." if remind_mins > 0 else "Выкл"
        tz_text = tz_label(tz_off)
        digest_text = f"{digest_h:02d}:00" if digest_on else "Выкл"
        cd_text = f"{cd_days} дн." if cd_days > 0 else "Выкл"
        autodel_text = f"{autodel_s} сек." if autodel_s > 0 else "Выкл"

        kb = InlineKeyboardMarkup(row_width=1)
        if page == 1:
            text = (
                "⚙️ <b>НАСТРОЙКИ РЕСТОВ (1/2 — Сроки и время)</b>\n"
                "━━━━━━━━━━━━━━━━━━━━\n"
                f"⏱ <b>Макс. срок:</b> {max_text}\n"
                "<i>Ограничивает максимальную длину одного реста.</i>\n\n"
                f"🔔 <b>Напоминание до конца:</b> {remind_text}\n"
                "<i>За сколько минут предупреждать в чат об окончании реста.</i>\n\n"
                f"🌍 <b>Часовой пояс:</b> {tz_text}\n"
                "<i>По этому времени считаются даты окончания и утренняя сводка.</i>\n\n"
                f"☀️ <b>Утренняя сводка:</b> {digest_text}\n"
                "<i>Тихий список всех отдыхающих раз в день (молчит, если список пуст).</i>"
            )
            kb.add(
                InlineKeyboardButton(f"⏱ Лимит дней: {max_text}", callback_data=f"set_max:{user_id}"),
                InlineKeyboardButton(f"🔔 Напоминание: {remind_text}", callback_data=f"set_remind:{user_id}"),
                InlineKeyboardButton(f"🌍 Часовой пояс: {tz_text}", callback_data=f"set_tz:{user_id}"),
                InlineKeyboardButton(f"☀️ Утренняя сводка: {digest_text}", callback_data=f"set_digest:{user_id}"),
            )
            kb.row(
                InlineKeyboardButton("➡️ Функции и права (2/2)", callback_data=f"set_page2:{user_id}"),
                InlineKeyboardButton("✖️ Закрыть", callback_data=f"set_close:{user_id}"),
            )
        else:
            text = (
                "⚙️ <b>НАСТРОЙКИ РЕСТОВ (2/2 — Функции и права)</b>\n"
                "━━━━━━━━━━━━━━━━━━━━\n"
                f"📩 <b>Заявки «хочу в рест»:</b> {'Вкл' if req_on else 'Выкл'}\n"
                "<i>Разрешает участникам самим просить рест с одобрением админа.</i>\n\n"
                f"⏳ <b>Кулдаун заявок:</b> {cd_text}\n"
                "<i>Пауза между рестами для заявок участников (админов не ограничивает).</i>\n\n"
                f"♾ <b>Бессрочный в заявках:</b> {'Вкл' if inf_req_on else 'Выкл'}\n"
                "<i>Можно ли просить бессрочный рест через «хочу в рест».</i>\n\n"
                f"🚶 <b>Кнопка «Я вернулся»:</b> {'Вкл' if self_ret_on else 'Выкл'}\n"
                "<i>Разрешает участнику самому досрочно снять свой рест.</i>\n\n"
                f"💬 <b>Подсказка при теге:</b> {'Вкл' if mention_on else 'Выкл'}\n"
                "<i>Бот подсказывает, если тегнули или ответили человеку в ресте.</i>\n\n"
                f"🧹 <b>Автоудаление подсказок:</b> {autodel_text}\n"
                "<i>Через сколько секунд подсказка сама удаляется из чата.</i>"
            )
            kb.add(
                InlineKeyboardButton(f"📩 Заявки участников: {'Вкл' if req_on else 'Выкл'}", callback_data=f"set_req:{user_id}"),
                InlineKeyboardButton(f"⏳ Кулдаун заявок: {cd_text}", callback_data=f"set_cd:{user_id}"),
                InlineKeyboardButton(f"♾ Бессрочный в заявках: {'Вкл' if inf_req_on else 'Выкл'}", callback_data=f"set_infreq:{user_id}"),
                InlineKeyboardButton(f"🚶 Кнопка «Я вернулся»: {'Вкл' if self_ret_on else 'Выкл'}", callback_data=f"set_selfret:{user_id}"),
                InlineKeyboardButton(f"💬 Подсказка при теге: {'Вкл' if mention_on else 'Выкл'}", callback_data=f"set_mention:{user_id}"),
                InlineKeyboardButton(f"🧹 Автоудаление подсказок: {autodel_text}", callback_data=f"set_autodel:{user_id}"),
                InlineKeyboardButton("🔄 Сбросить по умолчанию", callback_data=f"set_reset_ask:{user_id}"),
            )
            kb.row(
                InlineKeyboardButton("⬅️ Сроки и время (1/2)", callback_data=f"set_page1:{user_id}"),
                InlineKeyboardButton("✖️ Закрыть", callback_data=f"set_close:{user_id}"),
            )
        return text, kb

    def render_rests_list_view(chat_id: int, viewer_id: int) -> tuple[str, InlineKeyboardMarkup | None]:
        chat_rests = rest_logic.db.get("rests", {}).get(str(chat_id), {})
        if not chat_rests:
            return "🌴 В данный момент никто не находится в ресте. 😸", None

        now_ts = time.time()
        ordered = sort_rests_items(chat_rests)
        lines = [
            f"📋 <b>СПИСОК АКТИВНЫХ РЕСТОВ ({len(ordered)}):</b> 😺",
            "━━━━━━━━━━━━━━━━━━━━",
        ]
        for r_key, info in ordered:
            u_name = info.get("user_name", r_key)
            u_id = info.get("user_id")
            rem = format_remaining(info.get("end_time"), now_ts=now_ts, chat_id=chat_id)
            reason = html.escape(str(info.get("reason", "Не указана")))
            issued_by = info.get("issued_by")
            issuer_part = f" | Выдал: {html.escape(str(issued_by))}" if issued_by else ""
            lines.append(
                f"• {make_link(u_name, u_id, ping=False)} — {html.escape(rem)}\n"
                f"  <i>Причина: {reason}{issuer_part}</i>"
            )
        lines.append("━━━━━━━━━━━━━━━━━━━━")

        markup = InlineKeyboardMarkup()
        buttons = [InlineKeyboardButton("🔄 Обновить", callback_data=f"rest_refresh:{viewer_id}")]
        if is_admin(chat_id, viewer_id):
            buttons.append(InlineKeyboardButton("🗑 Снять рест", callback_data=f"rest_remove_menu:{viewer_id}"))
        markup.row(*buttons)
        return "\n".join(lines), markup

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

        lines = [
            f"📜 <b>ИСТОРИЯ РЕСТОВ: {make_link(clean_u, view.get('target_id'), ping=False)}</b> ({total})",
            "━━━━━━━━━━━━━━━━━━━━",
        ]
        for idx, item in enumerate(chunk, start + 1):
            by_str = f" | Кем: {html.escape(str(item['by']))}" if item.get("by") else ""
            lines.append(
                f"<b>{idx}. {html.escape(str(item.get('action', 'Рест')))}</b> ({html.escape(str(item.get('date', '—')))})\n"
                f"⏱ <code>{html.escape(str(item.get('duration', '—')))}</code> | "
                f"<i>{html.escape(str(item.get('reason', 'Не указана')))}</i>{by_str}"
            )
        lines.append("━━━━━━━━━━━━━━━━━━━━")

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
        return "\n".join(lines), (kb if kb.keyboard else None)

    def render_draft_view(draft: dict, token: str) -> tuple[str, InlineKeyboardMarkup]:
        u_link = make_link(draft["target_name"], draft["target_id"], ping=False)
        reason_html = html.escape(str(draft["reason"]))
        dur_label = "♾ Бессрочно" if draft["indefinite"] else f"📅 {days_label(draft['days'])}"

        header = "🌴 <b>ВЫДАЧА РЕСТА</b>"
        extra = ""
        if draft.get("already_in_rest"):
            header = "🔄 <b>УЧАСТНИК УЖЕ В РЕСТЕ</b>"
            extra = f"\n⏳ <b>Сейчас:</b> {html.escape(draft['current_remaining'])}"

        text = (
            f"{header}\n"
            "━━━━━━━━━━━━━━━━━━━━\n"
            f"👤 <b>Участник:</b> {u_link}{extra}\n"
            f"📝 <b>Причина:</b> {reason_html}\n"
            f"⏱ <b>Выбрано:</b> <b>{dur_label}</b>"
        )

        kb = InlineKeyboardMarkup()
        kb.row(
            InlineKeyboardButton("➖ 1 день", callback_data=f"rd_dec_{token}"),
            InlineKeyboardButton(dur_label, callback_data=f"rd_noop_{token}"),
            InlineKeyboardButton("➕ 1 день", callback_data=f"rd_inc_{token}"),
        )
        kb.row(
            InlineKeyboardButton("1 день", callback_data=f"rd_set1_{token}"),
            InlineKeyboardButton("3 дня", callback_data=f"rd_set3_{token}"),
            InlineKeyboardButton("7 дней", callback_data=f"rd_set7_{token}"),
            InlineKeyboardButton("♾ Бессрочно", callback_data=f"rd_inf_{token}"),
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
        dur_label = "♾ Бессрочно" if draft["indefinite"] else f"📅 {days_label(draft['days'])}"
        allow_inf = bool(get_chat_settings(draft["chat_id"]).get("allow_indefinite_requests", False))

        text = (
            "📩 <b>ВЫБОР СРОКА ДЛЯ ЗАЯВКИ</b>\n"
            "━━━━━━━━━━━━━━━━━━━━\n"
            f"👤 <b>Участник:</b> {u_link}\n"
            f"📝 <b>Причина:</b> {reason_html}\n"
            f"⏱ <b>Срок:</b> <b>{dur_label}</b>"
        )
        kb = InlineKeyboardMarkup()
        kb.row(
            InlineKeyboardButton("➖ 1 день", callback_data=f"srd_dec_{token}"),
            InlineKeyboardButton(dur_label, callback_data=f"srd_noop_{token}"),
            InlineKeyboardButton("➕ 1 день", callback_data=f"srd_inc_{token}"),
        )
        presets = [
            InlineKeyboardButton("1 день", callback_data=f"srd_set1_{token}"),
            InlineKeyboardButton("3 дня", callback_data=f"srd_set3_{token}"),
            InlineKeyboardButton("7 дней", callback_data=f"srd_set7_{token}"),
        ]
        if allow_inf:
            presets.append(InlineKeyboardButton("♾ Бессрочно", callback_data=f"srd_inf_{token}"))
        kb.row(*presets)
        kb.row(
            InlineKeyboardButton("📩 Отправить админам", callback_data=f"srd_send_{token}"),
            InlineKeyboardButton("❌ Отмена", callback_data=f"srd_cancel_{token}"),
        )
        return text, kb

    def render_admin_approval_card(req: dict, token: str) -> tuple[str, InlineKeyboardMarkup]:
        u_link = make_link(req["user_name"], req["user_id"], ping=False)
        text = (
            "📩 <b>ЗАЯВКА НА РЕСТ</b>\n"
            "━━━━━━━━━━━━━━━━━━━━\n"
            f"👤 <b>Участник:</b> {u_link}\n"
            f"⏱ <b>Срок:</b> {html.escape(str(req['duration']))}\n"
            f"📝 <b>Причина:</b> {html.escape(str(req['reason']))}"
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
        issued_by = rest_info.get("issued_by")
        issuer_line = f"\n🛡 <b>Выдал:</b> {html.escape(str(issued_by))}" if issued_by else ""
        text = (
            f"🌴 <b>ТВОЙ РЕСТ ({u_link})</b>\n"
            "━━━━━━━━━━━━━━━━━━━━\n"
            f"⏱ <b>Когда закончится:</b> {html.escape(rem_text)}\n"
            f"📝 <b>Причина:</b> {reason_html}{issuer_line}"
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

        candidates = []
        reply = getattr(message, "reply_to_message", None)
        if reply and getattr(reply, "from_user", None) and not getattr(reply.from_user, "is_bot", False):
            ru = reply.from_user
            if ru.id != message.from_user.id:
                candidates.append((ru.id, format_user_name(ru)))

        text = message.text or ""
        for tag in re.findall(r"@([a-zA-Z0-9_]{3,32})", text):
            uid, uname = resolve_user_from_string(tag)
            if uid != message.from_user.id:
                candidates.append((uid, uname or tag))

        for m_id in re.findall(r"tg://(?:openmessage\?user_id=|user\?id=)(\d+)", text):
            uid = int(m_id)
            if uid != message.from_user.id:
                _, uname = resolve_user_from_string(str(uid))
                candidates.append((uid, uname))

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
                sent = bot.reply_to(
                    message,
                    f"🌴 {u_link} сейчас в ресте ({html.escape(rem_text)}, причина: <i>{reason_html}</i>).",
                    parse_mode="HTML",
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
                bot.send_message(
                    chat.id,
                    "🌴 <b>Привет! Я бот для учёта рестов.</b>\n"
                    "━━━━━━━━━━━━━━━━━━━━\n"
                    "1. Выдайте мне права <b>администратора</b> (для проверки прав и автоудаления подсказок).\n"
                    "2. Настройте часовой пояс, лимиты и функции командой <code>/rest_settings</code>.\n"
                    "3. Список всех команд: <code>/help</code>.",
                    parse_mode="HTML",
                )
        except Exception:
            pass

    @bot.message_handler(commands=["start", "help"])
    def cmd_help(message):
        track_user(message.from_user)
        text, kb = render_help_view("user")
        bot.reply_to(message, text, reply_markup=kb, parse_mode="HTML")

    @bot.message_handler(commands=["ping"])
    def cmd_ping(message):
        track_user(message.from_user)
        chat_id = message.chat.id
        uptime = format_duration_short(time.time() - BOT_STARTED_AT)
        active_cnt = len(rest_logic.db.get("rests", {}).get(str(chat_id), {}))
        sett = get_chat_settings(chat_id)
        tz_str = tz_label(int(sett.get("tz_offset_hours", 3) or 0))
        db_mode = "Neon PostgreSQL" if config.DATABASE_URL else "Локальный JSON"
        bot.reply_to(
            message,
            "🏓 <b>Бот в сети!</b>\n"
            "━━━━━━━━━━━━━━━━━━━━\n"
            f"⏱ <b>Аптайм:</b> {html.escape(uptime)}\n"
            f"🌴 <b>Активных рестов в чате:</b> {active_cnt}\n"
            f"🌍 <b>Часовой пояс чата:</b> {html.escape(tz_str)}\n"
            f"💾 <b>Хранилище:</b> {db_mode}",
            parse_mode="HTML",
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
            bot.reply_to(message, "❌ Настройки доступны только администраторам чата.")
            return
        text, kb = render_settings_markup(message.chat.id, message.from_user.id, page=1)
        bot.reply_to(message, text, reply_markup=kb, parse_mode="HTML")

    def _handle_my_rest(message):
        chat_id = message.chat.id
        user_id = message.from_user.id
        u_name = format_user_name(message.from_user)
        chat_rests = rest_logic.db.get("rests", {}).get(str(chat_id), {})
        in_rest, rest_info, _ = check_user_rest(chat_rests, user_id=user_id, user_name=u_name)
        if not in_rest or not rest_info:
            kb = InlineKeyboardMarkup()
            kb.add(InlineKeyboardButton("📜 Моя история", callback_data=f"myrest_hist:{user_id}"))
            bot.reply_to(message, "✅ Ты сейчас не находишься в ресте! 😸", reply_markup=kb)
            return
        text, kb = render_my_rest_view(chat_id, user_id, rest_info)
        bot.reply_to(message, text, reply_markup=kb, parse_mode="HTML")

    def _handle_history(message, prefix: str):
        chat_id = message.chat.id
        target_user = None
        target_user_id = None

        if message.reply_to_message and message.reply_to_message.from_user:
            u = message.reply_to_message.from_user
            track_user(u)
            target_user = format_user_name(u)
            target_user_id = u.id
        else:
            raw_arg = re.sub(rf"^{re.escape(prefix)}\s*", "", message.text or "", flags=re.IGNORECASE).strip()
            if raw_arg:
                target_user_id, target_user = resolve_user_from_string(raw_arg)
            else:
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
        bot.reply_to(message, text, reply_markup=kb, parse_mode="HTML")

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
            try:
                bot.edit_message_text(
                    text,
                    chat_id=chat_id,
                    message_id=call.message.message_id,
                    reply_markup=kb,
                    parse_mode="HTML",
                )
            except Exception:
                pass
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
            try:
                bot.edit_message_text(
                    text,
                    chat_id=chat_id,
                    message_id=call.message.message_id,
                    reply_markup=kb,
                    parse_mode="HTML",
                )
            except Exception:
                pass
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
                try:
                    bot.edit_message_text("❌ Выдача реста отменена.", chat_id=chat_id, message_id=call.message.message_id)
                except Exception:
                    pass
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
                u_link = make_link(draft["target_name"], draft["target_id"], ping=True)
                rem_str = format_remaining(info.get("end_time"), chat_id=chat_id)
                log_event("РЕСТ ПРОДЛЁН", f"Чат: <code>{chat_id}</code>\nАдмин: {html.escape(actor_name)}\nПользователь: {u_link}\n+{days_label(add_d)}")
                try:
                    bot.edit_message_text(
                        f"✅ Рест для {u_link} продлён на <b>{days_label(add_d)}</b>!\n"
                        f"⏱ Теперь: {html.escape(rem_str)}",
                        chat_id=chat_id,
                        message_id=call.message.message_id,
                        parse_mode="HTML",
                    )
                except Exception:
                    pass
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
                u_link = make_link(draft["target_name"], draft["target_id"], ping=True)
                until_str = format_end_date(end_ts, chat_id=chat_id)
                log_event(
                    "РЕСТ ВЫДАН",
                    f"Чат: <code>{chat_id}</code>\nАдмин: {html.escape(actor_name)}\n"
                    f"Пользователь: {make_link(draft['target_name'], draft['target_id'], ping=False)}\n"
                    f"Срок: <b>{html.escape(str(display_dur))}</b> ({html.escape(until_str)})\n"
                    f"Причина: {html.escape(str(draft['reason']))}",
                )
                try:
                    bot.edit_message_text(
                        f"✅ Рест для {u_link} добавлен на <b>{html.escape(str(display_dur))}</b> "
                        f"({html.escape(until_str)})\n"
                        f"📝 Причина: <i>{html.escape(str(draft['reason']))}</i> 😺",
                        chat_id=chat_id,
                        message_id=call.message.message_id,
                        parse_mode="HTML",
                    )
                except Exception:
                    pass
                bot.answer_callback_query(call.id, "✅ Рест выдан!")
                return

            max_days = get_chat_settings(chat_id).get("max_days")
            if action == "inc":
                draft["indefinite"] = False
                new_d = draft["days"] + 1
                if max_days is not None and new_d > int(max_days):
                    bot.answer_callback_query(call.id, f"⚠️ Лимит чата: не более {max_days} дн.", show_alert=True)
                    return
                draft["days"] = new_d
            elif action == "dec":
                draft["indefinite"] = False
                draft["days"] = max(1, draft["days"] - 1)
            elif action == "set1":
                draft["indefinite"] = False
                draft["days"] = 1
            elif action == "set3":
                draft["indefinite"] = False
                draft["days"] = min(3, int(max_days)) if max_days is not None else 3
            elif action == "set7":
                draft["indefinite"] = False
                draft["days"] = min(7, int(max_days)) if max_days is not None else 7
            elif action == "inf":
                draft["indefinite"] = True

            text, kb = render_draft_view(draft, token)
            try:
                bot.edit_message_text(
                    text,
                    chat_id=chat_id,
                    message_id=call.message.message_id,
                    reply_markup=kb,
                    parse_mode="HTML",
                )
            except Exception:
                pass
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
                try:
                    bot.edit_message_text("❌ Заявка на рест отменена.", chat_id=chat_id, message_id=call.message.message_id)
                except Exception:
                    pass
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
                try:
                    bot.edit_message_text(
                        text_card,
                        chat_id=chat_id,
                        message_id=call.message.message_id,
                        reply_markup=kb_card,
                        parse_mode="HTML",
                    )
                except Exception:
                    pass
                bot.answer_callback_query(call.id, "📩 Заявка отправлена админам!")
                return

            sett = get_chat_settings(chat_id)
            max_days = sett.get("max_days")
            if action == "inc":
                draft["indefinite"] = False
                new_d = draft["days"] + 1
                if max_days is not None and new_d > int(max_days):
                    bot.answer_callback_query(call.id, f"⚠️ Лимит чата: не более {max_days} дн.", show_alert=True)
                    return
                draft["days"] = new_d
            elif action == "dec":
                draft["indefinite"] = False
                draft["days"] = max(1, draft["days"] - 1)
            elif action == "set1":
                draft["indefinite"] = False
                draft["days"] = 1
            elif action == "set3":
                draft["indefinite"] = False
                draft["days"] = min(3, int(max_days)) if max_days is not None else 3
            elif action == "set7":
                draft["indefinite"] = False
                draft["days"] = min(7, int(max_days)) if max_days is not None else 7
            elif action == "inf":
                if not sett.get("allow_indefinite_requests", False):
                    bot.answer_callback_query(call.id, "❌ Бессрочный рест в заявках отключён админами.", show_alert=True)
                    return
                draft["indefinite"] = True

            text, kb = render_self_draft_view(draft, token)
            try:
                bot.edit_message_text(
                    text,
                    chat_id=chat_id,
                    message_id=call.message.message_id,
                    reply_markup=kb,
                    parse_mode="HTML",
                )
            except Exception:
                pass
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
                try:
                    bot.edit_message_text(
                        f"🚫 {u_link} отменил(а) свою заявку на рест.",
                        chat_id=chat_id,
                        message_id=call.message.message_id,
                        parse_mode="HTML",
                    )
                except Exception:
                    pass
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

            u_link = make_link(req["user_name"], req["user_id"], ping=True)
            if action == "deny":
                try:
                    bot.edit_message_text(
                        f"❌ Заявка на рест от {u_link} отклонена ({html.escape(actor_name)}).",
                        chat_id=chat_id,
                        message_id=call.message.message_id,
                        parse_mode="HTML",
                    )
                except Exception:
                    pass
                bot.answer_callback_query(call.id, "Заявка отклонена")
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
            try:
                bot.edit_message_text(
                    f"✅ Заявка одобрена ({html.escape(actor_name)})! Рест для {u_link} выдан на "
                    f"<b>{html.escape(str(display_dur))}</b> ({html.escape(until_str)})\n"
                    f"📝 Причина: <i>{html.escape(str(req['reason']))}</i> 😺",
                    chat_id=chat_id,
                    message_id=call.message.message_id,
                    parse_mode="HTML",
                )
            except Exception:
                pass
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
            try:
                bot.edit_message_text(
                    text,
                    chat_id=chat_id,
                    message_id=call.message.message_id,
                    reply_markup=kb,
                    parse_mode="HTML",
                )
            except Exception:
                pass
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
            try:
                bot.edit_message_text(
                    "🤔 <b>Точно хочешь досрочно снять с себя рест?</b>",
                    chat_id=chat_id,
                    message_id=call.message.message_id,
                    reply_markup=kb,
                    parse_mode="HTML",
                )
            except Exception:
                pass
            bot.answer_callback_query(call.id)
            return

        if action_data == "myrest_keep":
            if str(user_id) != owner_id_str:
                bot.answer_callback_query(call.id, "❌ Это кнопка другого участника!", show_alert=True)
                return
            chat_rests = rest_logic.db.get("rests", {}).get(str(chat_id), {})
            in_rest, rest_info, _ = check_user_rest(chat_rests, user_id=user_id, user_name=actor_name)
            if not in_rest or not rest_info:
                try:
                    bot.edit_message_text("✅ Ты сейчас не находишься в ресте.", chat_id=chat_id, message_id=call.message.message_id)
                except Exception:
                    pass
                bot.answer_callback_query(call.id)
                return
            text, kb = render_my_rest_view(chat_id, user_id, rest_info)
            try:
                bot.edit_message_text(text, chat_id=chat_id, message_id=call.message.message_id, reply_markup=kb, parse_mode="HTML")
            except Exception:
                pass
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
            try:
                bot.edit_message_text(
                    f"🎉 С возвращением, {u_link}! Рест с тебя успешно снят. 😺",
                    chat_id=chat_id,
                    message_id=call.message.message_id,
                    parse_mode="HTML",
                )
            except Exception:
                pass
            bot.answer_callback_query(call.id, "✅ Рест снят!")
            return

        # 5. Список рестов: обновить / снять
        if action_data == "rest_refresh":
            text, kb = render_rests_list_view(chat_id, user_id)
            try:
                bot.edit_message_text(
                    text,
                    chat_id=chat_id,
                    message_id=call.message.message_id,
                    reply_markup=kb,
                    parse_mode="HTML",
                )
            except Exception:
                pass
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
            try:
                bot.edit_message_text(
                    "🗑 <b>ВЫБЕРИТЕ ПОЛЬЗОВАТЕЛЯ ДЛЯ СНЯТИЯ С РЕСТА:</b> 😺\n━━━━━━━━━━━━━━━━━━━━",
                    chat_id=chat_id,
                    message_id=call.message.message_id,
                    reply_markup=markup,
                    parse_mode="HTML",
                )
            except Exception:
                pass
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
                u_link = make_link(u_name, t_uid, ping=True)
                log_event("РЕСТ СНЯТ (КНОПКА)", f"Чат: <code>{chat_id}</code>\nАдмин: {html.escape(actor_name)}\nПользователь: {u_link}")
                bot.answer_callback_query(call.id, f"✅ Рест с {u_name} снят!")
                try:
                    bot.edit_message_text(
                        f"🗑 Рест с {u_link} успешно снят ({html.escape(actor_name)})! 😺",
                        chat_id=chat_id,
                        message_id=call.message.message_id,
                        parse_mode="HTML",
                    )
                except Exception:
                    pass
            else:
                bot.answer_callback_query(call.id, "❌ Пользователь уже не в ресте!", show_alert=True)
            return

        if action_data == "rest_cancel_menu":
            text, kb = render_rests_list_view(chat_id, user_id)
            try:
                bot.edit_message_text(
                    text,
                    chat_id=chat_id,
                    message_id=call.message.message_id,
                    reply_markup=kb,
                    parse_mode="HTML",
                )
            except Exception:
                pass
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
                    try:
                        bot.edit_message_text("⚙️ Меню настроек закрыто.", chat_id=chat_id, message_id=call.message.message_id)
                    except Exception:
                        pass
                bot.answer_callback_query(call.id, "Закрыто")
                return

            if action_data == "set_reset_ask":
                kb = InlineKeyboardMarkup()
                kb.row(
                    InlineKeyboardButton("✅ Да, сбросить", callback_data=f"set_reset_ok:{user_id}"),
                    InlineKeyboardButton("❌ Отмена", callback_data=f"set_page2:{user_id}"),
                )
                try:
                    bot.edit_message_text(
                        "🔄 <b>Сбросить все настройки рестов этого чата к стандартным?</b>",
                        chat_id=chat_id,
                        message_id=call.message.message_id,
                        reply_markup=kb,
                        parse_mode="HTML",
                    )
                except Exception:
                    pass
                bot.answer_callback_query(call.id)
                return

            if action_data == "set_reset_ok":
                reset_chat_settings(chat_id)
                text, kb = render_settings_markup(chat_id, user_id, page=1)
                try:
                    bot.edit_message_text(
                        text,
                        chat_id=chat_id,
                        message_id=call.message.message_id,
                        reply_markup=kb,
                        parse_mode="HTML",
                    )
                except Exception:
                    pass
                bot.answer_callback_query(call.id, "🔄 Настройки сброшены")
                return

            sett = get_chat_settings(chat_id)
            page = 1

            if action_data == "set_page1":
                page = 1
            elif action_data == "set_page2":
                page = 2
            elif action_data == "set_max":
                opts = [None, 7, 14, 30]
                cur = sett.get("max_days")
                sett["max_days"] = opts[(opts.index(cur) + 1) % len(opts)] if cur in opts else None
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
            elif action_data == "set_selfret":
                sett["self_return_enabled"] = not bool(sett.get("self_return_enabled", True))
                page = 2
            elif action_data == "set_mention":
                sett["mention_notify"] = not bool(sett.get("mention_notify", True))
                page = 2
            elif action_data == "set_autodel":
                opts = [0, 30, 60, 120]
                cur = int(sett.get("mention_autodelete_sec", 60) or 0)
                sett["mention_autodelete_sec"] = opts[(opts.index(cur) + 1) % len(opts)] if cur in opts else 60
                page = 2
            else:
                return

            mark_dirty()
            text, kb = render_settings_markup(chat_id, user_id, page=page)
            try:
                bot.edit_message_text(
                    text,
                    chat_id=chat_id,
                    message_id=call.message.message_id,
                    reply_markup=kb,
                    parse_mode="HTML",
                )
            except Exception:
                pass
            bot.answer_callback_query(call.id, "✅ Обновлено")

    @bot.message_handler(content_types=["text"])
    def handle_text(message):
        track_user(message.from_user)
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
            if not target_name:
                bot.reply_to(
                    message,
                    "💡 Укажите участника или ответьте на его сообщение:\n"
                    "<code>+рест @username</code> или <code>+рест @username 3 дня | причина</code>",
                    parse_mode="HTML",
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
                    bot.reply_to(
                        message,
                        "❌ Указанная дата уже прошла. Рест с прошедшей датой не создаётся.",
                        parse_mode="HTML",
                    )
                    return
                user_link = make_link(target_name, target_id, ping=True)
                until_str = format_end_date(end_ts, chat_id=chat_id)
                log_event(
                    "РЕСТ ВЫДАН",
                    f"Чат: <code>{chat_id}</code>\nАдмин: {html.escape(actor_name)}\n"
                    f"Пользователь: {make_link(target_name, target_id, ping=False)}\n"
                    f"Срок: <b>{html.escape(str(display_dur))}</b> ({html.escape(until_str)})\n"
                    f"Причина: {html.escape(str(reason))}",
                )
                bot.reply_to(
                    message,
                    f"✅ Рест для {user_link} добавлен на <b>{html.escape(str(display_dur))}</b> "
                    f"({html.escape(until_str)})\n"
                    f"📝 Причина: <i>{html.escape(str(reason))}</i> 😺",
                    parse_mode="HTML",
                )
                return

            token = uuid.uuid4().hex[:10]
            default_days = 1
            max_days = get_chat_settings(chat_id).get("max_days")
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
            bot.reply_to(message, msg_text, reply_markup=kb, parse_mode="HTML")
            return

        if text_lower.startswith("рест причина"):
            if not is_admin(chat_id, user_id):
                return
            target_name, target_id, new_reason = parse_reason_update_command(message)
            if not target_name or not new_reason:
                bot.reply_to(
                    message,
                    "💡 Пример: <code>рест причина @user учёба</code> (или ответом на сообщение).",
                    parse_mode="HTML",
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
                bot.reply_to(
                    message,
                    f"✏️ Причина реста для {u_link} обновлена: <i>{html.escape(new_reason)}</i> (таймер сохранён).",
                    parse_mode="HTML",
                )
            else:
                bot.reply_to(message, "❌ Активный рест для этого участника не найден.")
            return

        if text_lower.startswith("-рест"):
            if not is_admin(chat_id, user_id):
                return
            target_name = None
            target_id = None
            if message.reply_to_message and message.reply_to_message.from_user:
                u = message.reply_to_message.from_user
                track_user(u)
                target_name = format_user_name(u)
                target_id = u.id
            else:
                raw_arg = text[5:].strip()
                if raw_arg:
                    target_id, target_name = resolve_user_from_string(raw_arg)

            ok, display_name, resolved_uid = remove_rest(
                chat_id,
                user_id=target_id,
                user_name=target_name,
                by_admin=actor_name,
            )
            if ok:
                u_link = make_link(display_name, resolved_uid, ping=True)
                log_event("РЕСТ СНЯТ", f"Чат: <code>{chat_id}</code>\nАдмин: {html.escape(actor_name)}\nПользователь: {u_link}")
                bot.reply_to(message, f"🗑 Рест с {u_link} успешно снят. 😺", parse_mode="HTML")
            else:
                bot.reply_to(message, "❌ Рест для указанного пользователя не найден. 😿", parse_mode="HTML")
            return

        if text_lower in ("ресты", "рест"):
            resp, markup = render_rests_list_view(chat_id, user_id)
            bot.reply_to(message, resp, reply_markup=markup, parse_mode="HTML")
            return

        if text_lower in ("мой рест", "мойрест"):
            _handle_my_rest(message)
            return

        if re.match(r"^(?:хочу\s+в\s+рест|прошу\s+рест|запрос\s+реста)\b", text_lower):
            sett = get_chat_settings(chat_id)
            if not sett.get("self_requests_enabled", True):
                bot.reply_to(message, "❌ Заявки на рест в этом чате отключены администраторами.")
                return
            allowed, rem_sec = check_request_cooldown(chat_id, user_id)
            if not allowed:
                bot.reply_to(
                    message,
                    f"⏳ Ты недавно уже брал рест. Новую заявку можно подать через <b>{format_duration_short(rem_sec)}</b>.",
                    parse_mode="HTML",
                )
                return

            dur_opt, reason, has_dur = parse_self_rest_request(message)

            if has_dur and dur_opt:
                is_inf = any(m in dur_opt.lower() for m in rest_logic.INDEFINITE_MARKERS)
                if is_inf and not sett.get("allow_indefinite_requests", False):
                    bot.reply_to(message, "❌ Бессрочный рест нельзя запросить через заявку — укажи конкретный срок.")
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
                bot.reply_to(message, text_card, reply_markup=kb_card, parse_mode="HTML")
                return

            token = uuid.uuid4().hex[:10]
            default_days = 1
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
            bot.reply_to(message, msg_text, reply_markup=kb, parse_mode="HTML")
            return

        who_match = re.match(r"^(?:кто\s+ты)(?:\s+(.+))?$", text_lower)
        if who_match:
            target_query = who_match.group(1)
            target_found_id = None
            target_found_name = None
            if message.reply_to_message and message.reply_to_message.from_user:
                u = message.reply_to_message.from_user
                track_user(u)
                target_found_name = format_user_name(u)
                target_found_id = u.id
            elif target_query:
                target_found_id, target_found_name = resolve_user_from_string(target_query.strip())
            else:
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
                issued_by = rest_info.get("issued_by")
                issuer_line = f"\n🛡 <b>Выдал:</b> {html.escape(str(issued_by))}" if issued_by else ""
                bot.reply_to(
                    message,
                    f"🌴 <b>Пользователь {user_link} находится в ресте!</b> 😺\n"
                    f"📝 <b>Причина:</b> {html.escape(str(rest_info.get('reason', 'Не указана')))}\n"
                    f"⏱ <b>Осталось:</b> {html.escape(rem_text)}{issuer_line}",
                    parse_mode="HTML",
                )
            else:
                display_name = target_found_name or "Пользователь"
                user_link = make_link(display_name, target_found_id, ping=False)
                bot.reply_to(message, f"✅ Пользователь {user_link} сейчас не находится в ресте! 😸", parse_mode="HTML")
            return

        if text_lower == "история" or text_lower.startswith("история "):
            _handle_history(message, "история")
            return

        if text_lower in ("настройки рестов", "настройки реста"):
            if not is_admin(chat_id, user_id):
                return
            text_msg, kb = render_settings_markup(chat_id, user_id, page=1)
            bot.reply_to(message, text_msg, reply_markup=kb, parse_mode="HTML")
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
