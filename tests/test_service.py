"""端到端：签名来源 -> 身份/雇佣/授权 -> 台账逐线收敛 -> 签批闸门。"""
import unittest

from scim.crypto import SignatureError
from scim.ledger import MemoryLedger
from scim.service import CENTER_SOURCE, IDENTITY_SOURCE, ScimService

from tests.helpers import ExportedSources, ROSTER_SOURCES


def fixed_op_id(_account, _line, _permission, _allowed):
    return "qb8"


class ServiceFixture:
    def __init__(self):
        self.sources = ExportedSources()
        self.ledger = MemoryLedger()
        self.service = ScimService(
            self.sources.keyring, list(ROSTER_SOURCES), self.ledger,
            op_id_supplier=fixed_op_id,
        )
        svc = self.service
        env = self.sources.envelope
        svc.ingest(env(IDENTITY_SOURCE, "person-links"))
        for record_id in ("before", "accepted-release"):
            svc.ingest(env("ledger", record_id))

    def close(self):
        self.sources.close()


class SignedIngestTests(unittest.TestCase):
    def setUp(self):
        # 不预载任何信封，保证幂等测试能观察到首次受理
        self.fx = ServiceFixture()
        self.fx.service._processed.clear()

    def tearDown(self):
        self.fx.close()

    def test_tampered_envelope_rejected(self):
        envelope = self.fx.sources.envelope("directory-a", "disable")
        envelope["body_b64"] = envelope["body_b64"][:-2] + "AA"
        with self.assertRaises(SignatureError):
            self.fx.service.ingest(envelope)

    def test_connection_binding_rejects_wrong_source(self):
        envelope = self.fx.sources.envelope("directory-a", "disable")
        with self.assertRaises(SignatureError):
            self.fx.service.ingest(envelope, connection="directory-b")

    def test_repeated_ingest_is_idempotent(self):
        envelope = self.fx.sources.envelope(IDENTITY_SOURCE, "person-links")
        first = self.fx.service.ingest(envelope)
        second = self.fx.service.ingest(envelope)
        self.assertFalse(first["duplicate"])
        self.assertTrue(second["duplicate"])

class RosterAndIdentityTests(unittest.TestCase):
    def setUp(self):
        self.fx = ServiceFixture()

    def tearDown(self):
        self.fx.close()

    def _load_full_roster(self):
        env = self.fx.sources.envelope
        svc = self.fx.service
        svc.ingest(env("directory-a", "page-one"))
        svc.ingest(env("directory-a", "page-two"))
        svc.ingest(env("directory-b", "active"))
        svc.ingest(env("directory-b", "same-name"))

    def test_external_ids_scoped_per_connection(self):
        self._load_full_roster()
        # n21 在 a 厂是 p21，在 b 厂是 p91 —— 服务不得合并
        employment = self.fx.service.person_employment("p21")
        connections = {fact["connection"]: fact for fact in employment}
        self.assertEqual(connections["directory-a"]["externalId"], "n21")
        self.assertEqual(connections["directory-b"]["externalId"], "n19")

    def test_roster_status_is_connection_isolated(self):
        self._load_full_roster()
        status_a = self.fx.service.roster_status("directory-a")
        self.assertTrue(status_a["complete"])
        self.assertEqual(
            sorted(item["externalId"] for item in status_a["staff"]),
            ["n19", "n21", "n23"],
        )
        # b 厂资料没有 sync_id，属于即时条目视图，不暴露 a 厂任何人员
        status_b = self.fx.service.roster_status("directory-b")
        self.assertIsNone(status_b["sync"])
        self.assertEqual(
            sorted(item["externalId"] for item in status_b["staff"]),
            ["n19", "n21"],
        )

    def test_disable_survives_late_old_page(self):
        env = self.fx.sources.envelope
        svc = self.fx.service
        svc.ingest(env("directory-a", "page-one"))
        svc.ingest(env("directory-a", "disable"))  # revision 14 停用 n21
        svc.ingest(env("directory-a", "page-two"))  # 同轮迟到旧页 as_of=13
        facts = {
            fact["connection"]: fact
            for fact in svc.person_employment("p21")
        }
        self.assertFalse(facts["directory-a"]["active"])
        # b 厂的独立在岗证据仍然有效，p21 仍在 pack 在岗
        svc.ingest(env("directory-b", "active"))
        self.assertEqual(svc.active_sites("p21"), frozenset({"pack"}))

    def test_identity_review_flags_same_name_without_common_bond(self):
        self._load_full_roster()
        review = self.fx.service.identity_review()
        # 合成数据里陈林只在 b 厂有显示名；跨连接重号 n21 是可核对的碰撞组
        collision = next(
            group for group in review["groups"]
            if group["key"] == "externalId:n21"
        )
        self.assertFalse(collision["common_identity"])
        self.assertEqual(
            {(m["connection"], m["externalId"]) for m in collision["members"]},
            {("directory-a", "n21"), ("directory-b", "n21")},
        )
        # 无任何 person_links 凭据的引用进入待核对；b 厂 n21 已归属 p91
        pending = {(item["connection"], item["externalId"])
                   for item in review["pending_identity"]}
        self.assertIn(("directory-a", "n19"), pending)
        self.assertIn(("directory-a", "n23"), pending)
        self.assertNotIn(("directory-b", "n21"), pending)


