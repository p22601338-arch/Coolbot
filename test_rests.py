"""Unit tests for standalone RestBot v6 (Smart User Recognition & Premium UI)."""

import sys
import time
import types
import unittest
from types import SimpleNamespace

if "psycopg2" not in sys.modules:
    _pg = types.ModuleType("psycopg2")
    _pg_extras = types.ModuleType("psycopg2.extras")
    _pg_extras.Json = lambda x: x
    _pg.extras = _pg_extras
    sys.modules["psycopg2"] = _pg
    sys.modules["psycopg2.extras"] = _pg_extras

import rest_logic
import ui_style


class RestLogicTests(unittest.TestCase):
    def setUp(self):
        rest_logic.db = rest_logic.default_data_factory()

    def test_stylize_premium_emojis_and_html_safety(self):
        sample = "🌴 <b>Рест</b>\n<blockquote>⏱ 3 дня</blockquote>\n<pre>🌴 inside pre</pre>"
        styled = ui_style.stylize(sample)
        self.assertIn('<tg-emoji emoji-id="5449372007432985754">🌴</tg-emoji>', styled)
        self.assertIn('<tg-emoji emoji-id="5382194935057372936">⏱</tg-emoji>', styled)
        self.assertIn("<pre>🌴 inside pre</pre>", styled)
        self.assertEqual(ui_style.stylize(styled), styled)

    def test_text_mention_uses_real_profile_name_not_contact_name(self):
        real_user = SimpleNamespace(id=777, first_name="Александр", last_name="К.", username=None, is_bot=False)
        # Admin typed "+рест Кент Саня 3 дня | учёба" where "Кент Саня" is local contact name
        text = "+рест Кент Саня 3 дня | учёба"
        ent = SimpleNamespace(type="text_mention", offset=6, length=9, user=real_user)
        msg = SimpleNamespace(text=text, entities=[ent], reply_to_message=None)

        t_name, t_id, dur, reason, has_dur = rest_logic.parse_rest_command(msg)
        self.assertEqual(t_id, 777)
        self.assertEqual(t_name, "Александр К.")
        self.assertEqual(dur, "3 дня")
        self.assertEqual(reason, "учёба")
        self.assertTrue(has_dur)

        # Without duration
        msg2 = SimpleNamespace(
            text="+рест Кент Саня",
            entities=[SimpleNamespace(type="text_mention", offset=6, length=9, user=real_user)],
            reply_to_message=None,
        )
        t_name2, t_id2, dur2, reason2, has_dur2 = rest_logic.parse_rest_command(msg2)
        self.assertEqual((t_name2, t_id2, dur2, reason2, has_dur2), ("Александр К.", 777, None, "Не указана", False))

        # Reason update via text_mention
        msg3 = SimpleNamespace(
            text="рест причина Кент Саня уехал на дачу",
            entities=[SimpleNamespace(type="text_mention", offset=13, length=9, user=real_user)],
            reply_to_message=None,
        )
        r_name, r_id, new_reason = rest_logic.parse_reason_update_command(msg3)
        self.assertEqual((r_name, r_id, new_reason), ("Александр К.", 777, "уехал на дачу"))

        # Mention watcher sees text_mention too
        msg4 = SimpleNamespace(
            text="Кент Саня, ты тут?",
            entities=[SimpleNamespace(type="text_mention", offset=0, length=9, user=real_user)],
            from_user=SimpleNamespace(id=111),
            reply_to_message=None,
        )
        mentions = rest_logic.extract_mentioned_users(msg4)
        self.assertIn((777, "Александр К."), mentions)

        # Prefix search finds unique user by real name
        uid_pref, name_pref = rest_logic.resolve_user_from_string("алекс")
        self.assertEqual((uid_pref, name_pref), (777, "Александр К."))

    def test_track_user_binds_unresolved_rest_syncs_name_and_keeps_aliases(self):
        # Rest given by @vasya before user ever wrote in chat
        rest_logic.apply_rest(100, "@vasya", "2 дня", "отпуск", target_user_id=None, issued_by="Vlad")
        self.assertIn("vasya", rest_logic.db["rests"]["100"])

        # User speaks -> auto-binds to real user_id and real profile name
        u1 = SimpleNamespace(id=888, first_name="Василий", last_name="", username="vasya", is_bot=False)
        rest_logic.track_user(u1)
        self.assertNotIn("vasya", rest_logic.db["rests"]["100"])
        self.assertIn("888", rest_logic.db["rests"]["100"])
        self.assertEqual(rest_logic.db["rests"]["100"]["888"]["user_name"], "Василий")
        self.assertEqual(
            rest_logic.make_link("Василий", 888, ping=False),
            "<b>Василий</b> (<code>@vasya</code>)",
        )

        # User renames themselves & changes @username -> active rest updates, old username still resolves!
        u2 = SimpleNamespace(id=888, first_name="Васян", last_name="", username="vasyan_new", is_bot=False)
        rest_logic.track_user(u2)
        self.assertEqual(rest_logic.db["rests"]["100"]["888"]["user_name"], "Васян")
        self.assertEqual(rest_logic.resolve_user_from_string("vasya"), (888, "Васян"))
        self.assertEqual(rest_logic.resolve_user_from_string("Василий"), (888, "Васян"))

    def test_parse_duration_relative_and_indefinite(self):
        self.assertEqual(rest_logic.parse_duration_to_seconds("3 дня"), 3 * 86400)
        self.assertEqual(rest_logic.parse_duration_to_seconds("5 часов"), 5 * 3600)
        self.assertEqual(rest_logic.parse_duration_to_seconds("30 мин"), 30 * 60)
        self.assertIsNone(rest_logic.parse_duration_to_seconds("бессрочно"))

    def test_past_explicit_year_date_rejected(self):
        self.assertEqual(rest_logic.parse_duration_to_seconds("01.01.2020"), -1)
        ok, dur, end_ts = rest_logic.apply_rest(100, "TestUser", "01.01.2020", "отпуск", 123)
        self.assertFalse(ok)
        self.assertIsNone(dur)
        self.assertIsNone(end_ts)

    def test_apply_issuer_update_reason_extend_and_remove(self):
        ok, dur, end_ts = rest_logic.apply_rest(100, "@alex", "2 дня", "учёба", 555, issued_by="Vlad")
        self.assertTrue(ok)
        self.assertEqual(dur, "2 дня")
        self.assertIsNotNone(end_ts)
        self.assertEqual(rest_logic.db["rests"]["100"]["555"]["issued_by"], "Vlad")

        r_ok, disp, uid = rest_logic.update_rest_reason(100, "экзамены", user_id=555, by_admin="Vlad")
        self.assertTrue(r_ok)
        self.assertEqual(disp, "alex")
        self.assertEqual(uid, 555)
        self.assertEqual(rest_logic.db["rests"]["100"]["555"]["reason"], "экзамены")
        self.assertEqual(rest_logic.db["rests"]["100"]["555"]["end_time"], end_ts)

        ext_ok, info, status = rest_logic.extend_rest(100, add_days=1, user_id=555, by_admin="Vlad")
        self.assertTrue(ext_ok)
        self.assertEqual(status, "ok")
        self.assertGreater(info["end_time"], end_ts + 86300)

        removed, name, uid2 = rest_logic.remove_rest(100, user_id=555, by_admin="Vlad")
        self.assertTrue(removed)
        self.assertEqual(name, "alex")
        self.assertEqual(uid2, 555)

        hist = rest_logic.get_user_history(100, "alex", user_id=555)
        self.assertEqual(len(hist), 4)
        self.assertEqual(hist[0]["by"], "Vlad")

    def test_sort_rests_soonest_first_indefinite_last(self):
        now_ts = time.time()
        chat_rests = {
            "a": {"user_name": "Forever", "end_time": None},
            "b": {"user_name": "Later", "end_time": now_ts + 50000},
            "c": {"user_name": "Soon", "end_time": now_ts + 1000},
        }
        ordered = [k for k, _ in rest_logic.sort_rests_items(chat_rests)]
        self.assertEqual(ordered, ["c", "b", "a"])

    def test_reset_settings_and_cooldown_and_digest(self):
        sett = rest_logic.get_chat_settings(300)
        sett["request_cooldown_days"] = 7
        sett["tz_offset_hours"] = 2

        rest_logic.apply_rest(300, "Olga", "2 дня", "отпуск", 999, issued_by="Admin")
        allowed_after, rem = rest_logic.check_request_cooldown(300, 999)
        self.assertFalse(allowed_after)
        self.assertGreater(rem, 6 * 86400)

        digest = rest_logic.build_daily_digest_text(300, rest_logic.db["rests"]["300"])
        self.assertIsNotNone(digest)
        self.assertIn("Olga", digest)
        self.assertIn("<blockquote>", digest)
        self.assertIn("5402477260982731644", digest)

        fresh = rest_logic.reset_chat_settings(300)
        self.assertEqual(fresh["request_cooldown_days"], 0)
        self.assertEqual(fresh["tz_offset_hours"], 3)
        self.assertIsNone(fresh["min_days"])
        self.assertIsNone(fresh["max_active_rests"])
        self.assertFalse(fresh["require_reason"])
        self.assertTrue(fresh["notify_ping"])
        self.assertTrue(fresh["expire_notify"])
        self.assertTrue(fresh["show_issuer"])

        fresh["min_days"] = 3
        self.assertEqual(rest_logic.parse_duration_to_seconds("1 день", chat_id=300), 3 * 86400)


if __name__ == "__main__":
    unittest.main()
