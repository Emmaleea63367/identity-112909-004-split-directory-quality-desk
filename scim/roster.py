"""工厂值班目录（雇佣关系侧）的 SCIM 接收与状态判定。

工厂只能确认在岗、离岗和厂区；班组/厂区不构成签放行资格。
每个连接独立维护自己的权威时序：分页清册带 ``sync_id``/``as_of``，
即时停用是 issued_revision 单调推进的 PatchOp。
"""
from dataclasses import dataclass, field

from .crypto import LIST_RESPONSE, PATCH_OP


@dataclass
class Employment:
    """一名外部员工在本连接内的最新雇佣事实。"""

    external_id: str
    active: bool
    sites: frozenset
    revision: int
    last_event: str
    display_name: str = None

    def to_dict(self):
        return {
            "externalId": self.external_id,
            "active": self.active,
            "sites": sorted(self.sites),
            "revision": self.revision,
            "last_event": self.last_event,
            "displayName": self.display_name,
        }


@dataclass
class SyncSession:
    """一轮分页清册的接收进度。"""

    sync_id: str
    as_of: int
    total_results: int
    received: int = 0
    pages: list = field(default_factory=list)
    seen_external: set = field(default_factory=set)
    complete: bool = False

    def to_dict(self):
        return {
            "sync_id": self.sync_id,
            "as_of": self.as_of,
            "totalResults": self.total_results,
            "received": self.received,
            "pages": [list(span) for span in self.pages],
            "complete": self.complete,
            "seen_external": sorted(self.seen_external),
        }


class RosterError(ValueError):
    """清册或补丁结构不符合本连接约定。"""


class RosterConnection:
    """单个工厂目录连接的全部状态，连接之间互不可见。"""

    def __init__(self, name):
        self.name = name
        self._employment = {}
        self.session = None
        # 已受理事件摘要，支持来源反复提交时的幂等应答
        self.accepted = []

    # ---- 分页清册 -----------------------------------------------------
    def ingest_page(self, page):
        if page.get("schemas", [None])[0] != LIST_RESPONSE:
            raise RosterError("分页清册必须是 SCIM ListResponse")
        sync_id = str(page["sync_id"])
        as_of = int(page["as_of"])
        total = int(page["totalResults"])
        start = int(page["startIndex"])  # SCIM 1 基索引
        size = int(page["itemsPerPage"])
        resources = page.get("Resources", [])
        if start < 1 or size < 1 or len(resources) > size:
            raise RosterError("分页字段越界")
        if start + len(resources) - 1 > total:
            raise RosterError("分页覆盖范围超过 totalResults")

        if self.session is None or self.session.sync_id != sync_id:
            self.session = SyncSession(sync_id, as_of, total)
        session = self.session
        if session.as_of != as_of or session.total_results != total:
            raise RosterError("同一 sync_id 下 as_of/totalResults 必须一致")
        page_span = (start, start + len(resources) - 1) if resources else (start, start - 1)
        if page_span in session.pages:
            return self._receipt("page", sync_id, duplicate=True)
        # 旧轮次迟到页：新轮次已经开始时不再让旧页改状态
        session.pages.append(page_span)
        session.received += len(resources)
        session.complete = session.received >= total

        for resource in resources:
            if self._apply_resource(resource, as_of, event="page"):
                session.seen_external.add(str(resource["externalId"]))

        # 只有页全部送齐，才允许把“没看到的人”认定为离岗
        if session.complete:
            self._mark_absent(as_of, session.seen_external)
        return self._receipt("page", sync_id)

    def _apply_resource(self, resource, revision, event):
        external_id = str(resource["externalId"])
        active = bool(resource.get("active", True))
        sites = frozenset(resource.get("sites", []))
        display_name = resource.get("displayName")
        known = self._employment.get(external_id)
        # 同一连接按权威时序取舍：旧事实不能覆盖新事实
        if known is not None and known.revision > revision:
            return False
        self._employment[external_id] = Employment(
            external_id, active, sites, revision, event, display_name
        )
        return True

    def _mark_absent(self, as_of, complete_seen):
        """完整清册中缺席且没有更高时序事实的员工，认定为离岗。"""
        for external_id, employment in self._employment.items():
            if external_id in complete_seen:
                continue
            # 即时停用等更新的时序更高：缺席清册不能复活也不能改写它
            if employment.revision > as_of:
                continue
            self._employment[external_id] = Employment(
                external_id, False, employment.sites, as_of, "absent"
            )

    # ---- 即时停用补丁 -------------------------------------------------
    def ingest_patch(self, patch):
        if patch.get("schemas", [None])[0] != PATCH_OP:
            raise RosterError("即时停用必须是 SCIM PatchOp")
        external_id = str(patch["externalId"])
        revision = int(patch["issued_revision"])
        operations = patch.get("Operations", [])
        if len(operations) != 1:
            raise RosterError("本连接每次只接受单条补丁操作")
        operation = operations[0]
        if operation.get("op") != "replace" or operation.get("path") != "active":
            raise RosterError("工厂连接仅受理 active 替换操作")
        active = bool(operation["value"])
        known = self._employment.get(external_id)
        if known is not None and revision < known.revision:
            # 明确的旧时序消息不能复活较新的停用
            return self._receipt("patch", external_id, stale=True)
        sites = known.sites if known else frozenset()
        display_name = known.display_name if known else None
        self._employment[external_id] = Employment(
            external_id, active, sites, revision, "patch", display_name
        )
        return self._receipt("patch", external_id)

    def _receipt(self, kind, key, duplicate=False, stale=False):
        receipt = {
            "connection": self.name,
            "kind": kind,
            "key": key,
            "accepted": not stale,
            "duplicate": duplicate,
            "stale": stale,
        }
        if not duplicate:
            self.accepted.append(receipt)
        return receipt

    # ---- 即时条目（不带 SCIM 信封的连接内资源消息） -------------------
    def ingest_entry(self, resource):
        """受理连接直接推送的员工条目（带连接自己的 issued_revision）。"""
        if "externalId" not in resource or "issued_revision" not in resource:
            raise RosterError("员工条目必须包含 externalId 与 issued_revision")
        external_id = str(resource["externalId"])
        revision = int(resource["issued_revision"])
        known = self._employment.get(external_id)
        if known is not None and revision < known.revision:
            return self._receipt("entry", external_id, stale=True)
        applied = self._apply_resource(resource, revision, event="entry")
        if not applied:
            return self._receipt("entry", external_id, stale=True)
        return self._receipt("entry", external_id)

    # ---- 查询 ---------------------------------------------------------
    def get(self, external_id):
        return self._employment.get(str(external_id))

    def all_employment(self):
        return dict(self._employment)

    def roster_status(self):
        """生产经理视角：名册同步是否完成、各员工当前状态。"""
        return {
            "connection": self.name,
            "sync": self.session.to_dict() if self.session else None,
            "complete": bool(self.session and self.session.complete),
            "staff": [item.to_dict() for item in self._employment.values()],
            "accepted": list(self.accepted),
        }
