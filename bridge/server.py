# -*- coding: utf-8 -*-
"""SilverBullet MCP server — expose page list/read/write/delete as MCP tools.

Designed to run next to SilverBullet (same NAS) and be reached from
claude.ai custom connectors over HTTPS.

Security model (layered):
  1. URL path secret (MCP_PATH_SECRET, required): the endpoint only exists at
     /<secret>/mcp — a capability URL. Anything else 404s.
  2. Optional bearer token (MCP_BEARER_TOKEN): if set, requests must also
     carry "Authorization: Bearer <token>". Leave unset for claude.ai
     connectors (their UI cannot send custom headers; the path secret is
     the credential there).
  3. SilverBullet credentials live only in this process's environment —
     they are never exposed through the MCP surface.

Env vars:
  SB_URL            SilverBullet base URL as seen from this container
                    (e.g. http://<NAS-IP>:3001)
  SB_USER           SilverBullet username
  SB_PASSWORD       SilverBullet password
  MCP_PATH_SECRET   long random string, e.g. secrets.token_urlsafe(32)
  MCP_BEARER_TOKEN  optional second factor (see above)
  PORT              listen port (default 8008)
"""
import contextvars
import hashlib
import hmac
import html
import json
import mimetypes
import os
import re
import secrets
import subprocess
import sys
import threading
import time
from contextlib import asynccontextmanager
from datetime import datetime
from urllib.parse import quote

import httpx
import markdown
import uvicorn
from fastmcp import FastMCP
from fastmcp.server.dependencies import get_context
from fastmcp.server.middleware import Middleware
from starlette.applications import Starlette
from starlette.middleware.base import BaseHTTPMiddleware
from starlette.middleware.cors import CORSMiddleware
from starlette.responses import HTMLResponse, JSONResponse, PlainTextResponse
from starlette.routing import Mount, Route

SB_URL = os.environ["SB_URL"].rstrip("/")
SB_USER = os.environ["SB_USER"]
SB_PASSWORD = os.environ["SB_PASSWORD"]
# preferred auth: API bearer token (SB_AUTH_TOKEN on the SilverBullet side);
# falls back to cookie login with user/password when unset
SB_TOKEN = os.environ.get("SB_TOKEN", "")
PATH_SECRET = os.environ["MCP_PATH_SECRET"]
BEARER_TOKEN = os.environ.get("MCP_BEARER_TOKEN", "")
# public read-only share links: /share/<SHARE_SECRET>/<page>, only for pages
# whose frontmatter opts in with `share: true` (or `share: edit`).
# Empty = feature disabled.
SHARE_SECRET = os.environ.get("SHARE_SECRET", "")
# collaboration write access: scoped MCP at /ally/<ALLY_SECRET>/mcp and raw
# GET/PUT at /edit/<ALLY_SECRET>/<page>, only for pages whose frontmatter
# opts in with `share: edit`. Empty = feature disabled.
ALLY_SECRET = os.environ.get("ALLY_SECRET", "")
PORT = int(os.environ.get("PORT", "8008"))
LOG_LEVEL = os.environ.get("LOG_LEVEL", "info")
# page history: the space folder is mounted read-only and mirrored into a
# git repo living OUTSIDE the space (SilverBullet never sees .git). Every
# successful write through this bridge commits with a source label; a sweep
# thread catches manual/browser edits. Feature auto-disables if the mounts
# are absent (e.g. local testing).
SPACE_DIR = os.environ.get("SPACE_DIR", "/space")
HISTORY_DIR = os.environ.get("HISTORY_DIR", "/history")
GIT_SWEEP_SECONDS = int(os.environ.get("GIT_SWEEP_SECONDS", "600"))
BUILD_TAG = "2026-12-27 (an original repeating half of an existing one is refused; a merge with a source answers M1)"
# pages under this prefix are user-archived: AI tools must not read or write
# them without the user's explicit permission (allow_archived=true)
ARCHIVE_PREFIX = "Archive/"
# serve TLS directly (for router-forwarded deployments with no reverse proxy):
# set both to enable; plain HTTP is then rejected at the handshake
SSL_CERTFILE = os.environ.get("SSL_CERTFILE", "")
SSL_KEYFILE = os.environ.get("SSL_KEYFILE", "")

if len(PATH_SECRET) < 16:
    sys.exit("MCP_PATH_SECRET too short — use at least 16 chars "
             "(python -c \"import secrets;print(secrets.token_urlsafe(32))\")")

SYNC_HEADERS = {"X-Sync-Mode": "true"}


class SilverBullet:
    """Thin client over SilverBullet's /.fs HTTP API. Bearer-token auth when
    SB_TOKEN is set (stateless, never expires); cookie re-login otherwise."""

    def __init__(self):
        headers = {"Authorization": f"Bearer {SB_TOKEN}"} if SB_TOKEN else {}
        self.client = httpx.Client(base_url=SB_URL, timeout=20,
                                   headers=headers)
        if not SB_TOKEN:
            self._login()

    def _login(self):
        r = self.client.post("/.auth",
                             data={"username": SB_USER,
                                   "password": SB_PASSWORD,
                                   "from": "/"})
        if r.status_code >= 400:
            raise RuntimeError(f"SilverBullet login failed: HTTP {r.status_code}")
        # SilverBullet answers HTTP 200 with an error JSON on bad credentials
        if "application/json" in r.headers.get("content-type", ""):
            body = r.json()
            if body.get("status") != "ok":
                raise RuntimeError(f"SilverBullet login rejected: {body}")

    def _request(self, method: str, path: str, **kwargs) -> httpx.Response:
        headers = {**SYNC_HEADERS, **kwargs.pop("headers", {})}
        r = self.client.request(method, path, headers=headers, **kwargs)
        # cookie mode: expired cookie shows as 401/403 or the login page
        expired = not SB_TOKEN and (
            r.status_code in (401, 403) or (
                r.status_code == 200
                and "text/html" in r.headers.get("content-type", "")
            )
        )
        if expired:
            self._login()
            r = self.client.request(method, path, headers=headers, **kwargs)
        r.raise_for_status()
        return r

    def listing(self) -> list[dict]:
        return self._request("GET", "/.fs").json()

    def read(self, path: str) -> bytes:
        return self._request("GET", f"/.fs/{quote(path)}").content

    def write(self, path: str, body: bytes):
        ctype = mimetypes.guess_type(path)[0] or "text/markdown"
        self._request("PUT", f"/.fs/{quote(path)}", content=body,
                      headers={"Content-Type": ctype})

    def delete(self, path: str):
        self._request("DELETE", f"/.fs/{quote(path)}")


sb = SilverBullet()

GIT_ENABLED = os.path.isdir(SPACE_DIR) and os.path.isdir(HISTORY_DIR)
GIT_ENV = {**os.environ, "GIT_DIR": os.path.join(HISTORY_DIR, "git"),
           "GIT_WORK_TREE": SPACE_DIR}
_git_lock = threading.Lock()


def _git(*args, check=False) -> str:
    r = subprocess.run(
        ["git", "-c", "user.name=sb-mcp", "-c", "user.email=sb-mcp@nas",
         *args],
        env=GIT_ENV, cwd=SPACE_DIR, capture_output=True, encoding="utf-8")
    if check and r.returncode != 0:
        raise RuntimeError(f"git {args[0]} failed: {r.stderr.strip()}")
    return r.stdout


def git_commit(message: str):
    if not GIT_ENABLED:
        return
    # SilverBullet may flush the write to disk a beat after replying
    time.sleep(0.3)
    with _git_lock:
        _git("add", "-A")
        _git("commit", "-m", message)  # exits 1 when clean — fine


def git_commit_async(message: str):
    threading.Thread(target=git_commit, args=(message,), daemon=True).start()


def _git_init():
    if not GIT_ENABLED:
        print("git history disabled (space/history mounts missing)",
              flush=True)
        return
    if not os.path.isdir(os.path.join(HISTORY_DIR, "git")):
        _git("init", check=True)
    git_commit("startup snapshot")
    print(f"git history enabled ({SPACE_DIR} -> {GIT_ENV['GIT_DIR']})",
          flush=True)


def _sweep_loop():
    while True:
        time.sleep(GIT_SWEEP_SECONDS)
        git_commit("sweep (manual/browser edits)")


def _require_git():
    if not GIT_ENABLED:
        raise RuntimeError("page history is not available on this "
                           "deployment (space/history mounts missing)")


def norm(path: str) -> str:
    path = path.strip().strip("/")
    if "." not in path.rsplit("/", 1)[-1]:
        path += ".md"
    return path


def _check_archive(full: str, allow_archived: bool):
    if full.startswith(ARCHIVE_PREFIX) and not allow_archived:
        raise ValueError(
            f"{full} 已封存:未經使用者允許不得讀寫。先向使用者取得允許,"
            "再帶 allow_archived=true 重試。")


mcp = FastMCP(
    name="SilverBullet",
    instructions=(
        "Read and write pages in the user's SilverBullet note space. "
        "FIRST ACTION in every session: call readme() and follow what it "
        "returns. It is the only description of how to use this space and "
        "these tools; the tool descriptions say only what each tool is."
    ),
)

# ---- record of tool calls ----
# Every MCP tool call is appended as one JSON line to a file per month under
# HISTORY_DIR/events (outside the space, so a line is not a page revision):
# when, which session id and client, which tool, what it pointed at, how it
# ended. What a page says is never recorded: the arguments that carry page
# text are left out. The review side (internal endpoints) is not recorded.
EVENTS_DIR = os.path.join(HISTORY_DIR, "events")
EVENT_ARGUMENTS_WITH_PAGE_TEXT = ("content", "original", "summaries", "reasoning", "checks")
EVENT_ARGUMENTS_KEPT_ELSEWHERE = ("session_id", "readme")
EVENT_RESULT_BY_REFUSAL_WORDING = (
    ("session_id 沒帶", "沒帶或不認得 session id"),
    ("要作廢它", "有舊 source 頁沒作廢"),
    ("要回報它用上了沒有", "讀了原文沒回報"),
    ("readme 參數不是現行版本", "readme 版本不對"),
    ("你還沒讀過", "沒讀原文"),
    ("個字元，上限", "超過長度"),
    ("已作廢", "頁已作廢或被取代"),
    ("已被取代", "頁已作廢或被取代"),
    ("已併入", "頁已作廢或被取代"),
    ("拒收", "其它拒收"),
)
_events_lock = threading.Lock()


def _event_target(tool: str, arguments: dict) -> dict:
    """What the call pointed at: its arguments without the ones that carry
    page text or are recorded in their own field. A glossary meaning counts
    as page text; a search text is kept."""
    target = {key: value for key, value in arguments.items()
              if key not in EVENT_ARGUMENTS_WITH_PAGE_TEXT + EVENT_ARGUMENTS_KEPT_ELSEWHERE
              and not (key == "text" and tool != "kb_search")}
    summaries = arguments.get("summaries")
    if isinstance(summaries, list):
        target["indexes"] = [item.get("index") for item in summaries if isinstance(item, dict)]
    return target


def _event_result_of_error(message: str) -> str:
    return next((result for wording, result in EVENT_RESULT_BY_REFUSAL_WORDING
                 if wording in message), "錯誤")


def _append_event(tool: str, arguments: dict, result: str):
    now = datetime.now().astimezone()
    line = json.dumps({"time": now.isoformat(timespec="seconds"),
                       "session_id": str(arguments.get("session_id") or ""),
                       "client": get_context().session.client_params.clientInfo.name,
                       "tool": tool, "target": _event_target(tool, arguments),
                       "result": result}, ensure_ascii=False)
    with _events_lock:
        os.makedirs(EVENTS_DIR, exist_ok=True)
        with open(os.path.join(EVENTS_DIR, f"{now:%Y-%m}.jsonl"), "a",
                  encoding="utf-8", newline="\n") as f:
            f.write(line + "\n")


class AppendEventForEveryToolCall(Middleware):
    async def on_call_tool(self, context, call_next):
        tool, arguments = context.message.name, context.message.arguments or {}
        try:
            reply = await call_next(context)
        except Exception as error:
            _append_event(tool, arguments, _event_result_of_error(str(error)))
            raise
        _append_event(tool, arguments, "ok")
        return reply


mcp.add_middleware(AppendEventForEveryToolCall())

README_PAGE = "AI 守則/SilverBullet 維護手冊.md"
README_VERSION_LABEL = "readme 版本："


def _readme_text_and_version() -> tuple[str, str]:
    text = sb.read(README_PAGE).decode("utf-8")
    return text, hashlib.sha256(text.encode("utf-8")).hexdigest()[:8]


def _readme_version_as_readme_returns_it(version: str) -> str:
    """The version with a part only readme() hands out, so that a caller
    cannot take the value from any other tool's reply."""
    return version + "-" + hmac.new(PATH_SECRET.encode("utf-8"), version.encode("utf-8"),
                                    hashlib.sha256).hexdigest()[:6]


def _raise_when_readme_version_is_not_current(tool: str, readme: str):
    """Refuse a call whose caller has not read the current usage text."""
    if (readme or "").strip() == _readme_version_as_readme_returns_it(_readme_text_and_version()[1]):
        return
    raise ValueError(
        f"{tool} 拒收：readme 參數不是現行版本，用法可能已經更新。重新呼叫 readme() 讀完，"
        "照現行用法、帶它回的版本再呼叫。工具清單裡沒有 readme 表示這條連線載入的是舊的工具清單，"
        "請使用者重連 connector 或開新的 session。")


@mcp.tool
def readme() -> str:
    """How to use this space and every tool here. Call it first in every
    session, and again whenever a tool tells you the usage has changed."""
    text, version = _readme_text_and_version()
    return f"{README_VERSION_LABEL}{_readme_version_as_readme_returns_it(version)}\n\n{text}"


# ---- callers and the follow-up they owe ----
# A caller is known by the session id get_session_id hands out for its
# working directory: one id per directory, one shared id for callers that
# have none. Every other tool but readme takes the id. The state lives
# outside the space, next to the page history.
#
# Some calls leave a follow-up the caller must do before anything else. Each
# kind is one entry of FOLLOW_UPS; a tool that creates one calls
# _owe_follow_up_and_get_warning and puts the returned text after its reply;
# until the follow-up is cleared (_clear_follow_ups) every tool outside that
# kind's `tools_open` is refused with the same text. So the caller is told
# twice, in the same words: by the call that created the follow-up, and by
# any call it makes instead of doing it.
SESSIONS_FILE = os.path.join(HISTORY_DIR, "sessions.json")
SESSION_ID_LABEL = "session_id："
NEXT_STEP_LABEL = "【接下來】"
FOLLOW_UP_LABEL = "【接下來必須做】"
FOLLOW_UPS = {
    "retire_old_source": {
        "tools_open": ("kb_read_original", "kb_deprecate", "kb_report"),
        "what": "你取代了知識頁，舊 source 頁已經沒有知識頁連著，要作廢它",
        "how": lambda entry: (f"kb/{entry['old_source']}（它的知識頁已由 kb/{entry['new_page']} 取代）："
                              f"kb_deprecate(name=\"{entry['old_source']}\", reason=\"{entry['new_page']}\"，"
                              "加上 readme 與 session_id)"),
        "manual": "動作:作廢舊 source 頁",
        "when_not_yours": "這不是你這個對話造成的時候，把上面的清單報給使用者，停下。",
    },
    "report_original": {
        "tools_open": ("kb_report",),
        "what": "你讀了原文，要回報它用上了沒有",
        "how": lambda entry: (f"kb/{entry['page']}：用上了 kb_report(result=\"used\", topic=\"<在找什麼>\", "
                              f"used=[{{\"name\": \"{entry['page']}\", \"line\": \"<用到的那一行>\"}}])；"
                              "沒用上 kb_report(result=\"not_used\", topic=\"<在找什麼>\")；都加上 session_id"),
        "manual": "動作:查 kb 的回報原文那一步",
        "when_not_yours": "",
    },
}
# clients (by the name they give when connecting) that always work in a
# directory, so they may not ask for the shared id
CLIENTS_WITH_A_DIRECTORY = ("claude-code",)
CALLER_SESSION_ID = contextvars.ContextVar("caller_session_id", default="")
_sessions_lock = threading.Lock()


def _sessions() -> dict:
    """{"ids": {directory: session id},
        "owed": {session id: [{"follow_up": kind, …what that kind needs}]},
        "originals_read": {session id: {kb page name: hash of what was read}}}
    A file written before the follow-ups shared one list is read as if it
    already had that shape."""
    if not os.path.exists(SESSIONS_FILE):
        return {"ids": {}, "owed": {}, "originals_read": {}}
    with open(SESSIONS_FILE, encoding="utf-8") as f:
        state = json.load(f)
    owed = state.setdefault("owed", {})
    for session_id, entries in state.pop("old_sources_owed", {}).items():
        owed.setdefault(session_id, []).extend({"follow_up": "retire_old_source", **e} for e in entries)
    for session_id, names in state.pop("originals_unreported", {}).items():
        owed.setdefault(session_id, []).extend({"follow_up": "report_original", "page": n} for n in names)
    return state


def _change_sessions_and_save(change):
    """Run change(state) on the stored state, save it, return what change returned."""
    with _sessions_lock:
        state = _sessions()
        result = change(state)
        with open(SESSIONS_FILE + ".new", "w", encoding="utf-8", newline="\n") as f:
            json.dump(state, f, ensure_ascii=False, indent=1)
        os.replace(SESSIONS_FILE + ".new", SESSIONS_FILE)
        return result


def _raise_when_session_is_unknown_or_owes_and_note_caller(tool: str, session_id: str):
    session_id = (session_id or "").strip()
    state = _sessions()
    if not session_id or session_id not in state["ids"].values():
        raise ValueError(
            f"{tool} 拒收：session_id 沒帶，或橋不認得這個 id。先呼叫 "
            "get_session_id(directory=\"<你的工作目錄>\")（沒有工作目錄就不帶 directory），"
            "之後每次呼叫工具都帶它回的 id。")
    owed = state["owed"].get(session_id) or []
    for kind, follow_up in FOLLOW_UPS.items():
        entries = [entry for entry in owed if entry["follow_up"] == kind]
        if entries and tool not in follow_up["tools_open"]:
            raise ValueError(f"{tool} 拒收，這次呼叫沒有執行。" + _follow_up_warning(kind, entries)
                             + follow_up["when_not_yours"])
    CALLER_SESSION_ID.set(session_id)


