#requires -Version 7.2
<#
双栈面板及通道上报令牌轮换。只输出状态和加密备份路径。
日期 2026-12-27
2026-12-27 M2 备份使用 Windows 当前用户 DPAPI，恢复时校验目录和配置版本。
#>
[CmdletBinding()]
param(
    [ValidateSet('Check', 'Rotate', 'Restore')][string]$Action = 'Check',
    [string]$BackupDirectory,
    [string]$BackupFile
)
$ErrorActionPreference = 'Stop'
Set-StrictMode -Version Latest
if (-not $IsWindows) { throw '本工具使用 Windows 当前用户加密存储。' }
$root = (Resolve-Path -LiteralPath (Join-Path $PSScriptRoot '..')).Path
$utf8 = [Text.UTF8Encoding]::new($false, $true)
$scope = [Security.Cryptography.DataProtectionScope]::CurrentUser
$files = @('V3.0-local/.env', 'Vdafeiyu/.env')
if (Test-Path -LiteralPath (Join-Path $root '.mcp.json')) { $files += '.mcp.json' }

function Get-ConfigDigest([byte[]]$Bytes) {
    return [Convert]::ToHexString([Security.Cryptography.SHA256]::HashData($Bytes))
}

function Set-LocalConfigBytes([string]$Path, [byte[]]$Bytes) {
    # 同目录原子替换，避免常驻客户端读到半份配置。
    $tmp = Join-Path (Split-Path -Parent $Path) ('.m2-credentials-' + [guid]::NewGuid().ToString('N') + '.tmp')
    try {
        [IO.File]::WriteAllBytes($tmp, $Bytes)
        [IO.File]::Replace($tmp, $Path, [NullString]::Value)
    } finally {
        if (Test-Path -LiteralPath $tmp) { Remove-Item -LiteralPath $tmp -Force }
    }
}

function Read-PrivateBackup([string]$Path) {
    $cipher = [IO.File]::ReadAllBytes($Path)
    $bytes = [Security.Cryptography.ProtectedData]::Unprotect($cipher, $null, $scope)
    $data = $utf8.GetString($bytes) | ConvertFrom-Json -AsHashtable -Depth 50
    if ($data.root -ne $root -or (Compare-Object @($data.before.Keys) $files)) {
        throw '备份与当前项目或文件列表不符。'
    }
    return $data
}

function New-StackConfig([string]$Text) {
    $newline = if ($Text.Contains([Environment]::NewLine)) { [Environment]::NewLine } else { [char]10 }
    foreach ($key in 'ACCESS_TOKEN', 'CHANNEL_TOKEN') {
        $pattern = '(?im)^[ \t]*(?:export[ \t]+)?' + $key + '[ \t]*=[^\r\n]*'
        $count = [regex]::Matches($Text, $pattern).Count
        if ($count -gt 1) { throw "存在重复配置 $key，未修改。" }
        $value = [Convert]::ToHexString([Security.Cryptography.RandomNumberGenerator]::GetBytes(32))
        if ($count -eq 1) {
            $Text = [regex]::Replace($Text, $pattern, "$key=$value")
        } else {
            if ($Text.Length -gt 0 -and -not $Text.EndsWith([char]10)) { $Text += $newline }
            $Text += "$key=$value" + $newline
        }
    }
    return $Text
}

function Update-LocalClients([string]$Text) {
    try {
        $config = $Text | ConvertFrom-Json -AsHashtable -Depth 60
        $changed = $false
        foreach ($name in 'chatbot-local', 'chatbot-dafeiyu') {
            $server = $config.mcpServers[$name]
            if ($server -and $server['env'] -and $server.env.Contains('PANEL_TOKEN')) {
                $stack = if ($name -eq 'chatbot-local') { 'V3.0-local' } else { 'Vdafeiyu' }
                $script = Join-Path $root "$stack/scripts/bot_mcp_server.py"
                if (-not ($server.args | Where-Object { [IO.Path]::GetFullPath($_, $root) -eq $script })) {
                    throw 'MCP 目标不匹配'
                }
                $server.env.Remove('PANEL_TOKEN')
                $changed = $true
            }
        }
        if ($changed) { return ($config | ConvertTo-Json -Depth 60) + [Environment]::NewLine }
        return $Text
    } catch { throw '本地 MCP 配置与预期不符，未修改。' }
}

