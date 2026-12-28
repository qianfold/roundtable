# 圆桌 一键安装（Windows 10 / 11，64 位）
#
# 做的事：
#   1. 检查并自动安装运行环境：Python（3.10 以上，推荐 3.14）、Python 依赖包、WebView2 运行库、Poppler（读 PDF，可选）
#   2. 编译桌面窗口程序 app\圆桌.exe，在桌面和开始菜单放“圆桌”图标
#   3. 检查各编程智能体（Claude Code、Codex、Gemini CLI、DeepSeek Harness；Antigravity 可选）装了没有：
#      默认缺哪家就直接跳过（不提示、不下载），只有一两家也能用；想顺便装上时加 -Agents
#   4. 最后列出还需要你自己做的事（主要是在各家应用里登录你自己的账号）
#
# 用法：普通用户双击“安装.bat”，会打开图形安装界面（setup_gui.ps1，中文 / English），不用看命令行。
# 命令行（给 AI 代装、或没有图形界面时；在本文件夹里打开 PowerShell）：
#   powershell -ExecutionPolicy Bypass -File install.ps1 -Yes                 # 装运行环境；缺的智能体直接跳过
#   powershell -ExecutionPolicy Bypass -File install.ps1 -Agents ask          # 缺哪家智能体逐个问你装不装
#   powershell -ExecutionPolicy Bypass -File install.ps1 -Yes -Agents all     # 不提问，几家缺的都装
#   powershell -ExecutionPolicy Bypass -File install.ps1 -Yes -Agents claude,codex
#   powershell -ExecutionPolicy Bypass -File install.ps1 -Yes -Agents none    # 只装运行环境，不装智能体
#   加 -CheckOnly 只检查、什么都不装；加 -NoShortcut 不建桌面图标
#
# 不会做的事：不会替你登录任何账号、不会读或改你的登录凭据、不会改系统安全设置。

param(
    [string]$Agents = 'none',      # 默认：缺哪家智能体都直接跳过，不提示下载（要装时写 -Agents all 或 claude,codex,...；ask = 逐个问）
    [switch]$Yes,
    [switch]$CheckOnly,
    [switch]$NoShortcut,
    [switch]$SkipPoppler,
    [switch]$OnlyAgents,           # 只装 -Agents 里的编程智能体（设置页的【安装】按钮用），不检查运行环境、不编译、不建图标
    [ValidateSet('install','prepare','finalize')][string]$UpdatePhase = 'install',  # 供 update.ps1 分阶段编译和迁移旧图标
    [ValidateSet('', 'zh', 'en')][string]$Language = ''   # 界面语言（安装程序里选的）：写进 config.json，之后在设置里也能改
)

$ErrorActionPreference = 'Stop'
try { [Console]::OutputEncoding = [System.Text.Encoding]::UTF8 } catch {}
$Root = Split-Path -Parent $MyInvocation.MyCommand.Path
. (Join-Path $Root 'tools/install_paths.ps1')
Assert-InstallPath $Root
Set-Location -LiteralPath $Root

$report = [ordered]@{}
function Say($tag, $msg) { Write-Host ("[{0}] {1}" -f $tag, $msg) }
function Note($key, $state, $detail) {
    $report[$key] = [pscustomobject]@{ 项目 = $key; 状态 = $state; 说明 = $detail }
    Write-Host ("##NOTE|{0}|{1}|{2}" -f $key, $state, $detail)   # 给图形安装界面读的进度行
}

function Refresh-Path {
    $m = [Environment]::GetEnvironmentVariable('Path', 'Machine')
    $u = [Environment]::GetEnvironmentVariable('Path', 'User')
    $env:Path = ($m, $u | Where-Object { $_ }) -join ';'
}

function Has-Winget { [bool](Get-Command winget.exe -ErrorAction SilentlyContinue) }

