"""质量检验中心侧的逐线资质管理。

中心按自然人（person）发放生产线能力，与工厂连接的 externalId 无关。
中心可以撤一条线上的资质，但不能触碰该员工在别处有效的雇佣关系。
``issued_revision`` 是中心连接自己的权威时序。
"""
from dataclasses import dataclass, field

PERMISSIONS = ("read", "release")


class CenterError(ValueError):
    """中心消息结构或权限值不合法。"""


@dataclass
class LineGrant:
    """一条生产线上当前有效的权限集合及其来源时序。"""

    permissions: frozenset = frozenset()
    revision: int = 0

    def allows(self, permission):
        return permission in self.permissions


@dataclass
class PersonCertification:
    """一名自然人在各生产线上的授权。"""

    person: str
    lines: dict = field(default_factory=dict)
    revision: int = 0

    def effective(self, line):
        grant = self.lines.get(line)
        return frozenset(grant.permissions) if grant else frozenset()


class QualityCenter:
    """中心连接的全部授权状态。"""

    def __init__(self):
        self._persons = {}
        self.accepted = []

    def ingest_certification(self, message):
        """整份资质快照，按 issued_revision 整体取舍。"""
        person = str(message["person"])
        revision = int(message["issued_revision"])
        permissions = message.get("permissions", {})
        known = self._persons.get(person)
        if known is not None and revision < known.revision:
            return self._receipt("certification", person, stale=True)
        certification = PersonCertification(person, {}, revision)
        for line, grants in permissions.items():
            self._validate_permissions(grants)
            certification.lines[line] = LineGrant(frozenset(grants), revision)
        self._persons[person] = certification
        return self._receipt("certification", person)

    def ingest_line_update(self, message):
        """单条生产线的即时授权变更。"""
        person = str(message["person"])
        line = str(message["line"])
        permission = str(message["permission"])
        revision = int(message["issued_revision"])
        if permission not in PERMISSIONS:
            raise CenterError(f"未知权限：{permission}")
        certification = self._persons.get(person)
        if certification is None:
            # 没有快照先到：建立空壳，等快照到达时再按整体时序对账
            certification = PersonCertification(person)
            self._persons[person] = certification
        grant = certification.lines.get(line, LineGrant())
        if revision < grant.revision or revision < certification.revision:
            return self._receipt("line-update", f"{person}/{line}", stale=True)
        current = set(grant.permissions)
        if message.get("allowed", True):
            current.add(permission)
        else:
            current.discard(permission)
        certification.lines[line] = LineGrant(frozenset(current), revision)
        certification.revision = max(certification.revision, revision)
        return self._receipt("line-update", f"{person}/{line}")

    @staticmethod
    def _validate_permissions(grants):
        invalid = set(grants) - set(PERMISSIONS)
        if invalid:
            raise CenterError(f"未知权限：{sorted(invalid)}")

    def _receipt(self, kind, key, stale=False):
        receipt = {
            "connection": "quality-center",
            "kind": kind,
            "key": key,
            "accepted": not stale,
            "stale": stale,
        }
        if not stale:
            self.accepted.append(receipt)
        return receipt

    def person(self, person):
        return self._persons.get(str(person))

    def effective_permissions(self, person, line):
        """某自然人在某条线上的当前中心授权（不考虑雇佣关系）。"""
        certification = self._persons.get(str(person))
        if certification is None:
            return frozenset()
        return certification.effective(line)

    def all_persons(self):
        return dict(self._persons)

    def status(self):
        return {
            "connection": "quality-center",
            "persons": [
                {
                    "person": certification.person,
                    "revision": certification.revision,
                    "lines": {
                        line: {
                            "permissions": sorted(grant.permissions),
                            "revision": grant.revision,
                        }
                        for line, grant in certification.lines.items()
                    },
                }
                for certification in self._persons.values()
            ],
            "accepted": list(self.accepted),
        }
