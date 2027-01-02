# Changelog

## Unreleased

### Added

- **Your decisions are written down.** Say in a room "from now on always SQLite", and the agent has it added to `DECISIONS.md` in the project's folder. Every agent in every room of this project hears of it once, also one that comes in much later. Below the message you see what was written, and **Remove** takes it out again. Parlens writes the file itself, one decision after another, so agents that may only read can do it too. You can also change the file by hand.

### Changed

- **The remaining quota of Claude and Codex is up to date.** Parlens now asks them like Antigravity, every five minutes while you look at the page and when you open the quota window, without using quota. What you use in their own apps counts too; until now the numbers were from their last answers on this computer. Claude Code has to be 2.1.350 or newer. Below an old number of any agent the page says that less may be left.
- **A broken MCP server no longer makes Antigravity slow in Parlens.** For a single message agy waits for every MCP server you gave it, up to five minutes if one doesn't answer, and even if you turned it off. In its own window it doesn't wait, so it looked as if Parlens were slow. Read-only agy may not use these servers anyway: on Windows Parlens now starts it without them. Your agy, its sign-in, its conversations and your instructions stay as they are.
  - In the other modes, on macOS and on Linux, the viewer and the answer say which server agy waits for and how to remove it.
- The page **npm logs** is only in the menu if an npm task has run through Parlens.
- The viewer shows the logo next to its name.
- In the theme Plain, every room, conversation and agent in the columns at the sides stands in a box of its own, and the settings of an agent open inside its box.

## 4.2.0

### Added

- **An agent in a room can ask you something, and you answer with a click.** When it is stuck on a choice that is yours, it ends its reply with a question and two to five options. A button sends exactly what stands on it, only to that agent, which then goes on. The list of rooms, the tab and your desktop show that somebody waits for you. Agents learn of it on their first turn in a room.
- **Hear when a long run has ended.** After a run or a turn in a room of more than a minute, a message on your desktop says that the agent has finished or failed. It names the agent and the room or the folder, never what was written. `notify_after_s` sets how long is long, `0` turns it off.
- **Install Parlens with one line, without Python.** The line in the README gets everything that is needed, asks which folders and apps you want to use, and leaves a Parlens that you already have alone.

### Fixed

- Parlens installed with uv or pipx finds them for an update also when it was started from a menu on macOS or Linux, where the `PATH` is short.
- After an update Parlens names the right command for new ready commands: `parlens connect claude-desktop` if Parlens is connected there. `parlens connect claude`, which it always named, would also have added Parlens to Claude Code.

### Changed

- `parlens init` asks less: only for folders, the menu entry and your apps. The npm tools are on (`--no-npm` turns them off), and the viewer uses port 8765 (`--port` for another one). Running it again keeps both as they were.
- If another program uses the port, Parlens takes the next free one: at `parlens init`, and also later, when the service starts. Apps that are open find it there. Until now it only told you to change `config.json`.
- Cursor is called Grok Build now, and so it is in Parlens. `parlens connect grok-build` adds Parlens to it; `cursor` still works. Its terminal tool is shown with its name and logo, no longer as `grok-shell-parlens`.
- The button for a new version appears sooner: Parlens now asks PyPI whenever you open the viewer (at most once in ten minutes), and every four hours while it stays open. Until now it asked once a day. `"check_updates": false` still turns it off.
- While Parlens updates itself, the page shows which step it is at. Afterwards it names all kinds of apps to restart, not only Claude, and says so if there are new ready commands to fetch.

## 4.1.0

### Added

- **Let your agents debate: `/parlens:debate`.** The other agents answer your question, then look for errors in each other's answers, without knowing whose they are. In the end you hear who was right and how that is known, and what stays open. It uses about twice the quota of `/parlens:ask-others`. Run `parlens connect claude` once more to get the command.
- **Your agent can look up what was said before.** Ask for example "What did Codex say about the login last week?": `agy_conversations` now finds past conversations by their words and reads them from Parlens's own log, without starting an agent.
- **A finished background task isn't forgotten.** When a task has ended and its result was not fetched, a line below the next Parlens answer says so, once. It only names the agent and the task, and it can't wake up an app that is doing nothing.
- Rooms: the form for a new room has a × in its corner, and `Esc` closes it too. What you typed stays.
- Rooms: the **Note** button says what it does: the message is saved without a reply, and the agents read it on their next turn.
- Parlens sends its logo and its web address to the app it is connected to. Whether the logo is shown depends on the app.
- The README says plainly that Parlens collects no usage data.

