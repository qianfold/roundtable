# 给 AI 的安装指引

安装或升级请使用 [GitHub Releases](https://github.com/qianfold/roundtable/releases) 提供的版本。发布页列出了 EXE 和 ZIP 的 SHA-256。

你是帮用户在 **Windows 10 / 11（64 位）** 上安装「圆桌」的编程助手（Claude Code、Codex 等都可以）。
请按下面的步骤做。每一步都把结果用中文简短告诉用户。

## 规则

- 登录只能用户本人来：**不要**替用户输入、读取、保存任何账号、密码、验证码、API Key 或令牌；
  也不要打开或修改各家应用的登录凭据文件（如 `~/.claude.json`、`~/.codex/auth.json`、`~/.dsh/.credentials.yaml`）。
- 装软件前先告诉用户要装什么（下面第 2 步会列出来），用户同意后再装；用户说哪家不用，就跳过哪家。
- 不要改系统安全设置、杀毒软件、执行策略（脚本已经用 `-ExecutionPolicy Bypass` 单独运行，不需要改全局设置）。
- 出错时把报错原文给用户看，再按“常见问题”处理；不要为了绕过错误去关安全功能。
- 不要提交或上传任何东西。

## 步骤

1. **确认位置**：本文件所在的文件夹就是安装目录（下面称为「安装目录」）。路径里有中文或空格都没关系。
   新装时可先把解压出的程序文件夹放到用户选定的位置。迁移已经使用的安装目录时，先退出圆桌，按 README 里 `tools\move_root.py` 的说明处理，以保留对话和 Git 工作树的引用。

2. **检查**：在安装目录运行
   ```powershell
   powershell -NoProfile -ExecutionPolicy Bypass -File install.ps1 -CheckOnly
   ```
   它只检查、不装任何东西，最后打印一张表：系统、Python、Python 依赖、WebView2、Poppler、桌面窗口，以及四个编程智能体
   （Claude Code、ChatGPT Codex、Gemini CLI、DeepSeek（DeepSeek Harness）；另有可选的 Antigravity）装没装。
   把结果告诉用户。**编程智能体没装的直接跳过，不要提示用户去下载**（只有一两家也能用，以后装了会自动出现）；
   只有用户自己说要装哪家时，才在下一步用 `-Agents` 装。

3. **安装**：
   ```powershell
   powershell -NoProfile -ExecutionPolicy Bypass -File install.ps1 -Yes
   ```
   （用户想用英文界面就加 `-Language en`，默认中文；装好后也能在设置里改。）
   （用户明确要装某几家智能体时才加 `-Agents claude,codex,gemini,deepseek` 里的那几家，全要写 `all`。）
   用户自己装的话，让他双击 `安装.bat`：会打开图形安装窗口（中文 / English），效果一样。
   脚本会：
   - 没有 Python 3.10+ 时用 winget 装 Python 3.14（只装给当前用户）
   - `pip install -r requirements.txt`（pywebview、pywin32、Pillow、imageio-ffmpeg、pypdfium2、xlrd、anthropic）
   - 没有 WebView2 运行库时安装；安装 Poppler（读 PDF，可选，失败不影响）
   - 编译桌面窗口程序 `app\圆桌.exe`，在桌面和开始菜单放“圆桌”图标
   - 只有加了 `-Agents` 时，才用 winget 安装选中的智能体：Claude Code（`Anthropic.ClaudeCode` 命令行 + `Anthropic.Claude` 桌面版）、
     Codex（`OpenAI.ChatGPT`，即 ChatGPT / Codex 桌面版）、Gemini CLI（`npm install -g @google/gemini-cli`，没有 Node.js 会先装 `OpenJS.NodeJS.LTS`）、DeepSeek Harness（`DeepSeek.DeepSeekHarness`）。Antigravity 是可选的另一种 Gemini 接法，只有 `-Agents antigravity` 时才装

   退出码 0 = 运行环境都好了；1 = Python 或依赖没装好（看输出里的说明）。winget 装某个应用失败时，告诉用户去表里给的官网下载安装，
   装好后可以再跑一次第 2 步确认。

4. **登录（用户自己做）**：把脚本最后列出的“还需要你自己做”逐条告诉用户，等用户说登录好了再继续：
   - 最方便：圆桌 ⚙ 设置 →“账号与安装”，每家一行，点【登录】就行（没装的也能在那里点【安装】）
   - Claude Code：在圆桌右上角 Claude 旁点【登录】（浏览器里登录，不弹命令行）；Claude 桌面版也登录同一个账号
   - Codex：可打开桌面版登录，已有本机 API 登录或自定义服务商时可直接选【本机 Codex】。无本机程序时，可由用户在【设置 → 模型与权限】配置 API 直连（仅文本），不要索取密钥。
   - Gemini CLI：在圆桌右上角 Gemini 旁点【登录】，在浏览器里用 Google 账号登录；没登录成功会提示，再点一次就行
   - DeepSeek Harness：打开后登录；然后在圆桌 ⚙ 设置 →“模型与权限”里勾“让 DeepSeek 沿用 DeepSeek Harness 桌面版的登录”
     （或者用户自己在系统环境变量里设 `DEEPSEEK_API_KEY`——这一步让用户自己做，你不要碰 Key）

5. **启动并确认**：让用户双击桌面“圆桌”图标（或运行 `start.bat`）。窗口右上角会显示四家的状态：
   要保留原账号并使用其他 API，在该席位下选【添加 API 来源】。用户自行填写来源、协议、基础地址、模型 ID 和密钥。保存后点参会条的模型名切换。Harness 的 headless 服务商和 Codex 配置中明确声明的服务商与模型组合可自动列出。不要读取、复制或代填登录凭据。

   四家的桌面接法需要打开对应应用。使用本机 CLI 或 API 直连时无需桌面窗口。四家均可由用户在【模型与权限】中填入服务商地址或回环端口并自行测试直连。测试会调用模型，可能计费。显示“需要登录”时，让用户点该席位的【登录】并按提示完成。
   可以请用户在输入框里发一句“你好，回复一句话确认你在线”，装了的几家都回复就装好了。

6. （可选）**检查安装目录**。以下三项抽查服务端、集成功能和网页；开发改动的完整验收命令见 `AGENTS.md`。
   ```powershell
   python -B tests\test_server.py
   python -B tests\test_full_version.py
   python -B tests\test_delete_page.py --headless
   ```
   前两条应输出 `OK`。第三条需要本机有 Edge 或 Chrome，结果 JSON 中各项应为 `"passed": true`。

## 用户要你帮忙更新时

1. 确认用户要更新的安装目录，以及提供的是单文件 EXE 还是 ZIP。从使用旧更新脚本的安装升级时，使用新版安装程序（发布附件中以 `-setup.exe` 结尾的文件），选原目录并点【更新】。安装包与已装版本相同时，选【覆盖安装】。普通打开后直接关窗不会写入目标或停服务。
2. 安装目录已有新版更新脚本时，可以在该目录用 PowerShell 调用本地包。把示例中的 ZIP 换成实际路径：

   ```powershell
   powershell -NoProfile -ExecutionPolicy Bypass -File .\update.ps1 -Zip "D:\下载\圆桌-安装包.zip" -Yes
   ```

   `-Yes` 只跳过更新脚本的确认。若要更新成功后保持关闭，加 `-NoRestart`。此版本关闭在线更新。
3. 若提示服务或另一份更新正在运行，请等它结束。正在处理会议时，用户可在桌面窗口的退出确认中选择继续等待。若包、清单或路径校验失败，按报错检查包和目标安装目录。
4. 数据备份位于目标目录 `backups\`，包括设置和对话记录。上传文件、各家项目目录、隔离工作树保留在原处。更新器报告失败时，核对窗口列出的还原结果和恢复位置，再决定是否重试。

## 常见问题

| 现象 | 处理 |
|---|---|
| 没有 `winget` | Windows 10 需要先从微软商店装“应用安装程序（App Installer）”；或者让用户按表里的官网链接手动安装 |
| pip 下载很慢或失败 | 重跑：`python -m pip install --user -r requirements.txt -i https://pypi.tuna.tsinghua.edu.cn/simple` |
| 编译 `app\圆桌.exe` 失败 | 首次安装可退回 pythonw + 浏览器窗口。使用新版安装包更新时，编译失败会触发程序文件回滚。确认 pywebview 装好后可单独验证编译： `powershell -ExecutionPolicy Bypass -File host\build.ps1` |
| 某家一直是灰色 | 对应的桌面应用要开着（Claude 桌面版、选用桌面接法的 Codex、DeepSeek Harness；Gemini 走 Antigravity 时还要开着 Antigravity 并等它加载完）。官方 Gemini CLI 只需检查是否已安装和登录。本机 Codex 检查是否能找到 `codex.exe` 及已有登录，API 直连请用户在设置中核对协议、地址、模型和密钥 |
| Gemini 显示“需要登录” | 使用官方 Gemini CLI 时，点【登录】后在浏览器里完成 Google 登录，圆桌会自动检测。使用 Antigravity 时，到该桌面应用里登录 |
| 某家显示“需要登录” | 让用户点右上角那家旁边的【登录】，按提示在浏览器 / 应用里登录 |
| 端口 8765 被占用 | 让用户在 ⚙ 设置 →“启动与服务”里改端口，或编辑安装目录下的 `config.json` 的 `port`，然后重开圆桌 |

## 安装完会生成的东西（都在安装目录里，属于用户自己，不要上传）

`config.json`（设置）、`data/`（对话记录、日志）、`workspace/`（共享文件和上传的附件）、`worktrees/`（隔离分工创建或保留的工作树）、`backups/`（更新或迁移备份）、
`圆桌claude` / `圆桌codex` / `圆桌gemini` / `圆桌deepseek`（四家各自的项目文件夹）、`app/`（编译出来的窗口程序）。
这些都已写进 `.gitignore`。
