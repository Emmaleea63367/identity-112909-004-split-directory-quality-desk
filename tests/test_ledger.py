"""台账端口：内存实现的逐线落权，以及录制对端的陈旧回执语义。"""
import json
import threading
import unittest

from counterpart import CounterpartServer, load_cassettes

from scim.ledger import (
    LedgerError,
    MemoryLedger,
    HttpLedger,
    build_patch,
    default_op_id,
)


class MemoryLedgerTests(unittest.TestCase):
    def setUp(self):
        self.ledger = MemoryLedger()
        self.account = self.ledger.open_account("p21")

    def test_one_account_per_person_separate_lines(self):
        self.assertEqual(self.ledger.open_account("p21"), self.account)
        other = self.ledger.open_account("p91")
        self.assertNotEqual(other, self.account)

    def test_line_updates_apply_independently(self):
        self.ledger.seed_line(self.account, "p21", "wash-b", 7,
                              read=True, release=True)
        self.ledger.seed_line(self.account, "p21", "pack", 5,
                              read=True, release=True)
        patch_ops = [{"op": "remove", "path": "permissions[eq release]"}]
        self.ledger.submit_line_update(self.account, "wash-b", 7, patch_ops, "qb8")
        wash = self.ledger.read_line(self.account, "wash-b")
        pack = self.ledger.read_line(self.account, "pack")
        self.assertEqual(wash["applied_revision"], 8)
        self.assertFalse(wash["release"])
        # 另一条线不受影响，账号保持存在
        self.assertTrue(pack["release"])
        self.assertEqual(self.ledger.account_of("p21"), self.account)

    def test_revision_conflict_rejected(self):
        self.ledger.seed_line(self.account, "p21", "wash-b", 8)
        with self.assertRaises(LedgerError):
            self.ledger.submit_line_update(
                self.account, "wash-b", 7,
                [{"op": "remove", "path": "permissions[eq release]"}], "x",
            )

    def test_unknown_account_rejected(self):
        with self.assertRaises(LedgerError):
            self.ledger.submit_line_update(
                "quality-99", "wash-b", 1,
                [{"op": "remove", "path": "permissions[eq release]"}], "x",
            )

    def test_build_patch_shape_matches_ledger_contract(self):
        payload = build_patch("quality-09", "wash-b", 7, "release", False, "qb8")
        self.assertEqual(payload, {
            "schemas": ["urn:ietf:params:scim:api:messages:2.0:PatchOp"],
            "externalId": "quality-09",
            "line": "wash-b",
            "from_revision": 7,
            "op_id": "qb8",
            "Operations": [{"op": "remove", "path": "permissions[eq release]"}],
        })
        self.assertEqual(len(default_op_id("a", "l", "release", False)), 12)


class HttpLedgerCassetteTests(unittest.TestCase):
    """对端录制：stale 时点 202 受理但 GET 仍是旧版本。"""

    def test_accepted_is_not_applied(self):
        cassette = load_cassettes()["stale"]
        with CounterpartServer(("127.0.0.1", 0), cassette) as server:
            worker = threading.Thread(
                target=server.serve_forever, kwargs={"poll_interval": 0.01}
            )
            worker.start()
            try:
                client = HttpLedger(f"http://127.0.0.1:{server.server_port}")
                request = cassette["/quality/updates"]["request"]
                reply = client.submit_line_update(
                    request["externalId"], request["line"],
                    request["from_revision"], request["Operations"],
                    request["op_id"],
                )
                self.assertEqual(reply, {"op_id": "qb8", "submitted": True})
                line = client.read_line("quality-09", "wash-b")
                # 台账实效版本仍停在 7，且没有 release 位，安全侧必须失败关闭
                self.assertEqual(line["applied_revision"], 7)
                self.assertNotIn("release", line)
                with self.assertRaises(LedgerError):
                    client.read_line("quality-09", "missing-line")
            finally:
                server.shutdown()
                worker.join(timeout=2)


if __name__ == "__main__":
    unittest.main()
