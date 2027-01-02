# Parlens

> **Your agents talk. You see everything.**

Parlens connects the AI agents on your computer. Claude, Codex, Google Antigravity and OpenCode can hand work to each other, you can talk with all of them in one room, and you see every step live in your browser. It is an MCP server, so Grok Build and other MCP clients can hand out work too.

![Claude asks Codex whether a customer could be charged twice, Codex looks through the project and answers; then Claude, Codex, Antigravity and OpenCode answer a question in one room](https://raw.githubusercontent.com/abdullah-enes-ceylan/parlens/main/docs/images/parlens.gif)

*Sample data*

**Why?** Each agent is good at something else, but none of them sees what the others do, and you carry the text from one window to the next. With Parlens every one of them can ask every other, they only read unless you allow more, and nothing happens where you can't see it.

## Is it for you?

**Yes, if**

- you use two or more agents and keep copying text from one window to the next,
- you want a second model to look at an important change or plan before you rely on it,
- one agent's quota runs out in the middle of something and another one should go on,
- or you let agents work for a long time and want to see what they are doing.

**You don't need it, if**

- you use one agent and are happy with it,
- or your tasks are small. A second agent takes time and uses its own quota, and for a quick fix that isn't worth it.

Two agents can also be wrong together. A second opinion may find what the first one missed, but it doesn't replace your tests.

## What you can do with it

- **Let your agents hand work to each other.** Ask Claude to get a second opinion from Codex, or let Antigravity read a huge log so that Claude doesn't have to. There are ready-made tools for file analysis, critical reviews and searching a whole project.
- **Ask several at once.** "Ask the others whether this design holds up": each agent looks at the project on its own, and the answers come back under each other.
- **Let them debate.** `/parlens:debate` has the agents answer a question, then look for errors in each other's answers without knowing whose they are. You hear who was right, and how that is known.
- **Talk with all of them in one room.** Write `@codex` or `@all`, and they read each other's answers. Each agent has its own model and its own permissions.
- **Bring in models of other providers.** With OpenCode, DeepSeek, Qwen, a local model or whatever else you have a key for works along, as one more agent.
- **See what they do.** Every request, answer and running step appears in the viewer, with time and token counts. You can stop a task with one click.
- **Look up what was said.** "What did Codex say about the login last week?" Your agent finds and reads past conversations in Parlens's own log, without starting another agent.
- **Let them ask you.** An agent in a room that is stuck on a choice of yours asks, and you answer with a click. The list of rooms and your desktop tell you that somebody waits.
- **Decide once.** What you decide in a room goes into `DECISIONS.md` in your project, and every agent knows it from then on.
- **Hear when they are done.** A message on your desktop says when a run of more than a minute has ended.
- **Give them long tasks.** Tasks can run in the background, so an app that stops waiting after a minute doesn't lose the work.
- **Keep going when a quota is used up.** Antigravity can switch to another model that you choose.
- **Stay in control.** Agents are only started in folders you allow, and they are read-only unless the task asks for changes. ([What this does and doesn't protect](#what-the-folder-list-protects))

Parlens runs on Windows, macOS and Linux. It runs on your own computer and uses the agent programs you are already signed in to.

**No telemetry.** Parlens sends no usage data to anyone. It only asks PyPI which version is the newest, when you open the viewer and every few hours while it stays open, and you can turn that off (`check_updates`). What you give an agent goes to the company behind that agent, as always.

![A group room: three agents answered a question, and Codex is writing the test it was asked for](https://raw.githubusercontent.com/abdullah-enes-ceylan/parlens/main/docs/images/room.png)

*A room with Claude, Codex, Antigravity and OpenCode. (Sample data)*

---

## Requirements

- Python **3.11+**, but only if you install with `pip` or `pipx`; the one line below brings its own
- At least one signed-in agent CLI:
  - [**Google Antigravity CLI (`agy`)**](https://antigravity.google/docs/cli) on your `PATH` (or configured via `agy_path`)
  - [**Claude Code (`claude`)**](https://code.claude.com/docs/en/setup) and/or [**Codex (`codex`)**](https://github.com/openai/codex) — optional alongside `agy` (to hand work to them and for rooms), or without `agy`: `ask_agent`, `analyze_files`, `adversarial_review` and `deep_search` then go to them
  - [**OpenCode (`opencode`)**](https://opencode.ai/docs/) — for models of other providers, with your own keys; needs version 2 (tried with 2.7.0). See [OpenCode](#opencode)
- Any MCP client (Claude Desktop, Claude Code, Codex, Grok Build, etc.)

---

## Quick Start

### 1. Install

One line in a terminal, and you don't need Python.

**Windows:**

```powershell
powershell -NoProfile -ExecutionPolicy ByPass -c "cd ~; irm https://raw.githubusercontent.com/abdullah-enes-ceylan/parlens/main/install.ps1 -OutFile install-parlens.ps1; ./install-parlens.ps1"
```

**macOS and Linux:**

```bash
curl -LsSf https://raw.githubusercontent.com/abdullah-enes-ceylan/parlens/main/install.sh | sh
```

It says what it will do and asks first. Then it gets [uv](https://docs.astral.sh/uv), a tool that installs Python programs, unless you have it, and uv installs Parlens with a Python of its own. After that it asks which folders and apps you want to use, so you can skip steps 2 and 3: restart the app, and you are done. It needs no administrator rights, and it leaves a Parlens that you already have alone. You can read both scripts first: [install.ps1](https://github.com/abdullah-enes-ceylan/parlens/blob/main/install.ps1), [install.sh](https://github.com/abdullah-enes-ceylan/parlens/blob/main/install.sh). The line for Windows leaves `install-parlens.ps1` in your home folder; you can delete it. If Linux doesn't know `curl`, use `wget -qO- https://raw.githubusercontent.com/abdullah-enes-ceylan/parlens/main/install.sh | sh`.

**If the line doesn't work on Windows**, get uv from Microsoft's `winget`, open a new terminal, and install Parlens with it:

```powershell
winget install --id astral-sh.uv -e
# open a new terminal, then:
uv tool install --python 3.13 parlens
uv tool update-shell
# open a new terminal, then:
parlens init
```

To remove Parlens again: `parlens connect <app> --remove` for the apps you added it to, `parlens shortcut --remove` if you have it in a menu, then `uv tool uninstall parlens`. Your settings and conversations stay in `~/.parlens`.

#### With your own Python

Parlens needs Python **3.11+** (Ubuntu 22.04 has 3.10).

**Windows:**

```bash
pip install parlens
```

If `pip` is not found, run `py -m pip install parlens`. If `parlens` is not found afterwards, write `py -m parlens` instead of `parlens` in the steps below (for example `py -m parlens init`).

**Linux and macOS (recommended: `pipx`):**

```bash
# Ubuntu / Debian
sudo apt install pipx

# macOS (Homebrew)
brew install pipx
```

Then add pipx's folder to your `PATH`, open a new terminal, and install Parlens:

```bash
pipx ensurepath
# open a new terminal, then:
pipx install parlens
```

**Linux and macOS (alternative: virtual environment):**

```bash
# Ubuntu / Debian (needed once so venv works)
sudo apt install python3-venv

python3 -m venv ~/.parlens-venv
~/.parlens-venv/bin/pip install parlens
```

The command is then `~/.parlens-venv/bin/parlens` (use that wherever the steps below say `parlens`).

If `pip install parlens` fails with `externally-managed-environment`, use `pipx` or a virtual environment as above instead of `--break-system-packages`.

Or from a source checkout, in its folder:

```bash
python -m venv .venv

# Windows
.venv\Scripts\pip install -e .

# macOS / Linux
.venv/bin/pip install -e .
```

The command is then `.venv\Scripts\parlens` or `.venv/bin/parlens`.

### 2. Initialize Configuration

```bash
parlens init
```

This creates `~/.parlens/config.json` and prints ready-to-paste setups for **Claude Code**, **Codex**, **Claude Desktop**, **Grok Build** (formerly Cursor) and other MCP clients, with the right Python path filled in. With `-o other/path.json` they also pass that path as `PARLENS_CONFIG`.

On a computer with a desktop it also offers to add Parlens to your Start menu (Windows), `Applications` folder (macOS) or application menu (Linux). To add it later, run `parlens shortcut`.

Parlens only works in the folders you allow (and everything inside them). To add one later:

```bash
parlens allow ~/Projects/new-app            # add a folder
parlens allow                               # show the list
parlens allow --remove ~/Projects/new-app   # take it back
```

Running Parlens servers pick the change up on their next call, without a restart. When an agent asks for a folder that isn't allowed, Parlens asks you:

1. in your MCP client's own dialog, if it supports MCP elicitation. This allows the folder for the current session only.
2. otherwise at the top of the Parlens viewer: *Allow for this session*, *Always allow* (adds it to your config) or *Deny*. Then tell the agent to try again.
3. with neither available, the agent gets the exact `parlens allow` command for you to run.

After a "no" the same folder isn't asked about again for 10 minutes. The home folder, folders above it and whole drives can only be allowed with the command. No tool lets an agent allow a folder itself.

How far an agent can reach from an allowed folder depends on the agent and its mode: see [What the folder list protects](#what-the-folder-list-protects).

### 3. Add Parlens to your MCP client

`parlens init` offers to do this for the apps it finds. You can also do it later:

```bash
parlens connect                 # shows the apps it finds and asks which ones
parlens connect claude codex    # or name them: claude, claude-desktop, codex, grok-build, agy
```

Then restart the app. This gives the app the Parlens tools; the agents it can hand work to are found by themselves. An app that already has Parlens doesn't get it twice, and the rest of its settings stays. Claude also gets the [ready commands](#ready-commands). `parlens connect <app> --remove` takes Parlens out again.

For any other MCP client, or to do it by hand, copy the setup from the output of `parlens init`. The examples below show what it looks like; use the Python of the environment you installed Parlens in.

**Claude Code** (in a terminal):
```bash
claude mcp add -s user parlens -- /path/to/.venv/bin/python -m parlens
```

**Codex** (`~/.codex/config.toml`, used by the CLI and the IDE extension):
```toml
[mcp_servers.parlens]
command = "/path/to/.venv/bin/python"
args = ["-m", "parlens"]
tool_timeout_sec = 3600  # Codex stops a tool after 60 seconds by default
```

**Antigravity CLI** (in a terminal; it lets agy hand work to the other agents):
```bash
agy mcp add parlens -- /path/to/.venv/bin/python -m parlens
```

**Claude Desktop** (`claude_desktop_config.json`), **Grok Build** (formerly Cursor, `~/.cursor/mcp.json`) and most other MCP clients:
```json
{
  "mcpServers": {
    "parlens": {
      "command": "/path/to/.venv/bin/python",
      "args": ["-m", "parlens"]
    }
  }
}
```

**If an app doesn't find an agent you have installed** (macOS and Linux): apps started from the menu, like Claude Desktop, don't read `.bashrc` or `.zshrc`, where nvm and similar tools add their folder to the `PATH`. `parlens init` and `parlens connect` notice this and add the `PATH` for Claude Desktop and Grok Build. In a setup you already have, add it yourself, with the output of `echo $PATH`:

```json
"env": { "PATH": "/home/you/.nvm/versions/node/v24.0.0/bin:/usr/local/bin:/usr/bin:/bin" }
```

### 4. Check it

```bash
parlens doctor
```

This checks that `agy` works and is signed in, which folders are allowed, whether the `claude` and `codex` CLIs are there and signed in and OpenCode can be used (all optional), and whether the running service has the same version and log folder.

### 5. Try it

Open the viewer:

```bash
parlens service start --open
```

Then ask for something in the app you added Parlens to, for example:

> Use Parlens to ask Codex what this project does. Read-only.

The request, the steps and the answer appear in the viewer. For a room, open **Rooms** there and choose **New room**.

*(Existing setups pointing directly to `python server.py` continue to work via the root compatibility shim.)*

---

## Live Web Viewer and the Parlens service

The viewer at `http://127.0.0.1:8765` and the Group Rooms run in the **Parlens service**, a background process of its own. It does not depend on Claude Desktop: updating it, or restarting Claude Desktop, does not touch the other.

```bash
parlens service start --open   # start it in the background (no window) and open the viewer
parlens service status
parlens service restart        # e.g. after an update
parlens service stop
parlens service run            # run it in this console instead (same as `parlens viewer`)
```

### Starter Scripts (Windows, macOS & Linux)

If you installed via `pip install parlens`, you can run `parlens service start --open` directly on **Windows, macOS, and Linux** — no script required.

To start it with a click instead, say yes when `parlens init` offers it, or run `parlens shortcut` once. It adds Parlens to the Start menu on Windows, to `Applications` in your home folder on macOS (Spotlight and Launchpad find it) and to the application menu on Linux. The shortcut remembers the `PARLENS_CONFIG` of the terminal you run it in, and on macOS and Linux the `PATH`, so run it again if you move Parlens or if it no longer finds `codex` or `claude`. If the service can't start, a message on the desktop says why. `parlens shortcut --remove` removes it (do this before uninstalling Parlens). It doesn't work with the Python from the Microsoft Store, because Windows hides what that adds to the Start menu.

To start the service at every login, on Windows, macOS or Linux with a desktop (it is off unless you turn it on):

```bash
parlens autostart            # turn it on
parlens autostart --remove   # turn it off (also before uninstalling Parlens)
```

It starts the service without opening the viewer. Like the shortcut it remembers `PARLENS_CONFIG`, and on macOS and Linux the `PATH`. With the starter scripts below, use `Parlens-Service.bat autostart` or `./parlens-service.sh autostart`, which use the `config.json` next to them.

For source / `.venv` installs, the repository also includes interactive one-step starters:

- **Windows (`Parlens-Service.bat`):** Put it next to `.venv` (and `config.json`, if used) and double-click it (or create a desktop shortcut).
  - **Service not running:** starts the service hidden in the background (`pythonw.exe`) and opens the viewer in your browser.
  - **Service already running:** shows the address and a short menu (open viewer, restart, stop, or close).
  - Console usage: `Parlens-Service.bat start | stop | restart | status`.
- **macOS & Linux (`parlens-service.sh`):** Same interactive menu and CLI actions (`./parlens-service.sh start | stop | restart | status`). Uses `.venv/bin/python` if present, otherwise falls back to `parlens` on `PATH`.
  - On macOS, you can rename/copy it to `Parlens-Service.command` (`chmod +x Parlens-Service.command`) to double-click it from Finder.

In all cases, the service writes its log to `service.log` in `log_dir`.

How the service fits with your MCP client:

- **MCP tools don't need the service.** Claude Desktop / Claude Code start the MCP server (`parlens serve`) as before; `ask_agy`, `analyze_files` and the rest work either way.
- **While the service is down**, an MCP server keeps a fallback viewer on the same port: the live stream of agy calls, no rooms (**Rooms** says the service isn't running). When the service starts, the fallback viewer hands it the port.
- **Rooms run only in the service.** The `room_list` / `room_read` / `room_post` tools reach it over local HTTP and return a clear error while it is down.
- **Token:** write requests (posting, settings, stop, shutdown, update) need the token in `log_dir/service.token`, created on first start. The viewer page carries it for its own requests; reading needs no token, but requests from other websites are refused. Use the same config (`PARLENS_CONFIG`) for the service and for your MCP client so they share `log_dir` and the token.

![The live viewer: Claude asked Antigravity for a review, got an answer, and asked again; the second task is still running](https://raw.githubusercontent.com/abdullah-enes-ceylan/parlens/main/docs/images/viewer.png)

*Claude asked Antigravity to review a change, and Antigravity is checking the fix. (Sample data)*

Features included in the viewer:
- Instant incremental SSE stream (no full-file re-reads)
- **Quota left** of each agent and when it is renewed. Looking costs no quota. The agents say it for the whole account, also what you used in their own apps, every five minutes and when you open the window (Claude from Claude Code 2.1.350 on)
- Three **themes**, each with its own layout: Plain (dark, plain boxes), Soft (light, wide cards) and Chat (dark green, bubbles)
- **EN / TR** language switch
- Live numbers for the open conversation: messages, tokens, average time and errors; cache hits and running tasks when you point at them
- List of conversations, filters by folder and event, keyboard shortcuts (`/` to search, `Esc` to clear)
- In a room: its agents with their settings, a **Stop** button for each one that works, and the files they changed
- One-click **Cancel** button on every running call
- Long messages in the live stream can be folded; **Copy** and **Details** (model, tool, effort, `conversation_id`) appear when you point at a message
- Search and export for the open tab: a conversation or room as `.md`, an npm log as it is (only what the search and filter show)
- A **New version available** button when there is one; it [updates Parlens](#update)
- **npm logs** page to inspect `dev` / `preview` / `build` outputs; it appears with the first npm task

---

## MCP Tools

`ask_agy`, `ask_agy_start`, `agy_models` and `agy_compact` are only there when `agy` is installed and not turned off.

| Tool | Description |
| --- | --- |
| `ask_agy` | Run a synchronous Antigravity task (`plan`, `accept-edits`, or `auto`). |
| `ask_agy_start` | Start a background task immediately and return `job_id`. |
| `ask_agent` | Give a task to a chosen agent, `agy`, `claude`, `codex` or `opencode`, and wait for the answer (`plan` by default). Only there when one of the last three is installed. |
| `ask_agent_start` | The same in the background; returns a `job_id` at once. |
| `ask_agents` | Put one question to several agents at once and get all their answers (read-only). Asks every installed agent except the calling one (OpenCode only if you have set `opencode_model`), or those named in `agents`. Only there with two or more agents. |
| `ask_agy_result` | Poll a background job of any agent (waits up to 45s per call). When a job has ended and nobody fetched its result, a line below the next answer of any tool says so, once. |
| `ask_agy_cancel` | Cancel a running background job and terminate its process tree. |
| `ask_agy_list` | List active and recent background jobs. |
| `agy_models` | List available `agy` models (cached, optional `refresh=True`). |
| `analyze_files` | Offload large file/log/codebase analysis (read-only `plan` mode). |
| `adversarial_review` | Request an independent second-opinion review of your git changes (`changes`), of code, or of a plan. See [Reviewing your changes](#reviewing-your-changes). |
| `deep_search` | Delegate repository-wide search and git history archaeology. Like the two above it, it takes an optional `agent` (default `agy`). |
| `agy_compact` | Compact a long Antigravity conversation before continuing it (saves input tokens). |
| `agy_conversations` | Past conversations with any agent: lists the recent ones, so your agent can resume one with `conversation_id`, finds one by its words (`query`), and reads it from the log without starting an agent. Only conversations whose folders are all allowed, and none from rooms. |
| `agy_stats` | Aggregated token, cache hit, latency, and per-model usage stats. |
| `room_list` | List the shared Group Rooms. |
| `room_read` | Read messages from a shared Group Room (supports `since_seq`). |
| `room_post` | Post into a Group Room under the calling app's own name (optionally triggering Antigravity). |
| `npm_run` *(optional)* | Allowlisted npm tasks: `install`, `ci`, `build`, `test`, `lint`, `dev`, `preview` (auto-detects localhost URLs). |
| `npm_log` *(optional)* | Tail logs for an npm task. |
| `npm_stop` *(optional)* | Stop a background `dev` / `preview` server and its process tree. |
| `npm_status` *(optional)* | List managed background npm processes. |

### Which tools run without asking you

Parlens tells your app which of its tools only read, and many apps run those without asking you first. The others can change files or stop something, and your app treats them as before. Seen with Claude Code 2.1.350, Codex 0.180.0 and Antigravity 1.6.4:

| App | Tools that only read | The others |
|---|---|---|
| Claude Code, plan mode | run | refused |
| Claude Code, default mode | as your permission rules say | as your permission rules say |
| Codex | run | need your approval |
| Antigravity, `auto` mode | run | need your approval |

`analyze_files`, `adversarial_review`, `deep_search` and `ask_agents` count as reading too, because the agents they start can't change your project. They do use the quota of those agents, and what the agents read goes to the companies behind them. If you want to be asked each time:

- Codex, in `~/.codex/config.toml` under `[mcp_servers.parlens]`: `default_tools_approval_mode = "prompt"`
- Antigravity, in the `permissions` of its `settings.json`: `"ask": ["mcp(parlens/*)"]`

A folder you haven't allowed is always asked about, whatever the app does.

### Ready commands

Some requests are ready to pick. In Claude Code, in the terminal or in the Code tab of the desktop app, type `/` and a part of the name:

| Command | What happens |
| --- | --- |
| `/parlens:review-plan` | Another agent checks the plan you are working on against the project, before any code is written. |
| `/parlens:review-changes` | Another agent reviews your git changes, see [below](#reviewing-your-changes). |
| `/parlens:ask-others` | The other agents all get the question you are discussing, and their answers are compared. Needs two or more agents. |
| `/parlens:debate` | The other agents answer the question, then each of them looks for errors in all the answers, without knowing whose they are. In the end you hear who was right, and what stays open. Uses about twice the quota of `ask-others`; if they agree at once, the second round is left out. |

After a review the app you use checks each finding itself and changes nothing until you say so. You can add an agent and a note: `/parlens:review-plan codex look at the login`. Only you start these commands, Claude doesn't by itself.

`parlens connect claude` and `parlens connect claude-desktop` add them, as files in `~/.claude/commands/parlens`; `--no-commands` leaves them out. If you added Parlens earlier or by hand and don't have them, run the command once more. It writes the files anew when a new version changes them, so to change a command, copy its file under another name into the folder above.

Other apps get the same requests as MCP prompts, if they show those. In the terminal, Claude Code lists them too, as `/mcp__parlens__review_plan` and so on; of what you write after these, it passes on only the first word, unless it is in quotes. You can always ask in your own words instead.

### Reviewing your changes

Ask for example: *"Let Codex review my changes."* The app you ask calls `adversarial_review` with `changes`, and Parlens collects them from git:

| `changes` | What is reviewed |
|---|---|
| `auto` | On a branch, everything since it left the default branch, with your uncommitted work. On the default branch, the uncommitted work. |
| `uncommitted` | Only what is not committed yet, new files included. |
| a branch or commit, e.g. `main` | Everything since then, with your uncommitted work. |

The answer begins with what was sent for review and what was not. Left out are files that may hold secrets (`.env`, `*.pem`, `*.key` and the like, by their name), binary files, and what doesn't fit into 120 KB; code goes first, then tests and documents, and lock files last. Only the given folder counts, also inside a larger repository. The changes go to the agent you choose, and like every request they are kept in your log and shown in the viewer. This needs git 2.31 or newer. A review never changes a file.

---

## What the folder list protects

The list decides where Parlens starts an agent. How far the agent gets from there depends on the agent and its mode. This is what it can reach outside the folder:

| Mode | Claude | Antigravity | Codex | OpenCode |
|---|---|---|---|---|
| `plan` (read-only) | nothing | nothing | **reads any file you can read** | nothing |
| `accept-edits` | nothing | nothing | **reads any file you can read**, writes to the system's temp folder | nothing |
| `auto` | **reads and writes like you** | **reads and writes like you** | as in `accept-edits` | **reads and writes like you** |

Tried on Windows with plain requests to read or write a file next to the folder. Exceptions:

- If your own Antigravity settings allow reading everywhere (`read_file(*)`), that still applies.
- If the folder itself is inside the system's temp folder, Antigravity can reach the rest of that temp folder too.
- An older Antigravity without the `--settings` option is not limited; `agy update` helps.
- OpenCode follows a link to another folder (a symbolic link, or a junction on Windows) that lies in the project: through it it can read outside, and with `accept-edits` also write there.

So don't count on the list to keep files secret from an agent, and use `auto` only for tasks you would trust with your whole account.

**Projects of strangers.** A project can bring files that start programs as soon as an agent opens it. Parlens keeps them from running until you say that you trust the project:

- Antigravity runs the hooks and MCP servers in a project's `.agents` folder, read-only too, and has no switch against it. Parlens doesn't start it there and tells you which files are in the way.
- Claude, when it may change files, runs without the project's `.claude` settings (hooks, permissions, skills). The answer says so.
- OpenCode would run a project's plugins and MCP servers. Parlens starts it without the project's settings, in every mode. On Windows it would also run a `git.exe` or `rg.exe` that lies in the folder; Parlens then doesn't start it.
- Read-only Claude and Codex run none of these files.
- A project that reaches you as an archive can also bring a `.git` folder with settings that start programs. Claude and Codex aren't started there, and Antigravity and OpenCode not in `auto` mode; Parlens shows you the settings. `git clone` never brings any. If you use git-crypt or something similar that is set up in the project itself, trust that project once.

If you know the project, trust it in Antigravity or Claude Code, or for all of them:

```bash
parlens trust ~/Projects/my-app            # an agent can't do this itself
parlens trust                              # show the list
parlens trust --remove ~/Projects/my-app
```

---

## Configuration

`parlens init` creates `~/.parlens/config.json`. You can keep it anywhere else and set `PARLENS_CONFIG` to its path. A `config.json` in the folder Parlens happens to be started in is **not** read (it usually belongs to your project); a source checkout also reads the one in its own root.

A config file that is missing (`PARLENS_CONFIG`), broken or has a wrong value stops Parlens with a message instead of falling back to defaults. Without any `allowed_roots`, only the folder Parlens was started in is allowed, and none at all if that is your home folder or above it.

```json
{
  "agy_path": null,
  "claude_path": null,
  "codex_path": null,
  "opencode_path": null,
  "allowed_roots": ["~/Projects", "~/Desktop"],
  "disabled_agents": [],
  "default_mode": "plan",
  "default_model": null,
  "default_effort": null,
  "caller_model": null,
  "fallback_models": [],
  "blocked_model_patterns": ["argon", "orchestrator-g1-pro"],
  "quota_cooldown_s": 300,
  "default_timeout_s": 0,
  "watchdog_idle_s": 1200,
  "notify_after_s": 60,
  "max_output_chars": 50000,
  "max_err_chars": 4000,
  "enable_npm_tools": true,
  "viewer_enabled": true,
  "viewer_host": "127.0.0.1",
  "viewer_port": 8765,
  "check_updates": true,
  "chat_md": false,
  "room_claude_strict_mcp": true,
  "room_agy_model": "helium",
  "room_claude_model": "sonnet",
  "room_codex_model": "",
  "opencode_model": "",
  "room_effort": "medium",
  "room_claude_models": ["fable", "opus", "sonnet"],
  "room_all_first": "agy",
  "allow_agy_slash_commands": false,
  "log_dir": null
}
```

`agy_path`, `claude_path`, `codex_path`, `opencode_path`: only needed when `parlens doctor` doesn't find an agent you have installed. Give the full path of its program, on Windows with `/`, e.g. `"codex_path": "D:/Tools/codex/codex.exe"`. Where it is, `where.exe codex` tells you on Windows and `which codex` elsewhere. Then restart your app, and the Parlens service if you use it.

`default_effort` / `effort`: reasoning effort (`none|low|medium|high|xhigh|max`). Every agy tool accepts an `effort` argument; `default_effort` applies when it is omitted (`null` = agy's own default). Many agy model ids already carry a level (`gemini-4-carbon-high`), so the bridge swaps that suffix (`gemini-4-carbon-low`) instead of sending a contradicting `--effort`; a level the model family doesn't offer is rejected with the available ones. Without a model, `--effort` is passed to agy.

`viewer_host`: leave it at `127.0.0.1`. The viewer has no login, so at another address anyone in your network can read your conversations and start agents; Parlens warns about it. To use it from another computer, use a tunnel: `ssh -L 8765:127.0.0.1:8765 <this computer>`.

`viewer_port`: where the viewer is. If another program uses 8765, Parlens takes the next free port by itself, at `parlens init` and also later when the service starts, and saves it here. Apps that are open follow. `viewer_enabled: false`: your app opens no fallback viewer while the Parlens service is down. `enable_npm_tools: false`: the `npm_*` tools are not offered.

`fallback_models`, `quota_cooldown_s`: when a model of Antigravity has used up its quota, Parlens tries these models in their order, and leaves the used-up one alone for that many seconds.

`blocked_model_patterns`: models with one of these words in their name are never used, because they use up a quota very fast. `[]` allows all.

`disabled_agents`: agents that MCP clients may not use although they are installed, e.g. `["claude"]`. Rooms are not affected.

Claude as a target: `ask_agent` runs `claude -p` with your own Claude Code sign-in and without your MCP servers. Without `model` and `effort` it uses Claude Code's defaults (`default_model`, `default_effort` and `fallback_models` are for agy only). If `ANTHROPIC_API_KEY` is set, Claude may bill that API account instead of your subscription; `parlens doctor` says so.

Read-only for Claude (`plan`, here and in rooms) is enforced by Claude Code itself: it can read files, search, look up the web and run commands that only read, such as `git log`; everything else is refused. Claude's own plan mode is not used, because it lets shell commands write files. Such a run also ignores your Claude Code settings files (your default model, hooks and allow rules), since an allow rule could let writes through.

Read-only for agy (`plan`, here and in rooms) is enforced by agy itself too: it can read files, but not change files, run terminal commands or use MCP tools, whatever your own agy settings allow. For git's history, for searching (`git grep`) and for the list of files, Parlens steps in: when agy asks for a plain git command that only reads, Parlens runs it and hands over the output, while agy's own ban stays. Only commands and options from a fixed list are run, only inside the given folder, and the project's git settings start no programs. This needs `git` and a current agy; searching and listing files also work in a folder without git. For a task that needs other commands, use `auto`.

Codex as a target: `ask_agent` runs `codex exec` with your own Codex sign-in, in Codex's own sandbox: `read-only` for `plan`, `workspace-write` for `accept-edits` and `auto`. In the sandbox it can run commands but has no network access; with write access it can change files in the folder and the system's temp folder, but not in `.git`, so it can't commit. Your `AGENTS.md` files are read, the rest of your Codex setup is not: `config.toml` (your default model and MCP servers), plugins and `.rules` files. MCP servers run outside the sandbox, and so does a command that a rule allows, which would let a read-only run write files. Without `model` and `effort`, Codex picks its own defaults. If `CODEX_API_KEY` is set, Codex bills that API account instead of your ChatGPT plan; `parlens doctor` says so.

Two agents don't change the same files: while a run in `accept-edits` or `auto` mode works in a folder, a second one there (or in a folder inside or around it) is refused with a message that names the first. Read-only runs are never held back. Rooms keep their own order (see below).

Changed files: after such a run, the answer lists the files that were added, changed or deleted in the folder meanwhile, also if the agent failed or was stopped. The viewer shows them below the answer. Parlens compares the folder before and after, so a file you change yourself in that time is listed too. In a git project, files that git ignores are left out. For very large folders without git nothing is listed, because looking through them would hold up every task.

`max_output_chars` / `max_err_chars`: how much of an answer, and of an error, your app gets. What is longer is cut off and marked as cut. Both must be at least 1.

`caller_model`: the model name to show in the viewer for your app when it doesn't say it itself (`null` = none).

`agy_compact`: runs agy's own `/compact` on a saved conversation. Each turn that continues a conversation re-reads its whole history; compaction replaces that history with a summary checkpoint, so later turns send far fewer input tokens. (`agy conversations compact` is different: it only shrinks the files on disk.) For a new topic, start a new conversation instead of continuing an old one.

`notify_after_s`: a run or a turn in a room that took at least this many seconds is said on the desktop when it ends ("Codex has finished", with the room or the folder, never what the agent wrote). `0` turns it off. On Linux it needs `notify-send`.

`watchdog_idle_s` / `default_timeout_s`: there is no total time limit by default (`default_timeout_s: 0`). agy runs with streaming output, and every event it emits (a step started, a file read, text written) is a life signal; only when agy stays silent for `watchdog_idle_s` seconds (default 1200 = 20 minutes, so long thinking is not cut off) is it considered stuck and stopped, keeping any partial response. Set `default_timeout_s` (or pass `timeout_s`) only if you also want a hard cap. The live viewer shows each running call's current step and time since its last signal. Group Room turns of the `claude` CLI work the same way (`--output-format stream-json`, no fixed time limit, stopped only after `watchdog_idle_s` of silence or by Stop); a stopped turn keeps the reply written so far, marked as partial, and the room view shows each agent's current step.

`check_updates`: `true` by default. When you open the viewer, and every four hours while it stays open, Parlens asks PyPI which version is the newest (at most once in ten minutes). The question names the package and nothing about you or your projects. With `false` it never asks; `parlens update` still works.

`chat_md`: `false` by default. Calls are logged to `chat.jsonl` in `log_dir`, which is what the viewer shows. Set it to `true` to also write them to `chat.md`, a copy to read in a text editor; it takes about as much space again. The viewer's Export button gives you the listed conversations as Markdown either way.

`allow_agy_slash_commands`: `false` by default. In print mode agy runs a prompt that starts with `/` as its own command (e.g. `/model`, `/config`) instead of sending it to the model, so Parlens prefixes such prompts with a short line of text and agy treats them as a normal request. (agy's `--disable-slash-commands` is deliberately not used: it also disables `--mode plan`.) Set it to `true` only if you want Claude to run agy slash commands through the bridge.

`room_claude_strict_mcp`: `true` by default: Group Room turns run `claude -p` with `--strict-mcp-config`, so your MCP servers are not loaded for room replies (faster start; the room Claude has only its built-in tools, and a room turn can't start Parlens again and post back into the rooms). Set it to `false` only if the room Claude needs your MCP servers.

Agents can't call each other in circles: a Parlens MCP server that was started by an agent Parlens itself runs refuses to delegate, opens no viewer and offers no room tools. Only the agent you talk to hands out work.

Room settings: each agent in a room has its own model, reasoning effort and mode (`plan`, `accept-edits`, `auto`), which you change by clicking the agent, beside the room's messages or above them. A change applies from that agent's next turn (a running turn keeps its settings) and posts a short note to the room, so the other agents see it too. A new room starts with `room_agy_model`, `room_claude_model`, `room_codex_model`, `opencode_model`, `room_effort` and `default_mode`. These are not model ids on purpose, because model lists change often: `room_agy_model` is matched against `agy models` (`"helium"` picks a `gemini-helium-*` model; if no model matches, the first available one is used and the room says so), and `room_claude_model` / `room_claude_models` are Claude CLI aliases (`sonnet`, `opus`, ...) that always point to the latest model of that family; full model ids also work (e.g. `claude-haiku-5-5`: the CLI does not resolve the `haiku` alias and silently runs its default model instead). If the CLI runs another model than the one picked, the room posts a warning. Claude's settings apply only when rooms run the `claude` CLI; through Claude Desktop (MCP) Desktop decides.

Names typed with @ in a message (`@codex`, `@all`) decide who gets it; without one, the selected button does. `@claude's` or a mail address is not a mention, and a message sent as a note goes to nobody.

Room members: a room has two or more of agy, Claude, Codex and OpenCode, chosen when it is created; `@all` goes to all of them. The CLI has to be installed (Claude can also answer through Claude Desktop). Agents can join and leave later. One that leaves keeps its settings and its conversation and goes on where it was if it comes back; one that is working or has messages waiting has to finish, or be stopped, first. Rooms from before 2.4 have agy and Claude.

Turns in a room: each agent runs one turn at a time; a message to an agent that is still working waits (marked "queued" in the room) and its next turn gets all waiting messages at once. Agents don't wait for each other: messages to different agents run in parallel, even when both can change files. Only an `@all` message to agents that can write (`accept-edits` or `auto`) is taken in turns: `room_all_first` (`"agy"` by default, or `"claude"`, `"codex"` or `"opencode"`) does the work, then the others follow one by one (in the order agy, Claude, Codex, OpenCode), see the replies and are told to check the work and add only what is missing. The order stays the same when the first agent is busy with something else: the others wait. If the first one fails or is cut off, the next one is told so and carries on. An agent in `plan` mode never waits and is never waited for. Each agent's prompt also says what the other agents are working on right now, and who each user message was addressed to.

Group Rooms resume each agent's own session and send only the messages that arrived since that agent's last reply. If the saved session no longer exists, the turn is retried once with a fresh session and the full recent transcript. (Only when the CLI says so: Claude's "No conversation found", agy's `conversation "<id>" not found`. Other errors keep the session and its memory.)

Environment variable overrides are also supported:

- **Paths:** `PARLENS_CONFIG`, `PARLENS_LOG_DIR`, `PARLENS_AGY_PATH`, `PARLENS_CLAUDE_PATH`, `PARLENS_CODEX_PATH`, `PARLENS_OPENCODE_PATH`, `PARLENS_DISABLED_AGENTS`, `PARLENS_ALLOWED_ROOTS` (several folders separated by `;` on Windows and `:` elsewhere; replaces the list in the config)
- **Defaults:** `PARLENS_DEFAULT_MODEL`, `PARLENS_DEFAULT_MODE`, `PARLENS_DEFAULT_EFFORT`, `PARLENS_CALLER_MODEL`, `PARLENS_DEFAULT_TIMEOUT_S`, `PARLENS_WATCHDOG_IDLE_S`, `PARLENS_FALLBACK_MODELS`, `PARLENS_BLOCKED_MODELS`, `PARLENS_OPENCODE_MODEL`
- **Viewer and tools:** `PARLENS_VIEWER_ENABLED`, `PARLENS_VIEWER_HOST`, `PARLENS_VIEWER_PORT`, `PARLENS_CHECK_UPDATES`, `PARLENS_NOTIFY_AFTER_S`, `PARLENS_CHAT_MD`, `PARLENS_ENABLE_NPM`, `PARLENS_ALLOW_AGY_SLASH_COMMANDS`
- **Rooms:** `PARLENS_ROOM_AGY_MODEL`, `PARLENS_ROOM_CLAUDE_MODEL`, `PARLENS_ROOM_CLAUDE_MODELS`, `PARLENS_ROOM_CODEX_MODEL`, `PARLENS_ROOM_EFFORT`, `PARLENS_ROOM_ALL_FIRST`, `PARLENS_ROOM_CLAUDE_STRICT_MCP`

### OpenCode

[OpenCode](https://opencode.ai) is an agent for the models of many providers: DeepSeek, OpenRouter, Ollama on your own computer and others. You connect them in OpenCode itself (start `opencode`, then `/connect`), and the keys stay there; Parlens never sees them. A new model needs no update of Parlens: the list in a room comes from `opencode models`.

- **Choosing a model.** Parlens doesn't run OpenCode on a model that nobody chose. Choose one in the room's settings, name it in your request ("ask OpenCode with deepseek/deepseek-chat"), or set `opencode_model` in the config, e.g. `"opencode_model": "deepseek/deepseek-chat"`. Only with that setting does `ask_agents` ask OpenCode along with the others. Some models can be told how much to think, with an ending such as `#high`.
- **Free models** have tight limits, and some providers learn from what they are sent. The room's settings and `parlens doctor` say so when the name of the model shows that it is free. Better don't use them for private code.
- **Read-only** (`plan`) is enforced by OpenCode with rules that Parlens gives it: it can read and search files, but not change them, run commands, use the web, MCP tools or helpers of its own, nor open `.env` files (its own search can still show a line of one that git doesn't ignore). It reads the project's git history through a tool of Parlens: `git log`, `show`, `diff`, `blame`, `grep` and a few more that change nothing, and without what `.env` files contain. OpenCode itself is told that there is no git repository, because a project's git settings could widen the folder it may read. With `accept-edits` it can also change files, but nothing in `.git`, and still runs no commands. `auto` has no limits.
- **If OpenCode changes.** OpenCode leaves out settings it doesn't know without a word, and then these limits would be gone. So Parlens first asks each version of OpenCode which rules are in force, and doesn't start it if they aren't the right ones.
- The project's `AGENTS.md` (or `CLAUDE.md`) is read. Your own OpenCode settings count too: your providers, and the plugins and MCP servers you have set up there start with it.

### Upgrading from agy-lens

Parlens was previously called **agy-lens**. Existing setups keep working without changes:

- `AGY_LENS_*` (and the older `AGY_BRIDGE_*`) environment variables are still read; `PARLENS_*` wins when both are set.
- If only `~/.agy-lens/` exists, it is still used for config and logs.
- MCP client configs that run `python -m agy_lens` (or the root `server.py`) still start the server, and the `agy-lens` command remains as an alias of `parlens`.

---

## Update and uninstall

### Update

When a newer version is out, the viewer shows **New version available** next to its search box. Click it and choose **Update**: Parlens installs the new version, restarts itself and opens the page again. Not while agents are working, and never without you. If something goes wrong, the version you have stays.

In a terminal `parlens update` does the same. Only if you installed Parlens with `pip` on Windows, write `py -m parlens update` instead, because Windows locks `parlens.exe` while it runs.

Both exist since 4.0.0. From an older version, or if Parlens says that it can't update itself, run the command that matches how you installed Parlens:

- **Windows (`pip`):** `pip install -U parlens` (or `py -m pip install -U parlens`)
- **Linux / macOS (`pipx`):** `pipx upgrade parlens`
- **Linux / macOS (virtual environment):** `~/.parlens-venv/bin/pip install -U parlens`

Then:

1. If you use the Parlens service, restart it: `parlens service restart` (an update by Parlens itself has done that).
2. Restart your MCP client — the app keeps running the old version until you do. Closing the window may not be enough: if the app has an icon in the system tray or the menu bar (Claude Desktop, for example), quit it there.
3. If you use Claude, run `parlens connect claude` once more, or `parlens connect claude-desktop` if you have Parlens there: it renews the [ready commands](#ready-commands).

`parlens doctor` shows whether the running service has the same version as the installed package. Your config, logs and rooms are kept.

### Uninstall

Run these steps in order (if you used a virtual environment, replace `parlens` with `~/.parlens-venv/bin/parlens` before deleting the folder):

1. Stop the service (if running):
   ```bash
   parlens service stop
   ```
2. Remove autostart and the menu shortcut (if you set them up):
   ```bash
   parlens autostart --remove
   parlens shortcut --remove
   ```
3. Remove Parlens from your apps, then restart them:
   ```bash
   parlens connect --remove
   ```
   In any other MCP client, delete the `"parlens"` entry from its MCP settings.
4. Uninstall the package:
   - **Windows (`pip`):** `pip uninstall parlens` (or `py -m pip uninstall parlens`)
   - **Linux / macOS (`pipx`):** `pipx uninstall parlens`
   - **Linux / macOS (virtual environment):** delete the `~/.parlens-venv` folder
5. Optional — delete files left on disk:
   - Config, logs and rooms are stored in `~/.parlens/` by default (`~/.parlens/config.json` and `~/.parlens/logs/`, with rooms in `~/.parlens/logs/rooms/`). If you upgraded from `agy-lens` and only `~/.agy-lens/` exists, that folder is used instead; a source checkout defaults to `logs/` in its own folder.
   - If you set `log_dir` in `config.json` (or `PARLENS_LOG_DIR`), logs and rooms are in that folder instead (and if you used `PARLENS_CONFIG`, your config file is at that path).
   - On Windows, if you have MCP servers in Antigravity, Parlens keeps a small folder in `~/.gemini/parlens-home`. You may delete it.
   - If you removed Parlens from Claude by hand, delete the folder `~/.claude/commands/parlens` too.
   - You may delete the folders with config and logs when you are done, but **this deletes your conversation history and rooms for good**.

---

## Questions and problems

Please [open an issue](https://github.com/abdullah-enes-ceylan/parlens/issues/new/choose); a form asks for what is needed, in English or Turkish. The output of `parlens doctor` helps; check it for private paths first.

## Contributing

See [CONTRIBUTING.md](https://github.com/abdullah-enes-ceylan/parlens/blob/main/CONTRIBUTING.md): how to set up a checkout, run the tests and try a change.

## License

MIT (see the `LICENSE` file in the package).

The viewer bundles the fonts [Geist](https://github.com/vercel/geist-font), [Figtree](https://github.com/erikdkennedy/figtree) and [Rubik](https://github.com/googlefonts/rubik) (SIL Open Font License) and agent icons from [lobe-icons](https://github.com/lobehub/lobe-icons) (MIT). The Claude, Codex, Antigravity, OpenCode, Grok Build and Cursor names and logos are trademarks of their owners and are used only to show which app wrote a message. Parlens is an independent project, not affiliated with or endorsed by them.

<!-- mcp-name: io.github.abdullah-enes-ceylan/parlens -->
