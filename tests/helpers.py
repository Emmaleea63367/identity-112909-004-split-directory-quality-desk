"""测试公用夹具：导出签名来源并组装内存服务。"""
import json
from pathlib import Path
from tempfile import TemporaryDirectory

from source_material import export_sources, load_sources

from scim.crypto import load_keyring, open_envelope
from scim.ledger import MemoryLedger
from scim.service import CENTER_SOURCE, IDENTITY_SOURCE, ScimService

ROSTER_SOURCES = ("directory-a", "directory-b")


def signed_envelope(export_root, source, record_id):
    return json.loads(
        (export_root / source / f"{record_id}.json").read_text(encoding="utf-8")
    )


class ExportedSources:
    """在临时目录里生成一份完整签名来源并提供取用辅助。"""

    def __init__(self):
        self._temp = TemporaryDirectory()
        self.root = Path(self._temp.name) / "sources"
        export_sources(self.root)
        self.keyring = load_keyring(self.root)
        self.raw = load_sources()

    def envelope(self, source, record_id):
        return signed_envelope(self.root, source, record_id)

    def open(self, source, record_id):
        return open_envelope(self.envelope(source, record_id), self.keyring)

    def close(self):
        self._temp.cleanup()

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        self.close()


def build_service(op_id_supplier=None):
    """组装内存台账服务，并预先喂入身份关联与台账初始事实。"""
    fixtures = ExportedSources()
    ledger = MemoryLedger()
    service = ScimService(
        fixtures.keyring, list(ROSTER_SOURCES), ledger,
        op_id_supplier=op_id_supplier,
    )
    service.ingest(fixtures.envelope(IDENTITY_SOURCE, "person-links"))
    # 台账来源资料：播种初始逐线版本与签批指针
    for record_id in fixtures.raw["ledger"]:
        service.ingest(fixtures.envelope("ledger", record_id))
    return fixtures, ledger, service
