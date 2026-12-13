"""Unit tests for standalone RestBot."""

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

    def test_apply_extend_check_and_remove_rest(self):
        ok, dur = rest_logic.apply_rest(100, "@alex", "2 дня", "учёба", 555)
        self.assertTrue(ok)
        self.assertEqual(dur, "2 дня")

        old_end = rest_logic.db["rests"]["100"]["555"]["end_time"]
        ext_ok, info, status = rest_logic.extend_rest(100, add_days=1, user_id=555)
        self.assertTrue(ext_ok)
        self.assertEqual(status, "ok")
        self.assertGreater(info["end_time"], old_end + 86300)

        removed, name, uid = rest_logic.remove_rest(100, user_id=555)
        self.assertTrue(removed)
        self.assertEqual(name, "alex")
        self.assertEqual(uid, 555)
        self.assertEqual(len(rest_logic.db["history"]["100"]["alex"]), 3)

    def test_parse_rest_command_with_and_without_duration(self):
        rest_logic.db["users"]["777"] = {
            "user_id": 777,
            "username": "ivan",
            "display_name": "Ivan Petrov",
        }
        msg_explicit = SimpleNamespace(
            text="+рест @ivan 5 дней | экзамены",
            reply_to_message=None,
            chat=SimpleNamespace(id=100),
        )
        name, uid, dur, reason, has_dur = rest_logic.parse_rest_command(msg_explicit)
        self.assertTrue(has_dur)
        self.assertEqual(uid, 777)
        self.assertEqual(name, "Ivan Petrov")
        self.assertEqual(dur, "5 дней")
        self.assertEqual(reason, "экзамены")

        msg_no_dur = SimpleNamespace(
            text="+рест @ivan | отпуск",
            reply_to_message=None,
            chat=SimpleNamespace(id=100),
        )
        name2, uid2, dur2, reason2, has_dur2 = rest_logic.parse_rest_command(msg_no_dur)
        self.assertFalse(has_dur2)
        self.assertIsNone(dur2)
        self.assertEqual(uid2, 777)
        self.assertEqual(reason2, "отпуск")

    def test_format_remaining_and_self_request(self):
        self.assertEqual(rest_logic.format_remaining(None), "♾ бессрочно")
        now_ts = time.time()
        text = rest_logic.format_remaining(now_ts + 90000, now_ts=now_ts)
        self.assertIn("1 д. 1 ч.", text)

        msg_req = SimpleNamespace(text="хочу в рест 4 дня | дела")
        dur, reason = rest_logic.parse_self_rest_request(msg_req)
        self.assertEqual(dur, "4 дня")
        self.assertEqual(reason, "дела")


if __name__ == "__main__":
    unittest.main()
