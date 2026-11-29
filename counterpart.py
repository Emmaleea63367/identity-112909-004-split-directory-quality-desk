"""联调对端返回已录制的受理回执，不处理业务授权。"""
import argparse
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import json
from pathlib import Path


class CounterpartServer(ThreadingHTTPServer):
    """通过固定动作的录制往返模拟某一时点的对端。"""

    def __init__(self, host, cassette):
        super().__init__(host, CounterpartHandler)
        self.cassette = cassette


class CounterpartHandler(BaseHTTPRequestHandler):
    """只响应选定的录制版本和对应请求。"""

    def do_GET(self):
        response = self.server.cassette.get(self.path)
        if response is None or "request" in response:
            self.reply(404, {"message": "此时点无对应回执"})
            return
        self.reply(response["status"], response["body"])

    def do_POST(self):
        response = self.server.cassette.get(self.path)
        if response is None or "request" not in response:
            self.reply(404, {"message": "此时点无对应请求"})
            return
        try:
            length = int(self.headers.get("Content-Length", 0))
            if not 0 < length <= 65536:
                raise ValueError
            payload = json.loads(self.rfile.read(length))
        except (ValueError, UnicodeError):
            self.reply(400, {"message": "请求格式错误"})
            return
        if payload != response["request"]:
            self.reply(409, {"message": "请求与这份记录不对应"})
            return
        self.reply(response["status"], response["body"])

    def reply(self, status, data):
        body = json.dumps(data, ensure_ascii=False).encode("utf-8")
        self.send_response(status)
        self.send_header("Content-Type", "application/json; charset=utf-8")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def log_message(self, format, *args):
        pass


def load_cassettes():
    """读取对端各时点的已录制请求和答复。"""
    path = Path(__file__).with_name("data") / "counterparts.json"
    return json.loads(path.read_text(encoding="utf-8"))


if __name__ == "__main__":
    phases = load_cassettes()
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("phase", choices=phases)
    parser.add_argument("--port", type=int, default=8765)
    args = parser.parse_args()
    with CounterpartServer(("127.0.0.1", args.port), phases[args.phase]) as server:
        print(f"已载入 {args.phase} 对端记录，端口 {server.server_port}", flush=True)
        server.serve_forever()
