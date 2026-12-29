# Roundtable (圆桌)

**English** · [简体中文](README.zh-CN.md)

**Ask once. Compare four answers.** Roundtable is an open-source Windows app that brings Claude Code, Codex, Gemini and DeepSeek into one conversation. Let them review drafts anonymously, debate a decision or split a task and check the result.

Keep your usual account or local tool, add direct text APIs, and choose a provider and model for each seat. Plugins can add more participants.

**[Download for Windows / 下载 Windows 版](https://github.com/qianfold/roundtable/releases/latest)** · Windows 10 or 11, 64-bit

[First conversation](#start-your-first-conversation) · [Five modes](#choose-a-mode) · [Switch providers](#switch-providers-from-the-model-picker) · [Add a fifth AI](docs/add-ai.md) · [Troubleshooting](#troubleshooting)

![Four answers side by side in the English interface, with two direct API sources and their model IDs expanded below the participant bar](docs/images/roundtable-debate.png)

*Roundtable 3.2.1 with sample responses and votes. Before sending, expand **Direct API · Text only** to check the source and model ID for each selected direct API seat. Local tools can still contact their own providers.*

## Install or update / 安装或更新

Open **Assets** on the release page. 打开发布页，展开 **Assets**。

| File / 文件 | When to use it / 用途 |
|---|---|
| `Roundtable-<version>-setup.exe` | **New install or upgrade.** The EXE contains the ZIP. Download just the EXE and double-click it. 初次安装或升级，只需下载并双击 EXE。 |
| `Roundtable-<version>-windows.zip` | **Manual ZIP update.** Choose this file in the app’s updater. 使用圆桌的手动更新器时，选择这个 ZIP。 |

For a new installation, choose a dedicated empty folder. To upgrade, select the existing Roundtable installation folder. The installer can download missing runtime dependencies, so the first installation may need an internet connection. Each release lists SHA-256 checksums for both files.

全新安装请选择专用空文件夹。升级请选择原安装目录。首次安装缺少依赖时需要联网。发布页列有两个文件的 SHA-256 校验值。[中文安装指南](README.zh-CN.md#安装)

For a manual update, finish any active meetings, then open **Settings → Startup & service → Update from a package…** and select the Windows ZIP. Keep a copy of any edits to program files. The updater backs up settings, session indexes and conversations before replacing program files. It keeps workspaces, agent projects and plugins. Updates require a local package.

### Start your first conversation

1. Open Roundtable from the desktop shortcut or run `start.bat` in the installation folder.
2. Open **Settings → Accounts & install** to see which agents are available. Sign in to the provider you want to use. You can start with a single agent. To use an API without installing a local agent, go to **Models & permissions**.
3. Select the agent, choose **Direct**, and send a question. To compare two answers, select a second agent before you send. To try **Debate**, ask a question with a real trade-off, such as “For a small Windows app, should the first release use a portable ZIP or an installer? Consider ease of use and upgrades.”

Agents are asked to reply in the language of your question. An explicit request takes priority. For example, “请用英语总结这次讨论” asks for an English summary even when the interface is set to Chinese. Choose **Settings → Appearance** to change the interface language. In Roundtable, a built-in project appears as “Roundtable – Codex” in English or “圆桌 – Codex” in Chinese. Switching languages keeps custom project names, folder paths, and chat history intact. External clients may show the folder name or refresh their project list the next time they register a project or restart.

## Choose a mode

| Mode | What happens |
|---|---|
| **Direct** | Each selected agent answers the same prompt independently. |
| **Workflow** | Agents propose, vote, split the work and integrate it. A separate read-only check can request revisions. |
| **Split** | A lead assigns tasks, agents work in parallel, and the lead checks and summarizes the results. Writing to a Git repository can use a separate worktree for each agent. |
| **Review** | One agent drafts while the others review it. In relay mode, each agent improves the previous agent’s result in turn. |
| **Debate** | Two or more agents answer independently, challenge each other’s reasoning, and vote on proposals. Each agent can approve multiple drafts and mark a first choice. |

Set the review or rebuttal round limit to any positive integer. A review can finish early when all reviewers accept the same draft. A debate can converge on a proposal, ask you for a decision, or reach its round limit. You can inspect the earlier arguments and votes in the same conversation. When a debate question explicitly asks for web research, DeepSeek starts with its available web tools and can check local sources in later steps. If DeepSeek returns only tool-call markup, Roundtable marks the reply as failed. Any public preliminary conclusion appears separately and does not count as a debate response or vote.

In **Options**, Quick starts with two voters and expands on disagreement. Balanced starts with everyone. Rigorous adds a verification pass to debates and requires unanimous proposal selection in Workflow, with manual selection if needed. Blind review randomizes labels and candidate order in fresh voting sessions. It does not remove identities embedded in the content. Scores are advisory. These settings can be saved with a template.

To try Workflow, choose at least two seats, keep write access off and leave **Confirm assignments** on. Review the task list before dispatch. All seats work in the shared workspace. For separate Git worktrees, choose Split. The revision limit includes a final check of the last revision. Quick uses one non-lead reviewer, while Balanced and Rigorous use all non-lead reviewers.

Verification costs additional model calls. The local checks compare quotations against the delivered text and recompute exact decimal arithmetic with parentheses and the four basic operations. Other evidence is reported by reviewers. Check source authenticity, units and assumptions independently.

A time budget of 0 means no per-run limit. A positive budget of up to 1,440 minutes restarts when you resume. Reopen the conversation and use the action under the last message to resume a supported step, fill in a missing review, or continue an unresolved ballot. A resumed debate collects fresh votes if the participants, draft texts or anonymous labels have changed. Sending a new message starts a new turn. Inspect any partial writes before resuming. Isolated worktrees and four-way ties keep their dedicated recovery procedures.

When all seats approve a debate draft, each seat also confirms whether it specifies a single course of action. If the draft still leaves a choice that changes the deliverable, such as PDF or plain text, Roundtable keeps the agreed text and puts each open choice to a vote. A unanimous choice is recorded immediately. Further votes cover only the remaining items. These rounds count toward the rebuttal limit. If the limit is reached with choices still open, Roundtable shows what was decided and asks you about the remaining items.

If Gemini reports an exhausted quota through Antigravity, its card shows the estimated reset time when available. In Review mode, use **Retry this review** on the missing reviewer's card to send the same draft back to that seat. The response appears on the original card. The author and the other reviewers keep their results.

### Advanced workflows

- **Compare answers.** Select **Side by side** above the conversation to see parallel answers in columns. **Tabs** keeps one answer visible at a time. Open a participant’s model menu to give it a role, such as a tester or a reviewer.
- **Reuse a setup.** Choose **Templates → Save current setup as a template…** to save participants, roles, models and permissions. After loading a template, check its sources and reselect the API seats you want. Template exports can include your custom role text. Check the file before sharing it.
- **Work on code in isolation.** In **Split**, enable edits and choose the Git worktree option for a repository. Review the base commit first. Worktrees start from that commit and exclude uncommitted edits. Review the result before merging. If a step fails, the final message identifies the worktrees or commits kept for recovery.
- **Retry a single answer.** In **Direct**, retry a failed seat on its own to keep the other answers. Finish or stop active work before quitting from the Windows tray. Closing the desktop window hides it in the tray.

## Connect agents

| Agent | Setup |
|---|---|
| Claude Code | Use Claude Code, an existing API sign-in or the Messages API. |
| Codex | Keep your desktop setup, use your local Codex sign-in with the app closed, or configure a direct text API. See below. |
| Gemini | Sign in with Google through Gemini CLI, use the running Antigravity desktop app or connect directly to a text API. |
| DeepSeek | Use DeepSeek Harness, DSH NEXT or a compatible API. |

Roundtable detects the agents you already have. You can add others later from **Accounts & install**. Select a model, reasoning level, and optional role for each participant. Reuse a combination of agents, roles, and permissions by saving it as a workflow template.

### Accounts, local tools and API endpoints

Open **Settings → Accounts & install** for a provider's sign-in flow. Complete browser consent or verification in its app. **Models & permissions** lets you switch each seat independently after its current turn. A configured key still needs a successful request to confirm access.

| Seat | Account and local tool | Direct API and default base URL |
|---|---|---|
| Claude | Use Claude Code and sign in with the browser. Auto-detect keeps the desktop check for account login. Local Claude runs the CLI without a window. A configured `ANTHROPIC_API_KEY` or `ANTHROPIC_AUTH_TOKEN` can also run without the app. | Messages via the official Anthropic SDK at `https://api.anthropic.com`. For a gateway that requires the legacy header, choose Messages (x-api-key). |
| Codex | Use the desktop app or existing `codex.exe` login. Auto-detect recognizes API keys and custom providers. Local Codex also works for other CLI sign-ins without a desktop window. | Responses at `https://api.openai.com/v1` or Chat Completions at a compatible service. |
| Gemini | Sign in with Google in Gemini CLI, reuse its `GEMINI_API_KEY` or select the running Antigravity desktop app. Antigravity manages its own login and local service port. | generateContent at `https://generativelanguage.googleapis.com/v1beta`. Enter a bare model ID, without `models/`. For Chat Completions, use the provider's compatible base URL. |
| DeepSeek | Select **Use Harness desktop account** to authorize your signed-in Harness or DSH NEXT app. Local Harness uses `DEEPSEEK_API_KEY` and the installed tool without a window. Auto-detect respects the existing desktop permission. | Chat Completions at `https://api.deepseek.com`. |

#### Switch providers from the model picker

Click a model name on the participant bar. The check mark shows the current model under its source. Choose a different group to change just that seat for the next turn. The current turn keeps its original source. You can keep your signed-in client and multiple APIs at the same time.

**Check who receives the prompt.** Select a direct API seat and expand **Direct API · Text only** below the participant bar. The list shows the selected direct API sources and model IDs. Each listed provider receives the prompt and relevant history. A local client or CLI manages its own connection separately.

Each open window keeps its current selection. Changing a model in another window does not redirect the current draft. If you remove a selected source, Roundtable clears that seat’s check mark. Review the replacement and select the seat again.

1. In **Settings → Models & permissions** choose **Add API source** under Claude, Codex, Gemini or DeepSeek. You can also use **Manage model sources** in the picker.
2. Enter a unique name, protocol, base URL and one or more model IDs, one per line. Enter a key you have permission to use. All seats support compatible Chat Completions and Responses endpoints in addition to the provider-specific options. Match the protocol to your gateway.
3. Select a model to test, then save. The test sends a short request that may be billed. Click the model name to switch back and forth. When two sources offer the same ID, check the source badge before sending. The selected service receives meeting text and relevant history.

**Native sources.** DeepSeek reads the Harness headless model list. A gateway alias can display a short name and send a different full model ID. Desktop-only entries are disabled until available in headless. Authorize the desktop account separately. Codex can also list provider/model pairs declared in local `[profiles]` in `config.toml`. It uses just the selected model, provider and reasoning level. It keeps Roundtable’s tool permissions. Claude Code and Gemini CLI use their current local sign-in. Add additional endpoints with **Add API source**. Antigravity uses the Gemini source list.

Native credentials stay with each client. Named API keys are isolated by source, even at the same URL. Removing a source and saving removes its dedicated key. A changed address requires a new key. After removing a source or replacing its key, reselect it before sending or start a new turn. Direct APIs are text only. Restored templates leave external API seats unchecked for review.

**Use a service or a local port.** Pick **Direct API**, its protocol and a model ID your provider enables. Use a base URL such as `http://127.0.0.1:8080/v1` for a compatible local gateway. Keep the path prefix it requires. Roundtable appends the operation path. Use HTTPS for remote services. On loopback only, you can explicitly select **This local service requires no key**. It sends no saved key. Leave Roundtable's own port unchanged.

1. Enter the key in the password field. **Test connection** sends a fixed short text request using the current form. It does not save settings or send meeting content. A test may incur a charge.
2. **Save**, then explicitly select the API seat in the participant list. Starting a meeting sends text and relevant conversation history to each selected provider, including any quoted material.
3. Direct API is text only. Remove attachments, selected paths and edit permissions for the meeting. Use the local tool for file access, its sandbox or a native project. Restore the previous connection to resume paused work.

Windows Credential Manager separates keys by Windows user, installation folder, seat, base URL and named source. Settings and meeting records do not contain the key. Leave the field blank to reuse the key for the same source and address. **Remove saved key** affects only the active API entry. Moving the installation requires entering keys again. Changing the primary direct address or uninstalling leaves earlier `Roundtable/<provider>/…` credentials in Windows. Verify the address in **Windows Credentials** before removing obsolete entries. API usage and costs are managed by the service provider.

For another independent participant, follow the [fifth-seat plugin guide](docs/add-ai.md).

### Reuse a Codex API sign-in

**Existing local setup.** Keep your current Codex sign-in. If detection fails, run `codex login status` in your own terminal, check that Roundtable can find `codex.exe`, then choose **Local Codex**. For an installation outside PATH, set `agents.codex.path` in `config.json` to its absolute path. A custom provider can use its own authentication. Launch Roundtable with the same `CODEX_HOME` and provider environment. A configured key is verified by the provider on request.

If you are **setting up API key sign-in for the first time** and your PowerShell environment already contains the key, the official login command is `$env:OPENAI_API_KEY | codex login --with-api-key`. Running it replaces the Codex sign-in. Skip this if your current setup works. See [Codex authentication](https://developers.openai.com/codex/auth/) and [custom providers](https://developers.openai.com/codex/config-advanced/).

## Files and privacy

- Conversations are stored in `data/jobs/`, local settings in `config.json`, and shared work in `workspace/`. Agents contact their own services. Reviews and debates share participant responses and any file content quoted in them with the other selected participants.
- Attach a file or folder to give participants access to relevant material. In read-only mode, DeepSeek can read its project, the shared workspace and the files or folders you select for that turn. An uploaded file is copied to `workspace/uploads/`. Choosing a folder authorizes access to its contents. When you attach a ZIP, participants receive an index of its contents and can open readable documents inside it during the turn. Subsequent turns in the same conversation can reuse an uploaded ZIP. File and command permissions depend on the selected backend. Debates run in read-only mode.
- Answer timeouts default to unlimited on new installations. In Settings, set the per-answer timeout to `0` to wait until a participant finishes. You can stop the meeting at any time. Existing installations keep their saved timeout until you change it.
- The web service listens on `127.0.0.1` and is designed for a trusted, single-user machine. Python plugins in `plugins/` execute locally. Use plugins from sources you trust.
- If you move an existing installation, quit Roundtable first. Use `tools/move_root.py` to preserve workspace, worktree, and agent project references. The uninstaller keeps user data by default. If you choose to delete app data, it removes settings, chat records, session indexes, and logs. User projects, uploads, backups, and plugins are retained.

## Troubleshooting

| What you see | What to check |
|---|---|
| A participant is missing | Open **Settings → Accounts & install** to check its local tool. For a text API, use **Models & permissions** to configure the seat without installing a client. For a plugin, check **Add another AI** and restart Roundtable from the tray after changing the plugin file. |
| The same model appears twice | Check the source badge beside its name. Choose the intended provider, then expand the direct API notice to verify the model ID. A different provider may charge separately. |
| The API seat is unchecked | A saved template or a change to a source can require confirmation. Review the provider and model, then check the seat. If the settings have changed in another window, refresh and choose again. |
| The connection test fails | Confirm the protocol, base URL and model ID. Check the provider’s key permissions and quota. For a local gateway, make sure it is running and that the port and path prefix match. Testing may incur a charge. |
| A file cannot be sent | Direct APIs accept text only. Use a local tool that supports the attachment or remove files and selected paths, then turn off edits. |
| The app still runs after closing its window | Right-click the tray icon and choose **Quit Roundtable**. Save unsent drafts first. Quitting cancels active work. |

## Source and contributions

The Python server in `server.py` serves the interface in `static/`. The conversation workflows are in `orchestrator.py`, and `agents.py` connects them to each provider. `model_routes.py` resolves per-seat sources and reads native model lists. `provider_api.py` manages direct text API requests and Windows credentials. The Windows desktop host and the installer are built from the C# sources in `host/`.

For development, use a Windows machine with Python 3.10 or later. The isolated test runner uses temporary data and simulated agents. [Development and test instructions (中文)](CONTRIBUTING.md) · [Plugin examples](docs/plugin-examples/) · [Full reference (中文)](README.zh-CN.md)

For security reports, follow the project’s [security policy](SECURITY.md).

Roundtable is licensed under **GPL-3.0-only**. Third-party libraries and fonts retain their own licenses. [Project license](LICENSE) · [Third-party notices](static/vendor/THIRD_PARTY.md)
