# 圆桌 图形安装 / 更新界面（中文 / English）
#
# 双击“安装.bat”或“更新.bat”时打开的就是它：在后台（不弹命令行窗口）运行 install.ps1 / update.ps1，
# 把进度、每一项的结果、还需要你自己做的事（登录）显示在窗口里。
#
#   powershell -STA -ExecutionPolicy Bypass -File setup_gui.ps1                         # 安装
#   powershell -STA -ExecutionPolicy Bypass -File setup_gui.ps1 -Mode update            # 更新（选择本地安装包）
#   powershell -STA -ExecutionPolicy Bypass -File setup_gui.ps1 -Mode update -Zip x.zip -Auto   # 直接开始更新
#   加 -Lang en / -Lang zh 指定界面语言（默认跟系统）

param(
    [ValidateSet('install', 'update')][string]$Mode = 'install',
    [string]$Zip = '',
    [string]$InstallRoot = '',    # 单文件安装程序从临时目录发起更新时指定实际目标
    [switch]$Auto,
    [string]$Lang = '',
    [switch]$NoShortcut,          # 不勾“放桌面图标”
    [string]$Agents = '',
    [switch]$Force,               # 更新时允许装同一个或更旧的版本（安装程序的“覆盖安装”）         # 只装这几家编程智能体（设置页“账号与安装”的【安装】按钮用），不动运行环境
    [string]$ResultFile = '',     # 测试用：结束时把结果写成 JSON
    [switch]$CloseWhenDone        # 测试用：结束后自动关窗口
)

$ErrorActionPreference = 'Stop'
$Root = $PSScriptRoot
if ($InstallRoot) {
    if ($Mode -ne 'update') { throw '-InstallRoot 只用于更新' }
    $Root = (Get-Item -LiteralPath $InstallRoot -ErrorAction Stop).FullName
}
Add-Type -AssemblyName System.Windows.Forms, System.Drawing
[System.Windows.Forms.Application]::EnableVisualStyles()

# 在后台跑脚本并收集输出（不弹窗口；输出按行放进队列，界面用定时器取）
Add-Type -TypeDefinition @'
using System;
using System.Diagnostics;
using System.Text;
using System.Collections.Concurrent;
public class RoundtableRunner {
    public ConcurrentQueue<string> Lines = new ConcurrentQueue<string>();
    public Process P;
    public void Start(string file, string args, string cwd) {
        var si = new ProcessStartInfo(file, args);
        si.UseShellExecute = false; si.CreateNoWindow = true;
        si.RedirectStandardOutput = true; si.RedirectStandardError = true; si.RedirectStandardInput = true;
        si.StandardOutputEncoding = Encoding.UTF8; si.StandardErrorEncoding = Encoding.UTF8;
        si.WorkingDirectory = cwd;
        si.EnvironmentVariables["PYTHONUTF8"] = "1";
        si.EnvironmentVariables["PYTHONIOENCODING"] = "utf-8";
        P = new Process(); P.StartInfo = si;
        P.OutputDataReceived += (s, e) => { if (e.Data != null) Lines.Enqueue(e.Data); };
        P.ErrorDataReceived += (s, e) => { if (e.Data != null) Lines.Enqueue(e.Data); };
        P.Start();
        P.StandardInput.Close();   // 脚本万一要问问题，直接读到“结束”，不会卡住
        P.BeginOutputReadLine(); P.BeginErrorReadLine();
    }
    public bool Finished() {
        if (P == null || !P.HasExited) return false;
        P.WaitForExit();           // 等输出读完
        return true;
    }
    public void Kill() {
        if (P == null || P.HasExited) return;
        try {
            var k = new ProcessStartInfo("taskkill.exe", "/T /F /PID " + P.Id);
            k.UseShellExecute = false; k.CreateNoWindow = true;
            Process.Start(k).WaitForExit(10000);
        } catch { }
    }
}
'@

