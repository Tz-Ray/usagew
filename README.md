# usagew

A small always-on-top desktop widget that shows how much of your **Claude** and **Codex**
subscription limits you've used, and every agent session running right now.

![usagew showing Claude and Codex usage with live sessions (demo data)](docs/screenshot.png)

- **Limits, exactly as your plan has them.** Claude: the 5-hour session window on Pro/Max,
  then the weekly limit, then any per-model weekly limit the server reports. Ultra plans have
  no 5-hour window, so the week is on top. Codex: its 5-hour and weekly windows. Each row shows
  % used and the time until it resets. It turns amber or red when the server says you're close.
- **Live.** With the optional status line tap (below), Claude numbers update after every
  response, so you see each 1% as it happens. Codex numbers update after every Codex turn.
  Between those updates the widget asks Claude's usage endpoint every minute while agents are
  working (every few minutes if the status line already delivers every meter). It asks Codex
  only while none of your own Codex sessions are running, because their logs already carry
  the numbers.
- **Light, even when busy.** Everything is cached between ticks. With 60 sessions running at
  once (45 of them working, 180 live subagents), the collector takes about 4 ms per 2-second
  tick, roughly 0.2% of one core. If there are more sessions than fit on the screen, the
  provider with the most rows folds the rest into "+N more sessions".
- **Every running agent:** each Claude Code session (terminal, VS Code, remote control,
  `claude -p`) and each Codex process. A session shows as **working**, **needs you** (waiting
  for a permission or answer) or **idle**. Its running subagents and workflows are listed under
  it, a workflow with its progress (for example "3/5 done") and its running agents. A session
  whose agents keep working after it returned to the prompt counts as working. More than two
  idle sessions fold into one row.
- **WSL-aware.** On Windows it also reads every *running* WSL distro, by piping the collector
  into `wsl.exe`. Nothing has to be installed inside WSL, and it never starts a stopped distro.

## Requirements

- Python 3.8+ with tkinter. On Windows, the python.org installer includes it.
- Claude Code and/or the Codex CLI, logged in with a subscription (Pro, Max, Ultra, Plus,
  Pro Lite…). The widget only reads what those tools already keep on disk.

## Run it

Windows (no console window):

```
pythonw usagew\widget.pyw
```

macOS / Linux:

```
python3 usagew/widget.pyw
```

To start it at login on Windows, right-click the widget and tick **Start with Windows**.

## Controls

| Do this | To |
| --- | --- |
| Drag anywhere | Move it. It snaps to screen edges and grows away from the edge it's anchored to |
| Double-click | Show or hide the session list |
| Hover a row | See details: exact reset time, pace, when it was last updated, a session's title, folder and subagents |
| Right-click | Refresh now, send to back / bring to front, hide idle sessions, pace marker, always on top, theme, text size, opacity, start with Windows, open a session's folder, quit |

The theme follows the Windows taskbar (light or dark) unless you pick one.

## Live Claude updates (optional, recommended)

Claude Code passes its status line command the same usage numbers `/usage` shows.
`usagew/statusline_tap.py` saves just that part (`rate_limits`, nothing else) to
`~/.claude/usagew/rate_limits.json`, and the widget picks it up within two seconds.

In `~/.claude/settings.json`, either:

```json
"statusLine": {"type": "command", "command": "python3 /path/to/usagew/statusline_tap.py"}
```

or, to keep the status line you already have, put your old command after `--`:

```json
"statusLine": {"type": "command", "command": "python3 /path/to/usagew/statusline_tap.py -- <your old command>"}
```

If your status line is a Python script, you can instead call `statusline_tap.save(payload)` from it.

## How it works

`usagew/collector.py` gathers everything for one machine and prints JSON (`--once` or `--stream`).
The widget runs one collector in-process and one inside each running WSL distro.

| What | Where it comes from |
| --- | --- |
| Claude limits | the status line tap, plus `GET https://api.anthropic.com/api/oauth/usage` (the endpoint behind `/usage`) using Claude Code's local login |
| Codex limits | `rate_limits` in `~/.codex/sessions/**/rollout-*.jsonl`, plus `codex app-server` → `account/rateLimits/read` |
| Claude sessions | `~/.claude/sessions/<pid>.json` (Claude Code's live-session registry), checked against the running process |
| Claude subagents | `~/.claude/projects/*/<session>/subagents/*.meta.json` that aren't finished, minus those the session's transcript says were stopped |
| Claude workflows | each run's `journal.jsonl` in `<session>/subagents/workflows/<run>/`, until `<session>/workflows/<run>.json` says it ended |
| Codex sessions | running `codex` processes, matched to their rollout log for working/idle and the thread name |

When two sources disagree about the same window, the higher reading wins, because usage only
goes up within a window. A later reset time means a newer window.

## Privacy and security

- The widget's own code makes one kind of network call: the Claude usage request above. It
  never follows a redirect, so the token can't be forwarded anywhere else. There's no telemetry.
- The Claude login token is read only to make that request. It's never written, logged,
  printed or refreshed: refreshing would rotate the login under Claude Code. If it has expired,
  the widget waits for Claude Code to renew it.
- The widget never reads Codex credentials. For Codex usage it starts the Codex CLI
  (`codex app-server`) and asks it, and only while no other Codex process is running on that
  machine. Like any Codex start, the CLI may refresh its own login and make its own network calls.
- Session files and collector output are treated as untrusted. Snapshots are type-checked and
  size-capped before use. **Open folder** only opens a path that is plainly an existing local
  folder, never a file, URL or network share. Inside WSL the collector runs as `python3 -I`
  from your home folder, so files in the launch folder can't be imported.
- No API keys are used, and `ANTHROPIC_API_KEY` / `OPENAI_API_KEY` are removed from the
  environment of anything the collector starts.
- Settings and a small log live in `%APPDATA%\usagew` (Windows) or `~/.config/usagew`.

## Settings

Most settings are in the right-click menu. The rest are in `settings.json`:

| Key | Default | Meaning |
| --- | --- | --- |
| `width` | `290` | Width in pixels at 100% scaling. It grows if the content needs more |
| `idle_collapse` | `2` | More idle sessions than this, per provider, fold into one row |
| `wsl` | `"auto"` | `"auto"` = every running distro, `"off"`, or a list of distro names |
| `claude_poll_s` | `[60, 180]` | Usage endpoint interval in seconds while agents are busy / idle (30 s minimum) |
| `codex_poll_s` | `[60, 300]` | The same for Codex, which is only asked while none of your Codex sessions run |

A value of the wrong type is ignored, and the default is used instead.

## Limitations

- The Claude usage endpoint isn't a public API, so it could change. The widget shows whatever
  meters it returns and falls back to the status line numbers.
- One account per provider is assumed. Readings from every machine are merged.
- On Windows, a Codex process's folder can't be read, so it's matched to its log by start time.
- The macOS code paths (keychain login, Finder) are written but untested.
- While the widget runs, each WSL distro it reads stays up. Its collector exits after 15 idle
  minutes so the distro can shut down, and the widget reconnects once the distro is running again.

## Development

```
python3 -m unittest discover -s tests      # unit tests, synthetic data only (widget tests need tkinter)
python3 usagew/collector.py --once         # what the collector sees on this machine
pythonw usagew\widget.pyw --demo           # made-up data, for layout checks and screenshots
pythonw usagew\widget.pyw --demo --many    # more sessions than fit on a screen
```