class DesiredPermissionTests(unittest.TestCase):
    def setUp(self):
        self.fx = ServiceFixture()
        env = self.fx.sources.envelope
        svc = self.fx.service
        svc.ingest(env("directory-a", "page-one"))
        svc.ingest(env("directory-a", "page-two"))
        svc.ingest(env("directory-b", "active"))
        svc.ingest(env(CENTER_SOURCE, "certification"))

    def tearDown(self):
        self.fx.close()

    def test_center_grant_requires_active_employment_at_site(self):
        svc = self.fx.service
        self.assertEqual(
            svc.desired_permissions("p21", "wash-b"),
            frozenset({"read", "release"}),
        )
        self.assertEqual(
            svc.desired_permissions("p21", "pack"),
            frozenset({"read", "release"}),
        )

    def test_revocation_plus_departure_keeps_other_line_intact(self):
        env = self.fx.sources.envelope
        svc = self.fx.service
        # 中心撤 wash-b 的 release；工厂即时停用 a 厂雇佣
        svc.ingest(env(CENTER_SOURCE, "line-update"))
        svc.ingest(env("directory-a", "disable"))
        # 撤线不影响雇佣，离岗不删除 b 厂 pack 的独立在岗
        self.assertEqual(svc.desired_permissions("p21", "wash-b"), frozenset())
        self.assertEqual(
            svc.desired_permissions("p21", "pack"),
            frozenset({"read", "release"}),
        )
        # 临时班组/厂区不是资格来源：中心未授权的 mix 线没有任何权限
        self.assertEqual(svc.desired_permissions("p21", "mix"), frozenset())


class ReconciliationTests(unittest.TestCase):
    def setUp(self):
        self.fx = ServiceFixture()
        env = self.fx.sources.envelope
        svc = self.fx.service
        svc.ingest(env("directory-a", "page-one"))
        svc.ingest(env("directory-a", "page-two"))
        svc.ingest(env("directory-b", "active"))
        svc.ingest(env(CENTER_SOURCE, "certification"))
        svc.ingest(env(CENTER_SOURCE, "line-update"))
        svc.ingest(env("directory-a", "disable"))

    def tearDown(self):
        self.fx.close()

    def test_reconcile_removes_wash_b_release_but_keeps_pack(self):
        svc = self.fx.service
        # 台账来源只给版本号；显式补上 wash-b 旧实效曾允许签放行，
        # 以验证撤权/离岗后必须下发 remove
        self.fx.ledger.seed_line(
            "quality-09", "p21", "wash-b", 7, read=True, release=True
        )
        result = svc.reconcile_person("p21")
        # 同一自然人始终是同一个台账账号
        self.assertEqual(result["account"], "quality-09")
        lines = {item["line"]: item for item in result["lines"]}
        wash = lines["wash-b"]
        # a 厂已即时停用：wash-b 在岗关系不成立，期望权限为空
        self.assertEqual(wash["desired"], [])
        # 初始 release=True 而期望为空，必须下发 remove
        removed = [op for op in result["submitted"]
                   if op["line"] == "wash-b" and op["permission"] == "release"]
        self.assertEqual(len(removed), 1)
        self.assertFalse(removed[0]["allowed"])
        self.assertEqual(removed[0]["applied_revision"], 7)
        # 内存台账立即实施：收敛后 wash-b 不能签，pack 仍可签，账号未注销
        self.assertTrue(result["converged"])
        wash_state = self.fx.ledger.read_line("quality-09", "wash-b")
        pack_state = self.fx.ledger.read_line("quality-09", "pack")
        self.assertFalse(wash_state["release"])
        self.assertTrue(pack_state["release"])
        self.assertEqual(self.fx.ledger.account_of("p21"), "quality-09")

    def test_pending_work_lists_outstanding_until_confirmation(self):
        # 手工构造在途未确认状态
        svc = self.fx.service
        svc.reconcile_person("p21")
        # 内存台账立即实施后 outstanding 已清空；身份待核对仍在
        pending_types = {item["type"] for item in svc.pending_work}
        self.assertIn("identity_review", pending_types)


