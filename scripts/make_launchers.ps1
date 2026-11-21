# 功能：桌面「ChatBot启动器」文件夹十三件套制作(幂等可重跑,已存在即覆盖刷新)
#   chatbot 启动器 / 大肥鱼 启动器 / chatbot-NapCat / 大肥鱼-NapCat /
#   chatbot-面板 / 大肥鱼-面板 / chatbot-NapCat登录 / 大肥鱼-NapCat登录 /
#   语音合成-TTS / chatbot-关闭器 / 大肥鱼-关闭器 / Ollama 启动器 / Ollama-关闭器
# 约定:栈启动器/NapCat/关闭器全走 powershell -WindowStyle Hidden(完全无窗,已在监听自动跳过);
#       TTS 保留状态窗口(显示模型加载/心跳,关窗口=连 api_v2+frpc 一起停,Job Object 绑定);
#       面板/NapCat登录 为 .url 纯网页快捷方式;
#       2026-11-21 快捷方式名对齐桌面实况(对齐桌面实况:2026-11-21 快捷方式名中性化回 chatbot-*(桌面如已被手动改名,重跑会并存中性命名版本,请自行取舍),补两栈启动器与 Ollama 对),
#       并清理旧 chatbot-* 残留防重复
# 日期：2026-10-26

$ErrorActionPreference = 'Continue'
$ProgressPreference = 'SilentlyContinue'
$desktop = [Environment]::GetFolderPath('Desktop')
$dir = Join-Path $desktop 'ChatBot启动器'
New-Item -ItemType Directory -Force -Path $dir | Out-Null
$sh = New-Object -ComObject WScript.Shell

function New-CbShortcut([string]$name, [string]$target, [string]$argLine,
                        [string]$icon = '', [string]$workDir = '', [int]$winStyle = 7) {
    $sc = $sh.CreateShortcut((Join-Path $dir $name))
    $sc.TargetPath = $target
    if ($argLine) { $sc.Arguments = $argLine }
    if ($icon) { $sc.IconLocation = $icon }
    if ($workDir) { $sc.WorkingDirectory = $workDir }
    $sc.WindowStyle = $winStyle
    $sc.Save()
    Write-Host ("  已创建: " + $name)
}

# 0.本脚本产物一律中性 chatbot-* 命名(仓库隐私铁律);桌面如存在手动改名的同名快捷方式不受影响
Get-ChildItem $dir -File -ErrorAction SilentlyContinue | Where-Object { $_.Name -like 'chatbot-*' } | ForEach-Object {
    Remove-Item $_.FullName -Force
    Write-Host ("  已清理旧命名残留: " + $_.Name)
}

Write-Host "=== ChatBot 启动器十三件套 -> $dir ==="

# 1/2.两栈全栈启动器(redis→Ollama→server→NapCat 一键,幂等无窗)
New-CbShortcut 'chatbot 启动器.lnk' 'C:\Windows\System32\WindowsPowerShell\v1.0\powershell.exe' `
    '-NoProfile -ExecutionPolicy Bypass -WindowStyle Hidden -File "D:\code\Git_Local\ChatBot\V3.0-local\scripts\start-qingxun.ps1"' `
    -icon 'C:\Windows\System32\imageres.dll,109'   # 绿色播放箭头(启动)
New-CbShortcut '大肥鱼 启动器.lnk' 'C:\Windows\System32\WindowsPowerShell\v1.0\powershell.exe' `
    '-NoProfile -ExecutionPolicy Bypass -WindowStyle Hidden -File "D:\code\Git_Local\ChatBot\Vdafeiyu\scripts\start-dafeiyu.ps1"' `
    -icon 'C:\Windows\System32\imageres.dll,109'

# 3/4.两栈 NapCat(无窗;对应端口已监听自动跳过;WMI 启动脱离父进程常驻)
New-CbShortcut 'chatbot-NapCat.lnk' 'C:\Windows\System32\WindowsPowerShell\v1.0\powershell.exe' `
    '-NoProfile -ExecutionPolicy Bypass -WindowStyle Hidden -File "D:\code\Git_Local\ChatBot\V3.0-local\scripts\start_napcat.ps1"' `
    -icon 'C:\Program Files\Tencent\QQNT\QQ.exe,0'
