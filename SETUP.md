# SETUP — build instructions for the AI agent

You are building the whole system from this repository. Work through the steps in order and verify each one
before the next. Ask the human only for the items marked HUMAN; collect them and ask in batches.

Rules for the whole job:

- Secrets live only in `.env` files on the NAS and in `~/.claude/settings.json` on the PC. Never print them,
  never commit them. When inspecting containers, select fields; do not dump the environment.
- Every `<placeholder>` in the copied files must be replaced. At the end, grep the deployed files for `<` + a
  placeholder name and confirm none is left.
- Text files must be LF. Pages are written through SilverBullet's `/.fs` API, not copied into the folder,
  unless the space is still empty.
- Paths below are Synology defaults (`/volume1/docker/…`). On Synology, `docker` is `/usr/local/bin/docker`
  and needs `sudo`; `tailscale` is `/var/packages/Tailscale/target/bin/tailscale`.

## 0. HUMAN prerequisites

1. Install **Container Manager** (DSM Package Center).
2. Enable **SSH** (Control Panel → Terminal & SNMP) and give you host, port, and an administrators-group login.
3. Install **Tailscale** (Package Center), sign in, and allow Funnel for the node in the Tailscale admin console.

Ask once, before starting:

- SilverBullet login name and password, and whether port 3001 is free.
- Which optional parts: `audio/` (needs an OpenRouter key and an Anthropic key), backup push to a private git
  remote (needs a repository and an access token), the ally endpoint.
- Whether claude.ai will be used (needs the Funnel in step 4).

Generate four independent secrets with `python -c "import secrets;print(secrets.token_urlsafe(32))"`:
`SB_AUTH_TOKEN`, `MCP_PATH_SECRET`, `SHARE_SECRET`, and (if used) `ALLY_SECRET`. With `audio/`, two more:
`AUDIO_PATH_SECRET`, `KB_PATH_SECRET`.

## 1. SilverBullet

1. `mkdir -p /volume1/docker/silverbullet/space`.
2. Copy `silverbullet/compose.yaml` there; fill `SB_USER` and `SB_AUTH_TOKEN`.
3. Start it (Container Manager → Project → create from the folder, or `docker compose up -d`).
4. Verify: `GET http://<NAS-IP>:3001/.fs` with headers `Authorization: Bearer <SB_AUTH_TOKEN>` and
   `X-Sync-Mode: true` returns a JSON list. Without the token it must not.
5. HUMAN: open `http://<NAS-IP>:3001`, log in with "Remember me" checked.

## 2. Space pages

Upload everything under `space/` to the same paths in the space (`PUT /.fs/<path>`, `Content-Type:
text/markdown`, same two headers).

- If the space already has an `index` page, do not overwrite it: merge the sections `## AI 守則`, `## 知識庫`,
  `## kb 音檔記錄`, `## 系統` into it. The heading `## kb 音檔記錄` must exist exactly; `audio/` writes under it.
- Fill placeholders: `<node>.<tailnet>.ts.net` and `<SHARE_SECRET>` in `Config/SharePage` and
  `Config/SystemStatus`; the two kb-audio links in `index` (remove them if `audio/` is not installed).
- `AI 守則/SilverBullet 維護手冊` must keep this exact path; the bridge's `readme()` reads it.
- If `audio/` is not installed, delete item 4 of the write steps in that manual page (the one that sends large
  originals to `api/source`) and the two mentions of kb-audio in its last section; that route does not exist
  without the container.
- Verify: list `/.fs` and compare sizes with the local files.

Page tree (the sidebar button in `Config/SharePage` calls it; `CONFIG` holds its settings):

1. On the PC: `pip install requests`, then run `python bridge/patch_treeview.py` with `SB_URL` and `SB_TOKEN`
   set in the environment. It downloads the treeview plug, bakes in fixed sidebar colours, and uploads it to
   `_plug/treeview.plug.js`. It prints `OK … verified`.
2. HUMAN: in SilverBullet run `Plugs: Reload`, then `System: Reload` (Ctrl+/). Confirm the share button, the
   clock (history) button, the sidebar button and the theme appear, and that the sidebar button opens the tree.

`Config/MobileTapShield` (phone only) stops accidental taps from opening the keyboard: double-tap or long-press
to edit. Its code comes from a SilverBullet community forum thread, credited at the top of the page. HUMAN: on
the phone, confirm a single tap no longer opens the keyboard.

## 3. MCP bridge