# ---------- 文字（中文 / English） ----------
if (-not $Lang) { $Lang = if ((Get-UICulture).Name -like 'zh*') { 'zh' } else { 'en' } }
$T = @{
    zh = @{
        title_install = '安装圆桌'; title_update = '更新圆桌'
        sub_install = '检查并安装运行环境、编译桌面窗口、放好快捷方式。这台电脑上没装的编程智能体会直接跳过。'
        sub_update = '只换程序文件：聊天记录、上传的文件、设置都不会动，更新前还会自动备份。'
        welcome_install = "将要做的事：`r`n`r`n  • 检查 Python、依赖包、WebView2，缺了自动安装`r`n  • 编译桌面窗口程序`r`n  • 检查本机已经装了哪些编程智能体（Claude Code、Codex、Gemini CLI、DeepSeek）`r`n    没装的直接跳过，不会下载；以后装好了，圆桌里会自动出现`r`n`r`n不会做的事：不会替你登录、不会读你的账号凭据、不会改系统安全设置。"
        welcome_update = '选择用哪个新版本更新：'
        shortcut = '在桌面和开始菜单放“圆桌”图标'
        from_zip = '用已核实来源的本地安装包（.zip）'; from_git = '在线更新尚未启用'
        browse = '浏览…'; zip_filter = '圆桌安装包 (*.zip)|*.zip'
        start_install = '开始安装'; start_update = '开始更新'; close = '关闭'; cancel = '取消'; launch = '打开圆桌'
        details = '显示详细信息'; hide = '隐藏详细信息'
        col_item = '项目'; col_state = '状态'; col_note = '说明'
        working = '正在处理，请稍候…（可能要几分钟）'
        done_ok = '完成！'; done_bad = '没有完成，看下面标红的项目和详细信息。'
        todo = '还需要你自己做（登录只能本人来）：'
        no_todo = '本机未找到编程智能体。安装任意一家后圆桌会自动识别，也可以在“模型与权限”中为任意一家配置 API 直连（仅文本）。'
        need_zip = '请先选择安装包文件'
        confirm_cancel = '安装还在进行，确定要停下吗？'
        close_update = '更新仍在进行。关闭进度窗口并让更新在后台完成吗？'
        upd_note = '圆桌正在运行的话会先被关掉（还有任务在跑时它会先问你），更新完自动重新打开。'
        lang = 'English'
        title_agent = '安装'; sub_agent = '用官方渠道（winget / npm）安装；装好后回到圆桌，设置里的“账号与安装”会自动显示，再点【登录】。'
    }
    en = @{
        title_install = 'Install Roundtable'; title_update = 'Update Roundtable'
        sub_install = 'Sets up the runtime, builds the desktop window and adds shortcuts. Coding agents that are not on this PC are simply skipped.'
        sub_update = 'Only program files are replaced: your chats, uploaded files and settings stay untouched, and a backup is made first.'
        welcome_install = "This will:`r`n`r`n  • Check Python, its packages and WebView2, installing whatever is missing`r`n  • Build the desktop window`r`n  • Detect which coding agents are already on this PC (Claude Code, Codex, Gemini CLI, DeepSeek)`r`n    Missing ones are skipped, nothing is downloaded; install one later and it shows up automatically`r`n`r`nIt will not sign in for you, read your credentials or change security settings."
        welcome_update = 'Choose the new version to update from:'
        shortcut = 'Add a Roundtable icon to the desktop and Start menu'
        from_zip = 'From a trusted local package (.zip)'; from_git = 'Online updates are not enabled'
        browse = 'Browse…'; zip_filter = 'Roundtable package (*.zip)|*.zip'
        start_install = 'Install'; start_update = 'Update'; close = 'Close'; cancel = 'Cancel'; launch = 'Open Roundtable'
        details = 'Show details'; hide = 'Hide details'
        col_item = 'Item'; col_state = 'Status'; col_note = 'Notes'
        working = 'Working, please wait… (this can take a few minutes)'
        done_ok = 'All done!'; done_bad = 'Not finished. See the items marked red and the details.'
        todo = 'Left for you to do (only you can sign in):'
        no_todo = 'No local agents found. Install an agent or set up a text-only Direct API connection in Models & permissions.'
        need_zip = 'Choose the package file first'
        confirm_cancel = 'Setup is still running. Stop it?'
        close_update = 'The update is still running. Close this window and let it finish in the background?'
        upd_note = 'If Roundtable is running it is closed first (it asks you if a task is still running) and reopened afterwards.'
        lang = '中文'
        title_agent = 'Install'; sub_agent = 'Installs from the official source (winget / npm). Back in Roundtable, Settings → Accounts shows it automatically; then click Sign in.'
    }
}
function L($k) { $T[$script:Lang][$k] }
function Agent-Name($k) { @{ claude = 'Claude Code'; codex = 'ChatGPT Codex'; gemini = 'Gemini CLI（官方命令行）'; antigravity = 'Antigravity'; deepseek = 'DeepSeek（DeepSeek Harness）' }[$k.Trim()] }