def _follow_up_warning(kind: str, entries: list[dict]) -> str:
    """The one wording for a follow-up: what is owed, how to do each, which
    tools are still taken meanwhile."""
    follow_up = FOLLOW_UPS[kind]
    return (f"{FOLLOW_UP_LABEL}{follow_up['what']}。做完之前這個 session_id 只收 readme、get_session_id、"
            + "、".join(follow_up["tools_open"]) + "，其它工具都拒收。\n"
            + "\n".join(f"- {follow_up['how'](entry)}" for entry in entries)
            + f"\n做法：readme()「{follow_up['manual']}」。")


def _owe_follow_up_and_get_warning(kind: str, **details) -> str:
    """Record the follow-up on the caller's session id (once) and return the
    text the creating tool puts after its reply."""
    entry = {"follow_up": kind, **details}

    def add(state):
        owed = state["owed"].setdefault(CALLER_SESSION_ID.get(), [])
        if entry not in owed:
            owed.append(entry)
    _change_sessions_and_save(add)
    return "\n\n" + _follow_up_warning(kind, [entry])


def _follow_ups_owed(kind: str) -> list[dict]:
    return [entry for entry in _sessions()["owed"].get(CALLER_SESSION_ID.get(), [])
            if entry["follow_up"] == kind]


def _clear_follow_ups(kind: str, should_clear=lambda entry: True):
    def clear(state):
        owed = state["owed"].get(CALLER_SESSION_ID.get(), [])
        owed[:] = [entry for entry in owed
                   if not (entry["follow_up"] == kind and should_clear(entry))]
    _change_sessions_and_save(clear)


def _next_step(text: str) -> str:
    """A line put after a reply to say what the caller does next; unlike a
    follow-up nothing is refused when it is skipped."""
    return f"\n{NEXT_STEP_LABEL}{text}"


def _caller_label() -> str:
    """How the caller of the running tool is named in the history and the kb log."""
    return f"main @{CALLER_SESSION_ID.get()}"


@mcp.tool
def get_session_id(directory: str = "") -> str:
    """Get the session id every other tool takes. See readme()."""
    key = (directory or "").strip().replace("\\", "/").rstrip("/").casefold()
    if not key and get_context().session.client_params.clientInfo.name in CLIENTS_WITH_A_DIRECTORY:
        raise ValueError("get_session_id 拒收：你有工作目錄，directory 帶它的完整路徑。")
    session_id = _change_sessions_and_save(
        lambda state: state["ids"].setdefault(key, secrets.token_hex(4)))
    return (f"{SESSION_ID_LABEL}{session_id}"
            + _next_step(f"之後每次呼叫工具都帶 session_id=\"{session_id}\"。"))


@mcp.tool
def list_pages(prefix: str = "", session_id: str = "") -> str:
    """List pages (and attachments) in the space, optionally filtered by
    path prefix. Returns one "size  name" line per file."""
    _raise_when_session_is_unknown_or_owes_and_note_caller("list_pages", session_id)
    lines = []
    for f in sorted(sb.listing(), key=lambda x: x["name"]):
        name = f["name"]
        if name.startswith("Library/"):
            continue
        if name.startswith(ARCHIVE_PREFIX):
            continue  # user-archived pages are invisible to AI tools
        if prefix and not name.startswith(prefix):
            continue
        lines.append(f"{f['size']:>9}  {name}")
    if not lines:
        return f"(no pages matching prefix '{prefix}')"
    return "\n".join(lines)


@mcp.tool
def read_page(path: str, allow_archived: bool = False, session_id: str = "") -> str:
    """Read the full content of a page. `path` example:
    "Projects/Notes" (no .md needed). Pages under Archive/ are
    user-archived: reading them requires the user's explicit permission
    in this conversation, then pass allow_archived=true."""
    _raise_when_session_is_unknown_or_owes_and_note_caller("read_page", session_id)
    full = norm(path)
    _check_archive(full, allow_archived)
    data = sb.read(full)
    try:
        return data.decode("utf-8")
    except UnicodeDecodeError:
        raise ValueError(f"{full} is binary ({len(data)} bytes) — "
                         "only text pages can be read through this tool")


@mcp.tool
def write_page(path: str, content: str, allow_archived: bool = False,
               session_id: str = "") -> str:
    """Create or REPLACE a page with `content` (full page text).
    To edit, read_page first, modify, then write back the whole text.
    Writing under Archive/ requires the user's explicit permission
    (then pass allow_archived=true)."""
    _raise_when_session_is_unknown_or_owes_and_note_caller("write_page", session_id)
    full = norm(path)
    _check_archive(full, allow_archived)
    body = content.encode("utf-8")
    sb.write(full, body)
    sizes = {f["name"]: f["size"] for f in sb.listing()}
    if sizes.get(full) != len(body):
        raise RuntimeError(f"wrote {full} but verification failed "
                           "(size mismatch in listing)")
    git_commit_async(f"write_page {full} ({_caller_label()})")
    return f"OK {full} ({len(body)} bytes, verified)"


@mcp.tool
def delete_page(path: str, allow_archived: bool = False, session_id: str = "") -> str:
    """Delete a page. Irreversible — confirm with the user before calling
    this on anything they did not explicitly ask to delete. Archived pages
    (Archive/) additionally require allow_archived=true after permission."""
    _raise_when_session_is_unknown_or_owes_and_note_caller("delete_page", session_id)
    full = norm(path)
    _check_archive(full, allow_archived)
    sb.delete(full)
    git_commit_async(f"delete_page {full} ({_caller_label()})")
    return f"deleted {full}"


@mcp.tool
def page_history(path: str, limit: int = 20, session_id: str = "") -> str:
    """List the change history of a page: one "rev  date  action" line per
    revision, newest first. Use the rev with page_diff / restore_page."""
    _raise_when_session_is_unknown_or_owes_and_note_caller("page_history", session_id)
    _require_git()
    full = norm(path)
    out = _git("log", f"-{int(limit)}", "--pretty=format:%h  %ad  %s",
               "--date=format:%Y-%m-%d %H:%M", "--", full)
    return out or f"(no history for {full})"


@mcp.tool
def page_diff(path: str, rev: str, allow_archived: bool = False,
              session_id: str = "") -> str:
    """Show what changed between revision `rev` (from page_history) and the
    page as it is now."""
    _raise_when_session_is_unknown_or_owes_and_note_caller("page_diff", session_id)
    _require_git()
    full = norm(path)
    _check_archive(full, allow_archived)
    if not full.endswith(".md"):
        raise ValueError("history tools handle text pages only")
    out = _git("diff", rev, "--", full)
    return out or f"(no difference between {rev} and current)"


@mcp.tool
def restore_page(path: str, rev: str, allow_archived: bool = False,
                 session_id: str = "") -> str:
    """Restore a page to its content at revision `rev` (from page_history).
    Writes through the normal API so SilverBullet reindexes immediately;
    the restore itself is recorded in history, so it can be undone."""
    _raise_when_session_is_unknown_or_owes_and_note_caller("restore_page", session_id)
    _require_git()
    full = norm(path)
    _check_archive(full, allow_archived)
    if not full.endswith(".md"):
        raise ValueError("history tools handle text pages only")
    content = _git("show", f"{rev}:{full}", check=True)
    body = content.encode("utf-8")
    sb.write(full, body)
    sizes = {f["name"]: f["size"] for f in sb.listing()}
    if sizes.get(full) != len(body):
        raise RuntimeError(f"restored {full} but verification failed "
                           "(size mismatch in listing)")
    git_commit_async(f"restore_page {full} @ {rev} ({_caller_label()})")
    return f"OK restored {full} to {rev} ({len(body)} bytes, verified)"


# ---- knowledge base (kb/) ----
# Layout: kb/<name> knowledge or _source page (flat, never moved);
# kb/index/<category> category index — a "/"-separated path of any depth
# (大類, 大類/小類, 大類/小類/子類, …), each level its own page — created only
# when the user approves (kb_create_index, or kb_move_pending_to_index on
# a target that does not exist yet); kb/index/week/<ISO week> staging page
# where this week's writes are registered with their proposed category for
# the user's weekly review; kb/log append-only timeline. A page's kind
# (knowledge / decision / record) is a value, not a structure: it is the
# 類型 line under the title and the #<kind> tag right after the link on the
# staging and index rows; a decision additionally carries a 理由 section
# above the separator. Routing hints are plain #tags at the end of the
# link lines in the index pages: a category's own line carries its pages'
# tags, each ancestor's line carries the names of its child categories;
# they ride the staging line and are appended when the line is moved.
# Changes to the tags of an existing line (kb_change_index_tags) are staged
# on the staging page too and carried out by kb_move_pending_tags.
# Every tool validates the input shape, then writes and logs; nothing is
# verified or checked afterwards.
KB_PREFIX = "kb/"
KB_ROOT_INDEX = "kb/index.md"
KB_INDEX_PREFIX = "kb/index/"
KB_WEEK_PREFIX = "kb/index/week/"
KB_DEPRECATED_PREFIX = "kb/deprecated/"
KB_DEPRECATED_INDEX = "kb/index/deprecated.md"
KB_LOG = "kb/log.md"
KB_SEPARATOR = "-----以下為原文，非必要不讀-----"
KB_LINKS_SEPARATOR = "-----連結記錄，工具維護-----"
KB_SUMMARY_HEADING = "## 總結｜"
KB_REASONING_HEADING = "## 理由"
KB_ORIGINAL_HEADING = "## 原文｜"
KB_KIND_LINE = "類型："
KB_FILE_LINE = "檔案："
KB_STATUS_LINE = "狀態："
KB_REASON_LINE = "原因："
KB_REPLACED_BY_LINE = "取代："
KB_ORIGINAL_INDEX_LINE = "原分類："
KB_LINK_OUT = "連到："
KB_LINK_IN = "被連："
KB_LINK_INDEX = "登記於："
KB_MEDIA_PREFIX = "kb-media/"
KB_KINDS = ("knowledge", "decision", "record", "source")
KB_MERGE_TARGET_KEYS = ("replace", "deprecate", "merge")
KB_RESERVED_INDEX_ROOTS = ("week", "deprecated")
# knowledge / decision / record pages hold only what was distilled from a
# source page, so their own text is capped (in characters: every letter,
# CJK character, punctuation mark and space counts one); the long material
# lives on the source page, which has no cap
KB_SUMMARY_MAX_CHARACTERS = 80
KB_REASONING_MAX_CHARACTERS = 500
KB_NAME_RE = re.compile(r"\A\d{8}_[a-z0-9_]+\Z")
KB_INDEX_RE = re.compile(r"\A[^/\s]+(?:/[^/\s]+)*\Z")
KB_TAG_RE = re.compile(r"\A[^\s#]+\Z")
KB_SOURCE_PAGE_FORBIDDEN = (KB_PREFIX, ARCHIVE_PREFIX, "Library/")


def _lf(value):
    return _normalize_lf(value) if isinstance(value, str) else value


def _kb_full(name: str) -> str:
    return f"{KB_PREFIX}{name}.md"


def _kb_index_full(index: str) -> str:
    return f"{KB_INDEX_PREFIX}{index}.md"


def _kb_bare_name(name: str, tool: str) -> str:
    """Every kb tool takes the page name in ONE form: without the kb/
    prefix. Anything else is rejected with the fix spelled out."""
    name = (name or "").strip()
    if name.startswith(KB_PREFIX):
        raise ValueError(f"{tool} 拒收：name 不含 kb/ 前綴，請傳 {name[len(KB_PREFIX):]}")
    if not KB_NAME_RE.match(name):
        raise ValueError(f"{tool} 拒收：name 須為 8 碼日期_小寫英數底線，不含 kb/")
    return name


def _kb_index_error(index) -> str | None:
    if not isinstance(index, str) or not KB_INDEX_RE.match(index):
        return "須為以 / 分層的分類路徑（層數不限，例 遊戲/screeps/capture；無空白）"
    if index.split("/")[0] in KB_RESERVED_INDEX_ROOTS:
        return f"{index.split('/')[0]} 是保留字，不能當分類"
    return None


def _kb_tags_error(tags) -> str | None:
    if not isinstance(tags, list) or not all(isinstance(t, str) for t in tags):
        return "須為字串陣列"
    bad = [t for t in tags if not KB_TAG_RE.match(t)]
    if bad:
        return f"不得含空白或 #：{', '.join(bad)}"
    if len(set(tags)) != len(tags):
        return "重複"
    return None


def _kb_lower_tags(tags) -> list:
    """Tags are lowercase everywhere; the tools normalise so callers need
    not. Non-list input is returned as is for the format check to reject."""
    if not isinstance(tags, list):
        return tags
    return [t.lower() if isinstance(t, str) else t for t in tags]


def _kb_lower_index(index):
    """Category paths are lowercase everywhere, like tags; the tools
    normalise so callers need not. Non-str input is returned as is for the
    format check to reject."""
    return index.strip().lower() if isinstance(index, str) else index


def _kb_tag_suffix(tags: list) -> str:
    return "".join(f" #{t}" for t in tags)


def _kb_text_as_compared_with_a_tag(text: str) -> str:
    """Case folded and without whitespace, _ and -, so a tag and the words it
    is made of compare equal however they are joined."""
    return re.sub(r"[\s_-]+", "", text.casefold())


def _kb_errors_of_tags_given_by_summary_path_or_line(summaries: list, names) -> list[str]:
    """One error for every tag of a page that says what the summary it comes
    with, its category path or its category's line already says."""
    categories = _kb_categories(names)
    carried = _kb_tags_carried_by_staged_pages(names)
    errors = []
    for position, item in enumerate(summaries):
        if not item["tags"]:
            continue
        summary = _kb_text_as_compared_with_a_tag(item["text"])
        on_line, child_names = _kb_category_tags_and_child_names(item["index"], names,
                                                                 categories, carried)
        for tag in item["tags"]:
            if _kb_text_as_compared_with_a_tag(tag) in summary:
                reason = "這一筆的總結已經講到它"
            elif tag in item["index"].split("/"):
                reason = "它在分類路徑裡"
            elif tag in on_line or tag in child_names:
                reason = f"{item['index']} 的行上已經有它"
            else:
                continue
            errors.append(f"summaries[{position}].tags: #{tag} 不收，{reason}；從 tags 拿掉")
    return errors


def _kb_categories_by_tag(names) -> dict:
    """{tag: the categories whose line carries it}, the names of a category's
    child categories counted among the tags of its line."""
    categories = _kb_categories(names)
    carried = _kb_tags_carried_by_staged_pages(names)
    categories_by_tag = {}
    for category in sorted({*categories, *carried}):
        tags, child_names = _kb_category_tags_and_child_names(category, names, categories, carried)
        for tag in tags + child_names:
            categories_by_tag.setdefault(tag, []).append(category)
    return categories_by_tag


def _kb_week_of(date: datetime) -> str:
    year, week, _ = date.isocalendar()
    return f"{year}-W{week:02d}"


# ---- link records (雙向鏈) ----
# Every kb page ends with a tool-maintained block listing the links that touch
# it: 連到 (pages it links to), 被連 (pages that link to it) and 登記於 (index
# pages that list it). Readers never see the block; retire / merge use it to
# update every referrer without scanning the space.

def _kb_split_links(text: str) -> tuple[str, list[str]]:
    body, _, block = text.partition(f"\n{KB_LINKS_SEPARATOR}\n")
    records = [line for line in block.split("\n") if line.strip()]
    return body, records


def _kb_join_links(body: str, records: list[str]) -> str:
    body = body.rstrip("\n") + "\n"
    if not records:
        return body
    return body + f"\n{KB_LINKS_SEPARATOR}\n" + "\n".join(records) + "\n"


def _kb_add_link_records(full: str, *new_records: str):
    body, records = _kb_split_links(sb.read(full).decode("utf-8"))
    added = [r for r in new_records if r not in records]
    if not added:
        return
    sb.write(full, _kb_join_links(body, records + added).encode("utf-8"))


def _kb_remove_link_records(full: str, should_remove) -> list[str]:
    """Drop the records `should_remove(record)` is true for; returns them."""
    body, records = _kb_split_links(sb.read(full).decode("utf-8"))
    dropped = [r for r in records if should_remove(r)]
    if dropped:
        sb.write(full, _kb_join_links(body, [r for r in records
                                             if r not in dropped]).encode("utf-8"))
    return dropped


def _kb_link_page(value: str) -> str:
    """'[[kb/x]]' / '[[kb/x|alias]]' / '[[index]]' → full page path."""
    inner = value.strip()[2:-2].split("|")[0]
    return norm(inner)


def _kb_registered_indexes(records: list[str]) -> list[str]:
    return [r[len(KB_LINK_INDEX):].strip() for r in records
            if r.startswith(KB_LINK_INDEX)]


def _kb_referrer_pages(records: list[str], exclude: set[str]) -> list[str]:
    pages = []
    for r in records:
        if r.startswith((KB_LINK_OUT, KB_LINK_IN)):
            value = r.split("：", 1)[1].split(" #", 1)[0]
            page = _kb_link_page(value)
            if page not in exclude and page not in pages:
                pages.append(page)
    return pages


def _kb_rewrite_links_on_page(full: str, old_name: str, new_path: str,
                              status: str, extra: str = ""):
    """Point every [[kb/<old_name>]] (alias kept) on the page at new_path
    and mark it: '[[new_path|alias]] #<status><extra>'. Already marked
    links are left alone."""
    text = _page_text_or_none(full)
    if text is None:
        return
    pattern = re.compile(rf"\[\[kb/{re.escape(old_name)}(\|[^\]]*)?\]\]"
                         rf"(?! #(?:deprecated|replaced|merged))")
    new_text = pattern.sub(lambda m: f"[[{new_path}{m.group(1) or ''}]] #{status}{extra}",
                           text)
    if new_text != text:
        sb.write(full, new_text.encode("utf-8"))


def _kb_page_kind(text: str) -> str | None:
    for line in text.split("\n")[:3]:
        if line.startswith(KB_KIND_LINE):
            return line[len(KB_KIND_LINE):].strip()
    return None


def _kb_week_rows_for(week_text: str, name: str) -> list[tuple]:
    """(kind_tag, proposed index, tag suffix, summary) of the page's pending rows."""
    return re.findall(rf"^- \[\[{re.escape(KB_PREFIX + name)}\]\] "
                      rf"(#\S+) → (\S+)((?: #\S+)*) — (.*)$", week_text, re.MULTILINE)


def _kb_marker_line(name: str, key: str, target: str, reason: str) -> str:
    line = f"  ⇒ [[{KB_PREFIX}{name}]] {key} [[{KB_PREFIX}{target}]]"
    return f"{line} — {reason}" if reason else line


