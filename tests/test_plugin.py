from __future__ import annotations

import base64
import json
import os
import subprocess
import sys
import threading
import unittest
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from urllib.parse import parse_qs, urlsplit

ROOT = Path(__file__).resolve().parent.parent
MANIFEST = json.loads((ROOT / "evo-plugin.json").read_text(encoding="utf-8"))
ENTRY = json.loads((ROOT / "market-entry.json").read_text(encoding="utf-8"))
APP_ID, APP_SECRET = "cli_test_app", "app-secret-northwind-0001"
BORING_JWT = "boring-jwt-northwind-0002"
TENANT_TOKEN, USER_TOKEN = "t-tenant-0003", "u-user-0004"
SECRETS = (APP_SECRET, BORING_JWT, TENANT_TOKEN, USER_TOKEN)
TASKLIST, SECTION, SOLVED = "tl-1", "sec-progress", "sec-solved"


class Fake(BaseHTTPRequestHandler):
    seen: list[dict] = []
    tokens = {TENANT_TOKEN, USER_TOKEN}
    issued = 0

    def log_message(self, *_args):
        pass

    def reply(self, status: int, body) -> None:
        data = json.dumps(body).encode()
        self.send_response(status)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(data)))
        self.end_headers()
        self.wfile.write(data)

    def ok(self, data: dict) -> None:
        self.reply(200, {"code": 0, "msg": "success", "data": data})

    def bearer(self) -> str:
        return self.headers.get("Authorization", "").removeprefix("Bearer ")

    def record(self, body=None) -> tuple[str, dict]:
        url = urlsplit(self.path)
        query = {name: values[0] for name, values in parse_qs(url.query).items()}
        Fake.seen.append({"method": self.command, "path": url.path, "query": query, "body": body,
                          "token": self.bearer()})
        return url.path, query

    def authorized(self) -> bool:
        if self.bearer() in Fake.tokens:
            return True
        self.reply(400, {"code": 99991663, "msg": "Invalid access token for authorization"})
        return False

    def do_GET(self):
        path, query = self.record()
        if path == "/boring/v1/auth/lark-token":
            if self.bearer() != BORING_JWT:
                return self.reply(401, {"detail": "Invalid token"})
            Fake.issued += 1
            return self.reply(200, {"access_token": USER_TOKEN, "expires_in": 7200})
        if not self.authorized():
            return
        if path == "/open-apis/task/v2/tasklists":
            if query.get("page_token") == "p2":
                return self.ok({"items": [{"guid": "tl-2", "name": "Ops"}], "has_more": False})
            return self.ok({"items": [{"guid": TASKLIST, "name": "Bugs"}], "has_more": True, "page_token": "p2"})
        if path == "/open-apis/task/v2/sections":
            return self.ok({"items": [{"guid": SECTION, "name": "In progress", "is_default": True},
                                      {"guid": SOLVED, "name": "Solved"}], "has_more": False})
        if path == f"/open-apis/task/v2/sections/{SECTION}/tasks":
            rows = [{"guid": "t-1", "summary": "Login fails", "completed_at": "0",
                     "due": {"timestamp": "1767225600000", "is_all_day": True}},
                    {"guid": "t-2", "summary": "Old bug", "completed_at": "1767000000000"}]
            if query.get("completed") == "false":
                rows = rows[:1]
            return self.ok({"items": rows, "has_more": False})
        if path == "/open-apis/task/v2/tasks/t-1":
            return self.ok({"task": {"guid": "t-1", "summary": "Login fails", "description": "Google login 500",
                                     "completed_at": "0", "url": "https://applink.larksuite.com/t-1",
                                     "members": [{"id": "ou_1", "role": "assignee"}],
                                     "tasklists": [{"tasklist_guid": TASKLIST, "section_guid": SECTION}]}})
        if path == "/open-apis/task/v2/comments":
            return self.ok({"items": [{"id": "c1", "content": "Seen on prod", "creator": {"id": "ou_2"},
                                       "created_at": "1767000000000"}], "has_more": False})
        if path == "/open-apis/task/v2/attachments":
            return self.ok({"items": [], "has_more": False})
        return self.reply(404, {"code": 1470404, "msg": "not found"})

    def do_POST(self):
        body = json.loads(self.rfile.read(int(self.headers.get("Content-Length") or 0)) or b"{}")
        path, _query = self.record(body)
        if path == "/open-apis/auth/v3/tenant_access_token/internal":
            if body != {"app_id": APP_ID, "app_secret": APP_SECRET}:
                return self.reply(200, {"code": 10014, "msg": "app secret invalid"})
            Fake.issued += 1
            return self.reply(200, {"code": 0, "msg": "ok", "tenant_access_token": TENANT_TOKEN, "expire": 7200})
        if not self.authorized():
            return
        if path == "/open-apis/task/v2/comments":
            return self.ok({"comment": {"id": "c2", "content": body.get("content")}})
        if path == "/open-apis/task/v2/tasks/t-1/add_tasklist":
            return self.ok({"task": {"guid": "t-1"}})
        if path == "/open-apis/task/v2/tasks":
            return self.ok({"task": {"guid": "t-9", "summary": body["summary"], "url": "https://applink/t-9"}})
        return self.reply(404, {"code": 1470404, "msg": "not found"})


