"""HTTP 接口：独立连接认证、跨连接隔离、与录制台账对端联调。"""
import json
import threading
import unittest
from urllib.error import HTTPError
from urllib.request import Request, urlopen

from counterpart import CounterpartServer, load_cassettes

from scim.ledger import HttpLedger
from scim.server import ScimHttpServer
from scim.service import CENTER_SOURCE, IDENTITY_SOURCE, ScimService

from tests.helpers import ExportedSources, ROSTER_SOURCES

TOKENS = {
    "token-a": {"scope": "roster", "connection": "directory-a"},
    "token-b": {"scope": "roster", "connection": "directory-b"},
    "token-center": {"scope": "center", "connection": "quality-center"},
    "token-admin": {"scope": "admin"},
}


def http(method, url, token=None, payload=None):
    data = json.dumps(payload, ensure_ascii=False).encode("utf-8") if payload else None
    headers = {"Content-Type": "application/json"}
    if token:
        headers["Authorization"] = f"Bearer {token}"
    request = Request(url, data=data, headers=headers, method=method)
    try:
        with urlopen(request, timeout=5) as response:
            return response.status, json.loads(response.read().decode("utf-8"))
    except HTTPError as exc:
        return exc.code, json.loads(exc.read().decode("utf-8"))


class ServerTestBase(unittest.TestCase):
    def setUp(self):
        self.sources = ExportedSources()
        self.ledger = self.build_ledger()
        self.service = ScimService(
            self.sources.keyring, list(ROSTER_SOURCES), self.ledger
        )
        self.server = ScimHttpServer(("127.0.0.1", 0), self.service, TOKENS)
        self.worker = threading.Thread(
            target=self.server.serve_forever, kwargs={"poll_interval": 0.01}
        )
        self.worker.start()
        self.base = f"http://127.0.0.1:{self.server.server_port}"

    def build_ledger(self):
        from scim.ledger import MemoryLedger
        return MemoryLedger()

    def tearDown(self):
        self.server.shutdown()
        self.worker.join(timeout=2)
        self.server.server_close()
        self.sources.close()

    def ingest(self, source, record_id, token):
        return http("POST", f"{self.base}/sources/ingest", token,
                    self.sources.envelope(source, record_id))


class HttpAuthTests(ServerTestBase):
    def test_ingest_requires_token(self):
        status, body = http(
            "POST", f"{self.base}/sources/ingest",
            payload=self.sources.envelope(IDENTITY_SOURCE, "person-links"),
        )
        self.assertEqual(status, 401)

    def test_roster_token_bound_to_own_connection(self):
        # a 厂令牌不能投 b 厂来源（签名来源与连接不符）
        status, body = self.ingest("directory-b", "active", "token-a")
        self.assertEqual(status, 422)
        # 投本连接消息正常受理
        status, body = self.ingest("directory-a", "page-one", "token-a")
        self.assertEqual(status, 200)
        self.assertFalse(body["duplicate"])

    def test_center_token_ingests_center_only(self):
        status, _ = self.ingest("quality-center", "certification", "token-center")
        self.assertEqual(status, 200)
        status, _ = self.ingest("directory-a", "page-one", "token-center")
        self.assertEqual(status, 422)

    def test_roster_endpoint_cross_connection_forbidden(self):
        self.ingest("directory-a", "page-one", "token-a")
        status, body = http("GET", f"{self.base}/rosters/directory-a", "token-b")
        self.assertEqual(status, 403)
        status, body = http("GET", f"{self.base}/rosters/directory-a", "token-a")
        self.assertEqual(status, 200)
        self.assertFalse(body["complete"])

    def test_admin_endpoints_reject_roster_token(self):
        status, _ = http("GET", f"{self.base}/admin/pending", "token-a")
        self.assertEqual(status, 403)
        status, body = http("GET", f"{self.base}/admin/pending", "token-admin")
        self.assertEqual(status, 200)
        self.assertIn("pending", body)

    def test_repeated_submission_confirmed_duplicate(self):
        first = self.ingest("directory-a", "page-one", "token-a")
        second = self.ingest("directory-a", "page-one", "token-a")
        self.assertFalse(first[1]["duplicate"])
        self.assertTrue(second[1]["duplicate"])


class _BlackHoleLedger:
    """委托占位：读状态直接看内存台账，更新在 HTTP 阶段前全部吞掉。"""

    synchronous = True

    def __init__(self, memory):
        self.memory = memory

    def read_line(self, account, line):
        return self.memory.read_line(account, line)

    def submit_line_update(self, *args, **kwargs):
        return {"submitted": True}

    def read_release(self, entry):
        return self.memory.read_release(entry)


