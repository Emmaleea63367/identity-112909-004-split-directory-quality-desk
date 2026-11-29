"""SCIM 接入服务门面。

把四类来源接成一条可解释的链路：

工厂名册（雇佣/厂区） + 身份关联（person_links） + 中心授权（逐线能力）
    -> 期望权限（按人、按生产线）
    -> 台账逐线下发与实效核对
    -> 新签放行闸门与历史签批留存

关键不变量：
* 页未送齐时缺席不等于离岗；
* 更高时序的即时停用不会被迟到旧页复活；
* 中心撤线不动雇佣关系，工厂离岗不删别处有效资格；
* 202 受理不等于台账已实施，未确认前安全侧（签放行）失败关闭；
* 同一人只持有一个台账账号，逐线权限分别生效、分别收敛。
"""
from itertools import count

from .center import PERMISSIONS, CenterError, QualityCenter
from .crypto import LIST_RESPONSE, PATCH_OP, UnknownSource, open_envelope
from .identity import IdentityGraph
from .ledger import LedgerError, LedgerUnavailable, default_op_id
from .roster import RosterConnection, RosterError

IDENTITY_SOURCE = "identity-links"
CENTER_SOURCE = "quality-center"
LEDGER_SOURCE = "ledger"


class ServiceError(Exception):
    """服务层拒绝操作（范围越权、身份未核对等）。"""


