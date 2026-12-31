"""The backend of lark: plugin/1 on stdin and stdout, standard library only.

Reaches Lark Task v2 as a Lark app (app_id, app_secret) or as the Lark user of a boring-cli login (boring_token).
"""

from __future__ import annotations

import base64
import datetime
import http.client
import ipaddress
import json
import os
import socket
import ssl
import sys
import threading
import time
import urllib.parse
from pathlib import Path

PROTOCOL = "plugin/1"
MANIFEST = Path(__file__).resolve().parent.parent / "evo-plugin.json"
CALL_TIMEOUT_SECONDS = 12.0  # the hub waits 30 seconds for a whole call, which can make two or three requests
MAX_RESPONSE_BYTES = 8 * 1024 * 1024
MAX_WORKERS = 8
TOKEN_MARGIN_SECONDS = 300
USER_TOKEN_FALLBACK_SECONDS = 600
ROLES = ("reader", "writer", "admin")
DOMAINS = {"lark": "https://open.larksuite.com", "feishu": "https://open.feishu.cn"}
TOKEN_ERRORS = {99991661, 99991663, 99991664, 99991665, 99991668, 99991671, 99991677}
TOOLS = ("status", "tasklists", "sections", "tasks", "task", "comment", "move", "create")
WRITES = ("comment", "move", "create")
USER_AGENT = "evo-plugin-lark"
INVALID_PARAMS, METHOD_NOT_FOUND, PARSE_ERROR, INVALID_REQUEST, INTERNAL = -32602, -32601, -32700, -32600, -32603

# Tests only: the plugin host builds a backend's environment from nothing, so no hub sets these.
ALLOW_LOCAL = os.environ.get("EVO_LARK_ALLOW_LOCAL") == "1"
API_OVERRIDE = os.environ.get("EVO_LARK_API_BASE", "") if ALLOW_LOCAL else ""


class Refused(Exception):
    def __init__(self, code: int, message: str):
        super().__init__(message)
        self.code = code


class LarkError(Exception):
    def __init__(self, message: str, status: int = 0, code: int = 0):
        super().__init__(message)
        self.status = status
        self.code = code


class NotConfigured(Exception):
    pass


def tools_of(manifest: dict) -> list[dict]:
    return [
        {
            "name": item["name"],
            "description": item.get("description", ""),
            "input_schema": item.get("input_schema", {"type": "object"}),
        }
        for item in manifest.get("contributes", {}).get("mcp_tools", [])
    ]


def defaults_of(manifest: dict) -> dict:
    properties = (manifest.get("config") or {}).get("properties") or {}
    return {name: field["default"] for name, field in properties.items() if "default" in field}


def public_addresses(host: str, port: int) -> list[str]:
    try:
        infos = socket.getaddrinfo(host, port, type=socket.SOCK_STREAM)
    except socket.gaierror as exc:
        raise LarkError(f"cannot resolve {host}: {exc.strerror or exc}") from None
    addresses = list(dict.fromkeys(info[4][0] for info in infos))
    if not addresses:
        raise LarkError(f"{host} has no address")
    if not ALLOW_LOCAL:
        for address in addresses:
            if not ipaddress.ip_address(address.split("%")[0]).is_global:
                raise LarkError(f"{host} resolves to {address}, which is not a public address")
    return addresses


class PinnedHTTPSConnection(http.client.HTTPSConnection):
    def __init__(self, host: str, port: int, address: str, timeout: float):
        super().__init__(host, port, timeout=timeout, context=ssl.create_default_context())
        self.address = address

    def connect(self) -> None:
        sock = socket.create_connection((self.address, self.port), self.timeout)
        self.sock = self._context.wrap_socket(sock, server_hostname=self.host)


class PinnedHTTPConnection(http.client.HTTPConnection):
    def __init__(self, host: str, port: int, address: str, timeout: float):
        super().__init__(host, port, timeout=timeout)
        self.address = address

    def connect(self) -> None:
        self.sock = socket.create_connection((self.address, self.port), self.timeout)