def _kb_report_lines_of_page(name: str, kind: str, summaries: list,
                             categories_by_tag: dict) -> list:
    """What the user is shown about a page just written: the page, then each
    category it is filed under with that category's tags, the other
    categories whose line carries each of those tags, and the summary."""
    lines = [f"- 頁：{KB_PREFIX}{name}（{kind}）"]
    for item in summaries:
        lines += [f"- 分類：{item['index']}",
                  f"  - tag：{_kb_tag_suffix(item['tags']).strip() or '沒有'}"]
        for tag in item["tags"]:
            others = [category for category in categories_by_tag.get(tag, [])
                      if category != item["index"]]
            lines.append(f"    - #{tag} 也在：{'、'.join(others) or '別的分類沒有'}")
        lines.append(f"  - 總結：{_lf(item['text']).strip()}")
    return lines


def _kb_report_line_of_merge_target(key: str, target: str, reason: str) -> str:
    line = f"- {key}：{KB_PREFIX}{target}"
    return f"{line}（{reason}）" if reason else line


def _kb_marker_re(name: str):
    return re.compile(rf"^  ⇒ \[\[{re.escape(KB_PREFIX + name)}\]\] "
                      rf"(replace|deprecate|merge) \[\[kb/([^\]]+)\]\](?: — (.*))?$",
                      re.MULTILINE)


def _kb_deprecate_marker_line(name: str, reason: str) -> str:
    """A standalone retirement proposal (no new page behind it)."""
    return f"  ⇒ deprecate [[{KB_PREFIX}{name}]] — {reason}"


def _kb_deprecate_marker_re(name: str):
    return re.compile(rf"^  ⇒ deprecate \[\[{re.escape(KB_PREFIX + name)}\]\] — (.*)$",
                      re.MULTILINE)


def _kb_has_pending(lines) -> bool:
    """A staging page still needs review while it holds a row or a marker."""
    return any(line.startswith("- [[") or line.startswith("  ⇒") for line in lines)


def _kb_find_deprecate_marker(name: str, names: set):
    """(staging page path, match) of the standalone deprecate proposal for
    the page, searched across every staging page; None when there is none."""
    marker_re = _kb_deprecate_marker_re(name)
    for week_full in sorted(n for n in names if n.startswith(KB_WEEK_PREFIX)):
        match = marker_re.search(sb.read(week_full).decode("utf-8"))
        if match:
            return week_full, match
    return None


KB_CHANGE_AGAINST_RE = re.compile(
    r"^  ⇒ (?:\[\[kb/([^\]]+)\]\] (replace|merge|deprecate)|(deprecate)) "
    r"\[\[kb/([^\]]+)\]\](?: — (.*))?$", re.MULTILINE)


def _kb_changes_registered_against_pages(names: set) -> dict:
    """{page name: (key, new page name or None, reason)} for every change on
    the staging pages that has not been carried out yet. Callers are served
    as if these were already done."""
    changes = {}
    for week_full in sorted(n for n in names if n.startswith(KB_WEEK_PREFIX)):
        for new_name, key, standalone_key, target, reason in KB_CHANGE_AGAINST_RE.findall(
                sb.read(week_full).decode("utf-8")):
            changes.setdefault(target, (key or standalone_key, new_name or None, reason))
    return changes


def _kb_gone_note(name: str, key: str, new_name: str | None, reason: str) -> str:
    """One wording for a page that no longer serves knowledge."""
    if key == "merge":
        return f"{KB_PREFIX}{name} 已併入 {KB_PREFIX}{new_name}，改讀那一頁"
    if key == "replace":
        return (f"{KB_PREFIX}{name} 已被取代（{reason}），不提供知識；"
                f"已由 {KB_PREFIX}{new_name} 取代，改讀那一頁")
    return f"{KB_PREFIX}{name} 已作廢（{reason}），不提供知識"


def _kb_page_categories(name: str, records: list[str]) -> list[str]:
    """Categories the page is listed in, or (still pending) proposed for."""
    categories = []
    for reg in _kb_registered_indexes(records):
        if not reg.startswith("week/"):
            categories.append(reg)
            continue
        week_text = _page_text_or_none(_kb_index_full(reg)) or ""
        categories += [proposed for _, proposed, _, _ in _kb_week_rows_for(week_text, name)]
    return categories


def _kb_unregister_from_indexes(name: str, records: list[str], names: set) -> list[str]:
    """Remove the page's rows (and its marker) from every index page it is
    registered in; returns the categories it was in or proposed for."""
    categories = []
    for reg in _kb_registered_indexes(records):
        full = _kb_index_full(reg)
        text = _page_text_or_none(full)
        if text is None:
            continue
        if reg.startswith("week/"):
            categories += [p for _, p, _, _ in _kb_week_rows_for(text, name)]
            row_re = re.compile(rf"^- \[\[{re.escape(KB_PREFIX + name)}\]\] .*$")
            marker_re = _kb_marker_re(name)
            kept = [line for line in text.split("\n")
                    if not row_re.match(line) and not marker_re.match(line)]
            _kb_save_week_page_or_remove_when_empty(full, kept, names)
        else:
            categories.append(reg)
            prefix = f"- [[{KB_PREFIX}{name}]]"
            kept = [line for line in text.split("\n")
                    if not (line == prefix or line.startswith(prefix + " "))]
            sb.write(full, "\n".join(kept).encode("utf-8"))
    return categories


def _kb_link_deprecated_index_from_root(names: set):
    link = f"- [[{KB_DEPRECATED_INDEX[:-3]}]] 已廢止"
    if KB_DEPRECATED_INDEX not in names:
        sb.write(KB_DEPRECATED_INDEX, "# 已廢止\n\n".encode("utf-8"))
        names.add(KB_DEPRECATED_INDEX)
    exists = KB_ROOT_INDEX in names
    if exists and link in sb.read(KB_ROOT_INDEX).decode("utf-8").split("\n"):
        return
    _kb_append_lines(KB_ROOT_INDEX, exists, "# kb index\n\n", [link])
    names.add(KB_ROOT_INDEX)


def _kb_retire(target: str, status: str, reason: str, new_name: str | None,
               names: set) -> list[str]:
    """deprecate / replace: move kb/<target> to kb/deprecated/<target> with
    status, reason, replacement and original categories in its header, drop
    it from every index page, point every referrer at the new location
    (marked), list it in kb/index/deprecated. Returns report lines."""
    full = _kb_full(target)
    body, records = _kb_split_links(sb.read(full).decode("utf-8"))
    categories = _kb_unregister_from_indexes(target, records, names)
    title, _, rest = body.partition("\n")
    header = [title, f"{KB_STATUS_LINE}{status}", f"{KB_REASON_LINE}{reason}"]
    if new_name:
        header.append(f"{KB_REPLACED_BY_LINE}[[{KB_PREFIX}{new_name}]]")
    header += [f"{KB_ORIGINAL_INDEX_LINE}{c}" for c in categories]
    kept_records = [r for r in records if not r.startswith(KB_LINK_INDEX)]
    deprecated_full = f"{KB_DEPRECATED_PREFIX}{target}.md"
    sb.write(deprecated_full,
             _kb_join_links("\n".join(header) + "\n" + rest, kept_records).encode("utf-8"))
    sb.delete(full)
    names.discard(full)
    names.add(deprecated_full)
    extra = f" [[{KB_PREFIX}{new_name}]]" if new_name else ""
    for page in _kb_referrer_pages(records, exclude={full}):
        _kb_rewrite_links_on_page(page, target, deprecated_full[:-3], status, extra)
    _kb_link_deprecated_index_from_root(names)
    note = f"原分類：{', '.join(categories) or '（無）'}；原因：{reason}"
    if new_name:
        note += f"；取代：[[{KB_PREFIX}{new_name}]]"
    _kb_append_lines(KB_DEPRECATED_INDEX, True, "",
                     [f"- [[{deprecated_full[:-3]}]] #{status} — {note}"])
    return [f"  {status}: {KB_PREFIX}{target} → {deprecated_full[:-3]}"
            + (f" (取代：{KB_PREFIX}{new_name})" if new_name else ""),
            f"  referrers updated: {len(_kb_referrer_pages(records, exclude={full}))}"]


def _kb_originals_under_headings(originals: list[tuple[str, str]]) -> str:
    """Each (page name, original) under its own 原文｜<name> heading, in the
    order given; a page with no original of its own gets no heading, and an
    original that already sits under such headings keeps them as they are."""
    return "\n".join(
        f"{original.strip(chr(10))}\n" if original.lstrip("\n").startswith(KB_ORIGINAL_HEADING)
        else f"{KB_ORIGINAL_HEADING}{name}\n{original.strip(chr(10))}\n"
        for name, original in originals if original.strip())


def _kb_merge(target: str, new_name: str, names: set) -> list[str]:
    """merge: the new page keeps its summaries / reasoning and gains both
    originals (each under 原文｜<id>) and the old page's link records; the
    old page is removed from every index and deleted; its referrers point at
    the new page (marked #merged). Returns report lines."""
    target_full, new_full = _kb_full(target), _kb_full(new_name)
    body_t, records_t = _kb_split_links(sb.read(target_full).decode("utf-8"))
    body_n, records_n = _kb_split_links(sb.read(new_full).decode("utf-8"))
    _kb_unregister_from_indexes(target, records_t, names)
    above_n, _, below_n = body_n.partition(f"\n{KB_SEPARATOR}\n")
    _, _, below_t = body_t.partition(f"\n{KB_SEPARATOR}\n")
    merged_body = (f"{above_n.rstrip(chr(10))}\n{KB_SEPARATOR}\n"
                   + _kb_originals_under_headings([(new_name, below_n), (target, below_t)]))
    link_to_target = f"{KB_LINK_OUT}[[{KB_PREFIX}{target}]]"
    link_from_new = f"{KB_LINK_IN}[[{KB_PREFIX}{new_name}]]"
    merged_records = [r for r in records_n if r != link_to_target]
    merged_records += [r for r in records_t
                       if not r.startswith(KB_LINK_INDEX) and r != link_from_new
                       and r not in merged_records]
    sb.write(new_full, _kb_join_links(merged_body, merged_records).encode("utf-8"))
    sb.delete(target_full)
    names.discard(target_full)
    referrers = _kb_referrer_pages(records_t, exclude={target_full, new_full})
    for page in referrers:
        _kb_rewrite_links_on_page(page, target, new_full[:-3], "merged")
    return [f"  merged: {KB_PREFIX}{target} → {KB_PREFIX}{new_name} (舊頁已移除)",
            f"  referrers updated: {len(referrers)}"]


def _kb_merge_target_pages(merge_target: dict) -> tuple[str, list]:
    """(key, the pages it names). Only merge may name several, as a list."""
    key = next(k for k in KB_MERGE_TARGET_KEYS if k in merge_target)
    target = merge_target[key]
    return key, target if key == "merge" and isinstance(target, list) else [target]


def _kb_source_page_behind(text: str) -> str | None:
    """Name of the source page a knowledge page keeps its original on."""
    _, below = _kb_above_and_below_separator(text)
    linked = re.match(r"原文：\[\[kb/([^\]]+)\]\]", below.strip())
    return linked.group(1) if linked else None


def _kb_hash_of_page_as_read(text: str) -> str:
    """Changes when the page's content does; link records do not count."""
    return hashlib.sha256(_kb_split_links(text)[0].encode("utf-8")).hexdigest()[:16]


def _kb_merge_target_page_error(key: str, target, name: str, kind: str, summaries: list,
                                names: set) -> list[str]:
    """Checks on one page a proposed change names."""
    if not isinstance(target, str) or target.startswith(KB_PREFIX) \
            or not KB_NAME_RE.match(target):
        return [f"merge_target.{key}: 須為現有知識 id（不含 kb/）"]
    if target == name:
        return [f"merge_target.{key}: 不能指向自己"]
    if _kb_full(target) not in names:
        return [f"merge_target.{key}: {KB_PREFIX}{target} 不存在（或已廢止）"]
    change = _kb_changes_registered_against_pages(names).get(target)
    if change:
        return [f"merge_target.{key}: {_kb_gone_note(target, *change)}，不能再指向它"]
    text = sb.read(_kb_full(target)).decode("utf-8")
    target_kind = _kb_page_kind(text)
    if not target_kind:
        return [f"merge_target.{key}: {KB_PREFIX}{target} 是 source 頁，不能改動"]
    if key == "deprecate":
        return []
    errors = []
    if target_kind != kind:
        errors.append(f"merge_target.{key}: 型態不同（{target_kind} ≠ {kind}），"
                      "只有同型態能 replace / merge")
    _, records = _kb_split_links(text)
    target_categories = set(_kb_page_categories(target, records))
    mine = {item.get("index") for item in summaries if isinstance(item, dict)}
    if target_categories != mine:
        errors.append(f"merge_target.{key}: 分類不同（{', '.join(sorted(target_categories))} ≠ "
                      f"{', '.join(sorted(str(m) for m in mine))}），"
                      "同分類才叫 replace / merge")
    holder = _kb_source_page_behind(text) or target
    holder_text = _page_text_or_none(_kb_full(holder))
    read = _sessions()["originals_read"].get(CALLER_SESSION_ID.get(), {}).get(holder)
    if holder_text is not None and read != _kb_hash_of_page_as_read(holder_text):
        errors.append(f"merge_target.{key}: 你還沒讀過 {KB_PREFIX}{target} 現在的原文，"
                      f"先 kb_read_original(name=\"{holder}\") 讀完再寫")
    return errors


def _kb_merge_target_error(merge_target, name: str, kind: str, summaries: list,
                           names: set) -> list[str]:
    """Format and compatibility checks for a proposed change to existing pages."""
    if not isinstance(merge_target, dict):
        return ["merge_target: 須為物件，如 {\"replace\": \"<知識 id>\", \"reason\": \"…\"}"]
    keys = [k for k in KB_MERGE_TARGET_KEYS if k in merge_target]
    extra = [k for k in merge_target if k not in KB_MERGE_TARGET_KEYS + ("reason",)]
    if len(keys) != 1 or extra:
        return [f"merge_target: 只能有 replace / deprecate / merge 其中一個鍵（可加 reason）"]
    key, targets = _kb_merge_target_pages(merge_target)
    reason = (merge_target.get("reason") or "").strip() if isinstance(
        merge_target.get("reason"), str) else ""
    errors = []
    if key == "merge" and merge_target.get("reason"):
        errors.append("merge_target.reason: merge 不帶原因")
    if key != "merge" and not reason:
        errors.append(f"merge_target.reason: {key} 必填原因")
    if kind == "source":
        return errors + ["merge_target: source 頁不能提修改建議"]
    if not targets:
        return errors + ["merge_target.merge: 至少要指一頁"]
    if len({str(t) for t in targets}) != len(targets):
        return errors + ["merge_target.merge: 同一頁不能指兩次"]
    for target in targets:
        errors += _kb_merge_target_page_error(key, target, name, kind, summaries, names)
    return errors


def _is_kb_page_keeping_its_original_in_use(name: str, gone: dict) -> bool:
    """True for a page no change is registered against, and for a page that
    is merged into another: its original goes along into that page."""
    return name not in gone or gone[name][0] == "merge"


def _kb_old_source_left_without_pages(target: str, new_source: str, names: set) -> str | None:
    """Name of the source page behind kb/<target> when replacing that page
    with one that has `new_source` leaves no knowledge page on it; None when
    the page has no source page, keeps the same one, or others still use it."""
    old_source = _kb_source_page_behind(sb.read(_kb_full(target)).decode("utf-8"))
    gone = _kb_changes_registered_against_pages(names)
    if not old_source or old_source == new_source or old_source in gone \
            or _kb_full(old_source) not in names:
        return None
    _, records = _kb_split_links(sb.read(_kb_full(old_source)).decode("utf-8"))
    others = [page for page in _kb_referrer_pages(
                  [r for r in records if r.startswith(KB_LINK_IN)], exclude={_kb_full(target)})
              if page.startswith(KB_PREFIX) and page in names
              and _is_kb_page_keeping_its_original_in_use(page[len(KB_PREFIX):-3], gone)]
    return None if others else old_source


def _kb_check(name: str, kind: str, summaries: list, source: dict,
              original: str, reasoning: str, file: str, index: str,
              names: set, source_optional: bool) -> list[str]:
    errors = []
    if name.startswith(KB_PREFIX):
        errors.append(f"name: 不含 kb/ 前綴，請傳 {name[len(KB_PREFIX):]}")
    elif not KB_NAME_RE.match(name):
        errors.append("name: 須為 8 碼日期_小寫英數底線，"
                      "例 20261107_silverbullet_git_backup")
    else:
        try:
            datetime.strptime(name[:8], "%Y%m%d")
        except ValueError:
            errors.append("name: 前 8 碼不是合法日期")
        if _kb_full(name) in names:
            errors.append(f"name: {KB_PREFIX}{name} 已存在；要改它就用另一個 name 寫一頁新的，"
                          "並帶 merge_target 指向它")
    if kind not in KB_KINDS:
        errors.append(f"kind: 須為 {' / '.join(KB_KINDS)}")
        return errors
    if kind == "source":
        if not name.endswith("_source"):
            errors.append("name: kind=source 須以 _source 結尾")
        if not original.strip():
            errors.append("original: source 頁必填非空")
        if summaries:
            errors.append("summaries: source 頁不得帶")
        if source:
            errors.append("source: source 頁不得帶")
        if reasoning:
            errors.append("reasoning: source 頁不得帶")
        if file and (not file.startswith(KB_MEDIA_PREFIX)
                     or re.search(r"\s", file) or file == KB_MEDIA_PREFIX):
            errors.append(f"file: 須為 {KB_MEDIA_PREFIX}<檔名>，無空白")
        index_error = _kb_index_error(index)
        if index_error:
            errors.append(f"index: source 頁必填，登記在其知識的分類或最近共同母層；{index_error}")
        return errors
    if file:
        errors.append(f"file: 只有 source 頁能帶，{kind} 不得帶")
    if index:
        errors.append(f"index: {kind} 的分類寫在 summaries[].index，不用 index 參數")
    if name.endswith("_source"):
        errors.append(f"name: {kind} 不得以 _source 結尾")
    if original:
        errors.append(f"original: {kind} 不得帶，原文先用 kind=source 寫成 source 頁")
    if kind == "decision" and not reasoning.strip():
        errors.append("reasoning: decision 必填非空（為何這樣定、否決了什麼）")
    if kind != "decision" and reasoning:
        errors.append(f"reasoning: 只有 decision 能帶，{kind} 不得帶")
    if len(reasoning.strip()) > KB_REASONING_MAX_CHARACTERS:
        errors.append(f"reasoning: 現在 {len(reasoning.strip())} 個字元，上限 {KB_REASONING_MAX_CHARACTERS}"
                      "（中英文、標點、空白、換行各算一個）；只留為何這樣定，經過與細節放 source 頁")
    if not summaries:
        errors.append(f"summaries: {kind} 必填且非空")
    seen = set()
    for i, item in enumerate(summaries):
        label = f"summaries[{i}]"
        index = item.get("index") if isinstance(item, dict) else None
        text = _lf(item.get("text")) if isinstance(item, dict) else None
        index_error = _kb_index_error(index)
        if index_error:
            errors.append(f"{label}.index: {index_error}")
        elif index in seen:
            errors.append(f"{label}.index: {index} 重複")
        else:
            seen.add(index)
        if not isinstance(text, str) or not text.strip() \
                or "\n" in text.strip():
            errors.append(f"{label}.text: 須為非空單行")
        elif len(text.strip()) > KB_SUMMARY_MAX_CHARACTERS:
            errors.append(f"{label}.text: 現在 {len(text.strip())} 個字元，上限 {KB_SUMMARY_MAX_CHARACTERS}"
                          "（中英文、標點、空白各算一個）；總結只留一句結論，細節放 source 頁")
        tags_error = (_kb_tags_error(item.get("tags") or [])
                      if isinstance(item, dict) else None)
        if tags_error:
            errors.append(f"{label}.tags: {tags_error}")
    if not source and source_optional:
        return errors
    stype = source.get("type")
    if stype == "page":
        page = source.get("page")
        if not isinstance(page, str) or not page.strip():
            errors.append("source.page: 必填")
        elif page.strip().startswith(KB_SOURCE_PAGE_FORBIDDEN):
            errors.append("source.page: 不得指向 kb/、Archive/、Library/")
        elif norm(page) not in names:
            errors.append(f"source.page: {page} 不存在")
    elif stype == "source":
        source_name = source.get("name")
        if not isinstance(source_name, str) \
                or not source_name.endswith("_source"):
            errors.append("source.name: 須以 _source 結尾")
        elif _kb_full(source_name) not in names:
            errors.append(f"source.name: {KB_PREFIX}{source_name} 不存在，"
                          "先用 kind=source 寫入")
    else:
        errors.append("source.type: 須為 page 或 source；原文不放在知識頁裡，先用 kind=source "
                      "寫成 source 頁（既有的檔案送 api/source），再以 "
                      '{"type": "source", "name": "<source 頁 name>"} 連回')
    return errors


