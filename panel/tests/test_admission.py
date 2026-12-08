import os
import sys
import tempfile
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT / "panel" / "panel"))

import acl_files
import connection_policy


class FakeCollection:
    def __init__(self, docs):
        self.docs = docs

    def find(self, query=None, fields=None):
        return list(self.docs)

    def find_one(self, query, fields=None):
        for doc in self.docs:
            if doc.get("_id") == query.get("_id"):
                return doc
        return None


class FakeDB:
    def __init__(self, users, default=None):
        self.users = FakeCollection(users)
        settings = [] if default is None else [{"_id": "default_max_ips", "value": default}]
        self.settings = FakeCollection(settings)


class PolicyTests(unittest.TestCase):
    def test_unlimited_expiry_is_not_given_a_hidden_year(self):
        cap, expiry = connection_policy.user_policy({"max_ips": 3, "user_active_until": ""}, 5)
        self.assertEqual((cap, expiry), (3, 0))

    def test_unreadable_expiry_does_not_lock_the_account(self):
        cap, expiry = connection_policy.user_policy({"max_ips": 4, "user_active_until": "tomorrow"}, 5)
        self.assertEqual((cap, expiry), (4, 0))

    def test_used_up_quota_is_still_enforced(self):
        cap, expiry = connection_policy.user_policy({
            "max_ips": 4,
            "monthly_traffic": 10,
            "__cache_traffic_this_month": 10,
        }, 5)
        self.assertEqual(cap, 0)
        self.assertEqual(expiry, 0)

    def test_bad_quota_does_not_deny_a_valid_account(self):
        cap, expiry = connection_policy.user_policy({
            "max_ips": 4,
            "monthly_traffic": "not-a-number",
        }, 5)
        self.assertEqual((cap, expiry), (4, 0))

    def test_zero_cap_means_use_the_default(self):
        self.assertEqual(connection_policy.user_policy({"max_ips": 0}, 7)[0], 7)

    def test_duplicate_connect_url_keeps_the_first_account(self):
        db = FakeDB([
            {"_id": "a", "connect_url": "same", "max_ips": 2},
            {"_id": "b", "connect_url": "same", "max_ips": 9},
        ], default=5)
        default, by_connection, by_panel = connection_policy.read_policy(db)
        self.assertEqual(default, 5)
        self.assertEqual(by_connection["same"], (2, 0))
        self.assertEqual(by_panel["b"], (9, 0))

    def test_failed_read_does_not_replace_the_previous_snapshot(self):
        with tempfile.TemporaryDirectory() as folder:
            path = Path(folder) / "connection-policy.v1"
            path.write_text("previous\n")

            class Broken:
                class users:
                    @staticmethod
                    def find(query=None, fields=None):
                        raise RuntimeError("mongo hiccup")

                class settings:
                    @staticmethod
                    def find_one(query, fields=None):
                        return None

            with self.assertRaises(RuntimeError):
                connection_policy.publish(Broken(), path)
            self.assertEqual(path.read_text(), "previous\n")

    def test_snapshot_is_complete_before_it_becomes_visible(self):
        db = FakeDB([{"_id": "panel", "connect_url": "user-1", "max_ips": 6}], default=5)
        with tempfile.TemporaryDirectory() as folder:
            path = Path(folder) / "connection-policy.v1"
            connection_policy.publish(db, path)
            text = path.read_text()
            header, line = text.splitlines()
            parts = header.split()
            self.assertEqual(parts[0], "v1")
            self.assertEqual(int(parts[3]), 1)
            self.assertEqual(int(parts[4]), 5)
            self.assertTrue(line.endswith(" 6 0"))
            self.assertEqual(os.stat(path).st_mode & 0o777, 0o644)


class ListTests(unittest.TestCase):
    def test_camouflage_parser_matches_previous_behavior(self):
        self.assertEqual(acl_files.camouflage_host_and_port("https://example.com:8443/path"), ("example.com", 8443))
        self.assertEqual(acl_files.camouflage_host_and_port("http://example.com"), ("example.com", 80))
        self.assertEqual(acl_files.camouflage_host_and_port("example.com"), ("example.com", 443))
        self.assertEqual(acl_files.camouflage_host_and_port(""), ("", 443))
        self.assertEqual(acl_files.camouflage_host_and_port("http://example.com:8080"), ("example.com", 8080))

    def test_list_entry_rejects_line_breaks(self):
        self.assertIsNone(acl_files.list_entry("one\ntwo"))
        self.assertEqual(acl_files.list_entry("example.com"), "example.com")

    def test_publish_replaces_atomically_and_preserves_mode(self):
        with tempfile.TemporaryDirectory() as folder:
            target = Path(folder) / "domains.lst"
            target.write_text("old\n")
            os.chmod(target, 0o640)

            changed = acl_files.publish_lists(folder, lambda: {"domains.lst": "new\n"})
            self.assertTrue(changed)
            self.assertEqual(target.read_text(), "new\n")
            self.assertEqual(os.stat(target).st_mode & 0o777, 0o640)
            self.assertFalse(acl_files.publish_lists(folder, lambda: {"domains.lst": "new\n"}))

    def test_haproxy_no_longer_fails_open_or_kills_itself_on_reload(self):
        lua = (ROOT / "haproxy" / "script.lua").read_text()
        entry = (ROOT / "haproxy" / "entrypoint.sh").read_text()
        self.assertNotIn("return 9999", lua)
        self.assertNotIn("socket.http", lua)
        self.assertNotIn("killall", entry)
        self.assertIn("keeping the running configuration", entry)
        self.assertIn("keeping the last good snapshot", lua)


if __name__ == "__main__":
    unittest.main()
