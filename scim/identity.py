"""独立身份关联图谱。

``externalId`` 和组编号只在各自连接内有意义，不能跨连接直接比对。
``person_links`` 来自独立身份关联方，每条记录明确连接和不可复用的
人员标识；同一 ``person`` 下的各连接引用属于同一个自然人。
"""
from collections import defaultdict


class IdentityGraph:
    """按 person_links 建立 连接/externalId -> 自然人 的映射。"""

    def __init__(self, links=None):
        # (connection, external_id) -> person
        self._ref_to_person = {}
        # person -> {(connection, external_id)}
        self._person_refs = defaultdict(set)
        if links:
            self.load_links(links)

    def load_links(self, links):
        """载入 person_links 列表；同一引用重复出现必须指向同一人。"""
        for link in links:
            connection = link["source"]
            external_id = str(link["externalId"])
            person = str(link["person"])
            reference = (connection, external_id)
            known = self._ref_to_person.get(reference)
            if known is not None and known != person:
                raise ValueError(
                    f"引用 {connection}/{external_id} 被关联到不同自然人："
                    f"{known} 与 {person}"
                )
            self._ref_to_person[reference] = person
            self._person_refs[person].add(reference)

    def person_for(self, connection, external_id):
        """返回自然人标识；无独立关联凭据时返回 None，表示待核对。"""
        return self._ref_to_person.get((connection, str(external_id)))

    def references_of(self, person):
        """某个自然人在各连接上的全部引用。"""
        return frozenset(self._person_refs.get(str(person), set()))

    def persons(self):
        return frozenset(self._person_refs)

    def review(self, observed, display_names=None):
        """生成管理员身份核对视图。

        ``observed`` 为各连接实际见到的引用：{connection: [external_id...]}；
        ``display_names`` 为 {(connection, external_id): 显示名}，
        用于发现同名记录。返回同编号/同名分组，以及尚无关联凭据的引用。
        """
        display_names = display_names or {}
        groups = {}

        def add_group(key, members):
            refs = sorted(set(members))
            if len(refs) < 2:
                return
            persons = {
                self._ref_to_person.get(ref) for ref in refs
            }
            groups[key] = {
                "members": [
                    {"connection": ref[0], "externalId": ref[1]} for ref in refs
                ],
                # 共同归属证据：全部成员都有 person_links 且指向同一自然人
                "common_identity": (
                    len(persons) == 1 and next(iter(persons)) is not None
                ),
                "person": next(iter(persons)) if len(persons) == 1 else None,
            }

        # 同一 externalId 出现在不同连接（编号只在连接内有意义，天然可疑）
        by_external = defaultdict(list)
        # 同一显示名出现在不同连接
        by_name = defaultdict(list)
        pending = []
        for connection, external_ids in observed.items():
            for external_id in external_ids:
                ref = (connection, str(external_id))
                by_external[ref[1]].append(ref)
                name = display_names.get(ref)
                if name:
                    by_name[name].append(ref)
                if self._ref_to_person.get(ref) is None:
                    pending.append(
                        {"connection": ref[0], "externalId": ref[1]}
                    )
        for external_id, refs in by_external.items():
            # externalId 只在连接内有意义：仅跨连接的重号才需要管理员核对
            if len({ref[0] for ref in refs}) > 1:
                add_group(f"externalId:{external_id}", refs)
        for name, refs in by_name.items():
            if len({ref[0] for ref in refs}) > 1:
                add_group(f"displayName:{name}", refs)
        return {
            "groups": [dict(key=key, **value) for key, value in sorted(groups.items())],
            "pending_identity": sorted(
                pending, key=lambda item: (item["connection"], item["externalId"])
            ),
        }