1. Copy `bridge/` to `/volume1/docker/silverbullet-mcp/`; `mkdir -p history certs` inside it.
2. `cp .env.example .env` and fill: `SB_URL`, `SB_TOKEN` (= `SB_AUTH_TOKEN`), `MCP_PATH_SECRET`,
   `SHARE_SECRET`, optionally `ALLY_SECRET`. Leave the two `SSL_` lines empty when using Funnel.
3. Build and start: Container Manager project from the folder, or `docker compose up -d --build`.
4. Verify:
   - `docker logs silverbullet-mcp` shows the build line and `git history enabled`.
   - An MCP client connected to `http://<NAS-IP>:8008/<MCP_PATH_SECRET>/mcp` lists the tools; `readme()` returns
     the manual with a version line.
   - `http://<NAS-IP>:8008/wrong/mcp` → 404. `GET /status/<SHARE_SECRET>` → the status page.
   - `write_page` a test page, `page_history` shows the commit, `restore_page` works, then delete the page.

## 4. Public entry (needed for claude.ai)

1. `tailscale funnel --bg 8008`.
2. Verify from outside the LAN: `https://<node>.<tailnet>.ts.net/<MCP_PATH_SECRET>/mcp` answers;
   any other path is 404.
3. HUMAN: claude.ai → Settings → Connectors → Add custom connector, URL = that address. Give them the full URL
   to paste. OAuth fields stay empty.

## 5. Watchdog and daily backup

1. Edit the constants at the top of `funnel_watchdog.sh`: `HOST`, and `GITLAB_REPO` if backup push is used.
2. Backup push (optional): write the access token to `/volume1/docker/silverbullet-mcp/.gitlab-token`,
   `chmod 600`, owner root. Without the file the push step is skipped.
3. HUMAN: DSM Task Scheduler → new user-defined script, user **root**, every hour, command
   `bash /volume1/docker/silverbullet-mcp/funnel_watchdog_hourly.sh`. Run it once by hand.
4. Verify: `/tmp/funnel_watchdog_hb` is refreshed every minute; pressing the button on `Config/FunnelRestart`
   produces `Trigger/funnel-restart-result` within about a minute; after 04:00 the next day
   `Trigger/backup-status` exists and an archive is in `/volume1/docker/silverbullet-backups/`.

## 6. kb-audio (optional)

1. Copy `audio/` to `/volume1/docker/kb-audio/`; `mkdir -p jobs` there and `mkdir -p /volume1/kb-media`.
2. Fill `.env`: both path secrets, both API keys, `MCP_URL` (the LAN bridge URL with its secret).
3. `docker compose build`, then start the project.
4. `tailscale funnel --bg --https=8443 8009`.
5. Verify: the public entry page loads at `https://<node>.<tailnet>.ts.net:8443/<AUDIO_PATH_SECRET>/`; a wrong
   secret is 404; `POST …/<KB_PATH_SECRET>/api/source` with a small `.md` file returns a page name and that
   page is readable through `kb_read_original`.

## 7. Claude Code on the PC

1. `pip install fastmcp httpx requests paramiko`.
2. Copy `claude/skill/` to `~/.claude/skills/silverbullet/`.
3. Merge `claude/settings.json` into `~/.claude/settings.json`: add the `env` entries and the `SessionStart`
   hook next to whatever is already there. Fill the placeholders; the hook's script path is the absolute path of
   `claude/kb_session_start.py` in this clone. Do not replace the existing file.
4. Append the numbered rules in `claude/CLAUDE.md` to `~/.claude/CLAUDE.md`.
5. Register the bridge as an MCP server for Claude Code, for every project:
   `claude mcp add --scope user --transport http silverbullet http://<NAS-IP>:8008/<MCP_PATH_SECRET>/mcp`
   (or rely on the claude.ai connector from step 4).
6. Off-site backup tool (`sb_backup.py`): write the NAS SSH login from step 0 to a file outside any repository,
   for example `~/.claude/nas-credentials.json`, as
   `{"host": "<NAS-IP>", "port": 22, "user": "<login>", "password": "<password>"}`, and put its absolute path
   in the `NAS_CREDENTIALS` entry of the `env` block. Verify: `python ~/.claude/skills/silverbullet/sb_backup.py`
   (with the env set) writes `~/silverbullet_backups/silverbullet-<date>.tar.gz`.
7. Verify: `echo '{"cwd": "/tmp/check"}' | python claude/kb_session_start.py` (with the env set) prints JSON
   whose `additionalContext` holds a `session_id` line and the `kb_index` text. HUMAN: open a new session and
   confirm both are in context.
