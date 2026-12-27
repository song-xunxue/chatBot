"""
使用一次性项目副本验证 M2 令牌轮换和 DPAPI 恢复，不接触真实配置。
日期: 2026-12-27
2026-12-27 覆盖四值隔离、客户端去除覆盖、配置冲突保护及逐字节恢复。
"""
import json
import os
import shutil
import subprocess
from pathlib import Path

import pytest
from dotenv import dotenv_values


@pytest.mark.skipif(os.name != "nt" or not shutil.which("pwsh"), reason="需要 Windows DPAPI 和 PowerShell 7")
def test_rotate_and_restore_isolated_project(tmp_path):
    root = tmp_path / "project"
    script = root / "scripts" / "rotate-channel-credentials.ps1"
    script.parent.mkdir(parents=True)
    shutil.copyfile(Path(__file__).resolve().parents[1] / script.name, script)
    env = {k: v for k, v in os.environ.items() if k not in {"PANEL_TOKEN", "ACCESS_TOKEN", "CHANNEL_TOKEN"}}

    def invoke(*args, expect_success=True):
        proc = subprocess.run(["pwsh", "-NoProfile", "-File", str(script), *args], env=env, cwd=root,
                              capture_output=True, timeout=30)
        output = proc.stdout + proc.stderr
        assert b"fixture-prior" not in output
        if "面板端口正在监听".encode() in output:
            pytest.skip("轮换工具在面板运行时自动停止")
        assert (proc.returncode == 0) == expect_success, output.decode("utf-8", "replace")

    original = {}
    env_files = [root / stack / ".env" for stack in ("V3.0-local", "Vdafeiyu")]
    for path in env_files:
        path.parent.mkdir()
        original[path] = b"ACCESS_TOKEN=fixture-prior\r\nOTHER=unchanged\r\n"
    mcp = root / ".mcp.json"
    sample = {"mcpServers": {
        "chatbot-local": {"args": ["V3.0-local/scripts/bot_mcp_server.py"],
                          "env": {"PANEL_TOKEN": "fixture-prior", "PANEL_BASE": "http://127.0.0.1:8091"}},
        "other": {"env": {"keep": 1}},
    }}
    original[mcp] = json.dumps(sample).encode()
    for path, blob in original.items():
        path.write_bytes(blob)

    outside = tmp_path / "backups"
    invoke("-Action", "Check")
    invoke("-Action", "Rotate", "-BackupDirectory", str(root / "deny"), expect_success=False)
    assert all(p.read_bytes() == data for p, data in original.items())
    invoke("-Action", "Rotate", "-BackupDirectory", str(outside))
    backup, = outside.glob("*.dpapi")
    assert b"fixture-prior" not in backup.read_bytes()
    updated = json.loads(mcp.read_bytes())["mcpServers"]
    assert "PANEL_TOKEN" not in updated["chatbot-local"]["env"]
    assert updated["other"] == sample["mcpServers"]["other"]
    configs = [dotenv_values(p) for p in env_files]
    values = {v[k] for v in configs for k in ("ACCESS_TOKEN", "CHANNEL_TOKEN")}
    assert len(values) == 4 and all(len(x) == 64 for x in values)
    assert all(v["OTHER"] == "unchanged" for v in configs)

    changed = env_files[0]
    rotated = changed.read_bytes()
    changed.write_bytes(rotated + b"\nAPPEND=ok")
    invoke("-Action", "Restore", "-BackupFile", str(backup), expect_success=False)
    assert changed.read_bytes().endswith(b"APPEND=ok")
    changed.write_bytes(rotated)
    invoke("-Action", "Restore", "-BackupFile", str(backup))
    assert all(p.read_bytes() == data for p, data in original.items())