function Winget-Install($id, $extra) {
    if ($CheckOnly) { return $false }
    if (-not (Has-Winget)) { Say '!' "没有 winget，没法自动安装 $id"; return $false }
    $wargs = @('install', '--id', $id, '-e', '--accept-package-agreements', '--accept-source-agreements', '--disable-interactivity')
    if ($extra) { $wargs += $extra }
    Say '装' "winget $($wargs -join ' ')"
    & winget.exe @wargs
    $ok = ($LASTEXITCODE -eq 0) -or ($LASTEXITCODE -eq -1978335189)   # 后者 = 已经装过（APPINSTALLER_CLI_ERROR_UPDATE_NOT_APPLICABLE）
    Refresh-Path
    return $ok
}

function Npm-Install($pkg) {
    # 官方 CLI 是 npm 包：没有 Node.js 就先用 winget 装 Node.js LTS
    if (-not (Get-Command npm.cmd -ErrorAction SilentlyContinue)) {
        Say '装' '没有 Node.js，先安装 Node.js LTS'
        Winget-Install 'OpenJS.NodeJS.LTS' $null | Out-Null
        foreach ($d in "$env:ProgramFiles\nodejs", "$env:LOCALAPPDATA\Programs\nodejs") { if (Test-Path "$d\npm.cmd") { $env:Path = "$d;$env:Path" } }
    }
    if (-not (Get-Command npm.cmd -ErrorAction SilentlyContinue)) { Say '!' "没有 npm，没法安装 $pkg；请先装 Node.js（https://nodejs.org）"; return $false }
    Say '装' "npm install -g $pkg"
    & npm.cmd install -g $pkg
    $npmBin = Join-Path $env:APPDATA 'npm'
    if ((Test-Path $npmBin) -and (($env:Path -split ';') -notcontains $npmBin)) { $env:Path = "$npmBin;$env:Path" }
    return ($LASTEXITCODE -eq 0)
}

function Ask($question) {
    if ($Yes) { return $true }
    $a = Read-Host "$question [Y/n]"
    return ($a -eq '' -or $a -match '^[yY]')
}

# ---------- 改名前（三方会谈 / Sanfang）留下的东西：换成圆桌的 ----------
# 旧版本更新上来时：旧窗口程序 app\三方会谈.exe、指向它的旧快捷方式、“已安装的应用”里的旧登记，都换成新的。
# 只动指向这个文件夹的那些；你的数据、旧的智能体项目文件夹（三方会谈claude 等）都不动，照常使用。
function Migrate-OldName {
    $newExe = Join-Path $Root 'app\圆桌.exe'
    Assert-InstallPath $newExe
    # 旧快捷方式：只在新窗口程序编好了时才换（编译失败时旧的还能用），而且只换原来有的位置（原来没有桌面图标就不新建）
    $shell = New-Object -ComObject WScript.Shell
    if (Test-Path -LiteralPath $newExe) {
        foreach ($dir in [Environment]::GetFolderPath('Desktop'), [Environment]::GetFolderPath('Programs')) {
            if (-not $dir) { continue }
            $old = Join-Path $dir '三方会谈.lnk'
            if (-not (Test-Path -LiteralPath $old)) { continue }
            try { Assert-InstallPath $old; $o = $shell.CreateShortcut($old) } catch { continue }
            if (-not (Test-InstallShortcut $o $Root)) { continue }
            $destLink = Join-Path $dir '圆桌.lnk'
            try { Assert-InstallPath $destLink } catch { continue }
            $n = $shell.CreateShortcut($destLink)
            if ((Test-Path -LiteralPath $destLink) -and -not (Test-InstallShortcut $n $Root)) { continue }
            $n.TargetPath = $newExe; $n.Arguments = ''; $n.WorkingDirectory = $Root
            $n.IconLocation = $newExe + ',0'
            $n.Description = '圆桌：同时指挥本机的 Claude Code、Codex、Gemini、DeepSeek'
            $n.Save()
            Remove-Item -LiteralPath $old -Force -ErrorAction SilentlyContinue
            Note '快捷方式' '正常' '旧的「三方会谈」图标已换成「圆桌」'
        }
    }
    $oldKey = 'HKCU:\Software\Microsoft\Windows\CurrentVersion\Uninstall\SanfangHuitan'
    $newKey = 'HKCU:\Software\Microsoft\Windows\CurrentVersion\Uninstall\Roundtable'
    try {
        $o = Get-ItemProperty -LiteralPath $oldKey -ErrorAction Stop
        if (Test-SameInstallPath $o.InstallLocation $Root) {
            if (Test-Path -LiteralPath $newKey) {
                $registered = (Get-ItemProperty -LiteralPath $newKey -ErrorAction Stop).InstallLocation
                if (-not (Test-SameInstallPath $registered $Root)) { return }
            }
            New-Item -Path $newKey -Force | Out-Null
            foreach ($n in 'DisplayVersion', 'InstallLocation', 'UninstallString', 'NoModify', 'NoRepair') {
                if ($null -ne $o.$n) { Set-ItemProperty -LiteralPath $newKey -Name $n -Value $o.$n }
            }
            Set-ItemProperty -LiteralPath $newKey -Name DisplayName -Value '圆桌'
            Set-ItemProperty -LiteralPath $newKey -Name Publisher -Value '圆桌'
            Set-ItemProperty -LiteralPath $newKey -Name DisplayIcon -Value (Join-Path $Root 'static\icon.ico')
            Remove-Item -LiteralPath $oldKey -Recurse -Force
        }
    } catch {}
}