### Changed

- `agy_conversations` shows a conversation only if all folders it was ever in are allowed. Until now it listed every conversation with the beginning of its first question. Agents that Parlens started no longer get this tool.

### Fixed

- `agy_conversations` also finds a folder on Windows that is written with `/`.
- Claude's token count now includes the helpers (subagents) that Claude starts. With helpers in the background it also left out most of Claude's own work, so it could be far too low. Counts that are already in the log stay as they are.

## 4.0.0

### Added

- **OpenCode is the fourth agent.** It brings the models of many providers, such as DeepSeek, OpenRouter or Ollama on your own computer, with the keys you gave it; Parlens never sees them. It works in rooms (`@opencode`), in `ask_agent` and `ask_agents`, and for reviews, read-only unless you allow more. A new model needs no update of Parlens.
  - Parlens never runs OpenCode on a model that nobody chose. Choose one in the room, in your request, or with the new setting `opencode_model`.
  - Read-only is enforced by OpenCode with rules from Parlens. Before it starts, Parlens asks OpenCode whether these rules are in force, and otherwise doesn't start it.
  - It can look into the project's git history (`git log`, `show`, `diff`, `blame`, `grep`), also read-only. Parlens runs these commands for it and leaves out what `.env` files contain.
  - Like the others it runs nothing that a project brings along: no plugins, no MCP servers, and on Windows no `git.exe` that lies in the folder.
- Rooms: a long list of models is grouped by provider and has a search box. For a free model the settings say that its provider may learn from what it is sent.
- `parlens doctor` checks OpenCode.
- **Parlens can update itself.** When a newer version is out, the viewer shows a button for it next to the search box; `parlens update` does the same in a terminal. For this Parlens asks PyPI at most once a day while the viewer is open; `"check_updates": false` in `config.json` turns that off. Nothing is installed unless you ask for it.

If you use the ready commands in Claude, run `parlens connect claude` once more, and they know OpenCode too.

### Fixed

- `parlens service stop` and `restart` could end with an error, and a restart then left the service off, if it ended in the middle of an answer.
- Rooms: a long name of a model no longer hides what the agent may do (`read-only`, `can edit`).
- An answer is no longer lost when an agent reports its tokens in a form that Parlens doesn't know.
- A setting of the wrong kind in `config.json`, such as a number for `default_model`, gives a clear message instead of an error in the middle of a call. `max_output_chars: 0`, which cut every answer away, is refused.

## 3.5.2

**Please update, above all if you open projects that you got as an archive (a zip, for example).** Until then don't let agents look into such a project. Projects from `git clone` are not affected.

### Security

- A project from a stranger that came with its `.git` folder could start programs through Claude or Codex, also read-only. Parlens now looks at it first, and starts neither there until you trust the project with `parlens trust`.
- Rooms: a message could contain lines that an agent took for a message from you.
- The commands that Parlens gives you to paste, and `parlens connect` on Windows, now cope with every sign that the name of a folder can have.
- The viewer no longer answers requests that come from other websites. They couldn't read anything, but could make Parlens start programs.

### Fixed

- Folders with a curved apostrophe in their name (`Anna’s project`): the command to allow them didn't work in PowerShell.
- Windows: a helper program that was stopped could leave another one running.

## 3.5.1

### Fixed

- When Parlens was killed (a crash, or ended in the Task Manager), an agent it had started could work on unseen and change files. Agents now end with Parlens. What an agent left running on purpose, like a dev server, goes on once the agent is done.
- After such an end, a question in a room stayed without an answer and without a word about it. The room now says which agents had not answered yet, and whether they may already have changed files.

## 3.5.0

### Changed