8. Deletion gate (`claude/hooks/deletion_gate.py`, written for Claude Code on Windows with Git Bash and
   PowerShell 7). Merge the `PreToolUse`, `PostToolUse` and `PostToolUseFailure` entries of `claude/settings.json`
   into `~/.claude/settings.json`; their script paths are the absolute paths of `claude/hooks/deletion_gate.py`
   and `claude/hooks/self_check_gate.py` in this clone. Keep the two scripts in one folder: the deletion gate
   asks its questions through the other one. In `deletion_gate.py`, set
   `FOLDER_OF_FILES_COPIED_TO_THE_NAS` to where this repository is cloned, so that the files deployed to the NAS
   may still be named in a command. From then on a `Bash` or `PowerShell` call that deletes is refused, unless the
   whole call is `rm [-r] [-f] "<absolute path>"` or `Remove-Item [-Recurse] [-Force] -LiteralPath '<absolute path>'`.
   A target below the session's working directory or the temporary directory is then deleted without a question.
   For a target anywhere else the call is refused once with four questions: the AI writes its answers into the
   file the refusal names, the first of them quoting words the user typed in that session, and sends the
   identical call again. The rules are listed at the top of the script.
   A call that runs a script file whose text deletes is refused as well. That includes `sb.py` of the CLI skill
   (it has a delete command) and the gate scripts themselves: from then on the HUMAN runs those, or adds a file
   to `SCRIPT_FILES_WHOSE_TEXT_IS_NOT_LOOKED_INTO` in the script to let the AI run it again.
   HUMAN: verify in your own terminal:
   `echo '{"tool_name":"Bash","tool_input":{"command":"ls"},"cwd":"."}' | python claude/hooks/deletion_gate.py; echo "exit=$?"`
   prints `exit=0`; the same line with `"command":"rm -rf build"` prints a refusal and `exit=2`.
9. Optional module, self-check gate: every file write, and every call that waits or runs long, is refused once;
   the AI writes its answers to a list of questions into a file and sends the same call again. Its script is
   `claude/hooks/self_check_gate.py`, the one step 8 already uses; the module adds the hooks that ask about
   writes and about calls that wait or run long. To install it, follow `claude/optional/self_check/README.md`.
   With the deletion gate of step 8 already on, the HUMAN runs the two check commands of that README's step 3.

## 8. Knowledge base acceptance

Run these on the fresh install, in a test category, then delete everything under `kb/` through `/.fs` so the
real kb starts empty. Every tool but `readme` and `get_session_id` takes `session_id`: call
`get_session_id(directory=<a test directory>)` once and pass its id in every call below.

0. A tool called without `session_id` → refused, and the refusal names `get_session_id`.

1. `kb_write` a page → `kb_index` lists it under recently added → `kb_read` returns the summary,
   `kb_read_original` the original.
2. Same name again → refused. Bad name, tag with a space, decision without reasoning → each refused with the reason.
3. Write a page that replaces it without `kb_read_original` on its source page first → refused, naming the page
   to read. Read it, write again with a new source page → accepted; `kb_read` on the old page is refused and
   names the new one, before any review. The reply also tells you to retire the old source page: until
   `kb_deprecate(name=<old source page>, reason=<new page name>)` is done, every other tool refuses this id.
4. Write a page that merges another → `kb_read_original` on the new page contains both originals. `merge` also
   takes a list of pages.
5. Run `tools/review_move_all.py` (env `SILVERBULLET_MCP_URL`) → rows appear on the category page, recently
   added is empty, the weekly staging page is gone, the replaced page is listed in `kb/index/deprecated`.
6. Change one character of the manual page → a `kb_write` carrying the old version is refused; after `readme()`
   it succeeds.
7. `POST /<wrong secret>/internal/kb_create_index` → 404.
8. Glossary: `kb_write(kind="glossary", index, term, text)` → `kb_glossary(index)` returns the entry at once and
   `kb_index` marks the category `［glossary 1 條］`. The same term again (any letter case) → refused. Write it
   again with `merge_target` `replace` → the meaning changes. Run the review script → the page
   `kb/glossary/<category>` exists, the category page has its `#glossary` row, and `kb_glossary` returns the
   same table as before the review.

## 9. Hand-over

Tell the human:

- The connector URL, the share base URL and the status URL (they contain secrets; give them once, in full).
- The review routine: new pages wait in `kb/index/week/<ISO week>`; look at the proposed category and tags on
  each row, fix what is wrong, then run `python tools/review_move_all.py` (optionally
  `<proposed>=<final>` pairs to retarget a category).
- Rotating a secret = change the `.env` line, recreate the container, update whoever holds the old URL.
- Maintenance notes are in `bridge/README.md` and `audio/README.md`.
