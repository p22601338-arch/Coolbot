"""Standalone RestBot entry point and Telegram handlers."""

from __future__ import annotations

import html
import logging
import os
import re
import signal
import threading
import time

import telebot
from telebot.types import InlineKeyboardButton, InlineKeyboardMarkup

import config
from core import database as db_core
from rest_logic import (
    add_to_history,
    apply_rest,
    check_user_rest,
    clean_tag,
    get_chat_settings,
    init_db,
    make_link,
    mark_dirty,
    parse_rest_command,
    remove_rest,
    resolve_user_from_string,
    rest_manager_worker,
    save_db_now,
    track_user,
)
import rest_logic

LOG = logging.getLogger("restbot")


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

    def render_settings_markup(chat_id: int, user_id: int) -> tuple[str, InlineKeyboardMarkup]:
        sett = get_chat_settings(chat_id)
        max_days = sett.get("max_days")
        remind_mins = int(sett.get("remind_minutes", 60) or 0)
        max_text = f"{max_days} дн." if max_days is not None else "Без лимита"
        remind_text = f"{remind_mins} мин." if remind_mins > 0 else "Выкл"

        text = (
            "⚙️ <b>НАСТРОЙКИ РЕСТОВ ЧАТА</b>\n"
            "━━━━━━━━━━━━━━━━━━━━\n"
            f"⏱ <b>Макс. срок:</b> {max_text}\n"
            f"🔔 <b>Напоминание до конца:</b> {remind_text}"
        )
        kb = InlineKeyboardMarkup(row_width=1)
        kb.add(
            InlineKeyboardButton(f"⏱ Лимит дней: {max_text}", callback_data=f"rest_cycle_max:{user_id}"),
            InlineKeyboardButton(f"🔔 Напоминание: {remind_text}", callback_data=f"rest_cycle_remind:{user_id}"),
        )
        return text, kb

    @bot.message_handler(commands=["start", "help"])
    def cmd_help(message):
        track_user(message.from_user)
        bot.reply_to(
            message,
            "🌴 <b>Бот учёта рестов</b>\n"
            "━━━━━━━━━━━━━━━━━━━━\n"
            "• <code>+рест @user 3 дня | причина</code> — выдать рест (админы; можно ответом на сообщение)\n"
            "• <code>-рест @user</code> — досрочно снять рест (админы; можно ответом)\n"
            "• <code>ресты</code> или <code>рест</code> — список активных рестов\n"
            "• <code>кто ты</code> / <code>кто ты @user</code> — проверить, в ресте ли участник\n"
            "• <code>история</code> или <code>/history</code> — история рестов участника\n"
            "• <code>/rest_settings</code> или <code>настройки рестов</code> — настройки таймеров (админы)",
            parse_mode="HTML",
        )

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
        text, kb = render_settings_markup(message.chat.id, message.from_user.id)
        bot.reply_to(message, text, reply_markup=kb, parse_mode="HTML")

    def _handle_history(message, prefix: str):
        chat_id = message.chat.id
        str_chat = str(chat_id)
        target_user = None
        target_user_id = None

        if message.reply_to_message and message.reply_to_message.from_user:
            u = message.reply_to_message.from_user
            track_user(u)
            target_user = f"{u.first_name or ''} {u.last_name or ''}".strip() or u.username
            target_user_id = u.id
        else:
            raw_arg = re.sub(rf"^{re.escape(prefix)}\s*", "", message.text or "", flags=re.IGNORECASE).strip()
            if raw_arg:
                target_user_id, target_user = resolve_user_from_string(raw_arg)
            else:
                u = message.from_user
                target_user = f"{u.first_name or ''} {u.last_name or ''}".strip() or u.username
                target_user_id = u.id

        clean_u = clean_tag(target_user)
        hist_entries = rest_logic.db.get("history", {}).get(str_chat, {}).get(clean_u, [])
        if not hist_entries:
            bot.reply_to(
                message,
                f"📜 История рестов для <b>{html.escape(clean_u)}</b> в этом чате пуста! 😿",
                parse_mode="HTML",
            )
            return

        lines = [
            f"📜 <b>ИСТОРИЯ РЕСТОВ: {make_link(clean_u, target_user_id, ping=False)}</b> 😺",
            "━━━━━━━━━━━━━━━━━━━━",
        ]
        for idx, item in enumerate(reversed(hist_entries[-8:]), 1):
            lines.append(
                f"<b>{idx}. {html.escape(str(item.get('action', 'Рест')))}</b> ({html.escape(str(item.get('date', '—')))})\n"
                f"⏱ Срок: <code>{html.escape(str(item.get('duration', '—')))}</code> | "
                f"Причина: <i>{html.escape(str(item.get('reason', 'Не указана')))}</i>\n"
            )
        lines.append("━━━━━━━━━━━━━━━━━━━━")
        bot.reply_to(message, "\n".join(lines), parse_mode="HTML")

    @bot.callback_query_handler(func=lambda call: True)
    def handle_callbacks(call):
        track_user(call.from_user)
        data = call.data or ""
        if ":" not in data:
            return
        action_data, owner_id_str = data.rsplit(":", 1)
        chat_id = call.message.chat.id
        user_id = call.from_user.id

        if action_data == "rest_remove_menu":
            if not is_admin(chat_id, user_id):
                bot.answer_callback_query(call.id, "❌ Только для администраторов чата!", show_alert=True)
                return
            chat_rests = rest_logic.db.get("rests", {}).get(str(chat_id), {})
            if not chat_rests:
                bot.answer_callback_query(call.id, "🌴 В ресте никого нет!", show_alert=True)
                return
            markup = InlineKeyboardMarkup(row_width=1)
            for r_key, info in chat_rests.items():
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

        elif action_data.startswith("del_rest_user_"):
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
                add_to_history(str_chat, u_name, "Снят", "Досрочно по кнопке админом", t_uid, "Снят рест (кнопка)")
                mark_dirty()
                u_link = make_link(u_name, t_uid, ping=True)
                log_event("РЕСТ СНЯТ (КНОПКА)", f"Чат: <code>{chat_id}</code>\nАдмин: ID:{user_id}\nПользователь: {u_link}")
                bot.answer_callback_query(call.id, f"✅ Рест с {u_name} снят!")
                try:
                    bot.edit_message_text(
                        f"🗑 Рест с {u_link} успешно снят по кнопке! 😺",
                        chat_id=chat_id,
                        message_id=call.message.message_id,
                        parse_mode="HTML",
                    )
                except Exception:
                    pass
            else:
                bot.answer_callback_query(call.id, "❌ Пользователь уже не в ресте!", show_alert=True)

        elif action_data == "rest_cancel_menu":
            chat_rests = rest_logic.db.get("rests", {}).get(str(chat_id), {})
            if not chat_rests:
                try:
                    bot.edit_message_text(
                        "🌴 В данный момент никто не находится в ресте. 😸",
                        chat_id=chat_id,
                        message_id=call.message.message_id,
                    )
                except Exception:
                    pass
                bot.answer_callback_query(call.id)
                return

            resp = "📋 <b>СПИСОК АКТИВНЫХ РЕСТОВ:</b> 😺\n━━━━━━━━━━━━━━━━━━━━\n"
            for r_key, info in chat_rests.items():
                u_name = info.get("user_name", r_key)
                u_id = info.get("user_id")
                resp += (
                    f"• {make_link(u_name, u_id, ping=False)} — "
                    f"{html.escape(str(info.get('duration', '—')))} "
                    f"(Причина: {html.escape(str(info.get('reason', 'Не указана')))})\n"
                )
            resp += "━━━━━━━━━━━━━━━━━━━━"
            markup = InlineKeyboardMarkup()
            markup.add(InlineKeyboardButton("🗑 Снять рест (Выбрать)", callback_data=f"rest_remove_menu:{user_id}"))
            try:
                bot.edit_message_text(
                    resp,
                    chat_id=chat_id,
                    message_id=call.message.message_id,
                    reply_markup=markup,
                    parse_mode="HTML",
                )
            except Exception:
                pass
            bot.answer_callback_query(call.id)

        elif action_data in ("rest_cycle_max", "rest_cycle_remind"):
            if not is_admin(chat_id, user_id):
                bot.answer_callback_query(call.id, "❌ Только для администраторов чата!", show_alert=True)
                return
            sett = get_chat_settings(chat_id)
            if action_data == "rest_cycle_max":
                opts = [None, 7, 14, 30]
                cur = sett.get("max_days")
                sett["max_days"] = opts[(opts.index(cur) + 1) % len(opts)] if cur in opts else None
            else:
                opts = [0, 15, 30, 60, 120]
                cur = int(sett.get("remind_minutes", 60) or 0)
                sett["remind_minutes"] = opts[(opts.index(cur) + 1) % len(opts)] if cur in opts else 60
            mark_dirty()
            text, kb = render_settings_markup(chat_id, user_id)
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
            bot.answer_callback_query(call.id, "✅ Настройки обновлены")

    @bot.message_handler(content_types=["text"])
    def handle_text(message):
        track_user(message.from_user)
        text = (message.text or "").strip()
        text_lower = text.lower()
        chat_id = message.chat.id
        str_chat = str(chat_id)
        user_id = message.from_user.id

        if text_lower.startswith("+рест"):
            if not is_admin(chat_id, user_id):
                return
            target_name, target_id, duration_text, reason = parse_rest_command(message)
            if target_name and duration_text:
                ok, display_dur = apply_rest(chat_id, target_name, duration_text, reason, target_id)
                if not ok:
                    bot.reply_to(
                        message,
                        "❌ Указанная дата уже прошла. Рест с прошедшей датой не создаётся.",
                        parse_mode="HTML",
                    )
                    return
                user_link = make_link(target_name, target_id, ping=True)
                log_event(
                    "РЕСТ ВЫДАН",
                    f"Чат: <code>{chat_id}</code>\nПользователь: {make_link(target_name, target_id, ping=False)}\n"
                    f"Срок: <b>{html.escape(str(display_dur))}</b>\nПричина: {html.escape(str(reason))}",
                )
                bot.reply_to(
                    message,
                    f"✅ Рест для {user_link} добавлен на {html.escape(str(display_dur))} "
                    f"(Причина: {html.escape(str(reason))})! 😺",
                    parse_mode="HTML",
                )
            return

        if text_lower.startswith("-рест"):
            if not is_admin(chat_id, user_id):
                return
            target_name = None
            target_id = None
            if message.reply_to_message and message.reply_to_message.from_user:
                u = message.reply_to_message.from_user
                track_user(u)
                target_name = f"{u.first_name or ''} {u.last_name or ''}".strip() or u.username
                target_id = u.id
            else:
                raw_arg = text[5:].strip()
                if raw_arg:
                    target_id, target_name = resolve_user_from_string(raw_arg)

            ok, display_name, resolved_uid = remove_rest(chat_id, user_id=target_id, user_name=target_name)
            if ok:
                u_link = make_link(display_name, resolved_uid, ping=True)
                log_event("РЕСТ СНЯТ", f"Чат: <code>{chat_id}</code>\nАдмин: ID:{user_id}\nПользователь: {u_link}")
                bot.reply_to(message, f"🗑 Рест с {u_link} успешно снят. 😺", parse_mode="HTML")
            else:
                bot.reply_to(message, "❌ Рест для указанного пользователя не найден. 😿", parse_mode="HTML")
            return

        if text_lower in ("ресты", "рест"):
            chat_rests = rest_logic.db.get("rests", {}).get(str_chat, {})
            if not chat_rests:
                bot.reply_to(message, "🌴 В данный момент никто не находится в ресте. 😸")
                return
            resp = "📋 <b>СПИСОК АКТИВНЫХ РЕСТОВ:</b> 😺\n━━━━━━━━━━━━━━━━━━━━\n"
            for r_key, info in chat_rests.items():
                u_name = info.get("user_name", r_key)
                u_id = info.get("user_id")
                resp += (
                    f"• {make_link(u_name, u_id, ping=False)} — "
                    f"{html.escape(str(info.get('duration', '—')))} "
                    f"(Причина: {html.escape(str(info.get('reason', 'Не указана')))})\n"
                )
            resp += "━━━━━━━━━━━━━━━━━━━━"
            markup = None
            if is_admin(chat_id, user_id):
                markup = InlineKeyboardMarkup()
                markup.add(InlineKeyboardButton("🗑 Снять рест (Выбрать)", callback_data=f"rest_remove_menu:{user_id}"))
            bot.reply_to(message, resp, reply_markup=markup, parse_mode="HTML")
            return

        who_match = re.match(r"^(?:кто\s+ты)(?:\s+(.+))?$", text_lower)
        if who_match:
            target_query = who_match.group(1)
            target_found_id = None
            target_found_name = None
            if message.reply_to_message and message.reply_to_message.from_user:
                u = message.reply_to_message.from_user
                track_user(u)
                target_found_name = f"{u.first_name or ''} {u.last_name or ''}".strip() or u.username
                target_found_id = u.id
            elif target_query:
                target_found_id, target_found_name = resolve_user_from_string(target_query.strip())
            else:
                u = message.from_user
                target_found_name = f"{u.first_name or ''} {u.last_name or ''}".strip() or u.username
                target_found_id = u.id

            in_rest, rest_info, _ = check_user_rest(
                rest_logic.db.get("rests", {}).get(str_chat, {}),
                user_id=target_found_id,
                user_name=target_found_name,
            )
            if in_rest and rest_info:
                display_name = rest_info.get("user_name", target_found_name or "Пользователь")
                user_link = make_link(display_name, target_found_id or rest_info.get("user_id"), ping=False)
                bot.reply_to(
                    message,
                    f"🌴 <b>Пользователь {user_link} находится в ресте!</b> 😺\n"
                    f"📝 <b>Причина:</b> {html.escape(str(rest_info.get('reason', 'Не указана')))}\n"
                    f"⏱ <b>Срок:</b> {html.escape(str(rest_info.get('duration', 'Не указан')))}",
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
            text_msg, kb = render_settings_markup(chat_id, user_id)
            bot.reply_to(message, text_msg, reply_markup=kb, parse_mode="HTML")

    return bot


def main() -> None:
    _configure_logging()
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
