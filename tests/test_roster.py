"""工厂名册：分页完整性、缺席不离岗、即时停用不被旧页复活。"""
import unittest

from scim.roster import RosterConnection, RosterError


def page(sync_id, as_of, total, start, size, resources):
    return {
        "schemas": ["urn:ietf:params:scim:api:messages:2.0:ListResponse"],
        "sync_id": sync_id, "as_of": as_of, "totalResults": total,
        "startIndex": start, "itemsPerPage": size, "Resources": resources,
    }


def patch(external_id, revision, active):
    return {
        "schemas": ["urn:ietf:params:scim:api:messages:2.0:PatchOp"],
        "externalId": external_id, "issued_revision": revision,
        "Operations": [{"op": "replace", "path": "active", "value": active}],
    }


class RosterTests(unittest.TestCase):
    def setUp(self):
        self.roster = RosterConnection("directory-a")
        self.page_one = page("a61", 13, 3, 1, 2, [
            {"externalId": "n19", "active": True, "sites": ["press"]},
            {"externalId": "n21", "active": True, "sites": ["wash-b"]},
        ])
        self.page_two = page("a61", 13, 3, 3, 1, [
            {"externalId": "n23", "active": True, "sites": ["mix"]},
        ])

    def test_incomplete_pages_never_imply_departure(self):
        self.roster.ingest_page(self.page_one)
        status = self.roster.roster_status()
        self.assertFalse(status["complete"])
        # 页没送齐，不能因为没看到 n23 之类而认定任何人离岗
        self.assertTrue(self.roster.get("n21").active)
        self.assertIsNone(self.roster.get("n23"))

    def test_complete_roster_marks_absent_as_left(self):
        self.roster.ingest_page(self.page_one)
        # 先有一个上一轮已知在岗的人
        older = page("a60", 12, 1, 1, 1, [
            {"externalId": "n50", "active": True, "sites": ["mix"]},
        ])
        # 直接构造完整一轮让 n50 缺席
        single = page("a62", 15, 1, 1, 1, [
            {"externalId": "n19", "active": True, "sites": ["press"]},
        ])
        self.roster.ingest_page(older)
        self.roster.ingest_page(single)
        self.assertTrue(self.roster.get("n50").active is False)
        self.assertEqual(self.roster.get("n50").last_event, "absent")

    def test_immediate_disable_then_late_old_page_does_not_revive(self):
        self.roster.ingest_page(self.page_one)
        self.roster.ingest_patch(patch("n21", 14, False))
        self.assertFalse(self.roster.get("n21").active)
        # 同一轮清册的迟到旧页（as_of=13 < 停用 14）不能复活雇佣关系
        self.roster.ingest_page(self.page_two)
        self.assertFalse(self.roster.get("n21").active)
        self.assertEqual(self.roster.get("n21").revision, 14)

    def test_stale_patch_is_ignored_but_accepted_as_known(self):
        self.roster.ingest_page(self.page_one)
        self.roster.ingest_patch(patch("n21", 14, False))
        receipt = self.roster.ingest_patch(patch("n21", 13, True))
        self.assertTrue(receipt["stale"])
        self.assertFalse(self.roster.get("n21").active)

    def test_duplicate_page_is_idempotent(self):
        self.roster.ingest_page(self.page_one)
        receipt = self.roster.ingest_page(self.page_one)
        self.assertTrue(receipt["duplicate"])

    def test_new_sync_round_replaces_old_session(self):
        self.roster.ingest_page(self.page_one)
        new_round = page("a62", 20, 1, 1, 1, [
            {"externalId": "n19", "active": True, "sites": ["press"]},
        ])
        self.roster.ingest_page(new_round)
        self.assertEqual(self.roster.session.sync_id, "a62")
        self.assertTrue(self.roster.session.complete)

    def test_inconsistent_round_metadata_rejected(self):
        self.roster.ingest_page(self.page_one)
        bad = page("a61", 99, 3, 3, 1, [
            {"externalId": "n23", "active": True, "sites": ["mix"]},
        ])
        with self.assertRaises(RosterError):
            self.roster.ingest_page(bad)

    def test_only_active_replace_accepted(self):
        with self.assertRaises(RosterError):
            self.roster.ingest_patch({
                "schemas": ["urn:ietf:params:scim:api:messages:2.0:PatchOp"],
                "externalId": "n21", "issued_revision": 14,
                "Operations": [{"op": "add", "path": "groups", "value": ["temp"]}],
            })


if __name__ == "__main__":
    unittest.main()