# 安装脚本输出的中文项目名 / 状态 → 英文
$KeyEn = [ordered]@{ '界面语言' = 'Language'; '系统' = 'Windows'; 'Python 依赖' = 'Python packages'; 'Python' = 'Python'; 'WebView2' = 'WebView2 runtime'
    'Poppler' = 'Poppler (PDF, optional)'; '桌面窗口' = 'Desktop window'; '快捷方式' = 'Shortcuts'; 'Claude' = 'Claude Code'
    'ChatGPT' = 'ChatGPT Codex'; 'Gemini' = 'Gemini CLI'; 'Antigravity' = 'Antigravity (optional)'; 'DeepSeek' = 'DeepSeek Harness'
    '备份' = 'Backup'; '更新' = 'Update'; 'OK' = 'Done' }
$StateEn = @{ '正常' = 'OK'; '已装' = 'Installed'; '跳过' = 'Skipped'; '缺' = 'Missing'; '失败' = 'Failed' }
$LoginEn = @{
    claude = 'In Roundtable, click "Sign in" next to Claude and sign in to your Anthropic account in the browser; also sign in to the Claude desktop app (it must be open).'
    codex = 'Use the Codex desktop app, your local Codex sign-in or a text-only Direct API in Models & permissions.'
    gemini = 'In Roundtable, click "Sign in" next to Gemini and finish the Google sign-in in your browser (or set GEMINI_API_KEY yourself).'
    antigravity = 'Open Antigravity and sign in with your Google account; then pick Antigravity under Settings → Gemini backend.'
    deepseek = 'Open DeepSeek Harness and sign in; then tick "use the desktop login" in Roundtable settings (or set DEEPSEEK_API_KEY).'
}
function Key-Text($k) { if ($script:Lang -eq 'zh') { return $k }; foreach ($p in $KeyEn.Keys) { if ($k.StartsWith($p)) { return $KeyEn[$p] } }; return $k }
function State-Text($s) { if ($script:Lang -eq 'zh') { return $s }; if ($StateEn[$s]) { return $StateEn[$s] }; return $s }
function Note-Text($key, $s, $d) {
    if ($script:Lang -eq 'zh') { return $d }
    $agent = $key -match '^(Claude|ChatGPT|Gemini|Antigravity|DeepSeek)'
    switch ($s) {
        '正常' { if ($key -like 'Python*' -or $key -eq '系统' -or $key -eq 'WebView2') { return ($d -replace '[^\x20-\x7E]+', ' ').Trim() } else { return 'Ready' } }
        '已装' { return 'Installed — sign in with your own account (see the list below)' }
        '跳过' { if ($agent) { return 'Not on this PC — shown greyed out in Roundtable; appears automatically once installed' } else { return 'Optional, skipped' } }
        default { return 'See "Show details" for the error' }
    }
}

# ---------- 窗口 ----------
$font = New-Object System.Drawing.Font('Microsoft YaHei UI', 9)
$form = New-Object System.Windows.Forms.Form
$form.Font = $font; $form.AutoScaleMode = 'Dpi'
$form.ClientSize = New-Object System.Drawing.Size(680, 520)
$form.FormBorderStyle = 'FixedDialog'; $form.MaximizeBox = $false; $form.StartPosition = 'CenterScreen'
$ico = Join-Path $Root 'static\icon.ico'
if (Test-Path $ico) { try { $form.Icon = New-Object System.Drawing.Icon($ico) } catch {} }