def fetch(url: str, method: str = "GET", token: str = "", body=None, query=None) -> tuple[int, object]:
    """One HTTP call to a public https host, the address checked and pinned so an admin's URL never reaches the
    hub's own network."""
    parsed = urllib.parse.urlsplit(url)
    if parsed.scheme != "https" and not (ALLOW_LOCAL and parsed.scheme == "http"):
        raise LarkError("the URL must start with https://")
    if not parsed.hostname or parsed.username or parsed.password:
        raise LarkError("the URL names no host, or carries a login")
    port = parsed.port or (443 if parsed.scheme == "https" else 80)
    address = public_addresses(parsed.hostname, port)[0]
    path = parsed.path or "/"
    params = [(k, v) for k, v in (query or {}).items() if v not in (None, "")]
    if parsed.query or params:
        path += "?" + "&".join(filter(None, [parsed.query, urllib.parse.urlencode(params)]))
    headers = {"User-Agent": USER_AGENT, "Accept": "application/json"}
    if token:
        headers["Authorization"] = f"Bearer {token}"
    data = None
    if body is not None:
        data = json.dumps(body, ensure_ascii=False).encode("utf-8")
        headers["Content-Type"] = "application/json; charset=utf-8"
    kind = PinnedHTTPSConnection if parsed.scheme == "https" else PinnedHTTPConnection
    connection = kind(parsed.hostname, port, address, CALL_TIMEOUT_SECONDS)
    try:
        connection.request(method, path, body=data, headers=headers)
        response = connection.getresponse()
        raw = response.read(MAX_RESPONSE_BYTES + 1)
    except (OSError, http.client.HTTPException) as exc:
        raise LarkError(f"{parsed.hostname} did not answer: {type(exc).__name__}") from None
    finally:
        connection.close()
    if len(raw) > MAX_RESPONSE_BYTES:
        raise LarkError(f"{parsed.hostname} answered more than {MAX_RESPONSE_BYTES} bytes", response.status)
    try:
        payload = json.loads(raw) if raw else {}
    except ValueError:
        payload = {"msg": raw[:200].decode("utf-8", "replace")}
    return response.status, payload


class Lark:
    """One project's way into Lark, with its token cached until shortly before it expires."""

    def __init__(self, settings: dict, cache: dict, lock: threading.Lock):
        self.settings = settings
        self.cache = cache
        self.lock = lock
        domain = str(settings.get("domain") or "lark")
        self.base = (API_OVERRIDE or DOMAINS.get(domain, DOMAINS["lark"])).rstrip("/") + "/open-apis"
        if settings.get("app_id") and settings.get("app_secret"):
            self.mode = "app"
            self.key = ("app", self.base, str(settings["app_id"]), str(settings["app_secret"]))
        elif settings.get("boring_token"):
            self.mode = "boring"
            self.key = ("boring", str(settings.get("boring_url") or ""), str(settings["boring_token"]))
        else:
            raise NotConfigured(
                "Lark is not set up for this project: an admin sets app_id and app_secret, or boring_token "
                "(evo-agents hub plugin config lark --project PROJECT --set app_id=... --secret app_secret)"
            )

    def token(self, fresh: bool = False) -> str:
        with self.lock:
            held = self.cache.get(self.key)
            if held and not fresh and held[1] > time.time():
                return held[0]
        value, lifetime = self.app_token() if self.mode == "app" else self.user_token()
        with self.lock:
            self.cache[self.key] = (value, time.time() + max(lifetime - TOKEN_MARGIN_SECONDS, 60))
        return value

    def app_token(self) -> tuple[str, int]:
        status, payload = fetch(
            f"{self.base}/auth/v3/tenant_access_token/internal",
            "POST",
            body={"app_id": self.settings["app_id"], "app_secret": self.settings["app_secret"]},
        )
        if not isinstance(payload, dict) or payload.get("code") != 0 or not payload.get("tenant_access_token"):
            message = payload.get("msg") if isinstance(payload, dict) else ""
            raise LarkError(f"the app could not sign in: {message or status}", status)
        return str(payload["tenant_access_token"]), int(payload.get("expire") or 7200)

    def user_token(self) -> tuple[str, int]:
        root = str(self.settings.get("boring_url") or "").rstrip("/")
        status, payload = fetch(f"{root}/v1/auth/lark-token", token=str(self.settings["boring_token"]))
        if status in (401, 403):
            raise LarkError("the boring server refused boring_token: run `boring setup` again and set the new one",
                            status)
        if status >= 400 or not isinstance(payload, dict) or not payload.get("access_token"):
            raise LarkError(f"the boring server gave no Lark token (HTTP {status})", status)
        return str(payload["access_token"]), int(payload.get("expires_in") or USER_TOKEN_FALLBACK_SECONDS)

    def call(self, method: str, path: str, query=None, body=None) -> dict:
        for attempt in (0, 1):
            status, payload = fetch(f"{self.base}{path}", method, self.token(fresh=attempt == 1), body, query)
            code = payload.get("code") if isinstance(payload, dict) else None
            if attempt == 0 and (status == 401 or code in TOKEN_ERRORS):
                continue
            if status >= 400 or code not in (0, None):
                message = payload.get("msg") if isinstance(payload, dict) else ""
                raise LarkError(f"{message or 'error'} (HTTP {status}, code {code})", status, code or 0)
            return (payload.get("data") if isinstance(payload, dict) else None) or {}
        raise LarkError("Lark refused the token")

    def items(self, path: str, query: dict, limit: int) -> list[dict]:
        rows: list[dict] = []
        page_token = ""
        while len(rows) < limit:
            data = self.call("GET", path, dict(query, page_size=min(100, limit - len(rows)), page_token=page_token))
            rows.extend(data.get("items") or [])
            page_token = data.get("page_token") or ""
            if not data.get("has_more") or not page_token:
                break
        return rows[:limit]