- Parlens now tells your app what each of its tools does: whether it only reads, can change something, may be repeated, or goes online. In Claude Code's plan mode another agent can now review your plan; before, Claude Code refused every tool of Parlens there. Claude Code also runs several reading tools at the same time. **Codex and Antigravity (in `auto` mode) now run the reading tools without asking you**, among them `analyze_files`, `adversarial_review`, `deep_search` and `ask_agents`, which use the quota of other agents but can't change your project. The README says how to be asked anyway.

## 3.4.0

### Added

- The ready commands also show in the Code tab of the Claude desktop app, where those of 3.3.0 were missing: `/parlens:review-plan`, `/parlens:review-changes` and `/parlens:ask-others`. You can write a whole note after them, and only you can start them. `parlens connect` adds them to Claude; if you have Parlens already, run `parlens connect claude` (or `claude-desktop`) once more. `--no-commands` leaves them out.

### Fixed

- The viewer in English said "1 steps" and "1 messages".

## 3.3.0

### Added

- Ready commands, which you pick from the menu of your app instead of typing the request: *Review this plan* lets another agent look for faults in a plan before any code is written, *Review my changes* does the same with your git changes, and *Ask the others* puts the question at hand to the other agents and compares their answers. In Claude Code type `/` and look for `review_plan`, `review_changes` and `ask_others`. Other apps show them if they support MCP prompts.
- The viewer shows how much of each agent's quota is left and when it is renewed, at the bottom of the menu; a click shows every limit. Looking costs no quota. Antigravity is asked directly and Codex's numbers are from its last use on this computer. Claude's are from its last run through Parlens, so what you use in the Claude app is missing there; the time they are from stands next to them.

## 3.2.0

### Added

- Read-only Antigravity can look into git's history, search the project and list its files. It may still run no command: Parlens runs plain git commands that only read (`git log`, `show`, `diff`, `blame`, `grep`, `ls-files` and a few more) and hands it the output. So `deep_search`, reviews and rooms get answers from Antigravity that needed Claude or Codex before. Searching and listing files work without a git repository too. Needs git 2.31 or newer and a current `agy`.

### Security

- `adversarial_review` with `changes` (new in 3.1.0): a project of a stranger could name another project on your computer as the place of its git history, and the reviewing agent then got parts of that one to read. Parlens now refuses a history that lies outside of the project. Linked worktrees and submodules still work.

### Fixed

- `parlens allow` and `parlens trust`: two of these commands at the same moment could lose one of the folders.

## 3.1.0

### Added

- "Let Codex review my changes": `adversarial_review` has a new option `changes`, with which Parlens collects the git changes itself: `auto` (on a branch all its work, on the default branch what is not committed), `uncommitted`, or a branch or commit to compare with. The app that asks no longer has to read and pass on the diff, and Antigravity, which can't run git in read-only mode, sees the same as the others. The answer begins with what was sent and what was left out: files that may hold secrets (`.env`, keys), binary files, and what is too large.
- `parlens trust <folder>`: the agents may use the hooks, MCP servers and settings that this project brings along (see Security).

### Security

- A project's own files could start programs on your computer as soon as Parlens let Antigravity look at it, also read-only: hooks and MCP servers in `.agents`. Antigravity is no longer started in such a project until you say that you trust it, with `parlens trust` or in Antigravity itself.
- Claude ran the hooks in a project's `.claude` folder when it was allowed to change files. It now leaves out the settings of a project you haven't trusted, in Claude Code or with `parlens trust`, and says so in the answer. Read-only runs of Claude, and all of Codex, never ran them.

  If you used an older version on projects of strangers, update.

## 3.0.2

### Changed

- Viewer: in the theme Plain, the buttons below the menu (Themes, Auto-scroll and the language) have a border.
- Viewer: the message box of a room grows with its text.
- Viewer: a call you cancelled no longer counts as failed in the list of conversations. The filter "Errors & Cancelled" still finds it.
- Viewer: changing the theme or the language keeps your place in the messages.
- `parlens autostart` with the Python from the Microsoft Store says that it can't work there. It reported success, but nothing started.

### Security

