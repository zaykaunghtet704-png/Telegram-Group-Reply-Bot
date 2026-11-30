import unittest
import inspect
import re
from unittest.mock import patch

from telegram.ext import CommandHandler

import database
import bot
import security
import moderation
import learning
import member_features
import group_features
import owner_control
import relationship
import rpg
import advanced_security
import member_verification
import security_audit
import report_abuse
import protection_suite
from database import Connection


class FakeCursor:
    def __init__(self, rows=None):
        self.rows = list(rows or [])
        self.rowcount = len(self.rows)

    def fetchone(self):
        return self.rows.pop(0) if self.rows else None

    def fetchall(self):
        rows, self.rows = self.rows, []
        return rows

    def __iter__(self):
        return iter(self.rows)


class FakeRawConnection:
    def __init__(self):
        self.calls = []

    def execute(self, sql, params=()):
        self.calls.append((sql, params))
        if "information_schema.columns" in sql:
            return FakeCursor([{
                "ordinal_position": 1,
                "column_name": "chat_id",
                "data_type": "bigint",
                "is_nullable": "NO",
                "column_default": None,
            }])
        if "RETURNING id" in sql:
            return FakeCursor([{"id": 42}])
        return FakeCursor()


class DatabaseAdapterTests(unittest.TestCase):
    def test_sqlite_schema_syntax_is_converted(self):
        raw = FakeRawConnection()
        db = Connection(raw)
        db.execute(
            "CREATE TABLE replies (id INTEGER PRIMARY KEY AUTOINCREMENT, chat_id INTEGER)"
        )
        sql = raw.calls[-1][0]
        self.assertIn("BIGSERIAL PRIMARY KEY", sql)
        self.assertIn("chat_id BIGINT", sql)

    def test_text_timestamp_default_is_cast_for_postgres(self):
        raw = FakeRawConnection()
        db = Connection(raw)
        db.execute("CREATE TABLE replies (created_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP)")
        sql = raw.calls[-1][0]
        self.assertIn("CURRENT_TIMESTAMP::text", sql)

    def test_insert_ignore_and_lastrowid(self):
        raw = FakeRawConnection()
        db = Connection(raw)
        cur = db.execute(
            "INSERT OR IGNORE INTO blocked_words(chat_id,word) VALUES(?,?)",
            (-100123, "spam"),
        )
        sql, params = raw.calls[-1]
        self.assertIn("ON CONFLICT DO NOTHING RETURNING id", sql)
        self.assertEqual(params, (-100123, "spam"))
        self.assertEqual(cur.lastrowid, 42)

    def test_composite_key_tables_do_not_request_nonexistent_id(self):
        cases = (
            ("pro_protection_settings", "INSERT INTO pro_protection_settings(chat_id) VALUES(?)", (-100123,)),
            ("fake_admin_alerts", "INSERT INTO fake_admin_alerts(chat_id,user_id,alerted_at) VALUES(?,?,?)", (-100123, 1, 123.0)),
            ("forward_lock_settings", "INSERT INTO forward_lock_settings(chat_id,enabled) VALUES(?,?)", (-100123, 1)),
            ("service_message_settings", "INSERT INTO service_message_settings(chat_id) VALUES(?)", (-100123,)),
        )
        for table, sql, params in cases:
            with self.subTest(table=table):
                raw = FakeRawConnection()
                db = Connection(raw)
                db.execute(sql, params)
                statement, actual_params = raw.calls[-1]
                self.assertNotIn("RETURNING id", statement.upper())
                self.assertEqual(actual_params, params)


    def test_all_module_schemas_use_postgres_compatible_sql(self):
        class CaptureRaw:
            statements = []

            def execute(self, sql, params=()):
                self.statements.append(sql)
                if "information_schema.columns" in sql:
                    return FakeCursor([])
                return FakeCursor()

            def commit(self):
                pass

            def rollback(self):
                pass

            def close(self):
                pass

        raw_connections = []

        class FakePool:
            def __init__(self, *args, **kwargs):
                pass

            def open(self, wait=True, timeout=10):
                pass

            def getconn(self, timeout=10):
                raw = CaptureRaw()
                raw_connections.append(raw)
                return raw

            def putconn(self, raw):
                pass

            def close(self):
                pass

        with patch.object(database, "DATABASE_URL", "postgresql://test"), \
             patch.object(database, "_POOL", None), \
             patch.object(database, "ConnectionPool", FakePool):
            bot.init_db()
            learning.init_learning_db()
            security.init_security_db()
            security.init_forward_lock_db()
            moderation.init_moderation_db()
            member_features.init_member_features()
            group_features.init_group_features()
            owner_control.init_owner_control()
            relationship.init_relationship()
            rpg.init_rpg()
            advanced_security.init_advanced_security()
            member_verification.init_member_verification()
            security_audit.init_security_audit()
            report_abuse.init_report_abuse()
            protection_suite.init_protection_suite()

        statements = [
            sql
            for raw in raw_connections
            for sql in raw.statements
        ]
        self.assertTrue(statements)
        for sql in statements:
            self.assertNotIn("AUTOINCREMENT", sql.upper())
            self.assertNotRegex(
                sql,
                r"TEXT\s+NOT\s+NULL\s+DEFAULT\s+CURRENT_TIMESTAMP(?!::text)",
            )

    def test_member_join_handler_runs_before_catch_all_edit_guard(self):
        source = inspect.getsource(bot.main)
        join_handler = (
            "MessageHandler(filters.StatusUpdate.NEW_CHAT_MEMBERS | "
            "filters.StatusUpdate.LEFT_CHAT_MEMBER, member_update), group=-8"
        )
        edit_guard = "enforce_edit_guard(u, ctx, OWNER_ID)), group=1"
        self.assertIn(join_handler, source)
        self.assertIn(edit_guard, source)
        join_group = re.search(r"member_update\\), group=(-?\\d+)", source)
        edit_group = re.search(r"enforce_edit_guard\\(u, ctx, OWNER_ID\\)\\), group=(-?\\d+)", source)
        self.assertIsNotNone(join_group)
        self.assertIsNotNone(edit_group)
        self.assertLess(int(join_group.group(1)), int(edit_group.group(1)))

    def test_relationship_post_delete_command_is_registered(self):
        handlers = relationship.relationship_handlers()
        commands = {
            command
            for handler in handlers
            if isinstance(handler, CommandHandler)
            for command in handler.commands
        }
        self.assertIn("lovedeleteposts", commands)

    def test_security_tables_are_included_in_database_backups(self):
        expected = {
            "moderation_action_cases",
            "security_audit_logs",
            "allowed_link_domains",
            "group_media_locks",
            "join_raid_events",
            "join_raid_config",
            "member_verification_settings",
            "member_verification_challenges",
            "report_abuse_signals",
            "forward_lock_settings",
            "service_message_settings",
            "fake_admin_alerts",
            "pro_protection_settings",
            "pro_member_access",
            "pro_content_locks",
            "pro_emergency_state",
            "waifu_cards",
            "waifu_inventory",
            "waifu_group_settings",
            "waifu_active_drops",
            "game_wallets",
            "game_quiz_players",
            "game_mines",
            "learn_messages",
        }
        self.assertTrue(expected.issubset(set(database.MIGRATION_TABLES)))
        self.assertIn("security_audit_logs", database.SERIAL_TABLES)
        self.assertIn("allowed_link_domains", database.MIGRATION_TABLES)
        self.assertNotIn("allowed_link_domains", database.SERIAL_TABLES)
        self.assertIn("forward_lock_settings", database.MIGRATION_TABLES)
        self.assertNotIn("forward_lock_settings", database.SERIAL_TABLES)
        self.assertIn("service_message_settings", database.MIGRATION_TABLES)
        self.assertNotIn("service_message_settings", database.SERIAL_TABLES)
        self.assertNotIn("fake_admin_alerts", database.SERIAL_TABLES)
        self.assertIn("join_raid_events", database.SERIAL_TABLES)
        self.assertIn("report_abuse_signals", database.SERIAL_TABLES)


    def test_report_abuse_risk_scoring_and_throttle(self):
        low = report_abuse.calculate_report_risk(0, 0, 0)
        self.assertEqual(low["level"], "low")
        self.assertEqual(low["score"], 0)
        high = report_abuse.calculate_report_risk(2, 2, 3)
        self.assertEqual(high["level"], "high")
        self.assertGreaterEqual(high["score"], 50)
        throttled = report_abuse.calculate_report_risk(5, 0, 0)
        self.assertTrue(throttled["blocked"])
        self.assertEqual(throttled["level"], "medium")

    def test_mention_spam_counts_distinct_mentions(self):
        class Entity:
            def __init__(self, kind, offset, length, user=None):
                self.type, self.offset, self.length, self.user = kind, offset, length, user

        body = "@alice @bobby @carol @david @emily"
        entities = [
            Entity("mention", 0, 6),
            Entity("mention", 7, 6),
            Entity("mention", 14, 6),
            Entity("mention", 21, 6),
            Entity("mention", 28, 6),
        ]
        self.assertEqual(security.count_message_mentions(body, entities), 5)
        self.assertEqual(security.count_message_mentions("@alice hello", []), 1)

    def test_legacy_pragma_returns_sqlite_compatible_rows(self):
        raw = FakeRawConnection()
        db = Connection(raw)
        rows = db.execute("PRAGMA table_info(settings)").fetchall()
        self.assertEqual(rows[0][1], "chat_id")
        self.assertEqual(rows[0][5], 0)


