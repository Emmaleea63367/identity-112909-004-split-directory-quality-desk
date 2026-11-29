"""身份关联：externalId 仅连接内有效，同名/同编号分组与待核对清单。"""
import unittest

from scim.identity import IdentityGraph

LINKS = [
    {"person": "p21", "source": "directory-a", "externalId": "n21"},
    {"person": "p21", "source": "directory-b", "externalId": "n19"},
    {"person": "p91", "source": "directory-b", "externalId": "n21"},
]


class IdentityGraphTests(unittest.TestCase):
    def setUp(self):
        self.graph = IdentityGraph(LINKS)

    def test_external_id_only_meaningful_inside_connection(self):
        # 同样叫 n21，在两个连接里属于不同自然人
        self.assertEqual(self.graph.person_for("directory-a", "n21"), "p21")
        self.assertEqual(self.graph.person_for("directory-b", "n21"), "p91")
        # directory-b 的 n19 才与 directory-a 的 n21 是同一人
        self.assertEqual(self.graph.person_for("directory-b", "n19"), "p21")

    def test_references_of_person(self):
        refs = self.graph.references_of("p21")
        self.assertEqual(refs, {("directory-a", "n21"), ("directory-b", "n19")})

    def test_conflicting_link_rejected(self):
        graph = IdentityGraph()
        graph.load_links(LINKS[:1])
        with self.assertRaises(ValueError):
            graph.load_links([
                {"person": "p99", "source": "directory-a", "externalId": "n21"}
            ])

    def test_review_marks_shared_evidence_and_pending(self):
        review = self.graph.review(
            {"directory-a": ["n21"], "directory-b": ["n19", "n21", "n77"]},
            display_names={
                ("directory-a", "n21"): "陈林",
                ("directory-b", "n21"): "陈林",
            },
        )
        keys = {group["key"]: group for group in review["groups"]}
        # 同名两人：无共同归属证据
        same_name = keys["displayName:陈林"]
        self.assertFalse(same_name["common_identity"])
        self.assertIsNone(same_name["person"])
        # 同编号 n21 两人：同样不能合并
        same_external = keys["externalId:n21"]
        self.assertFalse(same_external["common_identity"])
        # n19 只在一个连接出现，但它有身份凭据，不进待核对；n77 无凭据
        self.assertIn(
            {"connection": "directory-b", "externalId": "n77"},
            review["pending_identity"],
        )
        self.assertNotIn(
            {"connection": "directory-b", "externalId": "n19"},
            review["pending_identity"],
        )

    def test_review_group_with_common_identity(self):
        review = self.graph.review(
            {"directory-a": ["n21"], "directory-b": ["n19"]}
        )
        # 这两个引用编号不同，不形成同编号分组；但各自都有同一 person 凭据
        self.assertEqual(self.graph.person_for("directory-a", "n21"),
                         self.graph.person_for("directory-b", "n19"))
        self.assertEqual(review["pending_identity"], [])


if __name__ == "__main__":
    unittest.main()