- Windows: Parlens looked for `git`, `npm`, `agy`, `claude`, `codex` and `taskkill` in the current folder first. MCP clients start it inside the open project, so a project from somebody else could have run a program of its own that way. Update if you open projects you don't know.

### Fixed

- Stop and the watchdog had no effect on Windows if its `taskkill` hung or failed; the agent went on working.
- Antigravity's finished answer was lost if the program then took more than 30 seconds to end.
- Viewer: confirming "Delete" or "Rename" could change another room, if the room had been deleted in another window while the question was open.
- Viewer: text you had typed in a room but not sent moved along to the next room you opened. It now stays with its room.
- Rooms: after stopping one agent, the next one was told that it "went first but did not finish", also for a message it had never begun, and could start while the stopped one was still ending.
- `npm_run`: cancelling the call now stops npm. It went on for up to ten minutes, and the same task could not be started again.
- `parlens connect`: moving an app to another installation of Parlens dropped settings of the entry, such as `timeout`, for Claude Code and Antigravity CLI, although it said they stay.
- `parlens connect claude`: if the change failed, the old entry could be gone. It is put back, and there is a copy of the file (`.claude.json.parlens-bak`).
- `parlens connect codex` stopped with a Python error if `config.toml` had been saved with a byte order mark, as some Windows editors do, or if the entry had unusual settings.
- `parlens init` offered no app at all if the settings file of one of them could not be read. It now names that file and offers the others.
- The list of changed files could show untouched files that git ignores as new, if an agent deleted all others or git's own folder.
- Rooms: the menu of Codex models stayed empty if Codex failed to list them once.
- `agy_models` and the room settings failed if the first allowed folder was gone, for example on an unplugged drive.
- The service sent its token to another program that held its port and answered at `/api/health`, and then named the wrong reason for not starting.
- Viewer: on a phone, the settings of the middle agent of a room were cut off. In the theme Chat, the numbers of a room stayed on the page of the npm logs. Escape in an agent's settings lost the keyboard's place.

## 3.0.1

### Changed

- Viewer: in the theme Plain, every message now has a box of its own. Whoever asks (an app, or you in a room) is on the right in blue, the answers are on the left.
- Viewer: in the theme Chat, the sign of the agent is at the top of its message, beside the name.
- Viewer: the button that hides and shows the menu on the left looks like a button, its arrow shows what it will do, and it says "Menu" while the menu is hidden.

### Fixed

- The Claude desktop app was shown as "local-agent-mode-…" without its logo, also in earlier conversations. It is Claude now. Without this, `ask_agents` also asked Claude when Claude itself was asking, and Claude's messages in a room counted as a guest's.

## 3.0.0

Nothing you have set up needs a change. The viewer looks different, which is why this is 3.0.0.

### New

- Viewer: a new look, and three themes to choose from under "Themes": Plain (dark, dense rows), Soft (light, wide cards) and Chat (dark green, bubbles). If you had chosen the light theme, you now get Soft; the dark one is now Plain.
- Viewer: the rooms are a list on the left, like the conversations. Beside a room you see its agents with their settings, the files they changed, and how many tokens and how much time they used.
- `parlens connect` adds Parlens to Claude Code, Claude Desktop, Codex, Cursor or Antigravity CLI, so you no longer edit their files yourself. `parlens connect <app> --remove` takes it out again. `parlens init` offers it for the apps it finds.
- `ask_agents` puts one question to several agents at the same time and returns all their answers. They can't change files, and if one of them fails, the others' answers still come.
- Rooms: while several agents work, each one has its own Stop button. The others go on.
- After a task in `accept-edits` or `auto` mode, the answer, the room and the viewer list the files that changed meanwhile, also if the agent was stopped or failed.

### Changed

- Viewer: a message shows who wrote it, the time, the duration and the tokens. Model, tool, effort and the like are under "Details", which appears with "Copy" when you point at the message.
- Viewer: up to five npm logs are buttons instead of a menu, and warnings and errors in them are coloured.
- Viewer: the conversation list no longer shows the beginning of the first message. It appears when you point at a conversation.

## 2.9.0