class Server:
    def __init__(self):
        self.server = ThreadingHTTPServer(("127.0.0.1", 0), Fake)
        self.thread = threading.Thread(target=self.server.serve_forever, daemon=True)
        self.thread.start()
        self.url = f"http://127.0.0.1:{self.server.server_address[1]}"

    def close(self):
        self.server.shutdown()
        self.server.server_close()


class Backend:
    def __init__(self, api_base: str = "", allow_local: bool = True):
        env = {"PATH": os.environ.get("PATH", ""), "PYTHONDONTWRITEBYTECODE": "1"}
        if allow_local:
            env["EVO_LARK_ALLOW_LOCAL"] = "1"
            env["EVO_LARK_API_BASE"] = api_base
        self.process = subprocess.Popen(
            [sys.executable, str(ROOT / MANIFEST["backend"]["entry"])],
            stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True, cwd=ROOT, env=env,
        )
        self.next = 0
        self.lines: list[str] = []

    def read(self) -> dict:
        line = self.process.stdout.readline()
        self.lines.append(line)
        return json.loads(line)

    def send(self, line: str) -> dict:
        self.process.stdin.write(line + "\n")
        self.process.stdin.flush()
        return self.read()

    def call(self, method: str, params: dict | None = None) -> dict:
        self.next += 1
        return self.send(json.dumps({"jsonrpc": "2.0", "id": self.next, "method": method, "params": params or {}}))

    def close(self) -> str:
        if self.process.poll() is None:
            self.call("shutdown")
            self.process.wait(timeout=5)
        stderr = self.process.stderr.read()
        for stream in (self.process.stdin, self.process.stdout, self.process.stderr):
            stream.close()
        return stderr


def initialize(backend: Backend, instance: dict | None = None, projects: dict | None = None) -> dict:
    return backend.call("initialize", {
        "protocol": "plugin/1",
        "plugin": {"id": MANIFEST["id"], "version": MANIFEST["version"]},
        "hub": {"url": "http://hub.test", "token": "test-token", "version": "0.90.0"},
        "config": {"instance": instance or {}, "projects": projects or {}},
        "grants": {},
    })


def route(backend: Backend, name: str, method: str = "GET", body: dict | None = None, query: dict | None = None,
          role: str = "writer") -> dict:
    request = {"method": method, "path": "/", "query": query or {}}
    if body is not None:
        request["body"] = base64.b64encode(json.dumps(body).encode()).decode()
    caller = {"login": "ada", "project": "northwind", "role": role}
    result = backend.call("route", {"route": name, "request": request, "caller": caller})["result"]
    return {"status": result["status"], "body": json.loads(base64.b64decode(result["body"]))}


def tool(backend: Backend, name: str, arguments: dict | None = None) -> dict:
    caller = {"login": "agent", "project": "northwind"}
    return backend.call("tool", {"tool": name, "arguments": arguments or {}, "caller": caller})["result"]


def text(result: dict) -> str:
    return result["content"][0]["text"]


