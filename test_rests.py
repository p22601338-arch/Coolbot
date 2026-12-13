"""Unit tests for standalone RestBot."""

import sys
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

    def test_apply_check_and_remove_rest(self):
        ok, dur = rest_logic.apply_rest(100, "@alex", "2 дня", "учёба", 555)
        self.assertTrue(ok)
        self.assertEqual(dur, "2 дня")

        in_rest, info, key = rest_logic.check_user_rest(
            rest_logic.db["rests"]["100"], user_id=555, user_name="alex"
        )
        self.assertTrue(in_rest)
        self.assertEqual(key, "555")
        self.assertEqual(info["reason"], "учёба")

        removed, name, uid = rest_logic.remove_rest(100, user_id=555)
        self.assertTrue(removed)
        self.assertEqual(name, "alex")
        self.assertEqual(uid, 555)
        self.assertEqual(len(rest_logic.db["history"]["100"]["alex"]), 2)

    def test_max_days_limit(self):
        sett = rest_logic.get_chat_settings(200)
        sett["max_days"] = 7
        self.assertEqual(rest_logic.parse_duration_to_seconds("30 дней", chat_id=200), 7 * 86400)

    def test_parse_rest_command_formats(self):
        rest_logic.db["users"]["777"] = {
            "user_id": 777,
            "username": "ivan",
            "display_name": "Ivan Petrov",
        }
        msg = SimpleNamespace(
            text="+рест @ivan 5 дней | экзамены",
            reply_to_message=None,
            chat=SimpleNamespace(id=100),
        )
        name, uid, dur, reason = rest_logic.parse_rest_command(msg)
        self.assertEqual(uid, 777)
        self.assertEqual(name, "Ivan Petrov")
        self.assertEqual(dur, "5 дней")
        self.assertEqual(reason, "экзамены")


if __name__ == "__main__":
    unittest.main()
