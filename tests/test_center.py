"""质量中心：逐线资质快照与即时撤权，按连接自己的时序取舍。"""
import unittest

from scim.center import CenterError, QualityCenter


CERT = {
    "person": "p21",
    "permissions": {
        "wash-b": ["read", "release"],
        "pack": ["read", "release"],
    },
    "issued_revision": 71,
}


class QualityCenterTests(unittest.TestCase):
    def setUp(self):
        self.center = QualityCenter()

    def test_snapshot_then_line_revocation(self):
        self.center.ingest_certification(CERT)
        self.assertEqual(
            self.center.effective_permissions("p21", "wash-b"),
            frozenset({"read", "release"}),
        )
        self.center.ingest_line_update({
            "person": "p21", "line": "wash-b", "permission": "release",
            "issued_revision": 72, "allowed": False,
        })
        self.assertEqual(
            self.center.effective_permissions("p21", "wash-b"),
            frozenset({"read"}),
        )
        # 撤一条线不影响另一条线，也不触碰任何雇佣关系（中心无雇佣状态）
        self.assertEqual(
            self.center.effective_permissions("p21", "pack"),
            frozenset({"read", "release"}),
        )

    def test_out_of_order_update_ignored(self):
        self.center.ingest_certification(CERT)
        stale = self.center.ingest_line_update({
            "person": "p21", "line": "wash-b", "permission": "release",
            "issued_revision": 70, "allowed": False,
        })
        self.assertTrue(stale["stale"])
        self.assertIn("release", self.center.effective_permissions("p21", "wash-b"))

    def test_older_snapshot_does_not_downgrade(self):
        self.center.ingest_certification(CERT)
        self.center.ingest_line_update({
            "person": "p21", "line": "wash-b", "permission": "release",
            "issued_revision": 72, "allowed": False,
        })
        # 旧快照不能把时序更新的逐线撤权盖回去
        older = self.center.ingest_certification(dict(CERT, issued_revision=71))
        self.assertTrue(older["stale"])
        self.assertEqual(
            self.center.effective_permissions("p21", "wash-b"),
            frozenset({"read"}),
        )

    def test_line_update_before_snapshot_creates_shell(self):
        self.center.ingest_line_update({
            "person": "p88", "line": "pack", "permission": "read",
            "issued_revision": 1, "allowed": True,
        })
        self.assertEqual(
            self.center.effective_permissions("p88", "pack"), frozenset({"read"})
        )

    def test_unknown_permission_rejected(self):
        with self.assertRaises(CenterError):
            self.center.ingest_certification({
                "person": "p21", "permissions": {"pack": ["admin"]},
                "issued_revision": 1,
            })


if __name__ == "__main__":
    unittest.main()
