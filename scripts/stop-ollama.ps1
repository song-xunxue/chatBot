# 功能：Ollama serve 共用关闭器——精确按 11434 监听者 PID + ollama 系进程名定位，杀进程树
# 日期：2026-11-21
# 变更日志：
#   2026-11-21 首版：taskkill /T /F 杀 ollama 系进程(serve 主进程+runner 子进程+ollama app 托盘)；
#               serve 无状态(模型在磁盘/无登录态/无落盘数据)可安全强杀，无需优雅期；
#               两栈各自的关闭器**不停** Ollama(共用实例，一栈关完另一栈可能还要用)——
#               全部收工时才用本脚本单独释放；QQ/NapCat 名称不匹配天然隔离绝不误伤
# 用法：
#   双击桌面「Ollama-关闭器」；可重复执行(未运行时提示后正常退出)。
# 日志：
#   D:\code\Git_Local\ChatBot\logs\ollama-stop.log

$Root = 'D:\code\Git_Local\ChatBot'
. (Join-Path $Root 'scripts\launcher-common.ps1')

$Log = Join-Path $Root 'logs\ollama-stop.log'
Write-SvcLog $Log 'STOP' '=== Ollama 关闭器 ==='

# 1.定位目标：①11434 监听者(名 ollama* 才算) ②名称精确匹配的 ollama 系进程兜底
#   (覆盖端口已释放但进程残留的异常态，及 'ollama app' 托盘进程)
$targets = @{}
foreach ($c in (Get-NetTCPConnection -LocalPort 11434 -State Listen -ErrorAction SilentlyContinue)) {
    $p = Get-Process -Id $c.OwningProcess -ErrorAction SilentlyContinue
    if ($p -and $p.ProcessName -like 'ollama*') { $targets[$p.Id] = $p }
}
foreach ($p in (Get-Process -ErrorAction SilentlyContinue | Where-Object { $_.ProcessName -in @('ollama', 'ollama app') })) {
    $targets[$p.Id] = $p
}

if (-not $targets.Count) {
    Write-SvcLog $Log 'kill' '无 ollama 系进程在运行'
    Write-SvcLog $Log 'done' '=== Ollama 未在运行,无需关闭 ==='
    exit 0
}

# 2.杀进程树(/T 连 runner 子进程一起；serve 无状态强杀安全)
foreach ($p in $targets.Values) {
    Write-SvcLog $Log 'kill' ("停止 {0} PID={1}" -f $p.ProcessName, $p.Id)
    taskkill /PID $p.Id /T /F 2>&1 | Out-Null
}
Start-Sleep -Seconds 2

# 3.核验：端口释放 + 无残留进程
$left = @()
foreach ($c in (Get-NetTCPConnection -LocalPort 11434 -State Listen -ErrorAction SilentlyContinue)) { $left += "11434(PID=$($c.OwningProcess))" }
foreach ($p in (Get-Process -ErrorAction SilentlyContinue | Where-Object { $_.ProcessName -in @('ollama', 'ollama app') })) { $left += "$($p.ProcessName)(PID=$($p.Id))" }
if ($left.Count) {
    Write-SvcLog $Log 'done' ("关闭后仍有残留: " + ($left -join ','))
    exit 1
}
Write-SvcLog $Log 'done' '=== Ollama 已全部停止(下次启动:桌面 Ollama 启动器或任一栈一键启动器自动带起) ==='
exit 0