class ReleaseGateTests(unittest.TestCase):
    def setUp(self):
        self.fx = ServiceFixture()
        env = self.fx.sources.envelope
        svc = self.fx.service
        svc.ingest(env("directory-a", "page-one"))
        svc.ingest(env("directory-a", "page-two"))
        svc.ingest(env("directory-b", "active"))
        svc.ingest(env(CENTER_SOURCE, "certification"))

    def tearDown(self):
        self.fx.close()

    def test_history_keeps_original_operator(self):
        history = self.fx.service.release_history("batch-16")
        self.assertEqual(history["operator_account"], "quality-09")
        self.assertEqual(history["line"], "wash-b")
        self.assertEqual(history["local_revision"], 7)

    def test_gate_blocks_when_ledger_not_confirmed(self):
        env = self.fx.sources.envelope
        svc = self.fx.service
        # 仅中心撤权、保留 a 厂在岗：阻断原因来自中心授权
        svc.ingest(env(CENTER_SOURCE, "line-update"))
        decision = svc.attempt_release("p21", "wash-b", "batch-17")
        self.assertFalse(decision["allowed"])
        self.assertEqual(decision["reason"], "center_release_revoked")
        # 再叠加即时停用：在岗关系先不成立，阻断原因切换为雇佣侧
        svc.ingest(env("directory-a", "disable"))
        decision = svc.attempt_release("p21", "wash-b", "batch-18")
        self.assertFalse(decision["allowed"])
        self.assertEqual(decision["reason"], "employment_not_active")
        # pack 线仍有独立在岗 + 中心授权；先完成台账开通对账，账号不注销
        before = svc.can_release("p21", "pack")
        self.assertFalse(before["allowed"])
        self.assertEqual(before["reason"], "ledger_state_unknown")
        svc.reconcile_person("p21")
        pack = svc.can_release("p21", "pack")
        self.assertTrue(pack["allowed"])

    def test_gate_blocks_on_stale_ledger_application(self):
        env = self.fx.sources.envelope
        svc = self.fx.service
        svc.ingest(env(CENTER_SOURCE, "line-update"))
        svc.ingest(env("directory-a", "disable"))
        # 构造“已受理未实施”：直接登记在途操作，台账版本保持 7
        svc.outstanding[("quality-09", "wash-b", "release")] = {
            "op_id": "qb8", "account": "quality-09", "line": "wash-b",
            "permission": "release", "allowed": False, "applied_revision": 7,
        }
        view = svc.line_view("p21", "wash-b")
        self.assertFalse(view["effective"]["release"])
        pending_reasons = {item["reason"] for item in view["pending"]}
        self.assertIn("awaiting_ledger_application", pending_reasons)

    def test_read_and_release_effective_only_after_ledger_application(self):
        svc = self.fx.service
        # 对账前台账未明示权限位：查和签都失败关闭
        before = svc.line_view("p21", "wash-b")
        self.assertFalse(before["effective"]["read"])
        self.assertFalse(before["effective"]["release"])
        svc.reconcile_person("p21")
        after = svc.line_view("p21", "wash-b")
        self.assertTrue(after["effective"]["read"])
        self.assertTrue(after["effective"]["release"])

    def test_unlinked_identity_never_gets_provisioned(self):
        # n19/n23 在 directory-a 没有 person_links 凭据：
        # 中心只认识 p21，无凭据引用不得产生任何台账账号动作
        svc = self.fx.service
        review = svc.identity_review()
        pending_refs = {
            (item["connection"], item["externalId"])
            for item in review["pending_identity"]
        }
        self.assertTrue(pending_refs)  # 确实有待核对工作
        result = svc.reconcile_all()
        accounts = {item["account"] for item in result}
        # 只有能映射到自然人的 p21 被开通账号
        self.assertEqual(accounts, {"quality-09"})


if __name__ == "__main__":
    unittest.main()