def _kb_knowledge_page(name: str, kind: str, summaries: list, source: dict,
                       reasoning: str) -> str:
    lines = [f"# {name}", f"{KB_KIND_LINE}{kind}", ""]
    for item in summaries:
        lines += [f"{KB_SUMMARY_HEADING}{item['index']}",
                  _lf(item["text"]).strip(), ""]
    if reasoning:
        lines += [KB_REASONING_HEADING, reasoning.strip("\n"), ""]
    lines += [KB_SEPARATOR, ""]
    if not source:
        return "\n".join(lines) + "\n"
    if source["type"] == "page":
        full = norm(source["page"])
        link = full[:-3] if full.endswith(".md") else full
        lines.append(f"來源：[[{link}]]")
    else:
        lines.append(f"原文：[[{KB_PREFIX}{source['name']}]]")
    return "\n".join(lines) + "\n"


def _kb_append_lines(full: str, exists: bool, header: str, lines: list):
    current = sb.read(full).decode("utf-8") if exists else header
    if current and not current.endswith("\n"):
        current += "\n"
    sb.write(full, (current + "\n".join(lines) + "\n").encode("utf-8"))


# A page is written only once its writer has answered every item of the list
# below against the page's own text. An item asks either for the sentence
# that carries something the page must have, or for the sentence that breaks
# a rule (KB_DRAFT_NONE when there is none). A sentence given as an answer
# has to be found in the part of the page the item is about, so no item can
# be answered without reading that part. Pages a service lays out for the
# user in a form of its own, where the user confirms them, come without.
DIRECTORIES_WRITING_WITHOUT_CHECKS = ("kb-audio",)
KB_DRAFT_NONE = "無"
KB_DRAFT_ANSWER_KINDS = {
    "sentence": "照抄{part}裡的那一句",
    "none": f"照抄{{part}}裡的那一段字；沒有就填「{KB_DRAFT_NONE}」",
    "none_or_sentence": f"照抄{{part}}裡的那一段字；沒有就填「{KB_DRAFT_NONE}」",
    "free": "整句寫出來",
}
KB_DRAFT_ORIGINAL_SENTENCES_BY_KIND = {
    "knowledge": (("K1", "講它是什麼的那一句"), ("K2", "講它怎麼運作的那一句"),
                  ("K3", "講它為什麼這樣的那一句")),
    "decision": (("D1", "寫談定的選擇的那一句"),),
    "record": (("E1", "寫那個時間點發生了什麼的那一句"),),
}


def _kb_draft_items(kind: str, summaries: list, reasoning: str,
                    original: str | None, original_of_merged_pages: str | None) -> list[dict]:
    """Every item a page of this shape has to answer, in the order they are
    listed. `original` is the text the page rests on: what a source page is
    about to hold, what the source of a knowledge page holds, or None when
    the page does not point at one. `original_of_merged_pages` is the part
    of it that comes from the pages a new page with a source of its own
    takes in by merge, or None when there is no such part."""
    items = []

    def add(item_id, part, text, answer_kind, question, tags=()):
        items.append({"id": item_id, "part": part, "text": text, "answer_kind": answer_kind,
                      "question": question, "tags": tags})

    if kind == "source":
        add("O1", "原文", original, "none", "寫入當下不為真的句子")
        add("O2", "原文", original, "none",
            "講做了沒、做到哪、怎麼改出來的經過、誰回報了什麼、待辦的句子")
        add("O3", "原文", original, "none",
            "這份原文是文章、逐字稿或談定這件事的那段對話時：被改寫過、不是原樣的句子")
        return items
    if original is not None:
        for item_id, question in KB_DRAFT_ORIGINAL_SENTENCES_BY_KIND[kind]:
            add(item_id, "原文", original, "sentence", question)
    if original_of_merged_pages is not None:
        add("M1", "舊原文", original_of_merged_pages, "sentence",
            "新頁寫的內容裡出自舊原文、現在仍然成立的那一句；一句都沒有時新頁不連舊原文，"
            "merge_target 改用 replace")
    for item in summaries:
        suffix = f"@{item['index']}"
        text = _lf(item["text"]).strip()
        if original is not None:
            add("S1" + suffix, "原文", original, "sentence", "這句總結依據的那一句")
        add("S2" + suffix, "總結", text, "sentence", "這句總結的對象")
        add("S3" + suffix, "總結", text, "none_or_sentence", "日期與工程狀態（做了沒、做到哪、第幾輪、已修、待辦）")
        add("S4" + suffix, "總結", text, "none",
            "數字明細、清單、步驟、各輪結果、檔案路徑、括號裡的補充")
        add("S5" + suffix, "總結", text, "none",
            "沒讀過這頁的人看不懂的名字（實驗代號、流水號、輪次）")
        if item["tags"]:
            add("T1" + suffix, "", None, "free",
                f"「這頁除了 {item['index']} 之外，還牽涉＿＿＿」；空格只填另一個主題"
                "（別的分類的名字、產品、系統、平台）；帶的每個 tag 都要是這一句裡的詞",
                tuple(item["tags"]))
            add("T2" + suffix, "tag", " ".join(item["tags"]), "none",
                "這頁自己的現象、原因、解法、元件名，或「怎麼取 tag」的「不帶的詞」任何一種")
    if kind == "decision":
        add("R1", "", None, "free", "這個理由是誰講的、原話是什麼（照抄）；不是人講的就寫它的依據在哪")
        add("R2", "理由", reasoning.strip(), "none", "談的經過、細節、工程狀態")
    return items


def _kb_draft_item_line(item: dict) -> str:
    part = f"{item['part']}｜" if item["part"] else ""
    how = KB_DRAFT_ANSWER_KINDS[item["answer_kind"]].format(part=item["part"])
    return f"{item['id']}｜{part}{item['question']}（{how}）"


def _kb_draft_answer_error(item: dict, answer) -> str | None:
    if not isinstance(answer, str) or not answer.strip():
        return "沒有填"
    answer = answer.strip()
    if item["answer_kind"] == "free":
        missing = [tag for tag in item["tags"] if tag not in answer.casefold()]
        return f"tag {' '.join(missing)} 不是這一句裡的詞" if missing else None
    if answer == KB_DRAFT_NONE:
        return f"這一項不能填「{KB_DRAFT_NONE}」" if item["answer_kind"] == "sentence" else None
    if re.sub(r"\s+", "", answer) not in re.sub(r"\s+", "", item["text"]):
        return f"{item['part']}裡沒有這段字，要照抄"
    if item["answer_kind"] == "none":
        return "你指出了不合規定的字句；改掉內容再送"
    return None


def _kb_draft_check_errors(items: list[dict], checks) -> list[str]:
    if not isinstance(checks, list) or [c for c in checks if not isinstance(c, dict)]:
        checks = []
    answers = {c.get("id"): c.get("answer") for c in checks}
    known = {item["id"] for item in items}
    errors = [f"checks: 沒有 {item_id} 這一項" for item_id in answers if item_id not in known]
    for item in items:
        error = _kb_draft_answer_error(item, answers.get(item["id"]))
        if error:
            errors.append(f"checks {_kb_draft_item_line(item)}：{error}")
    return errors


def _kb_original_text_behind(source: dict) -> str | None:
    if source.get("type") == "source":
        return _kb_split_links(sb.read(_kb_full(source["name"])).decode("utf-8"))[0]
    if source.get("type") == "page":
        return sb.read(norm(source["page"])).decode("utf-8")
    return None


KB_ORIGINAL_ON_SOURCE_PAGE_LINE_RE = re.compile(r"^原文：\[\[kb/([^\]]+)\]\]$", re.MULTILINE)


def _kb_original_text_of_knowledge_page(name: str) -> str:
    """The original text a knowledge page rests on, as a caller reads it: the
    lines of its own below the separator, followed by the text of every
    source page that part points at. Headings, the lines pointing at source
    pages and the title lines of source pages are not original text and are
    left out."""
    below = _kb_split(name, "kb_write")[1]
    lines_of_its_own = [line for line in below.split("\n")
                        if not line.startswith(KB_ORIGINAL_HEADING)
                        and not KB_ORIGINAL_ELSEWHERE_RE.match(line.strip())]
    texts_of_source_pages = [
        _kb_split_links(_page_text_or_none(_kb_full(source_page)) or "")[0].partition("\n")[2]
        for source_page in KB_ORIGINAL_ON_SOURCE_PAGE_LINE_RE.findall(below)]
    return "\n".join(lines_of_its_own + texts_of_source_pages)


# An original is written once; a later one holds only what is new, and a
# page that rests on both points at both. So a new original that repeats an
# existing one is refused. Originals are compared sentence by sentence, each
# sentence case folded and reduced to its letters and digits. The new one is
# refused when the sentences it shares with an existing one hold at least
# this share of that one's characters. On the source pages as they stood when
# the share was set, a rewrite of an original repeated 0.5 of it or more, and
# a page taken out of an original several pages share repeated under 0.3.
KB_SHARE_OF_AN_EXISTING_ORIGINAL_REFUSED = 0.5
KB_ORIGINAL_SENTENCE_END_RE = re.compile("[\n。！？；]")


def _kb_sentences_of_original_as_compared(text: str) -> set[str]:
    """The sentences of an original, each case folded and reduced to its
    letters and digits, so punctuation, spacing and list marks do not tell
    two sentences apart."""
    sentences = ("".join(character for character in sentence.casefold() if character.isalnum())
                 for sentence in KB_ORIGINAL_SENTENCE_END_RE.split(text))
    return {sentence for sentence in sentences if sentence}


def _kb_originals_held_by_pages(names: set) -> dict[str, str]:
    """{page path without .md: the original text it holds} for every kb page,
    retired ones included: the text of a source page, or what a knowledge
    page holds below its separator. A source page still in use that no page
    links back to is left out: no page rests on it."""
    originals = {}
    for full in sorted(names):
        prefix = KB_DEPRECATED_PREFIX if full.startswith(KB_DEPRECATED_PREFIX) else KB_PREFIX
        if not full.startswith(prefix) or not KB_NAME_RE.match(full[len(prefix):-3]):
            continue
        text = sb.read(full).decode("utf-8")
        above, below = _kb_above_and_below_separator(text)
        if below.strip():
            originals[full[:-3]] = below
            continue
        if not full.endswith("_source.md"):
            continue
        if prefix == KB_DEPRECATED_PREFIX or [record for record in _kb_split_links(text)[1]
                                              if record.startswith(KB_LINK_IN)]:
            originals[full[:-3]] = above.partition("\n")[2]
    return originals


def _kb_error_of_original_repeating_an_existing_one(original: str, names: set) -> str | None:
    """The error for an original whose sentences repeat at least
    KB_SHARE_OF_AN_EXISTING_ORIGINAL_REFUSED of an original a page already
    holds, naming the one it repeats the largest share of; None when it
    repeats none that far."""
    sentences = _kb_sentences_of_original_as_compared(original)
    most_repeated = None
    for page, original_held in _kb_originals_held_by_pages(names).items():
        sentences_held = _kb_sentences_of_original_as_compared(original_held)
        characters_held = sum(map(len, sentences_held))
        if not characters_held:
            continue
        sentences_repeated = sentences_held & sentences
        share = sum(map(len, sentences_repeated)) / characters_held
        if share >= KB_SHARE_OF_AN_EXISTING_ORIGINAL_REFUSED and (
                most_repeated is None or share > most_repeated[0]):
            most_repeated = (share, page, len(sentences_repeated), len(sentences_held))
    if most_repeated is None:
        return None
    share, page, count_repeated, count_held = most_repeated
    return (f"original: 這份原文重複了 {page} 的原文：那一頁原文 {count_held} 句裡有 {count_repeated} 句"
            f"原樣出現在這裡，占它字數的 {share:.0%}（一半以上不收）。既有的原文不重寫一份："
            "original 只寫新的事，那一頁原文裡的內容不寫進來，還成立的也不寫；"
            "知識頁怎麼連著新舊兩份原文，見 readme()「動作:改一頁既有的 kb 頁」第 3 步")


def _raise_when_caller_left_a_check_unanswered(kind: str, summaries: list, source: dict,
                                               original: str, reasoning: str, checks,
                                               merged_pages: list):
    """`merged_pages` are the pages the new page takes in by merge. Their
    originals stay with the new page, so they count as part of the original
    the new page rests on."""
    if _sessions()["ids"].get(DIRECTORIES_WRITING_WITHOUT_CHECKS[0]) == CALLER_SESSION_ID.get():
        return
    text_behind = original if kind == "source" else _kb_original_text_behind(source)
    original_of_merged_pages = None
    if text_behind is not None and merged_pages:
        original_of_merged_pages = "\n".join(_kb_original_text_of_knowledge_page(page)
                                             for page in merged_pages)
        text_behind = f"{text_behind}\n{original_of_merged_pages}"
    items = _kb_draft_items(kind, summaries, reasoning, text_behind, original_of_merged_pages)
    errors = _kb_draft_check_errors(items, checks)
    if errors:
        raise ValueError(
            "kb_write 拒收，什麼都沒寫：checks 要對下面每一項各填一筆 {\"id\": \"<項目>\", \"answer\": \"<答>\"}，"
            "一次填齊再送。\n" + "\n".join(f"- {e}" for e in errors))