### New

- `parlens init` offers to add Parlens to the Start menu (Windows), `Applications` (macOS) or the application menu (Linux). If you already have Parlens, run `parlens shortcut` once instead.
- `parlens init` says how to open the viewer, and how to run Parlens if the `parlens` command is not found (often after `py -m pip install` on Windows).
- macOS and Linux: if Claude or Codex is only found through your terminal's `PATH` (nvm, for example), the setup `parlens init` prints for desktop apps passes it on, and `parlens doctor` mentions it.
- `parlens doctor` and the service log warn if `viewer_host` opens the viewer to your network.

### Security

- Antigravity's read-only and folder rules were left out for new conversations if `agy --help` had failed once.
- Rooms: a message can no longer contain lines that look like a message of yours to the agents.
- The room tools only show and use rooms whose folder is allowed.

### Fixed

- A finished answer was lost if the agent had left a program running, such as a dev server, or did not end itself: Parlens waited until the watchdog stopped it. It now returns the answer, and the program goes on.
- Stop had no effect on Windows if the agent itself had already ended and only a program it started was still running.
- Windows: Parlens could take itself for a part of an agent it had started, and refuse to work, when Windows gave the id of an ended program to that agent.
- Viewer: the search now finds text anywhere in your conversations, not only at the start of the first request, and the conversation you are reading stays open while you type.
- Viewer and `agy_stats`: answers that failed count as errors, no longer as responses.
- Viewer: the room and npm log pages fit the window without a second scrollbar, and room messages use the whole width on a phone.
- `deep_search` and `adversarial_review` sent Antigravity into the git history, which it can't read in read-only mode. Their descriptions now say to choose Claude or Codex for that.
- Without Antigravity (or with it turned off), `ask_agy`, `ask_agy_start`, `agy_models` and `agy_compact` are no longer offered.
- Rooms: an agent that had missed more than about 1,000 messages could not answer there any more.
- Rooms: if an agent fails in the middle of a reply, what it had written stays, and the error no longer shows raw program output.
- Rooms: a message that the running turn already reads is no longer shown as waiting, or answered twice after an error.
- When Antigravity's quota is used up, the same model is no longer tried again, and `blocked_model_patterns` also holds for fallback models with another effort.
- An allowed folder that is created or connected after the start works without a restart.
- Claude's replies no longer contain text of its subagents when a task is stopped, and no longer name a subagent's model.
- `agy_conversations` no longer lists the sessions of rooms.
- macOS: a service started at login by `parlens autostart` now says why it could not start. Run `parlens autostart` once more to get this.
- Viewer: events that arrived during a lost connection could be missing in the open conversation.
- Viewer: code blocks marked `c#`, with a title, or containing other code blocks are shown correctly.
- Viewer: exporting a log search without a match no longer saves the "nothing matches" text, changing the language works without a connection, and some texts were English on the Turkish page.
- Finished tasks leave the list after an hour even if no new one starts.

## 2.8.0

### New

- `parlens shortcut` also works on Windows (Start menu) and macOS (`Applications` in your home folder), not only on Linux.
- macOS: if the service can't start after a click on the shortcut, a message says why.

### Fixed

- Viewer: the label at the top left said "Live" while the Parlens service was off, because an MCP server then keeps the page open. It now says "Service off".

## 2.7.1

### Security

- Antigravity stays in its folder in `plan` and `accept-edits` mode. Before, it could also read files in the system's temp folder, and change them in `accept-edits`; and it could reach everything if your own Antigravity settings had access outside the workspace turned on.
- README: corrected what each agent can reach outside the allowed folder. Codex can read any file you can read, in every mode, and `auto` lets Claude and Antigravity read and write everywhere.

### Changed

- The PyPI page describes all of Parlens and links to the repository, the issues and this changelog.
- Source checkout: the old `canli_izle.bat` is gone; `Parlens-Service.bat` does the same and more.

## 2.7.0

### New

