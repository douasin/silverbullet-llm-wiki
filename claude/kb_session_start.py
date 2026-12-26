"""Claude Code SessionStart hook: get the bridge's session id for the working
directory, load the kb root index (categories, routing tags, recently added
pages) through the SilverBullet MCP bridge, and hand both to the model as
additional context. On any failure it says so briefly and exits 0 so the
session still starts.

The bridge URL (with its path secret) comes from the SILVERBULLET_MCP_URL
environment variable, set in the "env" block of Claude Code's settings.json;
nothing is printed except the session id and the kb_index text.
"""
import asyncio
import json
import os
import sys


def emit(text: str):
    sys.stdout.reconfigure(encoding="utf-8")
    print(json.dumps({"hookSpecificOutput": {"hookEventName": "SessionStart",
                                             "additionalContext": text}},
                     ensure_ascii=False))


async def main():
    from fastmcp import Client
    directory = json.load(sys.stdin)["cwd"]
    async with Client(os.environ["SILVERBULLET_MCP_URL"], timeout=20) as c:
        r = await c.call_tool("get_session_id", {"directory": directory})
        session_line = r.content[0].text.split("\n")[0]
        r = await c.call_tool("kb_index", {"session_id": session_line.split("：", 1)[1]},
                              raise_on_error=False)
        return session_line, "\n".join(b.text for b in r.content if hasattr(b, "text"))


try:
    session_line, index = asyncio.run(main())
    emit(f"【SilverBullet MCP 工具的 {session_line}（這個工作目錄的 id，hook 已經用 get_session_id 取好；"
         "每次呼叫 SilverBullet MCP 工具都帶 session_id）】\n"
         "【kb_index 的結果（SessionStart hook 自動載入；session 開頭不必再呼叫，之後要看最新的內容再呼叫）】"
         "怎麼讀、怎麼寫照 SilverBullet MCP 工具 readme() 回的內容。\n\n" + index)
except Exception as e:  # bridge down, LAN unavailable, etc. — never block the session
    emit(f"【kb 知識庫】根 index 載入失敗（{type(e).__name__}），需要時手動呼叫 kb_index。")
sys.exit(0)