New-CbShortcut '大肥鱼-NapCat.lnk' 'C:\Windows\System32\WindowsPowerShell\v1.0\powershell.exe' `
    '-NoProfile -ExecutionPolicy Bypass -WindowStyle Hidden -File "D:\code\Git_Local\ChatBot\Vdafeiyu\scripts\start-napcat.ps1"' `
    -icon 'C:\Program Files\Tencent\QQNT\QQ.exe,0'

# 5~8.两栈管理面板 + 两栈 NapCat WebUI 登录页(.url 纯网页快捷方式)
$panels = @(
    , @('chatbot-面板.url', 'http://127.0.0.1:8091')
    , @('大肥鱼-面板.url', 'http://127.0.0.1:8081')
    , @('chatbot-NapCat登录.url', 'http://127.0.0.1:6099/webui')
    , @('大肥鱼-NapCat登录.url', 'http://127.0.0.1:6089/webui')
)
foreach ($p in $panels) {
    $content = "[InternetShortcut]`r`nURL=" + $p[1] + "`r`nIconIndex=0"
    [IO.File]::WriteAllText((Join-Path $dir $p[0]), $content)
    Write-Host ("  已创建: " + $p[0])
}

# 9.语音合成 TTS(控制台窗口显示加载状态;关窗口=api_v2+frpc 随 Job Object 一起停止)
New-CbShortcut '语音合成-TTS.lnk' 'D:\code\Git_Local\ChatBot\V3.0\tts-tools\GPT-SoVITS启动器3.0.exe' '' `
    -icon 'D:\code\Git_Local\ChatBot\V3.0\tts-tools\启动器.ico,0' `
    -workDir 'D:\code\Git_Local\ChatBot\V3.0\tts-tools' -winStyle 1

# 10/11.两栈关闭器(禁看护任务+杀该栈全部进程;配套启动器重新拉起;不停共用 Ollama)
New-CbShortcut 'chatbot-关闭器.lnk' 'C:\Windows\System32\WindowsPowerShell\v1.0\powershell.exe' `
    '-NoProfile -ExecutionPolicy Bypass -WindowStyle Hidden -File "D:\code\Git_Local\ChatBot\V3.0-local\scripts\stop-qingxun.ps1"' `
    -icon 'C:\Windows\System32\imageres.dll,101'   # 红叉/停用图标(imageres 101=关闭)
New-CbShortcut '大肥鱼-关闭器.lnk' 'C:\Windows\System32\WindowsPowerShell\v1.0\powershell.exe' `
    '-NoProfile -ExecutionPolicy Bypass -WindowStyle Hidden -File "D:\code\Git_Local\ChatBot\Vdafeiyu\scripts\stop-dafeiyu.ps1"' `
    -icon 'C:\Windows\System32\imageres.dll,101'

# 12/13.Ollama 启动/关闭器(2026-11-21 加:两栈共用 11434 单实例,独立于两栈关闭器单独控制)
New-CbShortcut 'Ollama 启动器.lnk' 'C:\Windows\System32\WindowsPowerShell\v1.0\powershell.exe' `
    '-NoProfile -ExecutionPolicy Bypass -WindowStyle Hidden -File "D:\code\Git_Local\ChatBot\scripts\start-ollama.ps1"' `
    -icon 'D:\ollama\ollama.exe,0'
New-CbShortcut 'Ollama-关闭器.lnk' 'C:\Windows\System32\WindowsPowerShell\v1.0\powershell.exe' `
    '-NoProfile -ExecutionPolicy Bypass -WindowStyle Hidden -File "D:\code\Git_Local\ChatBot\scripts\stop-ollama.ps1"' `
    -icon 'C:\Windows\System32\imageres.dll,101'

Write-Host "=== 完成,共 13 件 ==="
Get-ChildItem $dir | ForEach-Object { "  " + $_.Name }