$head = New-Object System.Windows.Forms.Panel
$head.SetBounds(0, 0, 680, 78); $head.BackColor = [System.Drawing.Color]::White
$form.Controls.Add($head)
$hTitle = New-Object System.Windows.Forms.Label
$hTitle.Font = New-Object System.Drawing.Font('Microsoft YaHei UI', 14, [System.Drawing.FontStyle]::Bold)
$hTitle.SetBounds(20, 10, 520, 32); $head.Controls.Add($hTitle)
$hSub = New-Object System.Windows.Forms.Label
$hSub.SetBounds(22, 42, 630, 34); $hSub.ForeColor = [System.Drawing.Color]::DimGray; $head.Controls.Add($hSub)
$bLang = New-Object System.Windows.Forms.LinkLabel
$bLang.SetBounds(590, 14, 80, 20); $bLang.TextAlign = 'TopRight'; $head.Controls.Add($bLang)
$line = New-Object System.Windows.Forms.Label
$line.SetBounds(0, 78, 680, 1); $line.BackColor = [System.Drawing.Color]::Gainsboro; $form.Controls.Add($line)

# 第一页：说明 / 选项
$pWelcome = New-Object System.Windows.Forms.Panel
$pWelcome.SetBounds(0, 80, 680, 390); $form.Controls.Add($pWelcome)
$wText = New-Object System.Windows.Forms.Label
$wText.SetBounds(24, 16, 630, 210); $pWelcome.Controls.Add($wText)
$cShort = New-Object System.Windows.Forms.CheckBox
$cShort.SetBounds(26, 236, 600, 24); $cShort.Checked = -not $NoShortcut; $pWelcome.Controls.Add($cShort)
$rZip = New-Object System.Windows.Forms.RadioButton
$rZip.SetBounds(26, 52, 400, 24); $pWelcome.Controls.Add($rZip)
$tZip = New-Object System.Windows.Forms.TextBox
$tZip.SetBounds(46, 80, 500, 24); $tZip.Text = $Zip; $pWelcome.Controls.Add($tZip)
$bBrowse = New-Object System.Windows.Forms.Button
$bBrowse.SetBounds(554, 78, 96, 28); $pWelcome.Controls.Add($bBrowse)
$rGit = New-Object System.Windows.Forms.RadioButton
$rGit.SetBounds(26, 120, 600, 24); $pWelcome.Controls.Add($rGit)
$wNote = New-Object System.Windows.Forms.Label
$wNote.SetBounds(26, 164, 620, 44); $wNote.ForeColor = [System.Drawing.Color]::DimGray; $pWelcome.Controls.Add($wNote)

$rZip.Checked = $true
$rGit.Enabled = $false
foreach ($c in $rZip, $tZip, $bBrowse, $rGit, $wNote) { $c.Visible = ($Mode -eq 'update') }
$cShort.Visible = ($Mode -eq 'install')
$bBrowse.Add_Click({
    $d = New-Object System.Windows.Forms.OpenFileDialog
    $d.Filter = (L 'zip_filter')
    if ($d.ShowDialog($form) -eq 'OK') { $tZip.Text = $d.FileName; $rZip.Checked = $true }
})

# 第二页：进度和结果
$pRun = New-Object System.Windows.Forms.Panel
$pRun.SetBounds(0, 80, 680, 390); $pRun.Visible = $false; $form.Controls.Add($pRun)
$rStatus = New-Object System.Windows.Forms.Label
$rStatus.SetBounds(20, 10, 640, 22); $pRun.Controls.Add($rStatus)
$bar = New-Object System.Windows.Forms.ProgressBar
$bar.SetBounds(20, 34, 640, 18); $bar.Maximum = 1000; $pRun.Controls.Add($bar)
$list = New-Object System.Windows.Forms.ListView
$list.SetBounds(20, 60, 640, 196); $list.View = 'Details'; $list.FullRowSelect = $true; $list.HeaderStyle = 'Nonclickable'
[void]$list.Columns.Add('', 170); [void]$list.Columns.Add('', 80); [void]$list.Columns.Add('', 366)
$pRun.Controls.Add($list)
$todoBox = New-Object System.Windows.Forms.TextBox
$todoBox.SetBounds(20, 262, 640, 92); $todoBox.Multiline = $true; $todoBox.ReadOnly = $true; $todoBox.ScrollBars = 'Vertical'
$todoBox.BackColor = [System.Drawing.Color]::FromArgb(255, 250, 235); $pRun.Controls.Add($todoBox)
$logBox = New-Object System.Windows.Forms.TextBox
$logBox.SetBounds(20, 60, 640, 294); $logBox.Multiline = $true; $logBox.ReadOnly = $true; $logBox.ScrollBars = 'Both'; $logBox.WordWrap = $false
$logBox.Font = New-Object System.Drawing.Font('Consolas', 9); $logBox.Visible = $false; $pRun.Controls.Add($logBox)
$bDetails = New-Object System.Windows.Forms.LinkLabel
$bDetails.SetBounds(20, 362, 200, 22); $pRun.Controls.Add($bDetails)