if __name__ == "__main__":
    unittest.main()


class ForwardLockTests(unittest.TestCase):
    def test_forward_detection_supports_modern_and_legacy_fields(self):
        class Message:
            forward_origin = None
            forward_from = None
            forward_from_chat = None
            forward_sender_name = None
            forward_date = None
        message = Message()
        self.assertFalse(security.is_forwarded_message(message))
        message.forward_origin = object()
        self.assertTrue(security.is_forwarded_message(message))
        message.forward_origin = None
        message.forward_from_chat = object()
        self.assertTrue(security.is_forwarded_message(message))


class TempBanDurationTests(unittest.TestCase):
    def test_tempban_duration_parser(self):
        from bot import parse_ban_duration
        self.assertEqual(parse_ban_duration("10m"), 600)
        self.assertEqual(parse_ban_duration("2h"), 7200)
        self.assertEqual(parse_ban_duration("1d"), 86400)
        self.assertIsNone(parse_ban_duration("30s"))
        self.assertIsNone(parse_ban_duration("31d"))
        self.assertIsNone(parse_ban_duration("abc"))


class SecurityAuditExportTests(unittest.TestCase):
    def test_csv_export_includes_header_and_escaped_values(self):
        import csv
        from io import StringIO
        payload = security_audit.build_security_logs_csv([{
            "id": 12, "created_at": 0, "event_type": "test_event",
            "actor_id": 34, "target_id": 56, "details": "line one, line two"
        }])
        self.assertTrue(payload.startswith(bytes([239, 187, 191])))
        rows = list(csv.reader(StringIO(payload.decode("utf-8-sig"))))
        self.assertEqual(rows[0][0], "id")
        self.assertEqual(rows[1][2], "test_event")
        self.assertEqual(rows[1][5], "line one, line two")


class ProProtectionRuleTests(unittest.TestCase):
    def test_emoji_detector(self):
        from protection_suite import _is_emoji
        self.assertTrue(_is_emoji("🔥"))
        self.assertFalse(_is_emoji("A"))

    def test_scam_shortener_signal(self):
        from protection_suite import _scam_signal
        self.assertTrue(_scam_signal("Please visit https://bit.ly/claim-now"))
        self.assertFalse(_scam_signal("Hello everyone"))

    def test_scam_phrase_requires_link(self):
        from protection_suite import _scam_signal
        self.assertFalse(_scam_signal("claim free crypto now"))

    def test_protection_tables_registered_for_backup(self):
        from database import MIGRATION_TABLES, SERIAL_TABLES
        for table in ("pro_protection_settings", "pro_member_access",
                      "pro_content_locks", "pro_emergency_state"):
            self.assertIn(table, MIGRATION_TABLES)
        self.assertTrue({
            "pro_protection_settings", "pro_member_access",
            "pro_content_locks", "pro_emergency_state",
        }.isdisjoint(set(SERIAL_TABLES)))
