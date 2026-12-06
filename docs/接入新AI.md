# 接入新的 AI

圆桌内置了 Claude Code、Codex、Gemini 和 DeepSeek。想让别的编程 AI（比如 Qwen Code、Kimi、Aider、OpenCode 这类**能在命令行里一问一答的工具**）也坐上圆桌，不用改圆桌的代码：往插件文件夹里放一个描述文件，重启圆桌就行。

右上角的状态条和参会条只显示**检测到装好了**的 AI。插件接入的 AI 也一样：命令找得到就出现，找不到就不显示，并在 设置 → 账号与安装 里写明怎么装。

## 三步接入

1. **先确认它能在命令行里用。** 打开 PowerShell，试着让它“只回答一次就退出”，比如 `mycli -p "你好"` 或 `echo 你好 | mycli -p`。能打印出回答再继续。顺便看看 `mycli --help`，记下：怎么指定模型、怎么设只读 / 允许改文件、能不能输出 JSON、怎么续接会话。
2. **写一个插件文件。** 在 设置 → 接入新 AI 点【打开插件文件夹】（就是圆桌文件夹里的 `plugins`），新建 `mycli.json`。可以先点【打开样例文件夹】，把 `my-cli.json` 复制过去改。
3. **重启圆桌。** 回到 设置 → 接入新 AI，能看到“已加载”；如果写错了，会显示“没加载”和原因。装好了的话，右上角和参会名单里就有它了。

> 第一次接，建议先把样例里的 `echo-test.json` 复制进去试一下：它是个假的 AI，只会把你的话回一小段，用来确认整套流程是通的。用完删掉。

## 插件文件怎么写（命令行插件 .json）

最少只要四项：

```json
{
  "key": "mycli",
  "label": "My CLI",
  "exe": ["mycli.exe", "mycli"],
  "args": ["-p"]
}
```

这样圆桌会运行 `mycli -p`，把指令从标准输入发进去，把它打印的全部文字当作回答。

让插件修改一个外部文件时，可先把该文件上传到共享工作区。JSON 插件的目录参数由第三方 CLI 自行解释，圆桌无法验证其写入沙箱，因此不会让这类插件自动写回单独选定的外部原件。

完整的字段：

| 字段 | 必填 | 说明 |
|---|---|---|
| `key` | 是 | 英文小写名字，2–32 个字母 / 数字 / `-` / `_`，以字母开头；不能和别家重复（内置的有 claude、codex、gemini、antigravity、deepseek） |
| `label` | | 显示的名字，默认同 `key` |
| `short` | | 右上角和参会条上的短名字，默认同 `label` |
| `color` | | 颜色，`#rrggbb` |
| `exe` | 是 | 填可信程序的完整路径或 PATH 里的命令名，支持 `%APPDATA%`、`~`。Windows 的 npm 插件可填 `node.exe`，将已安装 CLI 的 JavaScript 入口完整路径写进 `args` 的第一项；设置登录或退出时，也将该入口作为对应参数的第一项。批处理包装和 cmd 命令解释器无法运行 |
| `install_hint` | | 没装时显示的安装说明，比如 `npm install -g my-cli` |
| `args` | | 每次都加的参数 |
| `prompt_via` | | 指令怎么交给它：`stdin`（默认，从标准输入发）或 `arg`（放进 `args` 里写的 `{prompt}`） |
| `read_args` | | 只读时加的参数（没勾“允许改文件”） |
| `write_args` | | 勾了“允许改文件”时加的参数 |
| `models` | | 下拉框里的模型列表；第一个是默认。写 `default` 表示“用它自己的默认模型” |
| `model_args` | | 选了模型时加的参数，比如 `["-m", "{model}"]`；选 `default` / `auto` 时不加 |
| `dir_args` | | 放行目录的参数，共享工作区和你在对话里指定的每个路径各加一组，比如 `["--include-directories", "{dir}"]` |
| `output` | | 怎么读回答：`text`（默认，整段文字）、`json`（一个 JSON 对象）、`jsonl`（每行一个 JSON，取最后一个有回答的） |
| `text_field` | | `json` / `jsonl` 时回答在哪个字段，默认 `response`；嵌套用点号，比如 `result.text` |
| `session_field` | | 会话 ID 在哪个字段。和 `resume_args` 一起写，圆桌就能接着上一次聊 |
| `resume_args` | | 续接时加的参数，比如 `["--resume", "{session}"]`。续接失败会自动开个新会话 |
| `login_files` | | 登录后会出现的文件（只看在不在，不读内容），用来在设置页显示“已登录 / 未登录” |
| `login_env` | | 有值就算已登录的环境变量，比如 API Key 的变量名 |
| `login_args` | | 打开登录的参数（设置页的【登录】按钮会在后台运行 `命令 + login_args`） |
| `logout_args` | | 退出登录的参数 |
| `env` | | 运行时额外设的环境变量，`{"名字": "值"}` |
| `note` | | 装好时在名字旁边显示的说明 |