class BackendTest(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.fake = Server()

    @classmethod
    def tearDownClass(cls):
        cls.fake.close()

    def setUp(self):
        Fake.seen.clear()
        Fake.tokens = {TENANT_TOKEN, USER_TOKEN}
        Fake.issued = 0
        self.backend = Backend(self.fake.url)
        self.addCleanup(self.close)

    def close(self):
        stderr = self.backend.close()
        for secret in SECRETS:
            self.assertNotIn(secret, stderr)
            self.assertNotIn(secret, "".join(self.backend.lines))

    def app(self, **project):
        defaults = {"tasklist_guid": TASKLIST, "section_guid": SECTION, "solved_section_guid": SOLVED}
        instance = {"app_id": APP_ID, "app_secret": APP_SECRET}
        return initialize(self.backend, instance=instance, projects={"northwind": {**defaults, **project}})

    def boring(self):
        instance = {"boring_url": self.fake.url + "/boring", "boring_token": BORING_JWT}
        return initialize(self.backend, instance=instance, projects={"northwind": {"tasklist_guid": TASKLIST}})

    def test_initialize_names_plugin_1_and_the_manifest_tools(self):
        result = initialize(self.backend)["result"]
        self.assertEqual(result["protocol"], "plugin/1")
        self.assertEqual(result["plugin"], {"id": "lark", "version": MANIFEST["version"]})
        self.assertEqual([item["name"] for item in result["tools"]],
                         ["status", "tasklists", "sections", "tasks", "task", "comment", "move", "create"])

    def test_a_project_without_credentials_is_told_how_to_set_them(self):
        initialize(self.backend)
        self.assertEqual(route(self.backend, "tasklists")["status"], 409)
        answer = tool(self.backend, "tasklists")
        self.assertTrue(answer["is_error"])
        self.assertIn("plugin config lark", text(answer))
        self.assertFalse(route(self.backend, "status")["body"]["ok"])
        self.assertEqual(Fake.seen, [])

    def test_an_app_signs_in_once_and_pages_through_tasklists(self):
        self.app()
        listed = route(self.backend, "tasklists")["body"]["tasklists"]
        self.assertEqual([row["guid"] for row in listed], [TASKLIST, "tl-2"])
        tool(self.backend, "tasklists")
        self.assertEqual(Fake.issued, 1)
        calls = [call for call in Fake.seen if call["path"].startswith("/open-apis/task")]
        self.assertTrue(all(call["token"] == TENANT_TOKEN for call in calls))

    def test_a_boring_login_reads_the_lark_user_token(self):
        self.boring()
        status = route(self.backend, "status", query={"render": "text"})["body"]["text"]
        self.assertIn("boring-cli login", status)
        sections = text(tool(self.backend, "sections"))
        self.assertIn(SOLVED, sections)
        sent = [call for call in Fake.seen if call["path"] == "/open-apis/task/v2/sections"][0]
        self.assertEqual(sent["token"], USER_TOKEN)
        self.assertEqual(sent["query"]["resource_id"], TASKLIST)

    def test_a_refused_boring_token_says_to_run_setup_again(self):
        initialize(self.backend, instance={"boring_url": self.fake.url + "/boring", "boring_token": "stale"})
        answer = tool(self.backend, "tasklists")
        self.assertTrue(answer["is_error"])
        self.assertIn("boring setup", text(answer))

    def test_an_expired_token_is_renewed_once(self):
        self.app()
        tool(self.backend, "tasklists")
        Fake.tokens = set()
        answer = tool(self.backend, "tasklists")
        self.assertTrue(answer["is_error"])
        self.assertEqual(Fake.issued, 2)
        Fake.tokens = {TENANT_TOKEN}
        self.assertFalse(tool(self.backend, "tasklists")["is_error"])

    def test_tasks_of_the_default_section_and_the_open_filter(self):
        self.app()
        everything = route(self.backend, "tasks")["body"]["tasks"]
        self.assertEqual([(row["guid"], row["done"]) for row in everything], [("t-1", False), ("t-2", True)])
        self.assertEqual(everything[0]["due"], "2026-01-01")
        listed = text(tool(self.backend, "tasks", {"completed": False}))
        self.assertIn("[ ] t-1  Login fails  (due 2026-01-01)", listed)
        self.assertNotIn("t-2", listed)

    def test_a_task_reads_as_markdown_with_its_comments(self):
        self.app()
        words = text(tool(self.backend, "task", {"task_guid": "t-1"}))
        for part in ("# Login fails", "Google login 500", "assignee: ou_1", "Seen on prod", "Comments (1)"):
            self.assertIn(part, words)

    def test_move_comments_first_then_goes_to_the_solved_section(self):
        self.app()
        answer = route(self.backend, "move", "POST", {"task_guid": "t-1", "comment": "Fixed in #12"})
        self.assertEqual(answer["status"], 200)
        posts = [call for call in Fake.seen if call["method"] == "POST" and "/task/" in call["path"]]
        self.assertEqual(posts[0]["body"], {"content": "Fixed in #12", "resource_type": "task", "resource_id": "t-1"})
        self.assertEqual(posts[1]["body"], {"tasklist_guid": TASKLIST, "section_guid": SOLVED})

    def test_create_puts_the_task_in_the_default_section(self):
        self.app()
        words = text(tool(self.backend, "create", {"summary": "New bug", "due": "2027-01-05"}))
        self.assertIn("Created task t-9", words)
        sent = [call for call in Fake.seen if call["path"] == "/open-apis/task/v2/tasks"][0]["body"]
        self.assertEqual(sent["tasklists"], [{"tasklist_guid": TASKLIST, "section_guid": SECTION}])
        self.assertTrue(sent["due"]["is_all_day"])

    def test_writes_from_the_cli_take_the_write_role(self):
        self.app(write_role="admin")
        answer = route(self.backend, "comment", "POST", {"task_guid": "t-1", "text": "hi"})
        self.assertEqual(answer["status"], 403)
        self.assertEqual(route(self.backend, "comment", "GET")["status"], 405)
        self.assertEqual(route(self.backend, "comment", "POST", {"task_guid": "t-1", "text": "hi"},
                               role="admin")["status"], 200)

    def test_a_bad_guid_is_refused_before_lark(self):
        self.app()
        answer = tool(self.backend, "task", {"task_guid": "../auth"})
        self.assertTrue(answer["is_error"])
        self.assertIn("not a Lark GUID", text(answer))
        self.assertEqual(Fake.seen, [])

    def test_unknown_methods_and_bad_lines_keep_it_serving(self):
        self.assertEqual(self.backend.call("nope")["error"]["code"], -32601)
        self.assertEqual(self.backend.send("not json")["error"]["code"], -32700)
        self.assertEqual(self.backend.call("ping")["result"], {})


class AddressTest(unittest.TestCase):
    def setUp(self):
        self.backend = Backend(allow_local=False)
        self.addCleanup(self.backend.close)

    def status_of(self, url: str) -> dict:
        initialize(self.backend, instance={"boring_url": url, "boring_token": BORING_JWT})
        return route(self.backend, "status")["body"]

    def test_plain_http_is_refused(self):
        self.assertIn("must start with https://", self.status_of("http://boring.example.com/api")["error"])

    def test_a_private_or_loopback_address_is_refused(self):
        for url in ("https://127.0.0.1:9", "https://10.0.0.8", "https://169.254.169.254"):
            with self.subTest(url=url):
                self.assertIn("not a public address", self.status_of(url)["error"])


class FilesTest(unittest.TestCase):
    def test_the_cli_commands_call_routes_the_manifest_declares(self):
        routes = {item["name"]: item.get("methods", ["GET"]) for item in MANIFEST["contributes"]["routes"]}
        for command in MANIFEST["contributes"]["cli"]:
            self.assertIn(command["http"]["method"], routes[command["http"]["path"]], command["name"])

    def test_every_tool_has_a_handler(self):
        sys.path.insert(0, str(ROOT / "backend"))
        try:
            import main
        finally:
            sys.path.pop(0)
        for item in MANIFEST["contributes"]["mcp_tools"]:
            self.assertIn(item["name"], main.TOOLS)
            self.assertTrue(callable(getattr(main.Plugin, item["name"])))

    def test_the_market_entry_matches_the_manifest(self):
        self.assertEqual(ENTRY["id"], MANIFEST["id"])
        self.assertEqual(ENTRY["publisher"]["id"], MANIFEST["publisher"])
        self.assertEqual(ENTRY["tier"], MANIFEST["tier"])
        self.assertIn(f"sigstore:{ENTRY['repo']}/", ENTRY["publisher"]["signer"])
        self.assertLessEqual(len(ENTRY["description"]), 280)

    def test_the_credentials_are_secret(self):
        for name in ("app_secret", "boring_token"):
            self.assertTrue(MANIFEST["config"]["properties"][name]["x-secret"])


if __name__ == "__main__":
    unittest.main()
