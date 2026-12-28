# Roundtable (圆桌)

**English** · [简体中文](README.zh-CN.md)

Roundtable is a Windows desktop app that brings **Claude Code, ChatGPT Codex, Gemini, and DeepSeek Harness** into one conversation. Give them the same question and compare their answers side by side, ask one to review another’s work, or run a debate that records what they agreed on and what still needs your decision. You choose which agents take part and use your own provider accounts.

**[Download for Windows / 下载 Windows 版](https://github.com/qianfold/roundtable/releases/latest)** · Windows 10 or 11, 64-bit

![Roundtable showing a sample debate in its English interface](docs/images/roundtable-debate.png)

## Install or update / 安装或更新

Open **Assets** on the release page. 打开发布页，展开 **Assets**。

| File / 文件 | When to use it / 用途 |
|---|---|
| `Roundtable-<version>-setup.exe` | **New install or upgrade.** The EXE contains the ZIP. Download just the EXE and double-click it. 初次安装或升级，只需下载并双击 EXE。 |
| `Roundtable-<version>-windows.zip` | **Manual ZIP update.** Choose this file in the app’s updater. 使用圆桌的手动更新器时，选择这个 ZIP。 |

For a new installation, choose a dedicated empty folder. To upgrade, select the existing Roundtable installation folder. The installer can download missing runtime dependencies, so the first installation may need an internet connection. Each release lists SHA-256 checksums for both files.

全新安装请选择专用空文件夹。升级请选择原安装目录。首次安装缺少依赖时需要联网。发布页列有两个文件的 SHA-256 校验值。[中文安装指南](README.zh-CN.md#安装)

### Start your first conversation

1. Open Roundtable from the desktop shortcut or run `start.bat` in the installation folder.
2. Open **Settings → Accounts & install** to see which agents are available. Sign in to the provider you want to use. You can start with a single agent.
3. Select the agent, choose **Direct**, and send a question. To compare two answers, select a second agent before you send. To try **Debate**, ask a question with a real trade-off, such as “For a small Windows app, should the first release use a portable ZIP or an installer? Consider ease of use and upgrades.”

Starting in 2.2.0, agents are asked to reply in the language of your question. An explicit request takes priority. For example, “请用英语总结这次讨论” asks for an English summary even when the interface is set to Chinese. Choose **Settings → Appearance** to change the interface language. In Roundtable, a built-in project appears as “Roundtable – Codex” in English or “圆桌 – Codex” in Chinese. Switching languages keeps custom project names, folder paths, and chat history intact. External clients may show the folder name or refresh their project list the next time they register a project or restart.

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

## Connect agents

| Agent | Setup |
|---|---|
| Claude Code | Sign in to the `claude` CLI and keep the Claude desktop app open. |
| ChatGPT Codex | Sign in to the Codex desktop app and keep it open. Roundtable finds its bundled Codex executable. |
| Gemini | The default connection uses the official Gemini CLI. Sign in with Google when prompted. You can also select Antigravity in settings and keep its desktop app open. |
| DeepSeek | Use DeepSeek Harness or DSH NEXT. Keep the desktop client open, then choose desktop login in settings or set `DEEPSEEK_API_KEY`. |

Roundtable detects the agents you already have. You can add others later from **Accounts & install**. Select a model, reasoning level, and optional role for each participant. Reuse a combination of agents, roles, and permissions by saving it as a workflow template.

## Files and privacy

- Conversations are stored in `data/jobs/`, local settings in `config.json`, and shared work in `workspace/`. Agents contact their own services. Reviews and debates share participant responses and any file content quoted in them with the other selected participants.
- Attach a file or folder to give participants access to relevant material. In read-only mode, DeepSeek can read its project, the shared workspace and the files or folders you select for that turn. An uploaded file is copied to `workspace/uploads/`. Choosing a folder authorizes access to its contents. When you attach a ZIP, participants receive an index of its contents and can open readable documents inside it during the turn. Subsequent turns in the same conversation can reuse an uploaded ZIP. File and command permissions depend on the selected backend. Debates run in read-only mode.
- Answer timeouts default to unlimited on new installations. In Settings, set the per-answer timeout to `0` to wait until a participant finishes. You can stop the meeting at any time. Existing installations keep their saved timeout until you change it.
- The web service listens on `127.0.0.1` and is designed for a trusted, single-user machine. Python plugins in `plugins/` execute locally. Use plugins from sources you trust.
- If you move an existing installation, quit Roundtable first. Use `tools/move_root.py` to preserve workspace, worktree, and agent project references. The uninstaller keeps user data by default. If you choose to delete app data, it removes settings, chat records, session indexes, and logs. User projects, uploads, backups, and plugins are retained.

## Source and contributions

The Python server in `server.py` serves the interface in `static/`. The conversation workflows are in `orchestrator.py`, and `agents.py` connects them to each provider. The Windows desktop host and the installer are built from the C# sources in `host/`.

For development, use a Windows machine with Python 3.10 or later. The isolated test runner uses temporary data and simulated agents. [Development and test instructions (中文)](CONTRIBUTING.md) · [Plugin examples](docs/plugin-examples/) · [Full reference (中文)](README.zh-CN.md)

For security reports, follow the project’s [security policy](SECURITY.md).

Roundtable is licensed under **GPL-3.0-only**. Third-party libraries and fonts retain their own licenses. [Project license](LICENSE) · [Third-party notices](static/vendor/THIRD_PARTY.md)
