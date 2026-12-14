"""Unit tests for standalone RestBot v3."""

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


class RestLogicTests(unittest.TestCase):
    def setUp(self):
        rest_logic.db = rest_logic.default_data_factory()

    def test_parse_duration_relative_and_indefinite(self):
        self.assertEqual(rest_logic.parse_duration_to_seconds("3 дня"), 3 * 86400)
        self.assertEqual(rest_logic.parse_duration_to_seconds("5 часов"), 5 * 3600)
        self.assertEqual(rest_logic.parse_duration_to_seconds("30 мин"), 30 * 60)
        self.assertIsNone(rest_logic.parse_duration_to_seconds("бессрочно"))

    def test_past_explicit_year_date_rejected(self):
        self.assertEqual(rest_logic.parse_duration_to_seconds("01.01.2020"), -1)
        ok, dur = rest_logic.apply_rest(100, "TestUser", "01.01.2020", "отпуск", 123)
        self.assertFalse(ok)
        self.assertIsNone(dur)

    def test_apply_update_reason_extend_and_remove(self):
        ok, dur = rest_logic.apply_rest(100, "@alex", "2 дня", "учёба", 555)
        self.assertTrue(ok)
        self.assertEqual(dur, "2 дня")

        old_end = rest_logic.db["rests"]["100"]["555"]["end_time"]
        r_ok, disp, uid = rest_logic.update_rest_reason(100, "экзамены", user_id=555)
        self.assertTrue(r_ok)
        self.assertEqual(disp, "alex")
        self.assertEqual(uid, 555)
        self.assertEqual(rest_logic.db["rests"]["100"]["555"]["reason"], "экзамены")
        self.assertEqual(rest_logic.db["rests"]["100"]["555"]["end_time"], old_end)

        ext_ok, info, status = rest_logic.extend_rest(100, add_days=1, user_id=555)
        self.assertTrue(ext_ok)
        self.assertEqual(status, "ok")
        self.assertGreater(info["end_time"], old_end + 86300)

        removed, name, uid2 = rest_logic.remove_rest(100, user_id=555)
        self.assertTrue(removed)
        self.assertEqual(name, "alex")
        self.assertEqual(uid2, 555)

    def test_cooldown_and_digest(self):
        sett = rest_logic.get_chat_settings(300)
        sett["request_cooldown_days"] = 7
        sett["tz_offset_hours"] = 2

        allowed_before, _ = rest_logic.check_request_cooldown(300, 999)
        self.assertTrue(allowed_before)

        rest_logic.apply_rest(300, "Olga", "2 дня", "отпуск", 999)
        allowed_after, rem = rest_logic.check_request_cooldown(300, 999)
        self.assertFalse(allowed_after)
        self.assertGreater(rem, 6 * 86400)

        digest = rest_logic.build_daily_digest_text(300, rest_logic.db["rests"]["300"])
        self.assertIsNotNone(digest)
        self.assertIn("Olga", digest)
        self.assertIn("отпуск", digest)

    def test_parse_self_request_and_reason_update(self):
        dur, reason, has_dur = rest_logic.parse_self_rest_request(SimpleNamespace(text="хочу в рест"))
        self.assertFalse(has_dur)
        self.assertIsNone(dur)
        self.assertEqual(reason, "Не указана")

        dur2, reason2, has_dur2 = rest_logic.parse_self_rest_request(SimpleNamespace(text="хочу в рест 4 дня | дела"))
        self.assertTrue(has_dur2)
        self.assertEqual(dur2, "4 дня")
        self.assertEqual(reason2, "дела")

        rest_logic.db["users"]["777"] = {"user_id": 777, "username": "ivan", "display_name": "Ivan"}
        name, uid, new_r = rest_logic.parse_reason_update_command(
            SimpleNamespace(text="рест причина @ivan поездка", reply_to_message=None)
        )
        self.assertEqual(uid, 777)
        self.assertEqual(name, "Ivan")
        self.assertEqual(new_r, "поездка")


if __name__ == "__main__":
    unittest.main()