@mcp.tool
def kb_write(name: str = "", kind: str = "", summaries: list[dict] | None = None,
             source: dict | None = None, original: str = "",
             reasoning: str = "", file: str = "", index: str = "",
             merge_target: dict | None = None, readme: str = "",
             term: str = "", text: str = "",
             checks: list[dict] | None = None, session_id: str = "") -> str:
    """Write ONE kb page or ONE glossary entry. Parameters and procedure:
    readme()."""
    _raise_when_session_is_unknown_or_owes_and_note_caller("kb_write", session_id)
    _raise_when_readme_version_is_not_current("kb_write", readme)
    if kind == KB_GLOSSARY_KIND:
        given = [label for label, value in (("name", name), ("summaries", summaries),
                                            ("source", source), ("original", original),
                                            ("reasoning", reasoning), ("file", file)) if value]
        if given:
            raise ValueError("kb_write 拒收：\n- glossary 只帶 index、term、text（與 merge_target），"
                             f"不得帶 {'、'.join(given)}")
        return _kb_check_and_register_glossary_entry(
            index, term, text, merge_target, {f["name"] for f in sb.listing()})
    if term or text:
        raise ValueError(f"kb_write 拒收：\n- term / text: 只有 {KB_GLOSSARY_KIND} 能帶")
    name = name.strip()
    original = _normalize_lf(original or "")
    reasoning = _normalize_lf(reasoning or "")
    summaries = summaries or []
    for item in summaries:
        if isinstance(item, dict):
            item["tags"] = _kb_lower_tags(item.get("tags") or [])
            item["index"] = _kb_lower_index(item.get("index"))
    source = source or {}
    names = {f["name"] for f in sb.listing()}
    file = (file or "").strip()
    index = _kb_lower_index(index or "")
    errors = _kb_check(name, kind, summaries, source, original, reasoning,
                       file, index, names,
                       isinstance(merge_target, dict) and "merge" in merge_target)
    if merge_target is not None and not errors:
        errors += _kb_merge_target_error(merge_target, name, kind, summaries, names)
    if not errors:
        errors += _kb_errors_of_tags_given_by_summary_path_or_line(summaries, names)
    if errors:
        raise ValueError("kb_write 拒收：\n" + "\n".join(f"- {e}"
                                                      for e in errors))
    merged_pages = (_kb_merge_target_pages(merge_target)[1]
                    if isinstance(merge_target, dict) and "merge" in merge_target else [])
    _raise_when_caller_left_a_check_unanswered(kind, summaries, source, original, reasoning, checks,
                                               merged_pages)
    if kind == "source":
        error_of_repeating = _kb_error_of_original_repeating_an_existing_one(original, names)
        if error_of_repeating:
            raise ValueError(f"kb_write 拒收，什麼都沒寫：\n- {error_of_repeating}")
    full = _kb_full(name)
    stamp = datetime.now().astimezone().strftime("%Y-%m-%d %H:%M%z")
    week = _kb_week_of(datetime.strptime(name[:8], "%Y%m%d"))
    week_full = f"{KB_WEEK_PREFIX}{week}.md"
    records = [f"{KB_LINK_INDEX}week/{week}"]
    if kind == "source":
        file_line = f"{KB_FILE_LINE}{file}\n" if file else ""
        sb.write(full, _kb_join_links(f"# {name}\n{file_line}\n{original.strip(chr(10))}\n",
                                      records).encode("utf-8"))
        label = file or next((line.strip() for line in original.split("\n")
                              if line.strip()), name)[:60]
        _kb_append_lines(week_full, week_full in names, f"# {week} 待審\n\n",
                         [f"- [[{KB_PREFIX}{name}]] #source → {index} — 原文：{label}"])
        _kb_link_week_from_root_index(week, names)
        _kb_append_lines(KB_LOG, KB_LOG in names, "# kb log\n\n",
                         [f"- {stamp}  write(source)  [[{KB_PREFIX}{name}]]  → {index}"
                          f"  ({_caller_label()})"])
        git_commit_async(f"kb_write {full} ({_caller_label()})")
        return f"OK {full} (source page)" + _next_step(
            f"寫連回它的知識頁，source 填 {{\"type\": \"source\", \"name\": \"{name}\"}}。")
    if source.get("type") == "source":
        records.append(f"{KB_LINK_OUT}[[{KB_PREFIX}{source['name']}]]")
        _kb_add_link_records(_kb_full(source["name"]), f"{KB_LINK_IN}[[{full[:-3]}]]")
    markers = []
    report_lines_of_merge_target = []
    old_source_owed = None
    if merge_target is not None:
        key, targets = _kb_merge_target_pages(merge_target)
        if key == "replace" and source.get("type") == "source":
            old_source_owed = _kb_old_source_left_without_pages(targets[0], source["name"], names)
        for target in targets:
            records.append(f"{KB_LINK_OUT}[[{KB_PREFIX}{target}]]")
            _kb_add_link_records(_kb_full(target), f"{KB_LINK_IN}[[{full[:-3]}]]")
            markers.append(_kb_marker_line(name, key, target,
                                           (merge_target.get("reason") or "").strip()))
            report_lines_of_merge_target.append(_kb_report_line_of_merge_target(
                key, target, (merge_target.get("reason") or "").strip()))
    sb.write(full, _kb_join_links(_kb_knowledge_page(name, kind, summaries, source,
                                                     reasoning), records).encode("utf-8"))
    rows = [f"- [[{KB_PREFIX}{name}]] #{kind} → {item['index']}"
            f"{_kb_tag_suffix(item['tags'])} — "
            f"{_lf(item['text']).strip()}" for item in summaries]
    _kb_append_lines(week_full, week_full in names, f"# {week} 待審\n\n", rows + markers)
    _kb_link_week_from_root_index(week, names)
    indexes = ", ".join(item["index"] for item in summaries)
    _kb_append_lines(KB_LOG, KB_LOG in names, "# kb log\n\n",
                     [f"- {stamp}  write({kind})  [[{KB_PREFIX}{name}]]  "
                      f"→ {indexes}" + "".join(f"  {m.strip()[2:]}" for m in markers)
                      + f"  ({_caller_label()})"])
    git_commit_async(f"kb_write {full} ({_caller_label()})")
    categories_by_tag = (_kb_categories_by_tag({f["name"] for f in sb.listing()})
                         if any(item["tags"] for item in summaries) else {})
    reply = f"OK {full}" + (" (+ merge_target)" if markers else "") + _next_step(
        "把下面這幾行原樣回報給使用者：\n" + "\n".join(
            _kb_report_lines_of_page(name, kind, summaries, categories_by_tag)
            + report_lines_of_merge_target))
    if not old_source_owed:
        return reply
    return reply + _owe_follow_up_and_get_warning(
        "retire_old_source", old_source=old_source_owed, new_page=name)


def _kb_link_week_from_root_index(week: str, names: set):
    """Every page must be reachable from the root index before review too:
    make sure kb/index exists and links this week's staging page (once)."""
    link = f"- [[{KB_WEEK_PREFIX}{week}]] 待審"
    exists = KB_ROOT_INDEX in names
    if exists and link in sb.read(KB_ROOT_INDEX).decode("utf-8").split("\n"):
        return
    _kb_append_lines(KB_ROOT_INDEX, exists, "# kb index\n\n", [link])
    names.add(KB_ROOT_INDEX)


def _kb_save_week_page_or_remove_when_empty(week_full: str, kept: list[str],
                                            names: set):
    """Write the staging page back; once nothing is left to review, delete
    the page and drop its line from the root index (kb_write recreates both
    when the next row arrives)."""
    if _kb_has_pending(kept):
        sb.write(week_full, "\n".join(kept).encode("utf-8"))
        return
    sb.delete(week_full)
    names.discard(week_full)
    link = f"- [[{week_full[:-3]}]] 待審"
    lines = sb.read(KB_ROOT_INDEX).decode("utf-8").split("\n")
    if link in lines:
        lines.remove(link)
        sb.write(KB_ROOT_INDEX, "\n".join(lines).encode("utf-8"))


def _kb_create_index_and_parents(index: str, names: set) -> list[str]:
    """Create kb/index/<index> and every missing ancestor, top down,
    registering each new page in its parent (a top-level category in the
    root kb/index). `names` is updated in place. Returns the pages created."""
    parts = index.split("/")
    created = []
    for depth in range(1, len(parts) + 1):
        part = "/".join(parts[:depth])
        full = _kb_index_full(part)
        if full in names:
            continue
        sb.write(full, f"# {part}\n\n".encode("utf-8"))
        names.add(full)
        parent = (_kb_index_full("/".join(parts[:depth - 1])) if depth > 1
                  else KB_ROOT_INDEX)
        _kb_append_lines(parent, parent in names, "# kb index\n\n",
                         [f"- [[{full[:-3]}]]"])
        names.add(parent)
        created.append(full)
    return created


def _kb_append_tags_to_index_and_ancestor_lines(index: str,
                                                tags: list) -> list[str]:
    """Routing tags by level: the line that links kb/index/<index> in its
    parent page gets the page tags; each ancestor's line (up to the root
    kb/index) gets only the NAME of the child category below it, so a
    parent row says which sub-categories exist instead of accumulating
    every leaf tag. Missing tags are appended, nothing is removed. Returns
    one report line per page changed."""
    parts = index.split("/")
    report = []
    for depth in range(len(parts), 0, -1):
        link = f"- [[{_kb_index_full('/'.join(parts[:depth]))[:-3]}]]"
        parent = (_kb_index_full("/".join(parts[:depth - 1])) if depth > 1
                  else KB_ROOT_INDEX)
        wanted = tags if depth == len(parts) else [parts[depth].lower()]
        lines = sb.read(parent).decode("utf-8").split("\n")
        hits = [i for i, line in enumerate(lines)
                if line == link or line.startswith(link + " ")]
        if len(hits) != 1:
            raise ValueError(f"{parent[:-3]} 沒有唯一的 {link} 行")
        present = set(re.findall(r" #(\S+)", lines[hits[0]]))
        missing = [t for t in wanted if t not in present]
        if not missing:
            continue
        lines[hits[0]] += _kb_tag_suffix(missing)
        sb.write(parent, "\n".join(lines).encode("utf-8"))
        report.append(f"  tags {parent[:-3]}: "
                      + " ".join(f"+#{t}" for t in missing))
    return report


KB_TAGS_ROW_RE = re.compile(
    r"^- \[\[kb/index/([^\]]+)\]\] #tags — ((?:[+-]#\S+)(?: [+-]#\S+)*)$")
KB_ROUTING_TAG_RE = re.compile(r"\A[^\s!@#$%^&*(),.?\":{}|<>\\]+\Z")


def _kb_routing_tags_error(tags) -> str | None:
    """The shape check plus what SilverBullet reads as one hashtag: no
    punctuation that ends a tag, and not digits only."""
    shape_error = _kb_tags_error(tags)
    if shape_error:
        return shape_error
    bad = [t for t in tags if not KB_ROUTING_TAG_RE.match(t) or t.isdigit()]
    if bad:
        return ("只能用中文、英文字母、數字、_、-，不可以全是數字，不可以有 . 與其它標點："
                + ", ".join(bad))
    return None


def _kb_categories(names) -> list[str]:
    return sorted(n[len(KB_INDEX_PREFIX):-3] for n in names
                  if n.startswith(KB_INDEX_PREFIX) and n.endswith(".md")
                  and not n.startswith(KB_WEEK_PREFIX) and n != KB_DEPRECATED_INDEX)


def _kb_parent_page_of_category(index: str) -> str:
    return _kb_index_full(index.rsplit("/", 1)[0]) if "/" in index else KB_ROOT_INDEX


def _kb_category_line_position(lines: list[str], index: str, parent: str) -> int:
    link = f"- [[{_kb_index_full(index)[:-3]}]]"
    hits = [i for i, line in enumerate(lines)
            if line == link or line.startswith(link + " ")]
    if len(hits) != 1:
        raise ValueError(f"{parent[:-3]} 沒有唯一的 {link} 行")
    return hits[0]


def _kb_child_category_names(index: str, categories: list[str]) -> list[str]:
    """Names of the direct child categories: the tags on a category's line
    that route into its children and are not open to change."""
    depth = index.count("/") + 1
    return [c.split("/")[-1] for c in categories
            if c.startswith(index + "/") and c.count("/") == depth]


def _kb_staged_tag_changes(names) -> list[dict]:
    """Every tag change on the staging pages, oldest first:
    {week_full, line, index, add, remove}."""
    changes = []
    for week_full in sorted(n for n in names if n.startswith(KB_WEEK_PREFIX)):
        for line in sb.read(week_full).decode("utf-8").split("\n"):
            row = KB_TAGS_ROW_RE.match(line)
            if row:
                signed = row.group(2).split(" ")
                changes.append({"week_full": week_full, "line": line, "index": row.group(1),
                                "add": [s[2:] for s in signed if s[0] == "+"],
                                "remove": [s[2:] for s in signed if s[0] == "-"]})
    return changes


KB_PAGE_ROW_WITH_TAGS_RE = re.compile(
    r"^- \[\[kb/(?!glossary/|index/)[^\]]+\]\] #\S+ → (\S+)((?: #\S+)*) — ", re.MULTILINE)


def _kb_tags_carried_by_staged_pages(names) -> dict:
    """{category: tags} from the page rows on the staging pages, oldest first.
    A category that has only such rows is in here with no index page yet."""
    carried = {}
    for week_full in sorted(n for n in names if n.startswith(KB_WEEK_PREFIX)):
        for index, tag_suffix in KB_PAGE_ROW_WITH_TAGS_RE.findall(sb.read(week_full).decode("utf-8")):
            tags = carried.setdefault(index, [])
            tags += [t for t in re.findall(r" #(\S+)", tag_suffix) if t not in tags]
    return carried


def _kb_category_tags_and_child_names(index: str, names, categories: list[str],
                                      carried: dict) -> tuple[list[str], list[str]]:
    """(tags of the category with every written page and every tag change
    counted, names of its child categories) — the same answer whether or not
    the category's index page exists yet."""
    locked = _kb_child_category_names(index, categories)
    tags = []
    if index in categories:
        parent = _kb_parent_page_of_category(index)
        lines = sb.read(parent).decode("utf-8").split("\n")
        tags = [t for t in re.findall(r" #(\S+)",
                                      lines[_kb_category_line_position(lines, index, parent)])
                if t not in locked]
    tags += [t for t in carried.get(index, []) if t not in tags and t not in locked]
    for change in _kb_staged_tag_changes(names):
        if change["index"] == index:
            tags = _kb_tags_after_change(tags, change, locked)
    return tags, locked


def _kb_tags_after_change(tags: list[str], change: dict, locked: list[str]) -> list[str]:
    kept = [t for t in tags if t not in change["remove"] or t in locked]
    return kept + [t for t in change["add"] if t not in kept]


def _kb_signed_tags(add: list, remove: list) -> str:
    return " ".join([f"-#{t}" for t in remove] + [f"+#{t}" for t in add])


@mcp.tool
def kb_tags(index: str = "", session_id: str = "") -> str:
    """List the routing #tags of a kb category and of every category below
    it. See readme()."""
    _raise_when_session_is_unknown_or_owes_and_note_caller("kb_tags", session_id)
    index = _kb_lower_index(index or "")
    names = {f["name"] for f in sb.listing()}
    categories = _kb_categories(names)
    carried = _kb_tags_carried_by_staged_pages(names)
    known = sorted({*categories, *carried})
    if index:
        index_error = _kb_index_error(index)
        if index_error:
            raise ValueError(f"kb_tags 拒收：index {index_error}")
        if index not in known:
            raise ValueError(f"kb_tags 拒收：index {KB_INDEX_PREFIX}{index} 不存在")
    wanted = [c for c in known if not index or c == index or c.startswith(index + "/")]
    rows = []
    for category in wanted:
        tags, locked = _kb_category_tags_and_child_names(category, names, categories, carried)
        rows.append(category + _kb_tag_suffix(tags)
                    + (f"　｜子分類（不能改）：{_kb_tag_suffix(locked).strip()}" if locked else ""))
    return "\n".join(["=== 分類與它現在的 tag ==="] + rows)


@mcp.tool
def kb_change_index_tags(index: str, add: list[str] | None = None,
                         remove: list[str] | None = None, readme: str = "",
                         session_id: str = "") -> str:
    """Add and remove routing #tags on one kb category. When
    and how: readme()."""
    _raise_when_session_is_unknown_or_owes_and_note_caller("kb_change_index_tags", session_id)
    _raise_when_readme_version_is_not_current("kb_change_index_tags", readme)
    index = _kb_lower_index(index)
    add = _kb_lower_tags(add or [])
    remove = _kb_lower_tags(remove or [])
    errors = []
    names = {f["name"] for f in sb.listing()}
    categories = _kb_categories(names)
    carried = _kb_tags_carried_by_staged_pages(names)
    index_error = _kb_index_error(index)
    if index_error:
        errors.append(f"index: {index_error}")
    elif index not in categories and index not in carried:
        errors.append(f"index: {KB_INDEX_PREFIX}{index} 不存在")
    add_error = _kb_routing_tags_error(add)
    if add_error:
        errors.append(f"add: {add_error}")
    remove_error = _kb_tags_error(remove)
    if remove_error:
        errors.append(f"remove: {remove_error}")
    if not errors and not add and not remove:
        errors.append("add / remove: 至少要有一個")
    if errors:
        raise ValueError("kb_change_index_tags 拒收：\n" + "\n".join(f"- {e}" for e in errors))
    tags, locked = _kb_category_tags_and_child_names(index, names, categories, carried)
    tags = locked + tags
    both = [t for t in add if t in remove]
    if both:
        errors.append(f"add / remove: 同一個 tag 不能又加又刪：{', '.join(both)}")
    locked_removed = [t for t in remove if t in locked]
    if locked_removed:
        errors.append(f"remove: 子分類的名字不能刪：{', '.join(locked_removed)}")
    absent = [t for t in remove if t not in tags]
    if absent:
        errors.append(f"remove: 這個分類沒有這些 tag：{', '.join(absent)}")
    present = [t for t in add if t in tags]
    if present:
        errors.append(f"add: 這個分類已經有這些 tag：{', '.join(present)}")
    in_path = [t for t in add if t in index.split("/")]
    if in_path:
        errors.append(f"add: 這些詞在分類路徑裡，不加：{', '.join(in_path)}")
    if errors:
        raise ValueError("kb_change_index_tags 拒收：\n" + "\n".join(f"- {e}" for e in errors))
    week = _kb_week_of(datetime.now())
    week_full = f"{KB_WEEK_PREFIX}{week}.md"
    signed = _kb_signed_tags(add, remove)
    _kb_append_lines(week_full, week_full in names, f"# {week} 待審\n\n",
                     [f"- [[{KB_INDEX_PREFIX}{index}]] #tags — {signed}"])
    _kb_link_week_from_root_index(week, names)
    stamp = datetime.now().astimezone().strftime("%Y-%m-%d %H:%M%z")
    _kb_append_lines(KB_LOG, KB_LOG in names, "# kb log\n\n",
                     [f"- {stamp}  propose(tags)  {KB_INDEX_PREFIX}{index}  {signed}"
                      f"  ({_caller_label()})"])
    git_commit_async(f"kb_change_index_tags {KB_INDEX_PREFIX}{index} ({_caller_label()})")
    return f"OK {KB_INDEX_PREFIX}{index} {signed}"


def kb_move_pending_tags(index: str) -> str:
    """Review side (internal endpoint): carry out the oldest staged tag
    change of category `index` on its line and drop it from the staging
    page. Tags to remove that are gone and tags to add that are present are
    skipped."""
    index = _kb_lower_index(index)
    names = {f["name"] for f in sb.listing()}
    change = next((c for c in _kb_staged_tag_changes(names) if c["index"] == index), None)
    if not change:
        raise ValueError(f"kb_move_pending_tags 拒收：\n- {index} 沒有待審的 tag 改動")
    categories = _kb_categories(names)
    if index not in categories:
        raise ValueError(f"kb_move_pending_tags 拒收：\n- {KB_INDEX_PREFIX}{index} 不存在；"
                         "請使用者改待審頁上的那一行")
    parent = _kb_parent_page_of_category(index)
    lines = sb.read(parent).decode("utf-8").split("\n")
    position = _kb_category_line_position(lines, index, parent)
    tags = re.findall(r" #(\S+)", lines[position])
    changed = _kb_tags_after_change(tags, change, _kb_child_category_names(index, categories))
    removed = [t for t in tags if t not in changed]
    added = [t for t in changed if t not in tags]
    if removed or added:
        lines[position] = f"- [[{_kb_index_full(index)[:-3]}]]" + _kb_tag_suffix(changed)
        sb.write(parent, "\n".join(lines).encode("utf-8"))
    kept = sb.read(change["week_full"]).decode("utf-8").split("\n")
    kept.remove(change["line"])
    _kb_save_week_page_or_remove_when_empty(change["week_full"], kept, names)
    signed = _kb_signed_tags(added, removed) or "(沒有變動)"
    stamp = datetime.now().astimezone().strftime("%Y-%m-%d %H:%M%z")
    _kb_append_lines(KB_LOG, KB_LOG in names, "# kb log\n\n",
                     [f"- {stamp}  tags  {KB_INDEX_PREFIX}{index}  {signed}"])
    git_commit_async(f"kb_move_pending_tags {KB_INDEX_PREFIX}{index} (main)")
    return f"OK {KB_INDEX_PREFIX}{index}\n  tags {parent[:-3]}: {signed}"