class ScimService:
    """持有全部连接状态的内存服务；各连接独立认证在 HTTP 层完成。"""

    def __init__(self, keyring, roster_sources, ledger, op_id_supplier=None):
        self.keyring = keyring
        # 来源名 -> 工厂连接（externalId 只在该连接内有意义）
        self.rosters = {name: RosterConnection(name) for name in roster_sources}
        self.center = QualityCenter()
        self.identities = IdentityGraph()
        self.ledger = ledger
        self._op_id = op_id_supplier or default_op_id
        # 已验签受理的信封，支持来源反复提交时幂等应答
        self._processed = {}
        # 来源档案备查（如台账签批指针解析）
        self.reference = {}
        # 每个账号需要跟踪的生产线
        self._tracked_lines = {}
        # 已下发待确认的操作：(account, line, permission) -> 在途信息
        self.outstanding = {}
        # 签批尝试审计
        self._attempts = []
        self._seq = count(1)

    # ------------------------------------------------------------------
    # 来源接入
    # ------------------------------------------------------------------
    def ingest(self, envelope, connection=None):
        """验签一份来源信封并路由到对应连接处理，返回事务回执。"""
        source, record_id, data = open_envelope(
            envelope, self.keyring, expected_source=connection
        )
        key = (source, record_id)
        if key in self._processed:
            return {"duplicate": True, "source": source, "id": record_id,
                    "receipt": self._processed[key]}
        if source in self.rosters:
            receipt = self._route_roster(source, data)
        elif source == IDENTITY_SOURCE:
            self.identities.load_links(data["person_links"])
            receipt = {"connection": source, "kind": "person-links",
                       "key": record_id, "accepted": True}
        elif source == CENTER_SOURCE:
            receipt = self._route_center(data)
        elif source == LEDGER_SOURCE:
            receipt = self._route_ledger_reference(record_id, data)
        else:
            raise UnknownSource(f"服务未登记该来源连接：{source}")
        self._processed[key] = receipt
        self.reference.setdefault(source, {})[record_id] = data
        return {"duplicate": False, "source": source, "id": record_id, "receipt": receipt}

    def _route_roster(self, source, data):
        connection = self.rosters[source]
        schema = data.get("schemas", [None])[0]
        if schema == LIST_RESPONSE:
            return connection.ingest_page(data)
        if schema == PATCH_OP:
            return connection.ingest_patch(data)
        if schema is None and "externalId" in data:
            # 部分工厂连接直接推送带 issued_revision 的员工条目
            return connection.ingest_entry(data)
        raise RosterError(f"工厂连接 {source} 不认识的消息类型：{schema}")

    def _route_center(self, data):
        if "permissions" in data:
            return self.center.ingest_certification(data)
        if "line" in data:
            return self.center.ingest_line_update(data)
        raise CenterError("中心消息既不是资质快照也不是逐线更新")

    def _route_ledger_reference(self, record_id, data):
        """台账来源档案用于解释录制对端；内存台账可直接播种同样事实。"""
        ingest = getattr(self.ledger, "ingest_reference", None)
        if callable(ingest):
            ingest(record_id, data)
        return {"connection": LEDGER_SOURCE, "kind": "reference",
                "key": record_id, "accepted": True}

    # ------------------------------------------------------------------
    # 雇佣与期望权限
    # ------------------------------------------------------------------
    def person_employment(self, person):
        """汇总某自然人在各工厂连接上的雇佣事实（只看有身份凭据的引用）。"""
        facts = []
        for connection_name, external_id in self.identities.references_of(person):
            connection = self.rosters.get(connection_name)
            if connection is None:
                continue
            employment = connection.get(external_id)
            if employment is not None:
                facts.append({
                    "connection": connection_name,
                    "externalId": external_id,
                    "active": employment.active,
                    "sites": sorted(employment.sites),
                    "revision": employment.revision,
                })
        return facts

    def active_sites(self, person):
        """该自然人当前仍在岗的厂区集合（跨连接取并集）。"""
        sites = set()
        for fact in self.person_employment(person):
            if fact["active"]:
                sites.update(fact["sites"])
        return frozenset(sites)

    def desired_permissions(self, person, line):
        """某条线的期望权限：中心授权与在岗厂区同时成立才有效。"""
        center_grants = self.center.effective_permissions(person, line)
        if line not in self.active_sites(person):
            return frozenset()
        return frozenset(center_grants)

    def person_lines(self, person):
        """该自然人涉及的全部生产线：中心授权线 + 在岗厂区 + 已跟踪台账线。"""
        lines = set(self._tracked_lines.get(str(person), set()))
        certification = self.center.person(person)
        if certification is not None:
            lines.update(certification.lines)
        lines.update(self.active_sites(person))
        return frozenset(lines)

    # ------------------------------------------------------------------
    # 台账下发与收敛
    # ------------------------------------------------------------------
    def reconcile_person(self, person):
        """把一个人的期望权限逐线与台账对账，返回下发/在途/收敛明细。"""
        person = str(person)
        account = self.ledger.open_account(person)
        result = {"person": person, "account": account, "lines": [],
                  "submitted": [], "pending": []}
        for line in sorted(self.person_lines(person)):
            line_result = self._reconcile_line(person, account, line)
            result["lines"].append(line_result)
            result["submitted"].extend(line_result["submitted"])
            result["pending"].extend(line_result["pending"])
        result["converged"] = not result["pending"] and all(
            line["converged"] for line in result["lines"]
        )
        return result

    def _observe_line(self, account, line):
        """读取台账实效；未建档的线视为空白版本，连接故障显式上抛。"""
        try:
            return self.ledger.read_line(account, line), None
        except LedgerUnavailable as exc:
            return None, str(exc)
        except LedgerError as exc:
            if "没有该账户/生产线状态" in str(exc) or "台账无此" in str(exc):
                return {"account": account, "line": line,
                        "applied_revision": 0}, None
            return None, str(exc)

    def _reconcile_line(self, person, account, line):
        desired = set(self.desired_permissions(person, line))
        observed, error = self._observe_line(account, line)
        submitted, pending = [], []
        if error is not None:
            for permission in sorted(desired | set(PERMISSIONS)):
                pending.append({
                    "account": account, "line": line, "permission": permission,
                    "reason": "ledger_unavailable", "detail": error,
                })
            return {"line": line, "desired": sorted(desired), "ledger": None,
                    "submitted": submitted, "pending": pending, "converged": False}

        baseline = observed["applied_revision"]
        # 新一轮读取先清理已落实的在途记录：台账版本已推进，
        # 或权限位已经变成在途操作期望的样子，都说明 202 受理真正生效了
        for permission in PERMISSIONS:
            op_key = (account, line, permission)
            in_flight = self.outstanding.get(op_key)
            if not in_flight:
                continue
            applied_by_revision = baseline > in_flight["applied_revision"]
            applied_by_state = observed.get(permission) == in_flight["allowed"]
            if applied_by_revision or applied_by_state:
                self.outstanding.pop(op_key, None)
        for permission in PERMISSIONS:
            want = permission in desired
            current = observed.get(permission)  # None 表示台账尚未明示
            op_key = (account, line, permission)
            if current is want and current is not None:
                self.outstanding.pop(op_key, None)
                continue
            in_flight = self.outstanding.get(op_key)
            if in_flight and in_flight["applied_revision"] == baseline:
                # 已下发且台账版本未推进：受理不等于实施，继续等
                pending.append({
                    "account": account, "line": line, "permission": permission,
                    "reason": "awaiting_ledger_application",
                    "op_id": in_flight["op_id"],
                })
                continue
            if current is None and not want:
                # 台账未明示且本地也不期望开通：安全侧天然失败关闭，
                # 无需下发也无需等待，视为该权限位已对齐（保持无权限）
                self.outstanding.pop(op_key, None)
                continue
            # 每个权限位独立 PatchOp，台账逐线分别落权、分别回执
            op_id = self._op_id(account, line, permission, want)
            operations = [{
                "op": "add" if want else "remove",
                "path": f"permissions[eq {permission}]",
            }]
            try:
                self.ledger.submit_line_update(
                    account, line, baseline, operations, op_id
                )
            except LedgerUnavailable as exc:
                pending.append({
                    "account": account, "line": line, "permission": permission,
                    "reason": "ledger_unavailable", "detail": str(exc),
                })
                continue
            except LedgerError as exc:
                # 台账版本已被别的流程推进：不重复下发，等下一轮读取
                pending.append({
                    "account": account, "line": line, "permission": permission,
                    "reason": "ledger_conflict", "detail": str(exc),
                })
                continue
            record = {"op_id": op_id, "account": account, "line": line,
                      "permission": permission, "allowed": want,
                      "applied_revision": baseline}
            self.outstanding[op_key] = record
            submitted.append(record)
            if getattr(self.ledger, "synchronous", False):
                # 同步台账：受理即落实，立即从在途清单移除
                self.outstanding.pop(op_key, None)
            else:
                pending.append({
                    "account": account, "line": line, "permission": permission,
                    "reason": "awaiting_ledger_application", "op_id": op_id,
                })
        converged = not any(item["line"] == line for item in pending)
        return {"line": line, "desired": sorted(desired),
                "ledger": observed, "submitted": submitted,
                "pending": pending, "converged": converged}

    def reconcile_all(self):
        # 只对中心实际授权过的自然人开通/对账；仅有身份引用或仅在岗、
        # 但没有任何生产线资质的人不产生台账账号
        persons = sorted(self.center.all_persons())
        return [self.reconcile_person(person) for person in persons]

    @property
    def pending_work(self):
        """管理员视角：还在等待身份核对或台账落实的工作清单。"""
        work = []
        observed = self._observed_references()
        review = self.identities.review(observed, self._display_names())
        for item in review["pending_identity"]:
            work.append({"type": "identity_review", **item})
        for record in self.outstanding.values():
            work.append({"type": "ledger_application", **record})
        return work

    # ------------------------------------------------------------------
    # 经办人视图与签放行闸门
    # ------------------------------------------------------------------
    def line_view(self, person, line):
        """台账经办人看到的这条线当前能否查、能否签。"""
        person = str(person)
        account = self.ledger.open_account(person)
        desired = set(self.desired_permissions(person, line))
        observed, error = self._observe_line(account, line)
        effective = {}
        for permission in PERMISSIONS:
            # 失败关闭：期望授权且台账明确实施，才算真正生效
            effective[permission] = (
                permission in desired
                and observed is not None
                and observed.get(permission) is True
            )
        return {
            "person": person,
            "account": account,
            "line": line,
            "employment_sites": sorted(self.active_sites(person)),
            "desired": sorted(desired),
            "ledger": observed if error is None else {"unavailable": error},
            "effective": effective,
            "pending": [
                item for item in self._reconcile_line(person, account, line)["pending"]
            ],
        }

    def can_release(self, person, line):
        """签放行决策：按当时在岗关系、生产线权限及台账实效判定。"""
        person = str(person)
        if line not in self.active_sites(person):
            return {"allowed": False, "reason": "employment_not_active"}
        if "release" not in self.center.effective_permissions(person, line):
            return {"allowed": False, "reason": "center_release_revoked"}
        account = self.ledger.open_account(person)
        observed, error = self._observe_line(account, line)
        if error is not None:
            return {"allowed": False, "reason": "ledger_unavailable", "detail": error}
        if observed.get("release") is not True:
            # 停用/变更尚未落到台账，或台账尚未明示该权限位：
            # 这条线不得继续执行新签放行（失败关闭）
            reason = (
                "ledger_not_confirmed"
                if "release" in observed
                else "ledger_state_unknown"
            )
            return {"allowed": False, "reason": reason, "ledger": observed}
        return {"allowed": True, "reason": "ok", "account": account,
                "applied_revision": observed["applied_revision"]}

    def attempt_release(self, person, line, entry):
        """记录一次签批尝试；是否落账只看当时关系与权限，不追溯改写。"""
        decision = self.can_release(person, line)
        attempt = {
            "seq": next(self._seq),
            "entry": entry,
            "person": str(person),
            "line": line,
            **decision,
        }
        self._attempts.append(attempt)
        return attempt

    def release_history(self, entry):
        """解析已落账签批；历史真实签成的记录仍显示原经办人账号。"""
        pointer = self.ledger.read_release(entry)
        record = dict(pointer)
        # 内存台账可能已保存完整记录；HTTP 对端只给来源指针，需再解析档案
        if "operator_account" in record:
            return record
        source = pointer.get("source")
        record_id = pointer.get("id")
        original = self.reference.get(source, {}).get(record_id)
        if original is not None:
            record["operator_account"] = original["account"]
            record["line"] = original["line"]
            record["decided_at"] = original["decided_at"]
            record["local_revision"] = original["local_revision"]
        return record

    @property
    def attempts(self):
        return list(self._attempts)

    # ------------------------------------------------------------------
    # 分连接管理视图（严格隔离，不能跨连接查另一厂人员资料）
    # ------------------------------------------------------------------
    def roster_status(self, connection):
        if connection not in self.rosters:
            raise ServiceError(f"未知工厂连接：{connection}")
        return self.rosters[connection].roster_status()

    def identity_review(self):
        return self.identities.review(
            self._observed_references(), self._display_names()
        )

    def known_persons(self):
        persons = set(self.identities.persons())
        persons.update(self.center.all_persons())
        return frozenset(persons)

    def _observed_references(self):
        observed = {}
        for name, connection in self.rosters.items():
            observed[name] = sorted(connection.all_employment())
        return observed

    def _display_names(self):
        names = {}
        for name, connection in self.rosters.items():
            for external_id, employment in connection.all_employment().items():
                display = getattr(employment, "display_name", None)
                if display:
                    names[(name, external_id)] = display
        return names
