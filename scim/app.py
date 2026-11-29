"""命令行入口：加载可信公钥并在本机启动 SCIM 接入服务。"""
import argparse
import json
from pathlib import Path

from .crypto import UnknownSource, load_keyring
from .ledger import HttpLedger, MemoryLedger
from .server import ScimHttpServer
from .service import CENTER_SOURCE, IDENTITY_SOURCE, ScimService

ROSTER_PREFIX = "directory-"


def build_service(export_dir, ledger_url=None):
    """按导出目录中的可信公钥组装服务；工厂连接取 directory-* 来源。"""
    keyring = load_keyring(export_dir)
    roster_sources = sorted(
        name for name in keyring if name.startswith(ROSTER_PREFIX)
    )
    if IDENTITY_SOURCE not in keyring or CENTER_SOURCE not in keyring:
        raise UnknownSource("可信公钥中缺少 identity-links 或 quality-center")
    ledger = HttpLedger(ledger_url) if ledger_url else MemoryLedger()
    return ScimService(keyring, roster_sources, ledger)


def load_tokens(token_file):
    """令牌表：{token: {"scope": ..., "connection": ...}}。"""
    path = Path(token_file)
    if not path.is_file():
        raise FileNotFoundError(f"令牌文件不存在：{token_file}")
    tokens = json.loads(path.read_text(encoding="utf-8"))
    for principal in tokens.values():
        if principal.get("scope") not in ("admin", "roster", "center"):
            raise ValueError("令牌 scope 必须是 admin/roster/center")
    return tokens


def main(argv=None):
    parser = argparse.ArgumentParser(description="本地 SCIM 台账权限接入服务")
    parser.add_argument("--export-dir", required=True,
                        help="source_material.py 导出的可信来源目录")
    parser.add_argument("--tokens", required=True, help="连接令牌 JSON 文件")
    parser.add_argument("--ledger-url", help="台账对端地址；缺省用内存台账")
    parser.add_argument("--host", default="127.0.0.1", help="仅监听本机")
    parser.add_argument("--port", type=int, default=8770)
    args = parser.parse_args(argv)

    service = build_service(args.export_dir, args.ledger_url)
    tokens = load_tokens(args.tokens)
    with ScimHttpServer((args.host, args.port), service, tokens) as server:
        print(f"SCIM 接入服务监听 {args.host}:{server.server_port}", flush=True)
        server.serve_forever()


if __name__ == "__main__":
    main()