$before = @{}
$after = @{}
$paths = @{}
foreach ($name in $files) {
    $item = Get-Item -LiteralPath (Join-Path $root $name) -Force
    if ($item.LinkType -or $item.Directory.LinkType) { throw '不处理链接指向的配置文件。' }
    if (Test-Path -LiteralPath (Join-Path $root '.git')) {
        git -C $root check-ignore -q -- $name
        if ($LASTEXITCODE -ne 0) { throw "$name 必须处于 Git 忽略范围。" }
    }
    $paths[$name] = $item.FullName
    $before[$name] = [IO.File]::ReadAllBytes($item.FullName)
}
if ($Action -eq 'Restore') {
    if (-not $BackupFile) { throw '请指定 BackupFile。' }
    $data = Read-PrivateBackup $BackupFile
    foreach ($name in $files) {
        $after[$name] = [Convert]::FromBase64String($data.before[$name])
        if ((Get-ConfigDigest $before[$name]) -notin @($data.expected[$name], (Get-ConfigDigest $after[$name]))) {
            throw "$name 已有其他修改，停止恢复以免覆盖。"
        }
    }
} else {
    foreach ($name in $files) {
        $text = $utf8.GetString($before[$name])
        $bom = if ($text.StartsWith([char]0xFEFF)) { [string][char]0xFEFF } else { '' }
        $text = $text.Substring($bom.Length)
        $updated = if ($name -eq '.mcp.json') { Update-LocalClients $text } else { New-StackConfig $text }
        $after[$name] = $utf8.GetBytes($bom + $updated)
    }
}
if ($Action -eq 'Check') {
    Write-Output "预检通过，共 $($files.Count) 个配置文件。未写入。"
    return
}
if (Get-ChildItem Env: | Where-Object { $_.Name -in 'ACCESS_TOKEN','CHANNEL_TOKEN','PANEL_TOKEN' -and $_.Value }) {
    throw '进程中存在令牌覆盖，先确认启动环境。'
}
if ([Net.NetworkInformation.IPGlobalProperties]::GetIPGlobalProperties().GetActiveTcpListeners() |
        Where-Object { $_.Port -in 8081, 8091 }) {
    throw '检测到面板端口正在监听。请先安排服务切换。'
}
if ($Action -eq 'Rotate') {
    if (-not $BackupDirectory) { throw '请指定仓库外的私有 BackupDirectory。' }
    $directory = [IO.Path]::GetFullPath($BackupDirectory)
    if ($directory -eq $root -or $directory.StartsWith($root + '\', [StringComparison]::OrdinalIgnoreCase)) {
        throw '备份位置必须在仓库外。'
    }
    [IO.Directory]::CreateDirectory($directory) | Out-Null
    $BackupFile = Join-Path $directory ("channel-" + [guid]::NewGuid().ToString('N') + '.dpapi')
    $bundle = @{root = $root; before = @{}; expected = @{}}
    foreach ($name in $files) {
        $bundle.before[$name] = [Convert]::ToBase64String($before[$name])
        $bundle.expected[$name] = Get-ConfigDigest $after[$name]
    }
    $plain = $utf8.GetBytes(($bundle | ConvertTo-Json -Depth 6 -Compress))
    $encrypted = [Security.Cryptography.ProtectedData]::Protect($plain, $null, $scope)
    [IO.File]::WriteAllBytes($BackupFile, $encrypted)
    $verified = Read-PrivateBackup $BackupFile
    foreach ($name in $files) {
        if ($verified.before[$name] -cne $bundle.before[$name]) { throw '备份核对失败，未写入。' }
    }
    Write-Output "已验证加密备份 $BackupFile"
}
$written = @()
try {
    foreach ($name in $files) {
        if ((Get-ConfigDigest ([IO.File]::ReadAllBytes($paths[$name]))) -ne (Get-ConfigDigest $before[$name])) {
            throw '配置在执行过程中发生变化。'
        }
        if ((Get-ConfigDigest $before[$name]) -eq (Get-ConfigDigest $after[$name])) { continue }
        Set-LocalConfigBytes $paths[$name] $after[$name]
        $written += $name
        if ((Get-ConfigDigest ([IO.File]::ReadAllBytes($paths[$name]))) -ne (Get-ConfigDigest $after[$name])) {
            throw '写入校验失败。'
        }
    }
} catch {
    foreach ($name in $written) { Set-LocalConfigBytes $paths[$name] $before[$name] }
    throw '写入中止，已撤销本次更改。'
}
Write-Output "已完成 $Action 并验证 $($written.Count) 个配置文件。"