def kb_create_index(index: str) -> str:
    """Review side (internal endpoint): create a category and any missing
    parents."""
    index = _kb_lower_index(index)
    index_error = _kb_index_error(index)
    if index_error:
        raise ValueError(f"kb_create_index 拒收：index {index_error}")
    names = {f["name"] for f in sb.listing()}
    if _kb_index_full(index) in names:
        raise ValueError(f"kb_create_index 拒收：{KB_INDEX_PREFIX}{index} 已存在")
    created = _kb_create_index_and_parents(index, names)
    stamp = datetime.now().astimezone().strftime("%Y-%m-%d %H:%M%z")
    _kb_append_lines(KB_LOG, KB_LOG in names, "# kb log\n\n",
                     [f"- {stamp}  create  {', '.join(c[:-3] for c in created)}"])
    git_commit_async(f"kb_create_index {KB_INDEX_PREFIX}{index} (main)")
    return "OK created:\n" + "\n".join(f"  {c[:-3]}" for c in created)


def kb_move_pending_to_index(name: str,
                             final_index_by_proposed: dict | None = None
                             ) -> str:
    """Review side (internal endpoint): move one page's staging rows into
    their categories and carry out the change it registered (replace /
    deprecate / merge), or the standalone retirement registered against it."""
    name = _kb_bare_name(name, "kb_move_pending_to_index")
    final_index_by_proposed = {proposed: _kb_lower_index(final) for proposed, final
                               in (final_index_by_proposed or {}).items()}
    errors = []
    names = {f["name"] for f in sb.listing()}
    full = _kb_full(name)
    if full not in names:
        raise ValueError(f"kb_move_pending_to_index 拒收：\n- name: {KB_PREFIX}{name} 不存在")
    week = _kb_week_of(datetime.strptime(name[:8], "%Y%m%d"))
    week_full = f"{KB_WEEK_PREFIX}{week}.md"
    week_text = sb.read(week_full).decode("utf-8") if week_full in names else ""
    line_re = re.compile(rf"^- \[\[{re.escape(KB_PREFIX + name)}\]\] "
                         rf"(#\S+) → (\S+)((?: #\S+)*) — (.*)$", re.MULTILINE)
    pending = line_re.findall(week_text)
    retirement = _kb_find_deprecate_marker(name, names)
    if not pending and not retirement:
        raise ValueError(f"kb_move_pending_to_index 拒收：\n- "
                         f"{KB_PREFIX}{name} 沒有待審行,也沒有作廢標記")
    marker_re = _kb_marker_re(name)
    markers = list(marker_re.finditer(week_text)) if pending else []
    for marker in markers:
        if _kb_full(marker.group(2)) not in names:
            errors.append(f"merge_target: {KB_PREFIX}{marker.group(2)} 已不存在"
                          "（先前已被廢止或合併），這頁的修改建議無法執行；"
                          "請使用者決定後改待審頁上的 ⇒ 行")
    proposed_all = [p for _, p, _, _ in pending]
    for proposed, final in final_index_by_proposed.items():
        if proposed not in proposed_all:
            errors.append(f"final_index_by_proposed: 提議分類 {proposed} "
                          "不在待審行裡")
        index_error = _kb_index_error(final)
        if index_error:
            errors.append(f"final_index_by_proposed[{proposed}]: {index_error}")
    targets = [final_index_by_proposed.get(p, p) for p in proposed_all]
    if len(set(targets)) != len(targets):
        errors.append("final_index_by_proposed: 最終分類重複")
    if errors:
        raise ValueError("kb_move_pending_to_index 拒收：\n"
                         + "\n".join(f"- {e}" for e in errors))
    created = []
    report = []
    stamp = datetime.now().astimezone().strftime("%Y-%m-%d %H:%M%z")
    if pending:
        # source pages carry no 總結 heading, so only knowledge-type rows retitle
        retitled = [(row[1], t) for row, t in zip(pending, targets)
                    if row[1] != t and row[0] != "#source"]
        if retitled:
            page_text = sb.read(full).decode("utf-8")
            for proposed, target in retitled:
                heading = f"{KB_SUMMARY_HEADING}{proposed}\n"
                if page_text.count(heading) != 1:
                    raise ValueError(f"kb_move_pending_to_index 拒收：\n- "
                                     f"{KB_PREFIX}{name} 沒有唯一的 "
                                     f"{heading.strip()} 標題")
                page_text = page_text.replace(
                    heading, f"{KB_SUMMARY_HEADING}{target}\n")
            sb.write(full, page_text.encode("utf-8"))
        for (kind_tag, proposed, tag_suffix, summary), target \
                in zip(pending, targets):
            created += _kb_create_index_and_parents(target, names)
            _kb_append_lines(_kb_index_full(target), True, "",
                             [f"- [[{KB_PREFIX}{name}]] {kind_tag} — {summary}"])
            report.append(f"  moved: {proposed} → {target}"
                          if target != proposed else f"  moved: {target}")
            tags = _kb_lower_tags([t[1:] for t in tag_suffix.split()])
            if tags:
                report += _kb_append_tags_to_index_and_ancestor_lines(target,
                                                                      tags)
        kept = [line for line in week_text.split("\n")
                if not line_re.fullmatch(line) and not marker_re.fullmatch(line)]
        _kb_save_week_page_or_remove_when_empty(week_full, kept, names)
        _kb_remove_link_records(full, lambda r: r == f"{KB_LINK_INDEX}week/{week}")
        _kb_add_link_records(full, *[f"{KB_LINK_INDEX}{t}" for t in targets])
        _kb_append_lines(KB_LOG, KB_LOG in names, "# kb log\n\n",
                         [f"- {stamp}  move  [[{KB_PREFIX}{name}]]  → "
                          f"{', '.join(targets)}"])
        for marker in markers:
            key, change_target, reason = marker.group(1), marker.group(2), marker.group(3) or ""
            if key == "merge":
                report += _kb_merge(change_target, name, names)
            else:
                report += _kb_retire(change_target, "replaced" if key == "replace" else "deprecated",
                                     reason, name if key == "replace" else None, names)
            _kb_append_lines(KB_LOG, True, "",
                             [f"- {stamp}  {key}  [[{KB_PREFIX}{change_target}]]  by [[{KB_PREFIX}{name}]]"
                              + (f"  — {reason}" if reason else "")])
        report.append(f"  week: {week_full[:-3]} (-{len(pending)} lines)")
    if retirement:
        marker_week_full, found = retirement
        reason = found.group(1)
        report += _kb_retire(name, "deprecated", reason, None, names)
        lines = sb.read(marker_week_full).decode("utf-8").split("\n")
        kept = [line for line in lines if not _kb_deprecate_marker_re(name).fullmatch(line)]
        _kb_save_week_page_or_remove_when_empty(marker_week_full, kept, names)
        _kb_append_lines(KB_LOG, KB_LOG in names, "# kb log\n\n",
                         [f"- {stamp}  deprecate  [[{KB_PREFIX}{name}]]  — {reason}"])
    git_commit_async(f"kb_move_pending_to_index {full} (main)")
    if created:
        report.append("  created: " + ", ".join(c[:-3] for c in created))
    return "\n".join([f"OK {full}"] + report)


@mcp.tool
def kb_deprecate(name: str, reason: str, readme: str = "", index: str = "",
                 session_id: str = "") -> str:
    """Retire one existing kb page, or one glossary entry. Parameters and
    procedure: readme()."""
    _raise_when_session_is_unknown_or_owes_and_note_caller("kb_deprecate", session_id)
    _raise_when_readme_version_is_not_current("kb_deprecate", readme)
    if index:
        return _kb_check_and_register_glossary_retirement(
            name, index, reason, {f["name"] for f in sb.listing()})
    name = _kb_bare_name(name, "kb_deprecate")
    reason = (reason or "").strip()
    names = {f["name"] for f in sb.listing()}
    errors = []
    owed = next((entry for entry in _follow_ups_owed("retire_old_source")
                 if entry["old_source"] == name), None)
    if _kb_full(name) not in names:
        errors.append(f"name: {KB_PREFIX}{name} 不存在（或已廢止）")
    elif not _kb_page_kind(sb.read(_kb_full(name)).decode("utf-8")):
        if not owed:
            errors.append(f"name: {KB_PREFIX}{name} 是 source 頁，不能廢止")
        elif reason != owed["new_page"]:
            errors.append(f"reason: 作廢 source 頁時填取代它的新頁 {owed['new_page']}")
        else:
            reason = f"由 {KB_PREFIX}{owed['new_page']} 取代"
    if not reason:
        errors.append("reason: 必填")
    change = _kb_changes_registered_against_pages(names).get(name)
    if change:
        errors.append(f"name: {_kb_gone_note(name, *change)}")
    if errors:
        raise ValueError("kb_deprecate 拒收：\n" + "\n".join(f"- {e}" for e in errors))
    week = _kb_week_of(datetime.now().astimezone())
    week_full = f"{KB_WEEK_PREFIX}{week}.md"
    _kb_append_lines(week_full, week_full in names, f"# {week} 待審\n\n",
                     [_kb_deprecate_marker_line(name, reason)])
    _kb_link_week_from_root_index(week, names)
    stamp = datetime.now().astimezone().strftime("%Y-%m-%d %H:%M%z")
    _kb_append_lines(KB_LOG, KB_LOG in names, "# kb log\n\n",
                     [f"- {stamp}  deprecate-proposed  [[{KB_PREFIX}{name}]]  — {reason}"
                      f"  ({_caller_label()})"])
    git_commit_async(f"kb_deprecate {_kb_full(name)} ({_caller_label()})")
    if owed:
        _clear_follow_ups("retire_old_source", lambda entry: entry == owed)
    return f"OK {KB_PREFIX}{name}"


def kb_register_backlink(name: str, from_page: str) -> str:
    """Record on kb/<name> that the SilverBullet page `from_page` (path
    without .md, e.g. "index") links to it, so later changes to the page can
    update that link."""
    name = _kb_bare_name(name, "kb_register_backlink")
    from_page = (from_page or "").strip()
    if not from_page or from_page.endswith(".md"):
        raise ValueError("kb_register_backlink 拒收：from_page 須為頁名（不含 .md）")
    full = _kb_full(name)
    if _page_text_or_none(full) is None:
        raise ValueError(f"kb_register_backlink 拒收：{KB_PREFIX}{name} 不存在")
    _kb_add_link_records(full, f"{KB_LINK_IN}[[{from_page}]]")
    return f"OK {KB_PREFIX}{name} ← [[{from_page}]]"


# ---- glossary (詞意查表) ----
# One term → meaning table per category, stored as kb/glossary/<category>.
# The unit is the entry, not the page. A new entry is a row on the staging
# page and reaches the table when the row is moved; a change to an existing
# entry (replace / merge / deprecate) rides the row as a marker line, or
# stands alone for a retirement with no new entry. Callers are served the
# table as it will be once every registered row and marker is carried out.
KB_GLOSSARY_PREFIX = "kb/glossary/"
KB_GLOSSARY_KIND = "glossary"
KB_GLOSSARY_ALIAS_JOIN = "、"
KB_GLOSSARY_TERM_FORBIDDEN = ("\n", " — ", "〔", "〕", "（同：", KB_GLOSSARY_ALIAS_JOIN)
KB_GLOSSARY_INDEX_ROW_NOTE = "#glossary — 詞意查表"
KB_GLOSSARY_ENTRY_RE = re.compile(r"^- (.+?)(?:（同：(.+?)）)? — (.*)$")
KB_GLOSSARY_ROW_RE = re.compile(
    r"^- \[\[kb/glossary/[^\]]+\]\] #glossary → (\S+) 〔(.+?)〕 — (.*)$")
KB_GLOSSARY_ATTACHED_MARKER_RE = re.compile(
    r"^  ⇒ 〔(.+?)〕 (replace|merge|deprecate) 〔(.+?)〕(?: — (.*))?$")
KB_GLOSSARY_STANDALONE_MARKER_RE = re.compile(r"^  ⇒ deprecate 〔(.+?)〕 @ (\S+) — (.*)$")


def _kb_glossary_full(index: str) -> str:
    return f"{KB_GLOSSARY_PREFIX}{index}.md"


def _kb_glossary_entries(index: str) -> list[dict]:
    """The stored table of a category, in page order: {term, aliases, text}."""
    entries = []
    for line in (_page_text_or_none(_kb_glossary_full(index)) or "").split("\n"):
        entry = KB_GLOSSARY_ENTRY_RE.match(line)
        if entry:
            aliases = entry.group(2).split(KB_GLOSSARY_ALIAS_JOIN) if entry.group(2) else []
            entries.append({"term": entry.group(1), "aliases": aliases, "text": entry.group(3)})
    return entries


def _kb_glossary_entry_line(entry: dict) -> str:
    aliases = (f"（同：{KB_GLOSSARY_ALIAS_JOIN.join(entry['aliases'])}）"
               if entry["aliases"] else "")
    return f"- {entry['term']}{aliases} — {entry['text']}"


def _kb_glossary_position(entries: list[dict], term: str) -> int | None:
    """Where the term (or an alias of it) sits in the table; case is ignored."""
    wanted = term.casefold()
    for position, entry in enumerate(entries):
        if wanted in [n.casefold() for n in (entry["term"], *entry["aliases"])]:
            return position
    return None


def _kb_glossary_staged_changes(names: set) -> list[dict]:
    """Every glossary row and marker on the staging pages, oldest first:
    {week_full, lines, index, term, text, key, target, reason}. `term` is
    None for a standalone retirement; `key` is None for a plain new entry."""
    changes = []
    for week_full in sorted(n for n in names if n.startswith(KB_WEEK_PREFIX)):
        for line in sb.read(week_full).decode("utf-8").split("\n"):
            row = KB_GLOSSARY_ROW_RE.match(line)
            if row:
                changes.append({"week_full": week_full, "lines": [line], "index": row.group(1),
                                "term": row.group(2), "text": row.group(3),
                                "key": None, "target": None, "reason": ""})
                continue
            attached = KB_GLOSSARY_ATTACHED_MARKER_RE.match(line)
            if attached:
                last = changes[-1] if changes else None
                if last and last["week_full"] == week_full and not last["key"] \
                        and last["term"] == attached.group(1):
                    last.update(key=attached.group(2), target=attached.group(3),
                                reason=attached.group(4) or "")
                    last["lines"].append(line)
                continue
            standalone = KB_GLOSSARY_STANDALONE_MARKER_RE.match(line)
            if standalone:
                changes.append({"week_full": week_full, "lines": [line],
                                "index": standalone.group(2), "term": None, "text": "",
                                "key": "deprecate", "target": standalone.group(1),
                                "reason": standalone.group(3)})
    return changes


def _kb_glossary_apply_change_or_explain_refusal(entries: list[dict],
                                                 change: dict) -> str | None:
    """Carry the change out on `entries` in place and return None; when the
    change does not fit the table, leave it untouched and return why."""
    term, key, target = change["term"], change["key"], change["target"]
    target_at = _kb_glossary_position(entries, target) if key else None
    if key and target_at is None:
        return f"〔{target}〕 不在這個分類的 glossary 裡（或已作廢、已併入別的詞）"
    if not term:
        del entries[target_at]
        return None
    term_at = _kb_glossary_position(entries, term)
    if not key:
        if term_at is not None:
            return f"〔{term}〕 已存在；要改它就帶 merge_target 指向它"
        entries.append({"term": term, "aliases": [], "text": change["text"]})
        return None
    if term_at is not None and term_at != target_at:
        if key != "merge":
            return f"〔{term}〕 已是這個分類裡另一條的詞或別名"
        absorbed = [n for entry in (entries[term_at], entries[target_at])
                    for n in (entry["term"], *entry["aliases"]) if n.casefold() != term.casefold()]
        entries[term_at] = {"term": term, "aliases": absorbed, "text": change["text"]}
        del entries[target_at]
        return None
    old = entries[target_at]
    if key == "replace":
        kept = [a for a in old["aliases"] if a.casefold() != term.casefold()]
        entries[target_at] = {"term": term, "aliases": kept, "text": change["text"]}
        return None
    if term.casefold() == old["term"].casefold():
        return f"{key} 不能指向自己；改同一個詞的詞意用 replace"
    if key == "merge":
        absorbed = [n for n in (old["term"], *old["aliases"]) if n.casefold() != term.casefold()]
        entries[target_at] = {"term": term, "aliases": absorbed, "text": change["text"]}
        return None
    if term_at is not None:
        return f"〔{term}〕 是 〔{old['term']}〕 的別名；要把它變成主要的詞用 merge"
    del entries[target_at]
    entries.append({"term": term, "aliases": [], "text": change["text"]})
    return None


def _kb_glossary_entries_with_staged_changes(index: str, staged: list[dict]) -> list[dict]:
    """The category's table as callers see it: stored entries with every
    registered change for that category applied in order."""
    entries = _kb_glossary_entries(index)
    for change in staged:
        if change["index"] == index:
            _kb_glossary_apply_change_or_explain_refusal(entries, change)
    return entries


def _kb_glossary_term_error(term) -> str | None:
    if not isinstance(term, str) or not term.strip():
        return "必填"
    bad = [repr(piece) for piece in KB_GLOSSARY_TERM_FORBIDDEN if piece in term.strip()]
    return f"不得含 {' '.join(bad)}" if bad else None