if ($UpdatePhase -eq 'finalize') { Migrate-OldName; exit 0 }

# ---------- 界面语言 ----------
if ($Language -and -not $CheckOnly) {
    $cfgFile = Join-Path $Root 'config.json'
    try {
        if (Test-Path -LiteralPath $cfgFile) { $cfg = Get-Content -LiteralPath $cfgFile -Raw -Encoding UTF8 | ConvertFrom-Json }
        else { $cfg = Get-Content -LiteralPath (Join-Path $Root 'config.example.json') -Raw -Encoding UTF8 | ConvertFrom-Json }
        if ($cfg.PSObject.Properties['language']) { $cfg.language = $Language } else { $cfg | Add-Member -NotePropertyName language -NotePropertyValue $Language }
        [IO.File]::WriteAllText($cfgFile, ($cfg | ConvertTo-Json -Depth 10), (New-Object System.Text.UTF8Encoding($false)))
        Note '界面语言' '正常' $(if ($Language -eq 'en') { 'English' } else { '中文' })
    } catch { Note '界面语言' '失败' "没写进 config.json：$($_.Exception.Message)（可以之后在设置里改）" }
}

# ---------- 0. 系统 ----------
if (-not [Environment]::Is64BitOperatingSystem) { Say 'X' '需要 64 位 Windows'; exit 1 }
$os = [Environment]::OSVersion.Version
if ($os.Major -lt 10) { Say 'X' '需要 Windows 10 或 11'; exit 1 }
Note '系统' '正常' ("Windows {0}.{1}.{2}" -f $os.Major, $os.Minor, $os.Build)