def bounded(value, default: int, top: int = 200) -> int:
    try:
        number = int(value) if value not in (None, "") else default
    except (TypeError, ValueError):
        raise ValueError("limit is a whole number") from None
    return max(1, min(number, top))


def guid(value, name: str, required: bool = True) -> str:
    text = str(value or "").strip()
    if not text:
        if required:
            raise ValueError(f"{name} is missing, and the project has no default for it")
        return ""
    if len(text) > 64 or not all(ch.isalnum() or ch == "-" for ch in text):
        raise ValueError(f"{name} is not a Lark GUID")
    return text


def when(milliseconds) -> str:
    try:
        stamp = int(milliseconds or 0)
    except (TypeError, ValueError):
        return ""
    if stamp <= 0:
        return ""
    moment = datetime.datetime.fromtimestamp(stamp / 1000, tz=datetime.timezone.utc)
    return moment.strftime("%Y-%m-%d %H:%M UTC")


def day(milliseconds) -> str:
    return when(milliseconds)[:10]


def due_of(task: dict) -> str:
    due = task.get("due") or {}
    if not due.get("timestamp"):
        return ""
    return day(due["timestamp"]) if due.get("is_all_day") else when(due["timestamp"])


def done(task: dict) -> bool:
    return str(task.get("completed_at") or "0") not in ("", "0")