def _kb_check_and_register_glossary_entry(index: str, term: str, text: str,
                                          merge_target: dict | None, names: set) -> str:
    """kb_write(kind=glossary): validate one entry (and the change it makes
    to an existing one), then register it on this week's staging page."""
    index = _kb_lower_index(index)
    term = term.strip() if isinstance(term, str) else term
    text = _lf(text).strip() if isinstance(text, str) else text
    errors = []
    index_error = _kb_index_error(index)
    if index_error:
        errors.append(f"index: glossary 必填，這個詞屬於哪個分類；{index_error}")
    term_error = _kb_glossary_term_error(term)
    if term_error:
        errors.append(f"term: {term_error}")
    if not isinstance(text, str) or not text or "\n" in text:
        errors.append("text: 須為非空單行")
    change = {"index": index, "term": term, "text": text, "key": None, "target": None,
              "reason": ""}
    if merge_target is not None:
        keys = ([k for k in KB_MERGE_TARGET_KEYS if k in merge_target]
                if isinstance(merge_target, dict) else [])
        if len(keys) != 1 or [k for k in merge_target
                              if k not in KB_MERGE_TARGET_KEYS + ("reason",)]:
            errors.append("merge_target: 須為物件，只能有 replace / deprecate / merge 其中一個鍵（可加 reason）")
        else:
            reason = merge_target.get("reason")
            reason = reason.strip() if isinstance(reason, str) else ""
            target = merge_target[keys[0]]
            if keys[0] == "merge" and merge_target.get("reason"):
                errors.append("merge_target.reason: merge 不帶原因")
            if keys[0] != "merge" and not reason:
                errors.append(f"merge_target.reason: {keys[0]} 必填原因")
            target_error = _kb_glossary_term_error(target)
            if target_error:
                errors.append(f"merge_target.{keys[0]}: 須為同一分類裡既有的詞；{target_error}")
            else:
                change.update(key=keys[0], target=target.strip(), reason=reason)
    if not errors:
        entries = _kb_glossary_entries_with_staged_changes(
            index, _kb_glossary_staged_changes(names))
        refusal = _kb_glossary_apply_change_or_explain_refusal(entries, change)
        if refusal:
            errors.append(("merge_target: " if change["key"] else "term: ") + refusal)
    if errors:
        raise ValueError("kb_write 拒收：\n" + "\n".join(f"- {e}" for e in errors))
    rows = [f"- [[{_kb_glossary_full(index)[:-3]}]] #{KB_GLOSSARY_KIND} → {index} "
            f"〔{term}〕 — {text}"]
    if change["key"]:
        marker = f"  ⇒ 〔{term}〕 {change['key']} 〔{change['target']}〕"
        rows.append(f"{marker} — {change['reason']}" if change["reason"] else marker)
    now = datetime.now().astimezone()
    week = _kb_week_of(now)
    week_full = f"{KB_WEEK_PREFIX}{week}.md"
    _kb_append_lines(week_full, week_full in names, f"# {week} 待審\n\n", rows)
    _kb_link_week_from_root_index(week, names)
    _kb_append_lines(KB_LOG, KB_LOG in names, "# kb log\n\n",
                     [f"- {now.strftime('%Y-%m-%d %H:%M%z')}  write({KB_GLOSSARY_KIND})  "
                      f"{index} 〔{term}〕" + (f"  {rows[1].strip()[2:]}" if change["key"] else "")
                      + f"  ({_caller_label()})"])
    git_commit_async(f"kb_write {_kb_glossary_full(index)} ({_caller_label()})")
    return (f"OK {_kb_glossary_full(index)[:-3]} 〔{term}〕"
            + (" (+ merge_target)" if change["key"] else ""))


def _kb_check_and_register_glossary_retirement(term: str, index: str, reason: str,
                                               names: set) -> str:
    """kb_deprecate(index=…): validate, then register the retirement of one
    glossary entry on this week's staging page."""
    index = _kb_lower_index(index)
    term = (term or "").strip()
    reason = (reason or "").strip()
    errors = []
    index_error = _kb_index_error(index)
    if index_error:
        errors.append(f"index: {index_error}")
    term_error = _kb_glossary_term_error(term)
    if term_error:
        errors.append(f"name: 帶 index 時 name 是要作廢的詞；{term_error}")
    if not reason:
        errors.append("reason: 必填")
    change = {"index": index, "term": None, "text": "", "key": "deprecate", "target": term,
              "reason": reason}
    if not errors:
        entries = _kb_glossary_entries_with_staged_changes(
            index, _kb_glossary_staged_changes(names))
        refusal = _kb_glossary_apply_change_or_explain_refusal(entries, change)
        if refusal:
            errors.append(f"name: {refusal}")
    if errors:
        raise ValueError("kb_deprecate 拒收：\n" + "\n".join(f"- {e}" for e in errors))
    now = datetime.now().astimezone()
    week = _kb_week_of(now)
    week_full = f"{KB_WEEK_PREFIX}{week}.md"
    _kb_append_lines(week_full, week_full in names, f"# {week} 待審\n\n",
                     [f"  ⇒ deprecate 〔{term}〕 @ {index} — {reason}"])
    _kb_link_week_from_root_index(week, names)
    _kb_append_lines(KB_LOG, KB_LOG in names, "# kb log\n\n",
                     [f"- {now.strftime('%Y-%m-%d %H:%M%z')}  deprecate-proposed({KB_GLOSSARY_KIND})  "
                      f"{index} 〔{term}〕  — {reason}  ({_caller_label()})"])
    git_commit_async(f"kb_deprecate {_kb_glossary_full(index)} ({_caller_label()})")
    return f"OK {_kb_glossary_full(index)[:-3]} 〔{term}〕"


def kb_move_pending_glossary(index: str, term: str, final_index: str = "") -> str:
    """Review side (internal endpoint): carry out the oldest staging row or
    standalone retirement for `term` in category `index`, writing the table
    of `final_index` (default: the same category), and drop it from the
    staging page."""
    index = _kb_lower_index(index)
    final_index = _kb_lower_index(final_index or "") or index
    term = (term or "").strip()
    index_error = _kb_index_error(final_index)
    if index_error:
        raise ValueError(f"kb_move_pending_glossary 拒收：\n- final_index: {index_error}")
    names = {f["name"] for f in sb.listing()}
    change = next((c for c in _kb_glossary_staged_changes(names)
                   if c["index"] == index
                   and (c["term"] or c["target"]).casefold() == term.casefold()), None)
    if not change:
        raise ValueError(f"kb_move_pending_glossary 拒收：\n- {index} 〔{term}〕 沒有待審行,也沒有作廢標記")
    entries = _kb_glossary_entries(final_index)
    target_at = _kb_glossary_position(entries, change["target"]) if change["key"] else None
    old_line = _kb_glossary_entry_line(entries[target_at]) if target_at is not None else ""
    refusal = _kb_glossary_apply_change_or_explain_refusal(entries, change)
    if refusal:
        raise ValueError(f"kb_move_pending_glossary 拒收：\n- {final_index}: {refusal}"
                         "；它前面若還有同一個詞的待審行就先搬那一行,否則請使用者改待審頁")
    glossary_full = _kb_glossary_full(final_index)
    index_row = f"- [[{glossary_full[:-3]}]] {KB_GLOSSARY_INDEX_ROW_NOTE}"
    created = []
    if entries:
        created = _kb_create_index_and_parents(final_index, names)
        sb.write(glossary_full, ("\n".join([f"# glossary｜{final_index}", ""]
                                           + [_kb_glossary_entry_line(e) for e in entries])
                                 + "\n").encode("utf-8"))
        if index_row not in sb.read(_kb_index_full(final_index)).decode("utf-8").split("\n"):
            _kb_append_lines(_kb_index_full(final_index), True, "", [index_row])
    else:
        sb.delete(glossary_full)
        index_lines = sb.read(_kb_index_full(final_index)).decode("utf-8").split("\n")
        if index_row in index_lines:
            index_lines.remove(index_row)
            sb.write(_kb_index_full(final_index), "\n".join(index_lines).encode("utf-8"))
    kept = sb.read(change["week_full"]).decode("utf-8").split("\n")
    for line in change["lines"]:
        kept.remove(line)
    _kb_save_week_page_or_remove_when_empty(change["week_full"], kept, names)
    shown = change["term"] or change["target"]
    action = change["key"] or "add"
    stamp = datetime.now().astimezone().strftime("%Y-%m-%d %H:%M%z")
    _kb_append_lines(KB_LOG, KB_LOG in names, "# kb log\n\n",
                     [f"- {stamp}  {action}({KB_GLOSSARY_KIND})  {final_index} 〔{shown}〕"
                      + (f"  舊：{old_line[2:]}" if old_line else "")
                      + (f"  — {change['reason']}" if change["reason"] else "")])
    git_commit_async(f"kb_move_pending_glossary {glossary_full} (main)")
    report = [f"OK {glossary_full[:-3]} 〔{shown}〕",
              f"  {action}: {index} → {final_index}" if final_index != index else f"  {action}: {index}",
              f"  entries: {len(entries)}"]
    if created:
        report.append("  created: " + ", ".join(c[:-3] for c in created))
    return "\n".join(report)


@mcp.tool
def kb_glossary(index: str, session_id: str = "") -> str:
    """Read the glossary (term → meaning table) of one kb category. See
    readme()."""
    _raise_when_session_is_unknown_or_owes_and_note_caller("kb_glossary", session_id)
    index = _kb_lower_index(index)
    index_error = _kb_index_error(index)
    if index_error:
        raise ValueError(f"kb_glossary 拒收：index {index_error}")
    names = {f["name"] for f in sb.listing()}
    entries = _kb_glossary_entries_with_staged_changes(index, _kb_glossary_staged_changes(names))
    if not entries:
        return f"(分類 {index} 沒有 glossary)"
    return "\n".join([f"# glossary｜{index}"] + [_kb_glossary_entry_line(e) for e in entries])


def _kb_above_and_below_separator(text: str) -> tuple[str, str]:
    """Page text above and below the separator (link records stripped); a
    page without a separator (a source page) is all 'above'."""
    body, _ = _kb_split_links(text)
    above, _, below = body.partition(f"\n{KB_SEPARATOR}\n")
    return above, below


def _kb_split(name: str, tool: str) -> tuple[str, str]:
    """What a caller may read of the page: (above, below) the separator. A
    page that was retired — or has a retirement / replacement / merge
    registered against it — is refused with one and the same wording. A page
    with a merge of its own registered gets the other page's original
    appended, as it will be stored once the merge is carried out."""
    name = _kb_bare_name(name, tool)
    text = _page_text_or_none(_kb_full(name))
    if text is None:
        retired = _page_text_or_none(f"{KB_DEPRECATED_PREFIX}{name}.md")
        if retired is None:
            raise ValueError(f"{tool} 拒收：{KB_PREFIX}{name} 不存在")
        head = {line.split("：", 1)[0]: line.split("：", 1)[1]
                for line in retired.split("\n")[1:6] if "：" in line}
        new_name = head.get(KB_REPLACED_BY_LINE[:-1], "").strip("[]")[len(KB_PREFIX):]
        raise ValueError(f"{tool} 拒收：" + _kb_gone_note(
            name, "replace" if new_name else "deprecate", new_name or None,
            head.get(KB_REASON_LINE[:-1], "")))
    names = {f["name"] for f in sb.listing()}
    change = _kb_changes_registered_against_pages(names).get(name)
    if change:
        raise ValueError(f"{tool} 拒收：" + _kb_gone_note(name, *change))
    above, below = _kb_above_and_below_separator(text)
    absorbed = []
    for week_full in sorted(n for n in names if n.startswith(KB_WEEK_PREFIX)):
        for own in _kb_marker_re(name).finditer(sb.read(week_full).decode("utf-8")):
            if own.group(1) == "merge":
                absorbed.append((own.group(2), _kb_above_and_below_separator(
                    _page_text_or_none(_kb_full(own.group(2))) or "")[1]))
    if absorbed:
        below = _kb_originals_under_headings([(name, below)] + absorbed)
    return above, below


@mcp.tool
def kb_read(name: str, session_id: str = "") -> str:
    """Read a kb page's summaries. See readme()."""
    _raise_when_session_is_unknown_or_owes_and_note_caller("kb_read", session_id)
    above, _ = _kb_split(name, "kb_read")
    return above


@mcp.tool
def kb_read_original(name: str, session_id: str = "") -> str:
    """Read a kb page's original material. See readme()."""
    _raise_when_session_is_unknown_or_owes_and_note_caller("kb_read_original", session_id)
    above, below = _kb_split(name, "kb_read_original")
    name = name.strip()
    page_hash = _kb_hash_of_page_as_read(sb.read(_kb_full(name)).decode("utf-8"))
    _change_sessions_and_save(lambda state: state["originals_read"].setdefault(
        CALLER_SESSION_ID.get(), {}).update({name: page_hash}))
    original = below or above
    lines_of_its_own = [line for line in original.split("\n")
                        if line.strip() and not line.startswith(KB_ORIGINAL_HEADING)
                        and not KB_ORIGINAL_ELSEWHERE_RE.match(line.strip())]
    source_pages = KB_ORIGINAL_ON_SOURCE_PAGE_LINE_RE.findall(original)
    if not lines_of_its_own and not source_pages:
        return original
    reply = original if not source_pages else original.rstrip("\n") + _next_step(
        "原文在" + ("那一頁，讀它：" if len(source_pages) == 1 else "這幾頁，每一頁都讀：")
        + "、".join(f"kb_read_original(name=\"{page}\")" for page in source_pages) + "。")
    if not lines_of_its_own:
        return reply
    return reply + _owe_follow_up_and_get_warning("report_original", page=name)


@mcp.tool
def kb_search(text: str, session_id: str = "") -> str:
    """Find the kb pages a piece of text appears in. See readme()."""
    _raise_when_session_is_unknown_or_owes_and_note_caller("kb_search", session_id)
    wanted = _normalize_lf(text or "").strip().casefold()
    if not wanted or "\n" in wanted:
        raise ValueError("kb_search 拒收：text 須為非空單行")
    names = {f["name"] for f in sb.listing()}
    gone = _kb_changes_registered_against_pages(names)
    found = []
    for full in sorted(names):
        name = full[len(KB_PREFIX):-3]
        if not full.startswith(KB_PREFIX) or not KB_NAME_RE.match(name) or name in gone:
            continue
        above, below = _kb_above_and_below_separator(sb.read(full).decode("utf-8"))
        part = "總結" if _kb_page_kind(above) else "原文"
        hits = [f"  {part}｜{line.strip()}" for line in above.split("\n")[1:]
                if wanted in line.casefold()]
        hits += [f"  原文｜{line.strip()}" for line in below.split("\n")
                 if wanted in line.casefold()]
        if hits:
            found += [f"{KB_PREFIX}{name}"] + hits
    return "\n".join(found) or "(沒有頁出現這段字)"


# Whether a lookup found something is read off what the caller did: a
# category page and nothing after it means nothing there was wanted; a
# summary without its original means the page was not used; only an original
# that was read leaves the question open, so that is what the caller owes a
# report for. An "original" that is just the line pointing at the source page
# does not count as read.
KB_REPORT_RESULTS = ("used", "not_used")
# group 1 is the source page's name when the line points at one in kb/
KB_ORIGINAL_ELSEWHERE_RE = re.compile(r"\A(?:原文：\[\[kb/([^\]]+)\]\]|來源：\[\[[^\]]+\]\])\Z")


@mcp.tool
def kb_report(result: str, topic: str, used: list[dict] | None = None,
              session_id: str = "") -> str:
    """Report whether the originals just read were used. When and how:
    readme()."""
    _raise_when_session_is_unknown_or_owes_and_note_caller("kb_report", session_id)
    used = used or []
    errors = []
    if result not in KB_REPORT_RESULTS:
        errors.append(f"result: 須為 {' / '.join(KB_REPORT_RESULTS)}")
    if not isinstance(topic, str) or not topic.strip() or "\n" in topic.strip():
        errors.append("topic: 須為非空單行，寫這次在找什麼")
    if result == "used" and not used:
        errors.append("used: result 是 used 時必填，列出用到的每一行")
    if result != "used" and used:
        errors.append(f"used: 只有 result 是 used 時帶，{result} 不得帶")
    for position, item in enumerate(used):
        if not isinstance(item, dict) or not all(
                isinstance(item.get(key), str) and item[key].strip() for key in ("name", "line")):
            errors.append(f"used[{position}]: 須為 {{\"name\", \"line\"}}，兩個都是非空字串")
    if errors:
        raise ValueError("kb_report 拒收：\n" + "\n".join(f"- {e}" for e in errors))
    _clear_follow_ups("report_original")
    return "OK kb_report"


@mcp.tool
def kb_index(session_id: str = "") -> str:
    """The kb entry point: root index, existing categories, every glossary
    table, recently added pages. See readme()."""
    _raise_when_session_is_unknown_or_owes_and_note_caller("kb_index", session_id)
    all_names = [f["name"] for f in sb.listing()]
    names = sorted(n for n in all_names
                   if n.startswith(KB_INDEX_PREFIX) and n.endswith(".md"))
    categories = [n[len(KB_INDEX_PREFIX):-3] for n in names
                  if not n.startswith(KB_WEEK_PREFIX) and n != KB_DEPRECATED_INDEX]
    gone = _kb_changes_registered_against_pages(set(names))
    recent = []
    for n in names:
        if not n.startswith(KB_WEEK_PREFIX):
            continue
        for line in (_page_text_or_none(n) or "").split("\n"):
            row = re.match(r"- \[\[kb/([^\]]+)\]\] ", line)
            if row and row.group(1) not in gone and not KB_GLOSSARY_ROW_RE.match(line) \
                    and not KB_TAGS_ROW_RE.match(line):
                recent.append(line)
    staged = _kb_glossary_staged_changes(set(names))
    glossary_tables = []
    for index in sorted({n[len(KB_GLOSSARY_PREFIX):-3] for n in all_names
                         if n.startswith(KB_GLOSSARY_PREFIX) and n.endswith(".md")}
                        | {change["index"] for change in staged}):
        entries = _kb_glossary_entries_with_staged_changes(index, staged)
        if entries:
            categories.append(index)
            glossary_tables.append("\n".join([f"# {index}"] + [_kb_glossary_entry_line(e) for e in entries]))
    categories = sorted(set(categories))
    root = [line for line in (_page_text_or_none(KB_ROOT_INDEX) or "(kb/index 不存在)").split("\n")
            if not line.startswith(f"- [[{KB_WEEK_PREFIX}")]
    return "\n".join([
        f"readme 版本的前 8 碼：{_readme_text_and_version()[1]}"
        "（你讀到的版本不是這 8 碼開頭就重新呼叫 readme()；寫入要帶的是 readme() 回的整個版本）",
        f"=== {KB_ROOT_INDEX[:-3]} ===",
        "\n".join(root),
        "=== 現有分類（分類路徑；對應頁是 kb/index/<分類>；寫入時知識頁填在 summaries[].index、source 頁填 index）===",
        "\n".join(categories) or "(尚無分類)",
        "=== glossary（詞 → 詞意，# 後面是它所屬的分類；問題裡的詞在哪個分類的表裡，就從那個分類讀起）===",
        "\n".join(glossary_tables) or "(沒有)",
        "=== 近期新增的頁（分類頁上還看不到，找知識時這裡也要比對；→ 後面是它的分類）===",
        "\n".join(recent) or "(沒有)",
    ])


FRONTMATTER_RE = re.compile(r"\A---\n(.*?)\n---\n", re.DOTALL)
SHARE_FLAG_RE = re.compile(r"^share:\s*(?:true|edit)\s*$", re.MULTILINE)
EDIT_FLAG_RE = re.compile(r"^share:\s*edit\s*$", re.MULTILINE)
WIDGET_LINE_RE = re.compile(r"^\$\{[^\n]*\}[ \t]*\n?", re.MULTILINE)
WIKILINK_RE = re.compile(r"\[\[([^\]|]+)\|([^\]]+)\]\]|\[\[([^\]]+)\]\]")