if (-not $OnlyAgents) {
# ---------- 1. Python ----------
function Find-Python {
    $cands = @()
    foreach ($n in 'python.exe', 'py.exe') {
        $c = Get-Command $n -ErrorAction SilentlyContinue
        if ($c -and $c.Source -notmatch '\\WindowsApps\\') { $cands += $c.Source }   # 跳过微软商店的“假 python”
    }
    $cands += Get-ChildItem "$env:LOCALAPPDATA\Programs\Python\Python3*\python.exe", "$env:ProgramFiles\Python3*\python.exe" -ErrorAction SilentlyContinue |
        Sort-Object FullName -Descending | ForEach-Object FullName
    foreach ($p in $cands) {
        try {
            $exe = if ($p -match 'py\.exe$') { (& $p -3 -c 'import sys;print(sys.executable)') } else { $p }
            # 注意：Windows PowerShell 5.1 传给外部程序的参数里不能有双引号，所以这里不用字符串
            $n = [int]((& $exe -c 'import sys;print(sys.version_info[0]*100+sys.version_info[1])') | Select-Object -Last 1)
            $maj = [math]::Floor($n / 100); $min = $n % 100; $v = "$maj.$min"
            if ($maj -eq 3 -and $min -ge 10) { return [pscustomobject]@{ Exe = $exe.Trim(); Version = $v } }
        } catch {}
    }
    return $null
}

$py = Find-Python
if (-not $py) {
    Say '缺' '没有找到 Python 3.10 以上'
    if (-not $CheckOnly -and (Ask '用 winget 安装 Python 3.14（只装给当前用户）？')) {
        Winget-Install 'Python.Python.3.14' @('--scope', 'user') | Out-Null
        $py = Find-Python
    }
}
if (-not $py) { Note 'Python' '缺' '请从 https://www.python.org/downloads/ 安装 Python 3.14（勾选 Add to PATH），然后重新运行本脚本'; $report.Values | Format-Table -AutoSize | Out-String -Width 200 | Write-Host; exit 1 }
$pyDir = Split-Path $py.Exe
if (($env:Path -split ';') -notcontains $pyDir) { $env:Path = "$pyDir;$pyDir\Scripts;$env:Path" }
$pyNote = "Python $($py.Version)：$($py.Exe)"
if ([version]$py.Version -lt [version]'3.14') { $pyNote += '（能用；3.14 以上时 DeepSeek 对话被桌面版占用时能完整复制接续，低版本退回摘要接续）' }
Note 'Python' '正常' $pyNote

# ---------- 2. Python 依赖 ----------
if ($CheckOnly) {
    $missing = & $py.Exe -c "import importlib.util as u, sys;print(','.join(m for m in ['webview','win32com','PIL','imageio_ffmpeg','pypdfium2','xlrd','anthropic','yaml','tomllib' if sys.version_info >= (3,11) else 'tomli'] if not u.find_spec(m)))"
    Note 'Python 依赖' ($(if ($missing) { '缺' } else { '正常' })) ($(if ($missing) { "缺：$missing" } else { 'requirements.txt 里的都装了' }))
} else {
    Say '装' 'python -m pip install -r requirements.txt'
    & $py.Exe -m pip install --user --disable-pip-version-check -r (Join-Path $Root 'requirements.txt')
    if ($LASTEXITCODE -ne 0) { Note 'Python 依赖' '失败' 'pip 安装失败，看上面的报错（常见原因：网络；可以换国内镜像：加 -i https://pypi.tuna.tsinghua.edu.cn/simple）'; }
    else { Note 'Python 依赖' '正常' 'pywebview、pywin32、Pillow、imageio-ffmpeg、pypdfium2、xlrd、anthropic、PyYAML' }
}

# ---------- 3. WebView2 运行库（桌面窗口要用；Windows 11 自带） ----------
$wvKeys = @(
    'HKLM:\SOFTWARE\WOW6432Node\Microsoft\EdgeUpdate\Clients\{F3017226-FE2A-4295-8BDF-00C3A9A7E4C5}',
    'HKLM:\SOFTWARE\Microsoft\EdgeUpdate\Clients\{F3017226-FE2A-4295-8BDF-00C3A9A7E4C5}',
    'HKCU:\SOFTWARE\Microsoft\EdgeUpdate\Clients\{F3017226-FE2A-4295-8BDF-00C3A9A7E4C5}')
function Has-WebView2 { foreach ($k in $wvKeys) { $v = (Get-ItemProperty $k -ErrorAction SilentlyContinue).pv; if ($v -and $v -ne '0.0.0.0') { return $v } }; return $null }
$wv = Has-WebView2
if (-not $wv -and -not $CheckOnly) { Winget-Install 'Microsoft.EdgeWebView2Runtime' $null | Out-Null; $wv = Has-WebView2 }
if ($wv) { Note 'WebView2' '正常' "版本 $wv" } else { Note 'WebView2' '缺' '没装上时圆桌会改用浏览器窗口打开；可从 https://developer.microsoft.com/microsoft-edge/webview2/ 安装' }

# ---------- 4. Poppler（读 PDF 的 pdftotext；没有也能用 pypdfium2 读） ----------
if (Get-Command pdftotext.exe -ErrorAction SilentlyContinue) { Note 'Poppler' '正常' 'pdftotext 可用' }
elseif ($SkipPoppler -or $CheckOnly) { Note 'Poppler' '跳过' '可选；没有时用 pypdfium2 读 PDF' }
else {
    if (Winget-Install 'oschwartz10612.Poppler' $null) { Note 'Poppler' '正常' '已安装（新开的终端里生效）' }
    else { Note 'Poppler' '跳过' '可选；没有时用 pypdfium2 读 PDF' }
}

# ---------- 5. 桌面窗口程序和快捷方式 ----------
$hostExe = Join-Path $Root 'app\圆桌.exe'
if (-not $CheckOnly) {
    try {
        & (Join-Path $Root 'host\build.ps1') -Python $py.Exe | Out-Host
        Note '桌面窗口' '正常' $hostExe
    } catch {
        if ($UpdatePhase -eq 'prepare') { throw "更新要求桌面窗口编译成功：$($_.Exception.Message)" }
        Note '桌面窗口' '失败' "编译失败（$($_.Exception.Message)）；圆桌会改用 pythonw + 浏览器窗口，功能不受影响"
    }
    if (-not $NoShortcut) {
        try { & (Join-Path $Root 'install_shortcut.ps1') | Out-Host; Note '快捷方式' '正常' '已处理可用的快捷方式位置' }
        catch { Note '快捷方式' '失败' $_.Exception.Message }
    }
    if ($UpdatePhase -eq 'install') { Migrate-OldName }
} else {
    Note '桌面窗口' ($(if (Test-Path $hostExe) { '正常' } else { '缺' })) $hostExe
}

}   # -OnlyAgents 时跳过 1~5

