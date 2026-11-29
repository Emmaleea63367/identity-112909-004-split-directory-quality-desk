"""本机监听的 SCIM 管理接口。

各连接独立认证：令牌绑定到具体来源连接，工厂连接只能看到自己的名册，
不能跨连接查另一厂的人员资料；管理接口只对独立的管理员令牌开放。
"""
import json
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

from .crypto import SignatureError, UnknownSource
from .ledger import LedgerError, LedgerUnavailable
from .roster import RosterError
from .service import ServiceError


class ScimHttpServer(ThreadingHTTPServer):
    """持有服务实例与令牌表的本机 HTTP 服务。"""

    daemon_threads = True

    def __init__(self, host, service, tokens):
        super().__init__(host, ScimHandler)
        self.service = service
        # token -> {"scope": "roster"|"center"|"admin", "connection": 名称}
        self.tokens = dict(tokens)


class ScimHandler(BaseHTTPRequestHandler):
    server_version = "LocalScim/1.0"

    def _principal(self):
        header = self.headers.get("Authorization", "")
        if not header.startswith("Bearer "):
            return None
        return self.server.tokens.get(header[len("Bearer "):].strip())

    def _send(self, status, payload):
        body = json.dumps(payload, ensure_ascii=False).encode("utf-8")
        self.send_response(status)
        self.send_header("Content-Type", "application/json; charset=utf-8")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def _read_json(self):
        length = int(self.headers.get("Content-Length", 0))
        if not 0 < length <= 1_048_576:
            raise ValueError("请求体为空或过大")
        return json.loads(self.rfile.read(length).decode("utf-8"))

    def do_POST(self):
        principal = self._principal()
        if principal is None:
            self._send(401, {"message": "缺少或无法识别的 Bearer 令牌"})
            return
        try:
            payload = self._read_json()
            if self.path == "/sources/ingest":
                connection = self._ingest_connection(principal)
                result = self.server.service.ingest(payload, connection=connection)
                self._send(200, result)
            elif self.path == "/admin/reconcile":
                self._require_admin(principal)
                person = payload.get("person")
                if person is None:
                    results = self.server.service.reconcile_all()
                else:
                    results = [self.server.service.reconcile_person(person)]
                self._send(200, {"results": results})
            elif self.path.startswith("/releases/attempt/"):
                self._require_admin(principal)
                entry = self.path.rsplit("/", 1)[-1]
                decision = self.server.service.attempt_release(
                    payload["person"], payload["line"], entry
                )
                self._send(200, decision)
            else:
                self._send(404, {"message": "未知路径"})
        except (ValueError, UnicodeDecodeError) as exc:
            self._send(400, {"message": f"请求格式错误：{exc}"})
        except (SignatureError, UnknownSource) as exc:
            self._send(422, {"message": f"来源校验失败：{exc}"})
        except (RosterError, LedgerError) as exc:
            self._send(409, {"message": str(exc)})
        except ServiceError as exc:
            self._send(403, {"message": str(exc)})
        except LedgerUnavailable as exc:
            self._send(503, {"message": str(exc)})

    def do_GET(self):
        principal = self._principal()
        if principal is None:
            self._send(401, {"message": "缺少或无法识别的 Bearer 令牌"})
            return
        try:
            path = self.path.rstrip("/")
            if path.startswith("/rosters/"):
                connection = path.rsplit("/", 1)[-1]
                self._require_roster(principal, connection)
                self._send(200, self.server.service.roster_status(connection))
            elif path.startswith("/lines/"):
                self._require_admin(principal)
                rest = path[len("/lines/"):].split("/")
                if len(rest) != 2:
                    raise ValueError("路径应为 /lines/{person}/{line}")
                person, line = rest
                self._send(200, self.server.service.line_view(person, line))
            elif path == "/admin/pending":
                self._require_admin(principal)
                self._send(200, {"pending": self.server.service.pending_work})
            elif path == "/admin/identities":
                self._require_admin(principal)
                self._send(200, self.server.service.identity_review())
            elif path.startswith("/releases/"):
                self._require_admin(principal)
                entry = path.rsplit("/", 1)[-1]
                self._send(200, self.server.service.release_history(entry))
            else:
                self._send(404, {"message": "未知路径"})
        except (ValueError, ServiceError) as exc:
            self._send(403 if isinstance(exc, ServiceError) else 400,
                       {"message": str(exc)})
        except LedgerUnavailable as exc:
            self._send(503, {"message": str(exc)})
        except LedgerError as exc:
            self._send(409, {"message": str(exc)})

    def _ingest_connection(self, principal):
        scope = principal["scope"]
        if scope == "admin":
            return None  # 管理员可代任意来源投递，仍以信封签名为准
        if scope == "roster":
            return principal["connection"]
        if scope == "center":
            return "quality-center"
        raise ServiceError("该令牌无权投递来源消息")

    @staticmethod
    def _require_admin(principal):
        if principal["scope"] != "admin":
            raise ServiceError("仅管理员令牌可访问该接口")

    @staticmethod
    def _require_roster(principal, connection):
        if principal["scope"] != "roster" or principal["connection"] != connection:
            raise ServiceError("工厂连接只能查看本连接名册，禁止跨连接查询")

    def log_message(self, format, *args):
        pass