- `parlens autostart` starts the service when you log in, on Windows, macOS and Linux; `parlens autostart --remove` turns it off. It is off unless you turn it on.
- Linux: if the service can't start after a click on the menu entry, a desktop notification says why. Run `parlens shortcut` once more to get this.
- README: how to install on Linux and macOS, where plain `pip` is often missing or refused, and how to update and uninstall Parlens.
- Viewer: search and export work on every tab. They now apply to the open room or npm log; before, they always meant the live stream.
- Viewer: a notice appears when the connection to Parlens is lost.

### Fixed

- Without agy, `analyze_files`, `adversarial_review` and `deep_search` failed unless an agent was named. They now go to Claude or Codex, and `parlens doctor` no longer calls the setup broken.
- Viewer: several texts were hard to read in the light theme.
- Viewer: the keyboard focus was hardly visible, got lost when the page redrew a button, and went into the hidden menu. The width of the menu can be changed with the arrow keys.
- Viewer: errors when cancelling a job, stopping a room, changing its members or settings, copying, or loading a conversation or log were not shown.
- Viewer: errors and room notes were in English on the Turkish page, and some texts stayed in the old language after switching. Notes already written in a room stay as they are.

## 2.6.0

### Security

- Another website could show the viewer inside its own page and trick you into clicking "Always allow" on a folder question. The viewer can no longer be shown in a frame.
- agy could change files in read-only `plan` mode if your own agy settings allow terminal commands or MCP tools. Both are now always refused in `plan` mode.
- An agent started by Parlens no longer gets the npm tools: a read-only one could change files through a project's scripts.
- `parlens init` offered your whole home folder when run there without a `Projects` or `Desktop` folder, for example on a Linux whose desktop folder has another name. It now finds that folder, and otherwise offers none.
- A setting written as text, such as `"allow_agy_slash_commands": "false"`, counted as true. It now means what it says.

### New

- Rooms can be renamed and deleted. A deleted room is moved to `rooms/deleted` in the log folder, so you can still get at its messages.
- Rooms show who each message went to, and the full path of the room's folder. `room_list` names the members.

### Fixed

- Rooms: a name typed in a message (`@codex`, `@all`) was ignored, and the message went to the selected button. The names now decide, and the buttons show it while you type. `support@claude.ai` or `@claude's` is not a mention.
- Tokens of a continued agy conversation were counted again with every turn. New calls are counted once; what is already in the log stays as it is.
- Calls an app waits for (`ask_agy`, `ask_agent`, `analyze_files` and the like) could not be cancelled, and their agent went on working, and changing files, after the app had cancelled the call or was closed. They now have a Cancel button in the viewer and end with the app.
- `agy_compact` did not compact: current agy versions took the command as an ordinary message.
- Rooms: if the list of rooms could not be read, creating a room replaced it and all other rooms were gone. It is now never written over, and you are told what is wrong.
- Rooms: an agent could stay "working" for good after an error at the start of its turn.
- Rooms: a message written after a crash could be lost together with the half-written one before it.
- agy's task was run again on a fallback model if agy failed and a file it had read mentioned a rate limit.
- `parlens viewer --port` could stop the viewer on the port from the config. An empty `service.token` kept the service from starting.
- The service's own log was listed under npm logs.

### Changed

- Errors in a room appear in the page instead of a browser message box.
- The answer of a call that the app stopped waiting for can still be fetched: `ask_agy_list` shows its job, `ask_agy_result` returns it.
- When agy may not run a command in `plan` mode, it is now told so and answers without it, instead of often ending without a reply.
- A wrong type in the config, such as text for `blocked_model_patterns`, stops Parlens with a message. Before, such a block was ignored without a word.
- `parlens init` warns about a folder that doesn't exist and about an invalid port.

## 2.5.0

### New

- Linux: `parlens shortcut` adds Parlens to the application menu. It starts the service and opens the viewer; `parlens shortcut --remove` takes it away.

### Changed

- `chat.md`, the text copy of the log, is no longer written unless you set `"chat_md": true`. The viewer never used it, and it took as much space as the log itself. A `chat.md` you already have stays as it is.

## 2.4.0

### New