class Plugin:
    def __init__(self, manifest: dict):
        self.manifest = manifest
        self.defaults = defaults_of(manifest)
        self.config: dict = {"instance": {}, "projects": {}}
        self.tokens: dict = {}
        self.lock = threading.Lock()

    def initialize(self, params: dict) -> dict:
        self.config = params.get("config") or {"instance": {}, "projects": {}}
        with self.lock:
            self.tokens.clear()
        plugin = params.get("plugin") or {}
        print(f"lark {plugin.get('version')}: serving {len(self.config.get('projects') or {})} project(s)",
              file=sys.stderr)
        return {
            "protocol": PROTOCOL,
            "plugin": {"id": self.manifest["id"], "version": self.manifest["version"]},
            "tools": tools_of(self.manifest),
        }

    def settings(self, project: str) -> dict:
        merged = dict(self.defaults)
        for layer in (self.config.get("instance") or {}, (self.config.get("projects") or {}).get(project) or {}):
            merged.update({key: value for key, value in layer.items() if value not in (None, "")})
        return merged

    def lark(self, project: str) -> Lark:
        return Lark(self.settings(project), self.tokens, self.lock)

    def status(self, project: str, _args: dict) -> tuple[dict, str]:
        settings = self.settings(project)
        answer = {
            "project": project,
            "domain": settings.get("domain") or "lark",
            "mode": None,
            "ok": False,
            "tasklist_guid": settings.get("tasklist_guid") or None,
            "section_guid": settings.get("section_guid") or None,
            "solved_section_guid": settings.get("solved_section_guid") or None,
        }
        try:
            lark = self.lark(project)
            answer["mode"] = lark.mode
            lark.token(fresh=True)
            answer["ok"] = True
        except NotConfigured as exc:
            answer["error"] = str(exc)
        except LarkError as exc:
            answer["error"] = str(exc)
        mode = {"app": "as a Lark app", "boring": "as the Lark user of a boring-cli login"}.get(answer["mode"] or "")
        lines = [
            f"Lark for {project}: " + ("signed in " + mode if answer["ok"] else f"not working: {answer.get('error')}"),
            f"  domain: {answer['domain']}",
        ]
        for name in ("tasklist_guid", "section_guid", "solved_section_guid"):
            lines.append(f"  {name}: {answer[name] or '-'}")
        return answer, "\n".join(lines)

    def tasklists(self, project: str, args: dict) -> tuple[dict, str]:
        rows = self.lark(project).items("/task/v2/tasklists", {}, bounded(args.get("limit"), 50))
        listed = [{"guid": row.get("guid"), "name": row.get("name"), "url": row.get("url")} for row in rows]
        lines = [f"{len(listed)} tasklist(s)"] + [f"  {row['guid']}  {row['name']}" for row in listed]
        return {"tasklists": listed}, "\n".join(lines)

    def sections(self, project: str, args: dict) -> tuple[dict, str]:
        tasklist = guid(args.get("tasklist_guid") or self.settings(project).get("tasklist_guid"), "tasklist_guid")
        rows = self.lark(project).items(
            "/task/v2/sections", {"resource_type": "tasklist", "resource_id": tasklist}, 200
        )
        listed = [{"guid": row.get("guid"), "name": row.get("name"), "is_default": bool(row.get("is_default"))}
                  for row in rows]
        lines = [f"{len(listed)} section(s) of tasklist {tasklist}"]
        lines += [f"  {row['guid']}  {row['name']}" + ("  (default)" if row["is_default"] else "") for row in listed]
        return {"tasklist_guid": tasklist, "sections": listed}, "\n".join(lines)

    def tasks(self, project: str, args: dict) -> tuple[dict, str]:
        section = guid(args.get("section_guid") or self.settings(project).get("section_guid"), "section_guid")
        completed = args.get("completed")
        if isinstance(completed, str):
            completed = {"true": True, "false": False}.get(completed.lower())
        query = {} if completed is None else {"completed": "true" if completed else "false"}
        rows = self.lark(project).items(f"/task/v2/sections/{section}/tasks", query, bounded(args.get("limit"), 50))
        listed = [
            {"guid": row.get("guid"), "summary": row.get("summary"), "done": done(row), "due": due_of(row) or None}
            for row in rows
        ]
        lines = [f"{len(listed)} task(s) in section {section}"]
        for row in listed:
            mark = "x" if row["done"] else " "
            lines.append(f"  [{mark}] {row['guid']}  {row['summary']}" + (f"  (due {row['due']})" if row["due"] else ""))
        return {"section_guid": section, "tasks": listed}, "\n".join(lines)

    def task(self, project: str, args: dict) -> tuple[dict, str]:
        task_guid = guid(args.get("task_guid"), "task_guid")
        lark = self.lark(project)
        task = lark.call("GET", f"/task/v2/tasks/{task_guid}").get("task") or {}
        comments = lark.items("/task/v2/comments", {"resource_type": "task", "resource_id": task_guid}, 200)
        attachments = lark.items("/task/v2/attachments", {"resource_type": "task", "resource_id": task_guid}, 100)
        lines = [f"# {task.get('summary') or task_guid}", ""]
        lines.append(f"- GUID: {task_guid}")
        lines.append(f"- Status: {'done ' + when(task.get('completed_at')) if done(task) else 'open'}")
        if due_of(task):
            lines.append(f"- Due: {due_of(task)}")
        if task.get("url"):
            lines.append(f"- Link: {task['url']}")
        for member in task.get("members") or []:
            lines.append(f"- {member.get('role') or 'member'}: {member.get('name') or member.get('id')}")
        for place in task.get("tasklists") or []:
            lines.append(f"- Tasklist {place.get('tasklist_guid')}, section {place.get('section_guid')}")
        if task.get("description"):
            lines += ["", "## Description", "", str(task["description"])]
        if attachments:
            lines += ["", "## Attachments", ""]
            lines += [f"- {item.get('name')} ({item.get('size') or '?'} bytes)" for item in attachments]
        if comments:
            lines += ["", f"## Comments ({len(comments)})", ""]
            for item in comments:
                author = (item.get("creator") or {}).get("id") or "?"
                lines.append(f"- {when(item.get('created_at'))}, {author}: {item.get('content') or ''}")
        answer = {
            "task": task,
            "comments": [{"id": c.get("id"), "content": c.get("content"), "creator": (c.get("creator") or {}).get("id"),
                          "created_at": when(c.get("created_at"))} for c in comments],
            "attachments": [{"guid": a.get("guid"), "name": a.get("name"), "size": a.get("size")} for a in attachments],
        }
        return answer, "\n".join(lines)

    def comment(self, project: str, args: dict) -> tuple[dict, str]:
        task_guid = guid(args.get("task_guid"), "task_guid")
        text = str(args.get("text") or "").strip()
        if not text:
            raise ValueError("the comment is empty")
        data = self.lark(project).call(
            "POST", "/task/v2/comments", body={"content": text, "resource_type": "task", "resource_id": task_guid}
        )
        comment = data.get("comment") or {}
        return {"task_guid": task_guid, "comment_id": comment.get("id")}, f"Commented on task {task_guid}."

    def move(self, project: str, args: dict) -> tuple[dict, str]:
        settings = self.settings(project)
        task_guid = guid(args.get("task_guid"), "task_guid")
        section = guid(args.get("section_guid") or settings.get("solved_section_guid"), "section_guid")
        tasklist = guid(args.get("tasklist_guid") or settings.get("tasklist_guid"), "tasklist_guid")
        lark = self.lark(project)
        if str(args.get("comment") or "").strip():
            self.comment(project, {"task_guid": task_guid, "text": args["comment"]})
        lark.call("POST", f"/task/v2/tasks/{task_guid}/add_tasklist",
                  body={"tasklist_guid": tasklist, "section_guid": section})
        answer = {"task_guid": task_guid, "tasklist_guid": tasklist, "section_guid": section}
        return answer, f"Moved task {task_guid} to section {section} of tasklist {tasklist}."

    def create(self, project: str, args: dict) -> tuple[dict, str]:
        settings = self.settings(project)
        summary = str(args.get("summary") or "").strip()
        if not summary:
            raise ValueError("the task has no summary")
        tasklist = guid(args.get("tasklist_guid") or settings.get("tasklist_guid"), "tasklist_guid", required=False)
        section = guid(args.get("section_guid") or settings.get("section_guid"), "section_guid", required=False)
        body: dict = {"summary": summary}
        if args.get("description"):
            body["description"] = str(args["description"])
        if args.get("due"):
            try:
                moment = datetime.datetime.strptime(str(args["due"]), "%Y-%m-%d").replace(tzinfo=datetime.timezone.utc)
            except ValueError:
                raise ValueError("due is a date, YYYY-MM-DD") from None
            body["due"] = {"timestamp": str(int(moment.timestamp() * 1000)), "is_all_day": True}
        if tasklist:
            body["tasklists"] = [dict({"tasklist_guid": tasklist}, **({"section_guid": section} if section else {}))]
        task = self.lark(project).call("POST", "/task/v2/tasks", body=body).get("task") or {}
        answer = {"guid": task.get("guid"), "summary": task.get("summary") or summary, "url": task.get("url")}
        return answer, f"Created task {answer['guid']}: {answer['summary']}" + (f"\n{answer['url']}" if answer["url"] else "")

    def may_write(self, project: str, role) -> bool:
        needed = str(self.settings(project).get("write_role") or "writer")
        have = str(role or "reader")
        return ROLES.index(have if have in ROLES else "reader") >= ROLES.index(needed if needed in ROLES else "writer")

    def perform(self, name: str, project: str, args: dict) -> tuple[dict, str]:
        return getattr(self, name)(project, args)

    @staticmethod
    def answer(status: int, body: dict) -> dict:
        data = json.dumps(body, ensure_ascii=False).encode("utf-8")
        return {
            "status": status,
            "headers": {"content-type": "application/json"},
            "body": base64.b64encode(data).decode("ascii"),
        }

    def route(self, params: dict) -> dict:
        name = params.get("route")
        caller = params.get("caller") or {}
        project = str(caller.get("project") or "")
        request = params.get("request") or {}
        method = str(request.get("method") or "GET").upper()
        query = dict(request.get("query") or {})
        text = query.pop("render", None) == "text"
        if name not in TOOLS:
            raise Refused(INVALID_PARAMS, f"no route {name!r}")
        if name in WRITES:
            if method != "POST":
                return self.answer(405, {"detail": f"{name} takes POST"})
            if not self.may_write(project, caller.get("role")):
                needed = self.settings(project).get("write_role")
                return self.answer(403, {"detail": f"{name} takes the role {needed} in {project}"})
            try:
                args = json.loads(base64.b64decode(request.get("body") or "") or b"{}")
            except ValueError:
                return self.answer(422, {"detail": "the body is not JSON"})
            if not isinstance(args, dict):
                return self.answer(422, {"detail": "the body is a JSON object"})
        else:
            args = query
        try:
            result, words = self.perform(name, project, args)
            return self.answer(200, {"text": words} if text else result)
        except NotConfigured as exc:
            return self.answer(409, {"detail": str(exc)})
        except (ValueError, TypeError) as exc:
            return self.answer(422, {"detail": str(exc)})
        except LarkError as exc:
            return self.answer(502, {"detail": f"Lark: {exc}", "lark_code": exc.code or None})

    def tool(self, params: dict) -> dict:
        name = params.get("tool")
        project = str((params.get("caller") or {}).get("project") or "")
        arguments = params.get("arguments") or {}
        if name not in TOOLS:
            raise Refused(INVALID_PARAMS, f"no tool {name!r}")
        try:
            return self.said(self.perform(name, project, arguments)[1])
        except (NotConfigured, ValueError, TypeError) as exc:
            return self.said(str(exc), error=True)
        except LarkError as exc:
            return self.said(f"Lark: {exc}", error=True)

    @staticmethod
    def said(text: str, error: bool = False) -> dict:
        return {"content": [{"type": "text", "text": text}], "is_error": error}

    def handle(self, method: str, params: dict) -> dict:
        handlers = {
            "initialize": self.initialize,
            "ping": lambda _params: {},
            "shutdown": lambda _params: {},
            "route": self.route,
            "tool": self.tool,
        }
        if method not in handlers:
            raise Refused(METHOD_NOT_FOUND, f"no method {method!r}")
        return handlers[method](params)