# 底部按钮
$bottom = New-Object System.Windows.Forms.Label
$bottom.SetBounds(0, 470, 680, 1); $bottom.BackColor = [System.Drawing.Color]::Gainsboro; $form.Controls.Add($bottom)
$bGo = New-Object System.Windows.Forms.Button;     $bGo.SetBounds(420, 482, 120, 30); $form.Controls.Add($bGo)
$bClose = New-Object System.Windows.Forms.Button;  $bClose.SetBounds(550, 482, 110, 30); $form.Controls.Add($bClose)
$bLaunch = New-Object System.Windows.Forms.Button; $bLaunch.SetBounds(280, 482, 130, 30); $bLaunch.Visible = $false; $form.Controls.Add($bLaunch)
$form.AcceptButton = $bGo

$script:notes = [ordered]@{}   # 项目 -> @(状态, 说明)
$script:todos = @()            # @(key, 名字, 中文说明)
$script:running = $false; $script:finished = $false; $script:exitCode = $null
$script:logAll = New-Object System.Text.StringBuilder

function Render-Results {
    $list.BeginUpdate(); $list.Items.Clear()
    foreach ($k in $script:notes.Keys) {
        $s, $d = $script:notes[$k]
        $it = New-Object System.Windows.Forms.ListViewItem((Key-Text $k))
        [void]$it.SubItems.Add((State-Text $s)); [void]$it.SubItems.Add((Note-Text $k $s $d))
        if ($s -in '缺', '失败') { $it.ForeColor = [System.Drawing.Color]::Firebrick }
        elseif ($s -eq '跳过') { $it.ForeColor = [System.Drawing.Color]::Gray }
        elseif ($s -in '正常', '已装') { $it.ForeColor = [System.Drawing.Color]::DarkGreen }
        $it.ToolTipText = $d
        [void]$list.Items.Add($it)
    }
    $list.EndUpdate(); $list.ShowItemToolTips = $true
    if ($script:finished -and $Mode -eq 'install') {
        $agentsSeen = @($script:notes.Keys | Where-Object { $_ -match '^(Claude|ChatGPT|Gemini|DeepSeek)' -and $script:notes[$_][0] -eq '已装' })
        if ($script:todos.Count) {
            $i = 1; $lines = @((L 'todo'))
            foreach ($t in $script:todos) { $lines += ($(if ($script:Lang -eq 'zh') { '{0}. {1}：{2}' } else { '{0}. {1}: {2}' }) -f $i, $(if ($script:Lang -eq 'zh') { $t[1] } else { Key-Text $t[1] }), $(if ($script:Lang -eq 'zh') { $t[2] } else { $LoginEn[$t[0]] })); $i++ }
            $todoBox.Text = ($lines -join "`r`n")
        } elseif (-not $agentsSeen.Count) { $todoBox.Text = (L 'no_todo') }
        $todoBox.Visible = [bool]$todoBox.Text -and -not $logBox.Visible
    } else { $todoBox.Visible = $false }
}