- Codex can be in a room, next to agy and Claude or instead of one of them: `@codex`. Read-only unless you choose another mode, as everywhere.
- A room has members, two or all three of agy, Claude and Codex, chosen when it is created; agents can also join and leave later. Rooms you already have keep agy and Claude.
- `room_codex_model` sets Codex's model in new rooms (empty: Codex's own default).
- The room screen shows who is in the room, with buttons to add or remove an agent, and a line of settings for each. Codex's models are the ones your account offers. An app that writes into a room through MCP is marked "guest".

### Changed

- Writing to an agent that is not in the room now says so.

- Rooms run Claude the same way as agy, through the code that also serves MCP clients. Claude's room turns are therefore written to the chat log too, as agy's already were; the live stream still leaves out both.
- Rooms: when agy is stopped halfway, what it had written so far is kept as its own message, marked "partial", as for Claude.
- Rooms: a long reply from agy is no longer cut off, and after a switch to a fallback model the message shows the model that really ran.
- Rooms: shorter error messages, without job ids and raw output.

## 2.3.2

### Changed

- When agy is refused a terminal command (it can't ask for approval when Parlens runs it) and ends its turn without a word, it now gets one more turn, with the same permissions, to answer without that command. The viewer marks such a reply with "1 action refused".
- A call that still ends without a reply is now reported as an error, with status `NO_REPLY`, instead of as a successful answer.

### Fixed

- The message for a missing reply only said that a step had failed. It now says what agy wanted to do, that the mode does not allow it, and what you can do. The viewer shows it in its own language.
- Rooms: an agent that wrote no reply counted as done, and the next one was told not to redo its work.

## 2.3.1

### Changed

- Rooms: on an `@all` message to agents that can both write, `room_all_first` always goes first, also when it is busy and the other one is free.
- Rooms: if the agent that went first on such a message failed, the next one is told so instead of being told to only check its work.

### Fixed

- Rooms: two `@all` messages sent while the agents were busy with separate tasks could leave both waiting for each other until Stop was pressed.
- Rooms: pressing Stop just as a turn ended cancelled the next message to that agent.
- Rooms: an agent that was just starting could read, and act on, an `@all` message it had to wait for.
- Rooms: an agent switched from read-only to a write mode while an `@all` message was waiting for it could change files at the same time as the other agent.

## 2.3.0

### New

- `ask_agent`, `ask_agent_start` and the optional `agent` of `analyze_files`, `adversarial_review` and `deep_search` can also hand work to Codex. Read-only unless asked otherwise, enforced by Codex's own sandbox. It appears when the `codex` CLI is installed; `disabled_agents` turns it off, `codex_path` says where it is.
- The viewer shows Codex's work under its own name and logo.
- `parlens doctor` checks that Codex is signed in and warns if `CODEX_API_KEY` is set.

## 2.2.0

### New

- `ask_agent` and `ask_agent_start` hand work to Claude as well as to agy, so Codex, agy or Cursor can call Claude. Read-only unless asked otherwise. They appear when the `claude` CLI is installed; `disabled_agents` turns an agent off.
- `analyze_files`, `adversarial_review` and `deep_search` take an optional `agent` (default: agy, as before).
- agy can be the one who calls: `parlens init` prints the `agy mcp add` command, and the viewer shows it as Antigravity.
- The viewer shows which agent did the work, with its own name and logo.
- `parlens doctor` checks that Claude is signed in and warns if `ANTHROPIC_API_KEY` is set.

### Changed

- While an agent may change files in a folder (`accept-edits` or `auto`), a second one there is refused instead of overwriting its work. Read-only calls are never held back.
- `ask_agy_list` and `agy_conversations` also show the agent of each line.

### Fixed

- Claude in a read-only (`plan`) room could still change files with a shell command, because Claude's own plan mode only stops its file tools. Read-only is now enforced by Claude Code's permission check.
- Agents could call each other in circles and burn quota: with Parlens also set up as an MCP server in agy, Claude -> agy -> Parlens -> agy had no end. An agent that Parlens runs can no longer start others through Parlens.

## 2.1.0

### New

- `parlens init` also prints the setup for Codex (with a longer tool timeout: Codex stops a tool after 60 seconds by default) and Cursor.
- `parlens doctor` checks that agy really works and is signed in, whether the `claude` CLI is there, and whether the running service has the same version and log folder.
- Parlens has its own logo in the viewer and the browser tab.
- The viewer works on narrow screens (the menu slides in) and with the keyboard alone, and its controls have labels for screen readers.

### Fixed

- Events were lost or mixed up in `chat.jsonl` and `chat.md` when several Parlens processes (Claude, Codex, the service) wrote at the same moment on Windows. Writers now take turns with a file lock, which the system frees if a process crashes. If a process hangs with it, the others continue after 2 seconds.
- A line left half-written by a crash no longer swallows the event after it.
- A message with a broken emoji (half of a surrogate pair) is logged instead of dropped.
- Linux and macOS: other users of the computer could read the log folder and the service token. New log folders, and existing ones in `~/.parlens`, are now private. For a log folder you chose yourself, `parlens doctor` says if others can open it.
- Linux and macOS: stopping agy or Claude also stops child processes whose parent has already exited.
- npm tools: projects with the same folder name no longer share a log file, a task that times out is stopped with its child processes, and the same task can't run twice at once in a project.
- `parlens service start --open` on a Linux server without a desktop prints the address and the SSH command instead of starting a text browser.
- Rooms: agents got only the first 2,500 characters of each message, so a question after a long pasted log never reached them. New messages now go in full; only older history on an agent's first turn is shortened.
- Rooms: a message that could not be sent was lost; it is now put back into the text box with the reason.
- The viewer no longer drops your text selection when something new arrives, and downloads only new room messages.
- `*` inside inline code and in `2 * 3 * 4` no longer turns into italics.
- The service's own log no longer shows up in the viewer's npm Logs tab.
- `parlens service start` shows the reason when the service crashes before it can open its log.

## 2.0.2

### Fixed

- Security: **`plan` mode is now really read-only.** agy drops plan mode when it continues a conversation, so a follow-up (`conversation_id`) or the second turn in a room could edit files. Parlens now also gives agy a rule that forbids writing files in `plan` mode. To let agy edit, use `accept-edits`.
- Prompts longer than about 32,000 characters failed on Windows. Prompts now go to agy through stdin, which also keeps them out of the process list on Linux and macOS.
- A prompt over 180,000 bytes is refused with a clear message. agy cuts such a message without an error, and its end (often the actual request) was lost.

## 2.0.1

### Changed: please read before updating

- **Only the folders you allow.** Without `allowed_roots`, Parlens used to allow your whole home folder. Now it allows only the folder it was started in, and nothing if that is your home folder or above it. Add folders with `parlens allow <folder>`.
- **A `config.json` in the current folder is no longer read.** It could be your project's own file and replace your settings. Use `~/.parlens/config.json`, or set `PARLENS_CONFIG`.
- **A broken config stops Parlens** with a message that names the file, instead of silently using the defaults.
- Needs `mcp` 2.3 or newer (pip installs it).

### New

- **Folder permission dialog.** When an agent asks for a folder that isn't allowed, you are asked in your MCP client (if it supports elicitation) or in the viewer: this session, always, or deny.
- `parlens allow [--remove] [folder]`. Running servers pick up the change without a restart.
- **The calling app has its own name and logo** (Claude, Codex, Cursor or any other MCP client) in the viewer, `chat.md` and rooms. Before, everything was shown as Claude.
- The target model is labelled "Target: ...", so it can't be read as the caller's model.

### Fixed

- Security: a crafted message could run as code in the viewer when you clicked Copy. The viewer now also sends a Content-Security-Policy.
- Copy did nothing for messages with an apostrophe.
- The result of a job that ran longer than an hour could be lost.
- Stop could miss a room turn that was just starting.
- Creating a room accepted blocked or invalid models; an effort chosen together with a model was ignored.
- macOS: `parlens service start` could give up although the service was starting (slow DNS lookup).
- `parlens init --roots` saved relative folders, and running it again overwrote your config without a backup.
- Browsers no longer translate names, models and code in the viewer.

## 2.0.0

First release on PyPI.
