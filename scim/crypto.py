"""来源信封的 Ed25519 验签与可信公钥管理。

演练资料里每条记录都是 ``body_b64`` + ``signature_b64`` 的信封。
公钥必须来自预先认可的渠道（导出目录中的 ``public.pem``），
记录正文中的 ``source`` 名称只是待核对信息，不能作为信任依据。
Python 标准库没有 Ed25519，验签通过本机 OpenSSL 完成。
"""
import base64
import json
import subprocess
import tempfile
from pathlib import Path

LIST_RESPONSE = "urn:ietf:params:scim:api:messages:2.0:ListResponse"
PATCH_OP = "urn:ietf:params:scim:api:messages:2.0:PatchOp"


class SignatureError(Exception):
    """签名无法验证或信封结构不合法。"""


class UnknownSource(Exception):
    """来源名称不在预先认可的公钥清单内。"""


def _openssl(*arguments, input_bytes=None):
    result = subprocess.run(
        ["openssl", *map(str, arguments)],
        input=input_bytes,
        capture_output=True,
    )
    return result


def verify_ed25519(public_pem, payload, signature):
    """用 PEM 公钥验证原始字节上的 Ed25519 分离签名，失败抛出 SignatureError。"""
    with tempfile.TemporaryDirectory() as temp:
        work = Path(temp)
        key_path = work / "public.pem"
        payload_path = work / "payload"
        signature_path = work / "signature"
        key_path.write_bytes(
            public_pem if isinstance(public_pem, bytes) else public_pem.encode("utf-8")
        )
        payload_path.write_bytes(payload)
        signature_path.write_bytes(signature)
        result = _openssl(
            "pkeyutl", "-verify", "-pubin", "-inkey", key_path,
            "-rawin", "-in", payload_path, "-sigfile", signature_path,
        )
    if result.returncode != 0:
        detail = result.stderr.decode("utf-8", "replace").strip()
        raise SignatureError(f"Ed25519 验签失败：{detail or '签名与公钥不匹配'}")


def load_keyring(export_dir):
    """从导出目录读取各来源公钥，键为来源目录名（即来源标识）。"""
    export_dir = Path(export_dir)
    keyring = {}
    if not export_dir.is_dir():
        raise UnknownSource(f"导出目录不存在：{export_dir}")
    for child in sorted(export_dir.iterdir()):
        public_key = child / "public.pem"
        if child.is_dir() and public_key.is_file():
            keyring[child.name] = public_key.read_bytes()
    if not keyring:
        raise UnknownSource(f"目录中未找到任何来源公钥：{export_dir}")
    return keyring


def open_envelope(raw_envelope, keyring, expected_source=None):
    """验签并解码一条来源信封。

    返回 ``(source, record_id, data)``。公钥按信封声称的来源选取，
    因此来源必须在可信 keyring 中；再用该来源公钥核验字节签名，
    签名通过才承认其声称的来源身份。
    """
    if not isinstance(raw_envelope, dict):
        raise SignatureError("信封必须是 JSON 对象")
    try:
        payload = base64.b64decode(raw_envelope["body_b64"], validate=True)
        signature = base64.b64decode(raw_envelope["signature_b64"], validate=True)
        body = json.loads(payload.decode("utf-8"))
    except (KeyError, ValueError, UnicodeDecodeError) as exc:
        raise SignatureError(f"信封字段无法解码：{exc}") from exc
    if not isinstance(body, dict) or set(body) < {"source", "id", "data"}:
        raise SignatureError("签名正文缺少 source/id/data 字段")
    source = body["source"]
    if expected_source is not None and source != expected_source:
        raise SignatureError(
            f"连接与来源不符：连接认可 {expected_source}，记录声称 {source}"
        )
    public_pem = keyring.get(source)
    if public_pem is None:
        raise UnknownSource(f"未预先认可的来源：{source}")
    verify_ed25519(public_pem, payload, signature)
    return source, body["id"], body["data"]