function Apply-Lang {
    $form.Text = (L "title_$Mode")
    $hTitle.Text = (L "title_$Mode"); $hSub.Text = (L "sub_$Mode"); $bLang.Text = (L 'lang')
    if ($Agents) { $hTitle.Text = (L 'title_agent') + '  ' + (($Agents.Split(',') | ForEach-Object { Key-Text (Agent-Name $_) }) -join ', '); $hSub.Text = (L 'sub_agent') }
    $wText.Text = $(if ($Mode -eq 'install') { L 'welcome_install' } else { L 'welcome_update' })
    if ($Mode -eq 'update') { $wText.Height = 30 }
    $cShort.Text = (L 'shortcut'); $rZip.Text = (L 'from_zip'); $bBrowse.Text = (L 'browse'); $wNote.Text = (L 'upd_note')
    $rGit.Text = (L 'from_git')
    $list.Columns[0].Text = (L 'col_item'); $list.Columns[1].Text = (L 'col_state'); $list.Columns[2].Text = (L 'col_note')
    $bDetails.Text = $(if ($logBox.Visible) { L 'hide' } else { L 'details' })
    $bGo.Text = $(if ($Mode -eq 'install') { L 'start_install' } else { L 'start_update' })
    $bClose.Text = $(if ($script:running -and $Mode -eq 'install') { L 'cancel' } else { L 'close' })
    $bLaunch.Text = (L 'launch')
    if ($script:finished) { $rStatus.Text = $(if ($script:exitCode -eq 0) { L 'done_ok' } else { L 'done_bad' }) }
    elseif ($script:running) { $rStatus.Text = (L 'working') }
    Render-Results
}

$bLang.Add_LinkClicked({ $script:Lang = $(if ($script:Lang -eq 'zh') { 'en' } else { 'zh' }); Apply-Lang })
$bDetails.Add_LinkClicked({
    $logBox.Visible = -not $logBox.Visible
    $list.Visible = -not $logBox.Visible
    if ($logBox.Visible) { $logBox.Text = $script:logAll.ToString(); $logBox.SelectionStart = $logBox.TextLength; $logBox.ScrollToCaret() }
    Apply-Lang
})

$runner = New-Object RoundtableRunner
$timer = New-Object System.Windows.Forms.Timer
$timer.Interval = 200
$expected = $(if ($Agents) { 6 } elseif ($Mode -eq 'install') { 12 } else { 8 })
$UpdSteps = @{ '当前' = 1; '查询' = 2; '最新' = 2; '下载' = 3; '新版' = 3; '关闭' = 4; '备份' = 5; '更新' = 6; '安装' = 7; 'OK' = 8 }

function Handle-Line([string]$s) {
    if ($s -match '^\s*$') { return }
    if ($s -match '[█▒]' -or $s -match '^[\s\-\\|/]+$') { return }   # winget 的进度条动画
    if ($s.StartsWith('##NOTE|')) {
        $p = $s.Split('|', 4); if ($p.Count -ge 4) { $script:notes[$p[1]] = @($p[2], $p[3]) }
        $script:changed = $true; return
    }
    if ($s.StartsWith('##TODO|')) { $p = $s.Split('|', 4); if ($p.Count -ge 4) { $script:todos += , @($p[1], $p[2], $p[3]) }; return }
    [void]$script:logAll.AppendLine($s)
    if ($logBox.Visible) { $logBox.AppendText($s + "`r`n") }
    if ($s -match '^\[(.+?)\] (.*)$') {
        if ($Mode -eq 'update' -and $UpdSteps.ContainsKey($Matches[1])) { $script:step = [math]::Max($script:step, $UpdSteps[$Matches[1]]) }
        if ($Mode -eq 'update' -or $Matches[1] -eq '装') { $rStatus.Text = (L 'working') + '  ' + $Matches[2] }
        if ($Mode -eq 'update' -and $Matches[1] -in 'X') { $script:notes[$(if ($script:Lang -eq 'zh') { '更新' } else { 'Update' })] = @('失败', $Matches[2]); $script:changed = $true }
        if ($Mode -eq 'update' -and $Matches[1] -in '备份', '更新', 'OK') { $script:notes[$Matches[1]] = @('正常', $Matches[2]); $script:changed = $true }
    }
}

