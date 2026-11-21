# 功能：Ollama serve 共用启动器——两栈本地 LLM(qwen3:8b)/记忆向量(bge-m3,仅 V3.0-local 栈(6390))共用
#       同一 11434 实例；无窗拉起 + 幂等(已在线自动跳过) + 模型在位核验；
#       两栈一键启动器(start-qingxun/start-dafeiyu)内部也会以独立进程调用本脚本
# 日期：2026-11-21
# 变更日志：
#   2026-11-21 首版：幂等(HTTP /api/version 应答=复用，端口在但 API 不应答=不双拉防冲突) +
#              OLLAMA_MODELS 指向 D:\ollama\models(zip 版必设，否则模型目录漂移) +
#              Start-Svc 无窗拉起 + /api/tags 核验模型在位(缺失只告警不自动拉，大模型下载由用户主动决定) +
#              互斥锁防两栈启动器并发双拉
#   2026-11-21 修：/api/tags 加重试(3 次间隔 3s)——冷启动时 serve 先做 GPU 探测(实测 ~10s)才应答，
#              单次 5s 短超时会误报「模型列表查询失败」
# 用法：
#   双击桌面「Ollama 启动器」，或被两栈一键启动器内部调用；可重复执行。
# 日志：
#   D:\code\Git_Local\ChatBot\logs\ollama-launcher.log（serve 本体 stdout/stderr=logs\ollama.out/err.log）

param()

$Root = 'D:\code\Git_Local\ChatBot'
. (Join-Path $Root 'scripts\launcher-common.ps1')

$LogPath      = Join-Path $Root 'logs\ollama-launcher.log'
$OllamaExe    = 'D:\ollama\ollama.exe'
$OllamaDir    = 'D:\ollama'
$OllamaModels = 'D:\ollama\models'
$OllamaApi    = 'http://127.0.0.1:11434'
$ModelsWant   = @('bge-m3', 'qwen3:8b')   # bge-m3=记忆向量嵌入(6390 栈) / qwen3:8b=本地 LLM(两栈 LOCAL_LLM)

$mtx = Enter-StackLock 'Ollama'
if (-not $mtx) { Write-SvcLog $LogPath 'lock' '其它 Ollama 启动器正在运行,本实例退出(互斥锁)'; exit 0 }
try {
    Write-SvcLog $LogPath 'START' '=== Ollama 启动器 ==='

    # 1.幂等判定：API 应答=健康复用；端口在但 API 不应答=可能启动中/卡死，不双拉(真卡死先跑关闭器)
    $apiOk = $false
    try {
        $null = Invoke-WebRequest "$OllamaApi/api/version" -UseBasicParsing -TimeoutSec 3
        $apiOk = $true
    } catch {}
    if ($apiOk) {
        Write-SvcLog $LogPath 'ollama' '11434 已在线且 API 应答,跳过(复用现有实例)'
    } elseif (Test-SvcPort 11434) {
        Write-SvcLog $LogPath 'ollama' '11434 端口在但 API 未应答(启动中或卡死),不重复拉起;若持续无响应请先跑 Ollama-关闭器'
    } elseif (-not (Test-Path $OllamaExe)) {
        Write-SvcLog $LogPath 'ollama' "未找到 Ollama 可执行文件: $OllamaExe,放弃"; exit 1
    } else {
        # OLLAMA_MODELS 只注入 serve 子进程进程级环境(Start-Svc 保存/恢复调用方环境)，不污染系统
        $pid1 = Start-Svc -Exe $OllamaExe -ArgumentLine 'serve' -WorkDir $OllamaDir `
            -OutLog (Join-Path $Root 'logs\ollama.out.log') -ErrLog (Join-Path $Root 'logs\ollama.err.log') `
            -EnvVars @{ OLLAMA_MODELS = $OllamaModels }
        Write-SvcLog $LogPath 'ollama' "启动 ollama serve PID=$pid1 (OLLAMA_MODELS=$OllamaModels)"
        if (-not (Wait-SvcPort 11434 30)) {
            Write-SvcLog $LogPath 'ollama' '11434 30s 未就绪,详见 logs\ollama.err.log'; exit 1
        }
        Write-SvcLog $LogPath 'ollama' '11434 已就绪'
    }

    # 2.模型在位核验(两栈各自的用途;缺失只告警)
    # serve 刚起时可能在 GPU 探测(实测 21-11 冷启动 ~10s),/api/tags 短超时会误报——重试 3 次每次间隔 3s
    $tags = $null
    for ($try = 1; $try -le 3 -and -not $tags; $try++) {
        try { $tags = Invoke-RestMethod -Uri "$OllamaApi/api/tags" -TimeoutSec 8 } catch { Start-Sleep -Seconds 3 }
    }
    if ($tags) {
        foreach ($m in $ModelsWant) {
            $hit = @($tags.models | Where-Object { $_.name -like "$m*" })
            Write-SvcLog $LogPath 'model' $(if ($hit.Count -gt 0) { "$m 已就绪" } else { "$m 缺失,请手动执行: ollama pull $m" })
        }
    } else {
        Write-SvcLog $LogPath 'model' '模型列表查询失败(serve 应答慢),不影响服务;稍后可手动核验 ollama list'
    }

    Write-SvcLog $LogPath 'done' '=== Ollama 就绪 ==='
    exit 0
}
finally {
    try { $mtx.ReleaseMutex() } catch {}
    try { $mtx.Dispose() } catch {}
}
