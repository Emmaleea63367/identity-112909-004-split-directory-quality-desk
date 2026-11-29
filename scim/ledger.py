"""质量台账侧端口与本地实现。

旧台账对同一个人只发一份账户号码，但各生产线的权限分别生效。
服务侧把台账视为可查询、可下发的对端：

* ``submit_line_update`` 发送逐线 PatchOp，202 只代表受理，不代表已实施；
* ``read_line`` 读取台账已经实施到哪一条线、当前权限位；
* ``read_release`` 解析已落账签批记录，历史签批保留原经办人。

连接中断或回执陈旧属于正常情形，由上层服务据此阻断新签放行。
"""
import hashlib
import json
from urllib.error import HTTPError, URLError
from urllib.request import Request, urlopen

from .crypto import PATCH_OP


class LedgerError(Exception):
    """台账业务拒绝了请求。"""


class LedgerUnavailable(LedgerError):
    """台账连接中断或响应无法解释。"""


class LedgerPort:
    """台账需要实现的最小端口。"""

    # 同步实施的台账（如内存实现）可置 True：受理即落实；
    # HTTP 对端保持 False，202 只代表受理，必须再读确认
    synchronous = False

    def open_account(self, person):
        raise NotImplementedError

    def submit_line_update(self, account, line, from_revision, operations, op_id):
        raise NotImplementedError

    def read_line(self, account, line):
        raise NotImplementedError

    def read_release(self, entry):
        raise NotImplementedError


def default_op_id(account, line, permission, direction):
    """无外部 id 生成器时的确定性 op_id（短哈希，便于重放去重）。"""
    digest = hashlib.sha256(
        f"{account}|{line}|{permission}|{direction}".encode("utf-8")
    ).hexdigest()
    return digest[:12]


def build_patch(account, line, from_revision, permission, allowed, op_id):
    """构造与台账约定一致的逐线 PatchOp。"""
    verb = "add" if allowed else "remove"
    return {
        "schemas": [PATCH_OP],
        "externalId": account,
        "line": line,
        "from_revision": from_revision,
        "op_id": op_id,
        "Operations": [
            {"op": verb, "path": f"permissions[eq {permission}]"}
        ],
    }


class MemoryLedger(LedgerPort):
    """测试用台账：立即实施更新，完整记录逐线状态与签批。"""

    synchronous = True

    def __init__(self):
        self._accounts = {}          # person -> account
        self._account_owner = {}     # account -> person
        self._next = 1
        self.lines = {}              # (account, line) -> 状态字典
        self.submitted = []          # 已受理的下发请求
        self.releases = {}           # entry -> 签批指针/内容
        # 每条线已受理过的下发基线，支持同一基版本上的逐权限连续提交
        self._accepted_baselines = {}

    def open_account(self, person):
        person = str(person)
        account = self._accounts.get(person)
        if account is None:
            account = f"quality-{self._next:02d}"
            self._next += 1
            self._accounts[person] = account
            self._account_owner[account] = person
        return account

    def account_of(self, person):
        return self._accounts.get(str(person))

    def submit_line_update(self, account, line, from_revision, operations, op_id):
        if account not in self._account_owner:
            raise LedgerError(f"台账未知账户：{account}")
        key = (account, line)
        state = self.lines.setdefault(
            key, {"account": account, "line": line, "applied_revision": from_revision}
        )
        accepted = self._accepted_baselines.setdefault(key, set())
        if state["applied_revision"] > from_revision and from_revision not in accepted:
            raise LedgerError(
                f"from_revision {from_revision} 落后于台账 {state['applied_revision']}"
            )
        changed = False
        for operation in operations:
            path = operation["path"]
            permission = path[path.find("eq ") + 3:path.rfind("]")].strip()
            allowed = operation["op"] == "add"
            if state.get(permission) != allowed:
                state[permission] = allowed
                changed = True
        # 同一基版本上多个逐权限操作按提交顺序实施；无实质变化保持幂等，
        # 有变化时版本只在该基版本上推进一次
        if changed and from_revision not in accepted:
            state["applied_revision"] = from_revision + 1
        accepted.add(from_revision)
        self.submitted.append(
            {"op_id": op_id, "account": account, "line": line, "operations": operations}
        )
        return {"op_id": op_id, "submitted": True}

    def read_line(self, account, line):
        state = self.lines.get((account, line))
        if state is None:
            raise LedgerError(f"台账没有该账户/生产线状态：{account}/{line}")
        return dict(state)

    def read_release(self, entry):
        if entry not in self.releases:
            raise LedgerError(f"台账无此签批记录：{entry}")
        return dict(self.releases[entry])

    def seed_line(self, account, person, line, applied_revision, **permissions):
        """装入台账初始状态（对应来源资料 ledger/before）。"""
        self._accounts.setdefault(str(person), account)
        self._account_owner.setdefault(account, str(person))
        self.lines[(account, line)] = {
            "account": account,
            "line": line,
            "applied_revision": applied_revision,
            **permissions,
        }

    def seed_release(self, entry, record):
        self.releases[entry] = dict(record)

    def ingest_reference(self, record_id, data):
        """消化 ledger 来源档案：初始逐线版本与已落账签批指针。"""
        if "applied_revision" in data:
            # 来源只给版本号，权限位留待服务按中心授权显式补齐；
            # 没有的位保持“未知”，安全侧失败关闭
            for line, revision in data["applied_revision"].items():
                self.seed_line(data["account"], data["person"], line, revision)
        elif "entry" in data:
            self.seed_release(data["entry"], {
                "source": "ledger", "id": record_id,
            })
        else:  # pragma: no cover - 来源资料只有上述两类
            raise LedgerError(f"无法解释的台账来源档案：{record_id}")


class HttpLedger(LedgerPort):
    """通过本机 HTTP 与录制/真实台账对端通信。"""

    def __init__(self, base_url, timeout=5):
        self.base_url = base_url.rstrip("/")
        self.timeout = timeout

    def _request(self, method, path, payload=None):
        data = json.dumps(payload, ensure_ascii=False).encode("utf-8") if payload else None
        request = Request(
            f"{self.base_url}{path}", data=data, method=method,
            headers={"Content-Type": "application/json; charset=utf-8"},
        )
        try:
            with urlopen(request, timeout=self.timeout) as response:
                return json.loads(response.read().decode("utf-8"))
        except HTTPError as exc:
            body = exc.read().decode("utf-8", "replace")
            if exc.code in (404, 409, 400):
                raise LedgerError(f"台账返回 {exc.code}：{body}") from exc
            raise LedgerUnavailable(f"台账 HTTP {exc.code}") from exc
        except (URLError, TimeoutError, ValueError, UnicodeDecodeError) as exc:
            raise LedgerUnavailable(f"台账连接不可用：{exc}") from exc

    def open_account(self, person):  # pragma: no cover - 演练中账户预先存在
        raise LedgerUnavailable("本地对端不支持账户开立，请先在台账建档")

    def submit_line_update(self, account, line, from_revision, operations, op_id):
        payload = {
            "schemas": [PATCH_OP],
            "externalId": account,
            "line": line,
            "from_revision": from_revision,
            "op_id": op_id,
            "Operations": operations,
        }
        return self._request("POST", "/quality/updates", payload)

    def read_line(self, account, line):
        return self._request("GET", f"/quality/lines/{line}")

    def read_release(self, entry):
        return self._request("GET", f"/quality/releases/{entry}")