SHARE_TEMPLATE = """<!doctype html>
<html><head>
<meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1">
<meta name="robots" content="noindex, nofollow">
<title>__TITLE__</title>
<style>
  /* 淺色=blackbeauty 的日間版(同色彩語彙,紙感底) */
  :root {
    --bg: #fbfaf6; --fg: #1c1c1c; --muted: #6b6b6b;
    --heading: #a020a0; --link: #2f5fd0; --accent: #9a7d00;
    --code-bg: #f0efe9; --border: #d8d6cf;
    --blockquote: #4a4a8a; --table-head: #f0efe9;
    --diff-add: #2e7d32; --diff-del: #b03a3a; --diff-hunk: #4a68c8;
  }
  /* 深色=blackbeauty 本尊 */
  html[data-theme="dark"] {
    --bg: #000000; --fg: #f0f0f0; --muted: #9a9a9a;
    --heading: #ff00ff; --link: #80a0ff; --accent: #ffff60;
    --code-bg: #141414; --border: #333333;
    --blockquote: #b0b0ff; --table-head: #101010;
    --diff-add: #60ff60; --diff-del: #ffa0a0; --diff-hunk: #80a0ff;
  }
  body { margin: 0; font-family: system-ui, -apple-system, "Segoe UI",
         "Noto Sans TC", sans-serif; line-height: 1.65;
         background: var(--bg); color: var(--fg);
         transition: background .15s, color .15s; }
  main { max-width: 720px; margin: 0 auto; padding: 2.5rem 1.25rem 4rem; }
  h1, h2, h3 { line-height: 1.3; color: var(--heading); }
  a { color: var(--link); }
  pre { overflow-x: auto; padding: .75rem; border-radius: 6px;
        background: var(--code-bg); }
  code { background: var(--code-bg); padding: .1em .3em; border-radius: 4px; }
  pre code { padding: 0; }
  table { border-collapse: collapse; display: block; overflow-x: auto; }
  th { background: var(--table-head); }
  th, td { border: 1px solid var(--border); padding: .35rem .6rem; }
  blockquote { margin-left: 0; padding-left: 1rem;
               border-left: 3px solid var(--border); color: var(--blockquote); }
  #theme-toggle { position: fixed; top: .75rem; right: .75rem;
    cursor: pointer; border: 1px solid var(--border);
    background: var(--code-bg); color: var(--fg);
    border-radius: 6px; padding: .25rem .6rem; font-size: 1rem;
    line-height: 1.4; }
  #theme-toggle:hover { color: var(--accent); border-color: var(--accent); }
  .d-add { color: var(--diff-add); }
  .d-del { color: var(--diff-del); }
  .d-hunk { color: var(--diff-hunk); }
  details { margin: .5rem 0; }
  summary { cursor: pointer; color: var(--heading); }
</style>
</head><body>
<button id="theme-toggle" aria-label="切換深淺主題">◐</button>
<main>__BODY__</main>
<script>
(function () {
  var root = document.documentElement;
  var saved = null;
  try { saved = localStorage.getItem("sb-share-theme"); } catch (e) {}
  var sys = window.matchMedia("(prefers-color-scheme: dark)").matches
    ? "dark" : "light";
  root.setAttribute("data-theme", saved || sys);
  document.getElementById("theme-toggle").onclick = function () {
    var next = root.getAttribute("data-theme") === "dark" ? "light" : "dark";
    root.setAttribute("data-theme", next);
    try { localStorage.setItem("sb-share-theme", next); } catch (e) {}
  };
})();
</script>
</body></html>"""


def render_share(title: str, body: str) -> str:
    return (SHARE_TEMPLATE
            .replace("__TITLE__", title)
            .replace("__BODY__", body))


def _shared_flag(target: str) -> bool:
    full = norm(target)
    if not full.endswith(".md") or full.startswith("Library/"):
        return False
    try:
        text = sb.read(full).decode("utf-8")
    except (httpx.HTTPStatusError, UnicodeDecodeError):
        return False
    fm = FRONTMATTER_RE.match(text)
    return bool(fm and SHARE_FLAG_RE.search(fm.group(1)))


def share_page(request):
    supplied = request.path_params["secret"]
    if not SHARE_SECRET or not hmac.compare_digest(supplied, SHARE_SECRET):
        return PlainTextResponse("Not Found", status_code=404)
    full = norm(request.path_params["page"])
    if (not full.endswith(".md") or full.startswith("Library/")
            or full.startswith(ARCHIVE_PREFIX)):
        return PlainTextResponse("Not Found", status_code=404)
    try:
        text = sb.read(full).decode("utf-8")
    except (httpx.HTTPStatusError, UnicodeDecodeError):
        return PlainTextResponse("Not Found", status_code=404)
    fm = FRONTMATTER_RE.match(text)
    if not fm or not SHARE_FLAG_RE.search(fm.group(1)):
        return PlainTextResponse("Not Found", status_code=404)
    body_md = FRONTMATTER_RE.sub("", text, count=1)
    body_md = WIDGET_LINE_RE.sub("", body_md)

    # wikilinks: targets that are themselves shared link to their share view,
    # everything else flattens to plain text (no dead links, no leaks)
    shared_cache: dict[str, bool] = {}

    def link_repl(m):
        target = (m.group(1) or m.group(3)).strip()
        alias = m.group(2) or m.group(3)
        if target not in shared_cache:
            shared_cache[target] = _shared_flag(target)
        if shared_cache[target]:
            href = f"/share/{SHARE_SECRET}/{quote(target, safe='/')}"
            return f"[{alias}]({href})"
        return alias

    body_md = WIKILINK_RE.sub(link_repl, body_md)
    body_html = markdown.markdown(body_md,
                                  extensions=["tables", "fenced_code"])
    title = html.escape(full[:-3].rsplit("/", 1)[-1])
    page_html = render_share(title, body_html)
    return HTMLResponse(page_html, headers={"Cache-Control": "no-store"})


ally = FastMCP(
    name="SilverBulletAlly",
    instructions=(
        "Collaboration endpoint for shared pages in the owner's note "
        "space. Only pages whose frontmatter contains `share: edit` are "
        "visible here — everything else does not exist for you. "
        "FIRST ACTION in every session: read_page the page the owner "
        "named and follow the format spec written in that page. To add "
        "an entry use append_page with the section parameter (the text "
        "of a `## ` heading) — it inserts at the top of that section and "
        "verifies the write. Use write_page only to fix structure, and "
        "keep the frontmatter intact. A write succeeded if and only if "
        "the reply contains 'verified'."
    ),
)


def _editable_text(path: str) -> tuple[str, str]:
    full = norm(path)
    if full.startswith(ARCHIVE_PREFIX):
        raise ValueError(f"{path}: not found or not opened for collaboration")
    try:
        text = sb.read(full).decode("utf-8")
    except (httpx.HTTPStatusError, UnicodeDecodeError):
        raise ValueError(f"{path}: not found or not opened for collaboration")
    fm = FRONTMATTER_RE.match(text)
    if not fm or not EDIT_FLAG_RE.search(fm.group(1)):
        raise ValueError(f"{path}: not found or not opened for collaboration")
    return full, text


def _normalize_lf(text: str) -> str:
    return text.replace("\r\n", "\n").replace("\r", "\n")


def _write_verified(full: str, text: str):
    body = text.encode("utf-8")
    sb.write(full, body)
    sizes = {f["name"]: f["size"] for f in sb.listing()}
    if sizes.get(full) != len(body):
        raise RuntimeError(f"wrote {full} but verification failed "
                           "(size mismatch in listing)")


@ally.tool
def read_page(path: str) -> str:
    """Read a collaboration page (only pages opened with `share: edit`
    exist here)."""
    return _editable_text(path)[1]


@ally.tool
def append_page(path: str, text: str, section: str = "") -> str:
    """Add an entry to a collaboration page and verify the write.
    With `section`, the text is inserted as the FIRST line under that
    `## section` heading — use this for dated entries.
    Without `section`, the text is appended to the end of the page.
    Safe for concurrent updates."""
    full, current = _editable_text(path)
    text = _normalize_lf(text).strip("\n")
    if section:
        lines = current.split("\n")
        wanted = f"## {section.strip()}"
        idx = next((i for i, line in enumerate(lines)
                    if line.strip() == wanted), None)
        if idx is None:
            heads = [line.strip()[3:] for line in lines
                     if line.strip().startswith("## ")]
            raise ValueError(f"section '{section}' not found — "
                             f"available sections: {heads}")
        j = idx + 1
        while j < len(lines) and not lines[j].strip():
            j += 1
        lines[j:j] = [text]
        new_text = "\n".join(lines)
    else:
        new_text = current if current.endswith("\n") else current + "\n"
        new_text += text + "\n"
    _write_verified(full, new_text)
    git_commit_async(f"append_page {full} (ally)")
    where = (f"top of section '## {section.strip()}'" if section
             else "end of page")
    return (f"OK {full} (+{len(text.encode('utf-8'))} bytes at {where}, "
            "verified)")


@ally.tool
def write_page(path: str, text: str) -> str:
    """REPLACE a whole collaboration page: read_page first, modify, write
    back the full text. The text must keep the page frontmatter
    (`share: edit`) or the write is rejected."""
    full, _ = _editable_text(path)
    text = _normalize_lf(text)
    fm = FRONTMATTER_RE.match(text)
    if not fm or not EDIT_FLAG_RE.search(fm.group(1)):
        raise ValueError("rejected: text must keep the page frontmatter "
                         "block containing `share: edit` — read_page, "
                         "reapply your change and retry")
    _write_verified(full, text)
    git_commit_async(f"write_page {full} (ally)")
    return f"OK {full} ({len(text.encode('utf-8'))} bytes, verified)"


async def edit_endpoint(request):
    supplied = request.path_params["secret"]
    if not ALLY_SECRET or not hmac.compare_digest(supplied, ALLY_SECRET):
        return PlainTextResponse("Not Found", status_code=404)
    try:
        full, text = _editable_text(request.path_params["page"])
    except ValueError:
        return PlainTextResponse("Not Found", status_code=404)
    if request.method == "GET":
        return PlainTextResponse(text,
                                 media_type="text/markdown; charset=utf-8")
    raw = _normalize_lf((await request.body()).decode("utf-8"))
    fm = FRONTMATTER_RE.match(raw)
    if not fm or not EDIT_FLAG_RE.search(fm.group(1)):
        return PlainTextResponse(
            "rejected: content must keep the frontmatter block "
            "containing `share: edit`", status_code=400)
    _write_verified(full, raw)
    git_commit_async(f"PUT {full} (edit)")
    return PlainTextResponse(f"OK {full} ({len(raw.encode('utf-8'))} bytes, "
                             "verified)")


def _colorize_diff(patch: str) -> str:
    out = []
    for line in patch.splitlines():
        esc = html.escape(line)
        if line.startswith("+") and not line.startswith("+++"):
            out.append(f'<span class="d-add">{esc}</span>')
        elif line.startswith("-") and not line.startswith("---"):
            out.append(f'<span class="d-del">{esc}</span>')
        elif line.startswith("@@"):
            out.append(f'<span class="d-hunk">{esc}</span>')
        else:
            out.append(esc)
    return "\n".join(out)


def history_page(request):
    """Read-only web view of a page's git history (timeline + colored
    diffs), guarded by the share secret."""
    supplied = request.path_params["secret"]
    if not SHARE_SECRET or not hmac.compare_digest(supplied, SHARE_SECRET):
        return PlainTextResponse("Not Found", status_code=404)
    full = norm(request.path_params["page"])
    if (not full.endswith(".md") or full.startswith("Library/")
            or full.startswith(ARCHIVE_PREFIX)):
        return PlainTextResponse("Not Found", status_code=404)
    if not GIT_ENABLED:
        return PlainTextResponse("history disabled", status_code=404)
    raw = _git("log", "-p", "-20", "--date=format:%Y-%m-%d %H:%M",
               "--pretty=format:\x01%h\x09%ad\x09%s", "--", full)
    if not raw.strip():
        return PlainTextResponse("Not Found", status_code=404)
    sections = []
    for block in raw.split("\x01"):
        if not block.strip():
            continue
        head, _, patch = block.partition("\n")
        rev, _, rest = head.partition("\x09")
        date, _, subject = rest.partition("\x09")
        title = html.escape(f"{rev}  {date}  {subject}")
        body = (f"<pre>{_colorize_diff(patch)}</pre>" if patch.strip()
                else "<p>(無差異內容)</p>")
        sections.append(f"<details><summary>{title}</summary>{body}"
                        f"</details>")
    page_name = html.escape(full[:-3])
    body_html = (f"<h1>頁面歷史:{page_name}</h1>"
                 f"<p>最近 {len(sections)} 筆修訂,點開看差異;"
                 f"還原請叫 AI 用 restore_page。</p>"
                 + "".join(sections))
    return HTMLResponse(render_share(f"歷史:{page_name}", body_html),
                        headers={"Cache-Control": "no-store"})


START_TIME = time.time()


def _page_text_or_none(name: str):
    try:
        return sb.read(name).decode("utf-8")
    except (httpx.HTTPStatusError, UnicodeDecodeError):
        return None


def status_page(request):
    supplied = request.path_params["secret"]
    if not SHARE_SECRET or not hmac.compare_digest(supplied, SHARE_SECRET):
        return PlainTextResponse("Not Found", status_code=404)
    files = sb.listing()
    space_files = [f for f in files if not f["name"].startswith("Library/")]
    total = sum(f["size"] for f in space_files)
    up_h = (time.time() - START_TIME) / 3600
    git_log = (_git("log", "-5", "--pretty=format:%h  %ad  %s",
                    "--date=format:%m-%d %H:%M")
               if GIT_ENABLED else "(git 未啟用)")
    funnel = _page_text_or_none("Trigger/funnel-restart-result.md") \
        or "(尚無 funnel 重啟紀錄)"
    backup = _page_text_or_none("Trigger/backup-status.md") \
        or "(尚無備份紀錄 — sb_backup.py 跑過一次後出現)"
    body = (
        f"<h1>系統狀態</h1>"
        f"<ul>"
        f"<li>MCP build:{html.escape(BUILD_TAG)}</li>"
        f"<li>容器連續運行:{up_h:.1f} 小時</li>"
        f"<li>空間:{len(space_files)} 檔,{total} bytes</li>"
        f"<li>版控:{'啟用' if GIT_ENABLED else '停用'}</li>"
        f"</ul>"
        f"<h2>最近 5 筆 commit</h2><pre>{html.escape(git_log)}</pre>"
        f"<h2>Funnel 最後重啟</h2><pre>{html.escape(funnel)}</pre>"
        f"<h2>最後備份</h2><pre>{html.escape(backup)}</pre>"
    )
    page_html = render_share("系統狀態", body)
    return HTMLResponse(page_html, headers={"Cache-Control": "no-store"})


# paths that visitors / the ally connector reach with their own URL secrets —
# the bearer token (if set) guards only the owner's MCP surface
PUBLIC_PREFIXES = ("/share/", "/edit/", "/ally/", "/status/", "/history/")


class BearerCheck(BaseHTTPMiddleware):
    async def dispatch(self, request, call_next):
        if BEARER_TOKEN and not request.url.path.startswith(PUBLIC_PREFIXES):
            supplied = request.headers.get("authorization", "")
            expected = f"Bearer {BEARER_TOKEN}"
            if not hmac.compare_digest(supplied, expected):
                return JSONResponse({"error": "unauthorized"}, status_code=401)
        return await call_next(request)


INTERNAL_OPERATIONS = {
    "kb_register_backlink": kb_register_backlink,
    "kb_move_pending_to_index": kb_move_pending_to_index,
    "kb_move_pending_glossary": kb_move_pending_glossary,
    "kb_move_pending_tags": kb_move_pending_tags,
    "kb_create_index": kb_create_index,
}


async def internal_operation_endpoint(request):
    """Operations that are not MCP tools, so callers never see them: the
    review side and the services that link to kb pages from outside kb/.
    Body: the operation's arguments as a JSON object."""
    operation = INTERNAL_OPERATIONS.get(request.path_params["operation"])
    if not operation:
        return PlainTextResponse("Not Found", status_code=404)
    try:
        reply = operation(**(await request.json()))
    except (ValueError, TypeError) as e:
        return PlainTextResponse(str(e), status_code=400)
    return PlainTextResponse(reply)


main_app = mcp.http_app(path=f"/{PATH_SECRET}/mcp")
ally_app = ally.http_app(path="/mcp")

routes = [Route(f"/{PATH_SECRET}/internal/{{operation}}",
                internal_operation_endpoint, methods=["POST"]),
          Route("/share/{secret}/{page:path}", share_page, methods=["GET"]),
          Route("/status/{secret}", status_page, methods=["GET"]),
          Route("/history/{secret}/{page:path}", history_page,
                methods=["GET"])]
if ALLY_SECRET:
    routes.append(Route("/edit/{secret}/{page:path}", edit_endpoint,
                        methods=["GET", "PUT"]))
    routes.append(Mount(f"/ally/{ALLY_SECRET}", app=ally_app))
routes.append(Mount("/", app=main_app))


@asynccontextmanager
async def _lifespan(app):
    async with main_app.lifespan(main_app):
        async with ally_app.lifespan(ally_app):
            yield


app = Starlette(routes=routes, lifespan=_lifespan)
app.add_middleware(BearerCheck)
# claude.ai's connector flow includes browser-side requests — without CORS the
# preflight dies and registration fails. Origins are not a security boundary
# here (the path secret is); expose the MCP session header for browser clients.
app.add_middleware(
    CORSMiddleware,
    allow_origins=["*"],
    allow_methods=["*"],
    allow_headers=["*"],
    expose_headers=["mcp-session-id", "mcp-protocol-version"],
    max_age=86400,
)

if __name__ == "__main__":
    ssl_kwargs = {}
    if SSL_CERTFILE or SSL_KEYFILE:
        if not (SSL_CERTFILE and SSL_KEYFILE):
            sys.exit("SSL_CERTFILE and SSL_KEYFILE must be set together")
        ssl_kwargs = {"ssl_certfile": SSL_CERTFILE, "ssl_keyfile": SSL_KEYFILE}
    scheme = "https" if ssl_kwargs else "http"
    _git_init()
    if os.path.isdir(HISTORY_DIR):
        os.makedirs(EVENTS_DIR, exist_ok=True)  # the daily backup packs it, so it must exist
    threading.Thread(target=_sweep_loop, daemon=True).start()
    print(f"SilverBullet MCP build {BUILD_TAG}", flush=True)
    print(f"listening on {scheme}://0.0.0.0:{PORT} "
          f"(endpoint path /<secret>/mcp, secret hidden)", flush=True)
    uvicorn.run(app, host="0.0.0.0", port=PORT, log_level=LOG_LEVEL,
                access_log=True, **ssl_kwargs)
