# Contributing

Bug reports, ideas and pull requests are welcome.

- **A fault:** [open an issue](https://github.com/abdullah-enes-ceylan/parlens/issues/new/choose) with the steps that show it, your system and the output of `parlens doctor`. Check that for private paths first.
- **A security problem:** please report it privately, see [SECURITY.md](SECURITY.md).
- **A small fix:** send a pull request.
- **Something larger, or a new feature:** open an issue first, so that we agree on it before you put work into it.

## Set up

You need Python 3.11 or newer. Some tests also use Git and Node.js, and are skipped without them.

```bash
git clone https://github.com/abdullah-enes-ceylan/parlens.git
cd parlens
python -m venv .venv

# Windows
.venv\Scripts\activate

# macOS / Linux
source .venv/bin/activate

pip install -e .
```

## Run the tests

```bash
python -m unittest discover -s tests                        # all of them, about two minutes
python -m unittest tests.test_parlens.TestViewerPage        # one group
python -m unittest tests.test_parlens -k word_in_its_name   # some of them
```

They use stand-ins for the agents, so you need no account and they cost no quota. On a pull request, GitHub runs them on Windows and Linux.

## Try your change

Give your checkout its own settings and port, so that it doesn't get in the way of a Parlens you already use:

```bash
parlens init --non-interactive -o config.json --roots . --port 8790
parlens service start --open
parlens service stop
```

`config.json` and `logs/` stay in the checkout, and Git ignores them. The page is read when the service starts, so restart it after a change: `parlens service restart`.

## Where things are

| File in `src/parlens` | What it does |
| --- | --- |
| `server.py` | The MCP server: puts the tools together and runs them. The small ones (history, npm) are in it. |
| `tools_agents.py`, `tools_review.py`, `tools_rooms.py` | The MCP tools: handing work to agents and background tasks; analysis, reviews and search; rooms. |
| `tool_kit.py` | What all tools share: what they say of themselves, and how they call an agent. |
| `past.py` | Past conversations from the log: the list, the search, reading one, and which of them may be seen. |
| `notify.py`, `notice.py` | When a long run is said on the desktop and with which words; how each system shows a message. |
| `open_tasks.py` | The word about a background task that has ended and whose result nobody fetched. |
| `folder_question.py` | The question to the user before a tool works in a folder that isn't allowed. |
| `commands.py`, `prompts.py` | The ready commands: their texts and the files for Claude Code, and the same as MCP prompts. |
| `runner.py` | Calls agents: who may run where, the jobs, what happens now. |
| `proc_exec.py` | Runs a program, reads its output, and stops it with everything it started. |
| `agents.py` | The list of agents, and what a new one needs. |
| `backends.py` | What is special about Claude and Codex: their command lines and their output; what is the same for all agents. |
| `agy_backend.py` | The same for Antigravity, with its models and their quota. |
| `opencode_backend.py` | The same for OpenCode, with the rules that keep it read-only and the checks before it starts. |
| `processes.py`, `live.py` | Agents end with Parlens and can't start each other in circles; what every Parlens process is doing right now. |
| `room.py` | Rooms: the messages, and whose turn it is. |
| `room_agents.py` | The agents of a room: whom a message is for, their model, effort and mode. |
| `decisions.py` | `DECISIONS.md` of a project: how agents have something written to it, and what each of them is told. |
| `questions.py` | The form in which an agent of a room asks the user something, and what the agents are told about it. |
| `room_context.py` | What an agent of a room gets to read. |
| `service.py` | The background service with the viewer and the rooms. |
| `chat_store.py` | The log of all calls, and how it is searched. |
| `viewer_http.py` | The viewer's web server: its addresses, and who may use them. `viewer.py` starts it. |
| `web/`, `web_page.py` | The page: its HTML, CSS and JavaScript, and how they are put together. |
| `updates.py` | Whether a newer version is out, and `parlens update`. |
| `quota.py` | How much of each agent's quota is left. |
| `diff.py` | The git changes for a review, and git itself in a folder that may be somebody else's. |
| `git_reads.py` | Git for agents that may run no command: the list of commands and options that only read. |
| `agy_home.py` | Keeps read-only Antigravity from waiting for the user's MCP servers, and says which one it waits for elsewhere. |
| `agy_git.py`, `opencode_git.py` | How these commands get there from Antigravity (a hook) and from OpenCode (a small MCP server). |
| `git_programs.py` | Git settings of a project that start programs or lead outside of it. |
| `permissions.py` | Asks the user to allow a folder. |
| `project_trust.py` | Files of a project that start programs, and whether the user trusts it. |
| `config.py` | The settings: where they come from, and what is refused. |
| `connect.py`, `cli.py` | `parlens connect` and the other commands. |
| `caller.py` | Which app has called, and what it is called on the page. |
| `npm_tools.py` | The npm tools: which tasks may run, and the servers they leave running. |
| `shortcut.py`, `winlink.py`, `autostart.py` | The menu entry and the start at login, on each system. |
| `terminal.py`, `filelock.py` | Commands as the user has to type them; a lock between Parlens processes. |

Most files begin with a few lines on why they work the way they do.

## What to keep in mind

- **Windows, macOS and Linux.** If your change depends on the system, say on which one you tried it.
- **Few dependencies.** Parlens needs only the MCP SDK. The page is plain HTML, CSS and JavaScript, without a build step.
- **Read-only stays read-only.** In `plan` mode no agent may change files, and work starts only in allowed folders. A change must not loosen that.
- **The project may be a stranger's.** Its files and its git settings must not start a program, and nothing from outside the folder may reach an agent. Run git only through the class `Git` in `diff.py`, or with settings that keep the project from starting anything, as `git_programs.py` and `changes.py` do.
- **Text from agents is not trusted.** On the page it goes through `escHtml()`.
- **The page** has three themes (Plain, Soft, Chat) and two languages. Try a change to it in all three themes and on a narrow window, and add new texts in English and Turkish. If you don't speak Turkish, say so in the pull request.
- **A test for every fix**, one that fails without it.
- **A line in `CHANGELOG.md`** under "Unreleased" (add the heading if it isn't there), if users will notice the change. Say what is different for them, not how it works inside.
- Leave the version number alone; it changes with a release, in `src/parlens/__init__.py` and in `server.json` (the entry for the official MCP registry).

By contributing you agree that your work is under the [MIT license](LICENSE) of the project.
