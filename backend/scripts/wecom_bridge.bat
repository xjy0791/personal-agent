@echo off
chcp 65001 >nul
rem 企业微信桥接程序：后台常驻运行，断线自动重连。日志在 backend\data\logs\app.log
rem 开机自启（只需执行一次，在 PowerShell 中运行）：
rem   schtasks /Create /TN "PersonalAgentWecom" /TR "\"D:\Claude Code\personal-agent\backend\scripts\wecom_bridge.bat\"" /SC ONLOGON /RL LIMITED /F
rem 取消自启：schtasks /Delete /TN "PersonalAgentWecom" /F
rem 停止运行：任务管理器中结束 pythonw.exe（命令行含 app.wecom）
cd /d "%~dp0.."
set "PYW=.venv\Scripts\pythonw.exe"
if not exist "%PYW%" set "PYW=..\..\fund_graph\.venv\Scripts\pythonw.exe"
if exist "%PYW%" (
    start "" /B "%PYW%" -m app.wecom
) else (
    echo 找不到 pythonw.exe：请在 backend 目录创建 .venv 并安装依赖（pip install -e .）
    pause
)
