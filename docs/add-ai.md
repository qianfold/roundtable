# Add another AI

Roundtable includes Claude Code, Codex, Gemini and DeepSeek. To add a **fifth seat** for another tool, place a plugin in the `plugins` folder and restart Roundtable. A JSON file works for a command-line tool that can answer one prompt and exit. Use a Python plugin for other integrations.

To change how **the existing Codex seat** connects, use **Settings → Models & permissions → Codex connection**. Auto-detect, Codex desktop, Local Codex and Direct API all use the same seat. Direct API accepts text only. It needs no plugin or local Codex installation.

## Try a fifth seat without an account

1. Under **Settings → Add another AI**, open the examples folder and the plugins folder. Copy `echo-test.json` from the examples to `plugins`.
2. Quit Roundtable completely, then start it again. The plugin should show **Loaded**. With Python available and all four built-in seats installed, the participant list will now have five entries.
3. Select only the echo seat (`回声`), choose **Direct** and send `hello`. It returns a character count and the start of its input locally. It does not contact a model.
4. To disable the test, rename the copy to `_echo-test.json` and restart. Keep the original in the examples folder.

## Connect a real tool

1. In PowerShell, test a one-shot command such as `mycli -p "Hello"` or `"Hello" | mycli -p`. Check `mycli --help` for model selection, read and write permissions, output format and session handling. Sign in using the tool's own supported method.
2. Copy `my-cli.json` from the examples folder into `plugins`. Rename the copy to `mycli.json` and edit it for your tool. Keep credentials out of this file.
3. Restart Roundtable. **Settings → Add another AI** shows whether the plugin loaded and any errors. An installed tool appears in the status bar and participant list. If the command is missing, check **Accounts & install** for its installation hint.

## JSON plugin reference

This example runs `mycli -p`, writes the prompt to standard input and reads the response from standard output.

```json
{
  "key": "mycli",
  "label": "My CLI",
  "exe": ["mycli.exe", "mycli"],
  "args": ["-p"]
}
```

Only `key` and `exe` are required. To let a plugin edit an external file, upload a copy to the shared workspace. Each CLI interprets directory arguments itself. Roundtable cannot verify its sandbox and blocks automatic writes back to a separately selected external original.

| Field | Meaning |
|---|---|
| `key` | Unique identifier of 2–32 lowercase letters, digits, hyphens or underscores. Start with a letter. Reserved names include `claude`, `codex`, `gemini`, `antigravity` and `deepseek`. |
| `label` | Display name. Defaults to `key`. |
| `short` | Short name for the status bar and participant list. Defaults to `label`. |
| `color` | Color in `#rrggbb` format. |
| `exe` | Trusted executable paths or names on PATH. Supports `%APPDATA%` and `~`. For an npm CLI on Windows, use `node.exe` and put the full path to the installed JavaScript entry point first in `args`, `login_args` and `logout_args` where applicable. Batch wrappers and the cmd interpreter are blocked. |
| `install_hint` | Instructions shown if the executable is missing, e.g. `npm install -g my-cli`. |
| `args` | Arguments for every request. |
| `prompt_via` | `stdin` (default) or `arg`. For `arg`, put `{prompt}` in `args`. |
| `read_args` | Extra arguments for read-only requests. |
| `write_args` | Extra arguments when edits are allowed. |
| `models` | Model choices. First entry is the default. Use `default` for the tool's own model. |
| `model_args` | Model arguments, e.g. `["-m", "{model}"]`. Omitted for `default` and `auto`. |
| `dir_args` | One set per authorized directory, including the workspace, e.g. `["--include-directories", "{dir}"]`. |
| `output` | `text` (default), `json` (one object), or `jsonl` (one object per line, last answer wins). |
| `text_field` | Answer field in JSON or JSONL. Defaults to `response`. Use dots for nested keys, e.g. `result.text`. |
| `session_field` | Response field containing the session ID. Use it with `resume_args`. |
| `resume_args` | Arguments to resume a session, e.g. `["--resume", "{session}"]`. A failed resume can start a new session. |
| `login_files` | Paths that exist after sign-in. Roundtable checks for existence only. |
| `login_env` | Environment variable names that indicate sign-in when set. Supply the names only. |
| `login_args` | Arguments for **Sign in**. The command runs in the background. |
| `logout_args` | Arguments for **Sign out**. |
| `env` | Extra environment variables as `{"NAME": "value"}`. Use the tool's credential store for secrets. |
| `note` | Note shown when the executable is available. |

Placeholders include `{model}`, `{session}`, `{workspace}` and `{project}` (the current working directory). Use `{dir}` only in `dir_args` and `{prompt}` only with `prompt_via` set to `arg`. Fields starting with `_` are ignored. Filenames starting with `_` or `.` disable loading.

## Settings and meeting modes

Choose a default model in **Settings → Models & permissions**. In `config.json`, `agents.<key>.path` overrides the executable path and `agents.<key>.models` overrides the model list. Plugins run in the shared workspace and can join Direct, Split, Review, Debate and Workflow. Structured steps require the tool to follow the requested output format. Install the third-party tool yourself, then choose **Refresh**.

## Python plugins

For custom output parsing or a local service, put a trusted `.py` file in `plugins`. See `docs/plugin-examples/example_agent.py`.

- Subclass `CliAgent` and set `SPEC` using the table. Override a method such as `parse_output` for custom behavior.
- For a custom `Agent`, implement `find()` (path or `None`) and `_ask(prompt, workspace, write, timeout, handle, model, key)` (return the reply text). See `Agent` in `agents.py` for optional sign-in, usage, cancellation and session support. A timeout of `None` means unlimited. A positive timeout is in seconds. Use `agents._run` with the supplied `handle` and `timeout` to keep subprocesses stoppable.

Python plugins run code on your computer. Only install files you trust.

## Troubleshooting

- **Could not load**. Check the reported problem, JSON punctuation and duplicate keys. Restart after editing.
- **Loaded but missing from the participant list**. Run `where.exe mycli`. Put the full executable path in `exe` or `agents.mycli.path`.
- **No answer found**. Compare the actual output with `output` and `text_field`. Try `text` first.
- **Timeout**. Check for an interactive confirmation prompt. Use a non-interactive mode that respects the selected read and write permissions.
- **Updates and removal**. The `plugins` folder belongs to your local data. Upgrades and default uninstalls preserve it.