class RoutedLedger:
    """wash-b 走录制 HTTP 对端，其余生产线在内存实施。"""

    def __init__(self, memory, http_ledger, delegated_lines):
        self.memory = memory
        self.http_ledger = http_ledger
        self.delegated = set(delegated_lines)

    def open_account(self, person):
        return self.memory.open_account(person)

    def submit_line_update(self, account, line, *args, **kwargs):
        if line in self.delegated:
            return self.http_ledger.submit_line_update(account, line, *args, **kwargs)
        return self.memory.submit_line_update(account, line, *args, **kwargs)

    def read_line(self, account, line):
        if line in self.delegated:
            return self.http_ledger.read_line(account, line)
        return self.memory.read_line(account, line)

    def read_release(self, entry):
        try:
            return self.http_ledger.read_release(entry)
        except Exception:
            return self.memory.read_release(entry)

    def ingest_reference(self, record_id, data):
        return self.memory.ingest_reference(record_id, data)


class CassetteStaleFlowTests(ServerTestBase):
    """用录制的 stale/confirmed 时点驱动真实 HTTP 台账客户端。"""

    def build_ledger(self):
        return None  # 在测试中按阶段替换

    def _drive_phase(self, phase):
        cassette = load_cassettes()[phase]
        with CounterpartServer(("127.0.0.1", 0), cassette) as ledger_server:
            worker = threading.Thread(
                target=ledger_server.serve_forever,
                kwargs={"poll_interval": 0.01},
            )
            worker.start()
            try:
                http_ledger = HttpLedger(
                    f"http://127.0.0.1:{ledger_server.server_port}"
                )
                self.service.ledger = RoutedLedger(
                    self.memory, http_ledger, {"wash-b"}
                )
                yield
            finally:
                ledger_server.shutdown()
                worker.join(timeout=2)

    def _load_full_scenario(self):
        from scim.ledger import MemoryLedger
        self.memory = MemoryLedger()
        self.service.ledger = self.memory
        for source, record_id in [
            (IDENTITY_SOURCE, "person-links"),
            ("ledger", "before"),
            ("ledger", "accepted-release"),
            ("directory-a", "page-one"),
            ("directory-a", "page-two"),
            ("directory-b", "active"),
            (CENTER_SOURCE, "certification"),
            (CENTER_SOURCE, "line-update"),
            ("directory-a", "disable"),
        ]:
            token = "token-center" if source == CENTER_SOURCE else "token-admin"
            status, body = self.ingest(source, record_id, token)
            self.assertEqual(status, 200, body)
        # 来源档案只给版本号；补上与录制对端一致的初始权限位：
        # wash-b 的 read 已撤销、release 仍在，使 HTTP 阶段只产生一条
        # cassette 里录制的 release remove
        self.memory.seed_line("quality-09", "p21", "wash-b", 7,
                              read=False, release=True)
        self.memory.seed_line("quality-09", "p21", "pack", 5,
                              read=True, release=True)
        # 先收敛非录制线：临时把 wash-b 标为委托，使内存阶段不触碰它
        self.service.ledger = RoutedLedger(
            self.memory, _BlackHoleLedger(self.memory), {"wash-b"}
        )
        self.service.reconcile_person("p21")
        wash = self.memory.read_line("quality-09", "wash-b")
        self.assertTrue(wash["release"])

    def test_stale_acceptance_blocks_release_until_confirmed(self):
        self._load_full_scenario()
        # 阶段一：台账只受理（202），GET 仍是 applied_revision=7 的旧实效
        for _ in self._drive_phase("stale"):
            status, body = http(
                "POST", f"{self.base}/admin/reconcile", "token-admin",
                {"person": "p21"},
            )
            self.assertEqual(status, 200)
            result = body["results"][0]
            self.assertFalse(result["converged"])
            pending = {
                (item["line"], item["permission"]): item["reason"]
                for item in result["pending"]
            }
            self.assertEqual(
                pending.get(("wash-b", "release")),
                "awaiting_ledger_application",
            )
            status, line = http(
                "GET", f"{self.base}/lines/p21/wash-b", "token-admin"
            )
            self.assertEqual(status, 200)
            self.assertFalse(line["effective"]["release"])
            self.assertEqual(line["ledger"]["applied_revision"], 7)

        # 阶段二：对端已实施到 revision 8，wash-b 撤权确认；历史签批可解析
        for _ in self._drive_phase("confirmed"):
            status, body = http(
                "POST", f"{self.base}/admin/reconcile", "token-admin",
                {"person": "p21"},
            )
            self.assertEqual(status, 200)
            self.assertTrue(body["results"][0]["converged"])
            status, wash = http(
                "GET", f"{self.base}/lines/p21/wash-b", "token-admin"
            )
            self.assertFalse(wash["effective"]["release"])
            self.assertEqual(wash["ledger"]["applied_revision"], 8)
            status, history = http(
                "GET", f"{self.base}/releases/batch-16", "token-admin"
            )
            self.assertEqual(status, 200)
            self.assertEqual(history["operator_account"], "quality-09")


if __name__ == "__main__":
    unittest.main()