# ---------- 6. 编程智能体 ----------
$want = @()
if ($Agents -eq 'all') { $want = 'claude', 'codex', 'gemini', 'deepseek' }
elseif ($Agents -ne 'ask' -and $Agents -ne 'none') { $want = $Agents.ToLower().Split(',') | ForEach-Object { $_.Trim() } }

function Test-Claude {
    $cli = (Get-Command claude.exe -ErrorAction SilentlyContinue).Source
    if (-not $cli -and (Test-Path "$env:USERPROFILE\.local\bin\claude.exe")) { $cli = "$env:USERPROFILE\.local\bin\claude.exe" }
    $desk = Get-ChildItem "$env:LOCALAPPDATA\AnthropicClaude\claude.exe", "$env:LOCALAPPDATA\Programs\Claude\Claude.exe" -ErrorAction SilentlyContinue | Select-Object -First 1
    if (-not $desk) { $desk = Get-AppxPackage -Name '*Claude*' -ErrorAction SilentlyContinue | Select-Object -First 1 }
    return [pscustomobject]@{ Cli = $cli; Desktop = $desk }
}
$agentDefs = @(
    [pscustomobject]@{ Key = 'claude'; Name = 'Claude Code'; Test = { $c = Test-Claude; [bool]($c.Cli -and $c.Desktop) }
        Ids = @('Anthropic.ClaudeCode', 'Anthropic.Claude'); Page = 'https://claude.com/download'
        Login = '打开圆桌，点右上角 Claude 旁的【登录】，在浏览器里登录 Anthropic 账号；Claude 桌面版也登录同一个账号（圆桌要求桌面版开着才把 Claude 当成在线）' },
    [pscustomobject]@{ Key = 'codex'; Name = 'ChatGPT Codex'; Test = { [bool](Get-Command codex.exe,codex.cmd -CommandType Application -ErrorAction SilentlyContinue) -or [bool](Get-AppxPackage -Name 'OpenAI.Codex' -ErrorAction SilentlyContinue) }
        Ids = @('OpenAI.ChatGPT'); Page = 'https://openai.com/codex'
        Login = '可用 Codex 桌面版或本机已有的登录。四家均可在圆桌“模型与权限”中配置 API 直连（仅文本）' },
    [pscustomobject]@{ Key = 'gemini'; Name = 'Gemini CLI（官方命令行）'; Test = { [bool](Get-Command gemini -ErrorAction SilentlyContinue) -or (Test-Path "$env:APPDATA\npm\gemini.cmd") }
        Ids = @(); Npm = '@google/gemini-cli'; Page = 'https://github.com/google-gemini/gemini-cli'
        Login = '打开圆桌，点右上角 Gemini 旁的【登录】，在浏览器里用自己的 Google 账号登录（或者自己设环境变量 GEMINI_API_KEY）' },
    [pscustomobject]@{ Key = 'antigravity'; Name = 'Antigravity（另一种接 Gemini 的方式，可选）'; Test = { Test-Path "$env:LOCALAPPDATA\Programs\Antigravity\Antigravity.exe" }
        Ids = @('Google.AntigravityIDE'); Page = 'https://antigravity.google'; Optional = $true
        Login = '打开 Antigravity，用自己的 Google 账号登录；要用它时在圆桌 ⚙ 设置里把“Gemini 走哪条路”改成 Antigravity，用的时候要开着它' },
    [pscustomobject]@{ Key = 'deepseek'; Name = 'DeepSeek（DeepSeek Harness 或社区版 DSH NEXT）'; Test = { (Test-Path "$env:LOCALAPPDATA\Programs\DeepSeek Harness\DeepSeek Harness.exe") -or (Test-Path "$env:LOCALAPPDATA\Programs\DSH NEXT\DSH NEXT.exe") }
        Ids = @('DeepSeek.DeepSeekHarness'); Page = 'https://www.deepseek.com'
        Login = '打开 DeepSeek Harness（或 DSH NEXT）用自己的账号登录，然后在圆桌 ⚙ 设置里勾“让 DeepSeek 沿用桌面版的登录”（或者自己设环境变量 DEEPSEEK_API_KEY）' }
)
$todo = @()
foreach ($a in $agentDefs) {
    if ($OnlyAgents -and -not ($want -contains $a.Key)) { continue }
    $have = & $a.Test
    if ($a.Optional -and -not $have -and -not ($want -contains $a.Key)) { Note $a.Name '跳过' '可选，没装'; continue }
    if (-not $have -and -not $CheckOnly -and ($Agents -eq 'ask' -or $want -contains $a.Key)) {
        $how = if ($a.Npm) { 'npm' } else { 'winget' }
        $go = if ($Agents -eq 'ask') { Ask "没有找到 $($a.Name)，现在用 $how 安装？" } else { $want -contains $a.Key }
        if ($go) {
            foreach ($id in $a.Ids) { Winget-Install $id $null | Out-Null }
            if ($a.Npm) { Npm-Install $a.Npm | Out-Null }
            $have = & $a.Test
        }
    }
    if ($have) { Note $a.Name '已装' '需要你登录自己的账号（见最后的清单）'; $todo += "$($a.Name)：$($a.Login)"; Write-Host ("##TODO|{0}|{1}|{2}" -f $a.Key, $a.Name, $a.Login) }
    elseif ($want -contains $a.Key -and -not $CheckOnly) { Note $a.Name '失败' "没装上（看详细信息里的报错）；也可以到 $($a.Page) 下载安装" }
    else { Note $a.Name '跳过' "这台电脑上没装，圆桌里它显示为灰色；以后装好了会自动出现" }
}

# ---------- 7. 结果 ----------
Write-Host ''
Write-Host '========== 安装结果 =========='
$report.Values | Format-Table -AutoSize | Out-String -Width 220 | Write-Host
if ($todo) {
    Write-Host '还需要你自己做（登录只能本人来）：'
    $i = 1; foreach ($t in $todo) { Write-Host ("  {0}. {1}" -f $i, $t); $i++ }
}
Write-Host ''
Write-Host '启动：双击桌面上的“圆桌”图标（或运行本文件夹里的 start.bat）。没开的应用在界面里显示为灰色，打开后几秒内自动变亮。'
$bad = @($report.Values | Where-Object { $_.状态 -in '缺', '失败' -and $_.项目 -in 'Python', 'Python 依赖' })
if ($OnlyAgents) { $bad = @($report.Values | Where-Object { $_.状态 -eq '失败' }) }   # 要装的那家没装上
if ($bad.Count) { exit 1 } else { exit 0 }