class Server:
    INLINE = ("initialize", "ping", "shutdown")

    def __init__(self, plugin: Plugin, out=None):
        self.plugin = plugin
        self.out = out or sys.stdout
        self.lock = threading.Lock()
        self.slots = threading.BoundedSemaphore(MAX_WORKERS)

    def reply(self, message_id, result=None, error=None) -> None:
        message = {"jsonrpc": "2.0", "id": message_id}
        message.update({"error": error} if error is not None else {"result": result})
        with self.lock:
            self.out.write(json.dumps(message) + "\n")
            self.out.flush()

    def run(self, method: str, message_id, params: dict) -> None:
        try:
            self.reply(message_id, self.plugin.handle(method, params))
        except Refused as exc:
            self.reply(message_id, error={"code": exc.code, "message": str(exc)})
        except Exception as exc:
            print(f"lark: {method} failed: {type(exc).__name__}", file=sys.stderr)
            self.reply(message_id, error={"code": INTERNAL, "message": "internal error"})

    def threaded(self, method: str, message_id, params: dict) -> None:
        try:
            self.run(method, message_id, params)
        finally:
            self.slots.release()

    def serve(self, lines) -> None:
        for line in lines:
            if not line.strip():
                continue
            try:
                message = json.loads(line)
            except ValueError:
                self.reply(None, error={"code": PARSE_ERROR, "message": "not JSON"})
                continue
            if not isinstance(message, dict):
                self.reply(None, error={"code": INVALID_REQUEST, "message": "not a request"})
                continue
            method, message_id = str(message.get("method")), message.get("id")
            params = message.get("params") if isinstance(message.get("params"), dict) else {}
            if method in self.INLINE or method not in ("route", "tool"):
                self.run(method, message_id, params)
                if method == "shutdown":
                    return
                continue
            self.slots.acquire()
            threading.Thread(target=self.threaded, args=(method, message_id, params), daemon=True).start()


def main() -> None:
    Server(Plugin(json.loads(MANIFEST.read_text(encoding="utf-8")))).serve(sys.stdin)


if __name__ == "__main__":
    main()