$script:step = 0
$timer.Add_Tick({
    $s = $null; $n = 0; $script:changed = $false
    while ($n -lt 400 -and $runner.Lines.TryDequeue([ref]$s)) { Handle-Line $s; $n++ }
    $done = if ($Mode -eq 'install') { $script:notes.Count } else { $script:step }
    $bar.Value = [int][math]::Min(950, 30 + 920 * $done / $expected)
    if ($script:changed) { Render-Results }
    if ($runner.Finished() -and $runner.Lines.IsEmpty) {
        $timer.Stop()
        $script:running = $false; $script:finished = $true; $script:exitCode = $runner.P.ExitCode
        $bar.Value = 1000
        $hostExe = Join-Path $Root 'app\圆桌.exe'
        $bLaunch.Visible = ($Mode -eq 'install' -and -not $Agents -and $script:exitCode -eq 0 -and (Test-Path $hostExe))
        $bGo.Visible = $false
        if ($script:exitCode -ne 0 -and -not $logBox.Visible) { $bDetails.ForeColor = [System.Drawing.Color]::Firebrick }
        Apply-Lang
        $form.Activate()
        if ($ResultFile) {
            $res = @{ exit = $script:exitCode; notes = @($script:notes.Keys | ForEach-Object { @{ key = $_; state = $script:notes[$_][0]; detail = $script:notes[$_][1] } })
                      todos = @($script:todos | ForEach-Object { $_[0] }); todo_text = $todoBox.Text; log = $script:logAll.ToString() }
            [IO.File]::WriteAllText($ResultFile, ($res | ConvertTo-Json -Depth 5), (New-Object System.Text.UTF8Encoding($false)))
        }
        if ($CloseWhenDone) { $form.Close() }
    }
})

function Start-Work {
    $ps = Join-Path $env:SystemRoot 'System32\WindowsPowerShell\v1.0\powershell.exe'
    if ($Mode -eq 'install') {
        if ($Agents) { $a = "-NoProfile -ExecutionPolicy Bypass -File `"$(Join-Path $Root 'install.ps1')`" -Yes -OnlyAgents -Agents $Agents" }
        else {
            $a = "-NoProfile -ExecutionPolicy Bypass -File `"$(Join-Path $Root 'install.ps1')`" -Yes -Agents none -Language $script:Lang"
            if (-not $cShort.Checked) { $a += ' -NoShortcut' }
        }
    } else {
        $a = "-NoProfile -ExecutionPolicy Bypass -File `"$(Join-Path $PSScriptRoot 'update.ps1')`" -Yes"
        if ($InstallRoot) { $a += " -InstallRoot `"$(Join-Path $Root '.')`"" }
        if ($Force) { $a += ' -Force' }
        if (-not $tZip.Text.Trim() -or -not (Test-Path -LiteralPath $tZip.Text.Trim())) { [void][System.Windows.Forms.MessageBox]::Show($form, (L 'need_zip'), $form.Text); return }
        $a += " -Zip `"$($tZip.Text.Trim())`""
    }
    $pWelcome.Visible = $false; $pRun.Visible = $true; $bGo.Enabled = $false
    $script:running = $true; $bar.Value = 30
    Apply-Lang
    $runner.Start($ps, $a, $Root)
    $timer.Start()
}

$bGo.Add_Click({ Start-Work })
$bLaunch.Add_Click({ Start-Process -FilePath 'explorer.exe' -ArgumentList "`"$(Join-Path $Root 'app\圆桌.exe')`""; $form.Close() })
$bClose.Add_Click({ $form.Close() })
$form.Add_FormClosing({
    param($sender, $e)
    if ($script:running) {
        if ($Mode -eq 'update') {
            if ([System.Windows.Forms.MessageBox]::Show($form, (L 'close_update'), $form.Text, 'YesNo', 'Question') -ne 'Yes') { $e.Cancel = $true }
            return
        }
        if ([System.Windows.Forms.MessageBox]::Show($form, (L 'confirm_cancel'), $form.Text, 'YesNo', 'Warning') -ne 'Yes') { $e.Cancel = $true; return }
        $timer.Stop(); $runner.Kill()
    }
})
$form.Add_Shown({ $form.Activate(); $form.ActiveControl = $bGo; if ($Auto) { Start-Work } })
$bLang.TabStop = $false

Apply-Lang
[void]$form.ShowDialog()
if ($Mode -eq 'update' -and $runner.P) {
    $runner.P.WaitForExit()
    # 从安装程序启动时，退出码也用于决定是否更新卸载登记。
    if ($InstallRoot) { exit $runner.P.ExitCode }
} elseif ($InstallRoot) { exit 1 }