参数里能用的占位符：`{model}` 模型、`{session}` 会话 ID、`{workspace}` 共享工作区、`{project}` 这次运行的文件夹、`{dir}`（只在 `dir_args` 里）放行的目录、`{prompt}`（只在 `prompt_via` 是 `arg` 时）指令。

以 `_` 开头的字段（比如 `_说明`）会被忽略，可以拿来写备注。文件名以 `_` 或 `.` 开头的插件不会加载，想临时停用某个插件，改个名就行。

## 设置里能改什么

插件接入的 AI 和内置的一样：设置 → 模型与权限 里能选默认模型；`config.json` 里 `agents.<key>.path` 可以手动指定程序路径，`agents.<key>.models` 可以覆盖模型列表。

它会在共享工作区里运行，能用直接下达、分工、互审、辩论所有模式。圆桌没法替你安装插件接入的 AI，【安装】按钮不会出现，请照 `install_hint` 自己装好后点【重新检查】。

## 命令行插件不够用时：Python 插件

如果它的输出要特别处理、或者根本不是“一问一答就退出”的命令行（比如要连本地服务），就写一个 Python 插件：在 `plugins` 里放一个 `.py` 文件，定义一个 `Agent`（或 `CliAgent`）的子类。样例见 `docs\plugin-examples\example_agent.py`。

- 继承 `CliAgent`：参数照上面的表写在 `SPEC` 里，只改要特殊处理的部分（比如重写 `parse_output`）。
- 继承 `Agent`：至少实现 `find()`（找到程序返回路径，找不到返回 `None`）和 `_ask(prompt, workspace, write, timeout, handle, model, key)`（发一条指令、返回回答文字）。其余可选的接口（登录、用量、取消方式、续接）见 `agents.py` 里 `Agent` 类的说明。`timeout` 为 `None` 表示不限时，为正数时表示秒数。启动子进程请用 `agents._run` 并传入 `handle` 和 `timeout`，这样用户仍能手动停止。

Python 插件就是在圆桌里运行的代码，只放你自己写的或信得过的文件。

## 常见问题

- **设置页显示“没加载”**：看后面写的原因，多半是 JSON 格式错了（少逗号、多逗号、引号不配对），或者 `key` 和别家重复。改好后重启圆桌。
- **加载了，但右上角没有它**：说明 `exe` 里的命令都没找到。在 PowerShell 里运行 `where.exe mycli` 看看在哪，把完整路径写进 `exe`，或在 `config.json` 里设 `agents.mycli.path`。
- **发出去报“输出里找不到回答”**：`output` / `text_field` 和它实际打印的对不上。先在命令行里跑一次看它打印了什么。拿不准就把 `output` 改回 `text`。
- **一直卡到超时**：它可能在等你确认（比如“允许运行这个命令吗？”）。在 `read_args` / `write_args` 里加上它的“不询问 / 自动批准”参数，或者让它在没有终端时不要停下来等输入。
- **更新圆桌会不会把插件弄丢**：不会。`plugins` 文件夹属于你自己的数据，更新和卸载（默认保留数据时）都不会动它。
