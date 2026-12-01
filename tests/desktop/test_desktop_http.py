import io
import json

from literature_screen.desktop_server import DesktopHandler, DesktopServer
from literature_screen.workspace import DesktopWorkspace


class LocalExchange:
    """Feed the real HTTP handler complete requests without leaving the offline fixture."""
    def __init__(self, request):
        self.input = io.BytesIO(request)
        self.output = io.BytesIO()

    def makefile(self, *args):
        return self.input

    def sendall(self, value):
        self.output.write(value)


def request(server, method, path, headers, body=None):
    raw = json.dumps(body).encode() if body is not None else b""
    headers = {"Host": server.host, "Content-Type": "application/json", "Content-Length": str(len(raw)), **headers}
    head = f"{method} {path} HTTP/1.0\r\n" + "".join(f"{k}: {v}\r\n" for k, v in headers.items()) + "\r\n"
    connection = LocalExchange(head.encode() + raw)
    DesktopHandler(connection, ("127.0.0.1", 1024), server)
    head, body = connection.output.getvalue().split(b"\r\n\r\n", 1)
    return int(head.split(b" ")[1]), body


def test_local_token_origin_host_and_static_allowlist(tmp_path):
    workspace = DesktopWorkspace(tmp_path / "pointer" / "pointer.json")
    with DesktopServer(workspace) as first, DesktopServer(workspace) as second:
        assert first.server_address[0] == "127.0.0.1" and first.server_port != second.server_port
        assert first.token != second.token
        token = {"X-App-Token": first.token}
        trusted = {**token, "Origin": first.origin}
        for headers in ({}, {"Origin": first.origin}, token, {**token, "Origin": "null"},
                        {**token, "Origin": "https://elsewhere.invalid"}, {**trusted, "Host": "elsewhere.invalid"},
                        {**trusted, "X-App-Token": second.token}):
            assert request(first, "POST", "/api/v1/app/onboarding", headers, {})[0] == 403
        assert request(first, "GET", "/api/v1/app/bootstrap", {})[0] == 403
        assert request(first, "GET", "/api/v1/app/bootstrap", token)[0] == 200
        code, body = request(first, "GET", "/", {})
        assert code == 200 and first.token.encode() not in body
        assert request(first, "GET", "/../secrets.json", trusted)[0] == 404
        assert request(first, "POST", "/api/v1/app/onboarding", trusted, ["invalid"])[0] == 400
        code, data = request(first, "POST", "/api/v1/app/onboarding", trusted,
                             {"workspace_dir": str(tmp_path / "workspace"), "api_key": "fixture-only"})
        assert code == 200 and b"fixture-only" not in data
        assert request(first, "PUT", "/api/v1/settings", trusted, {"downloads_watch": False})[0] == 200
        code, data = request(first, "GET", "/api/v1/settings", token)
        assert code == 200 and not json.loads(data)["downloads_watch"]
