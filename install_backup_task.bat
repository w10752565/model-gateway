@echo off
chcp 65001 >nul
REM ============================================================
REM  网关数据库 · 每日自动备份 · 定时任务安装脚本
REM  作用：注册一个 Windows 计划任务，每天 02:00 自动备份数据库
REM  用法：右键"以管理员身份运行"本文件
REM ============================================================

set TASK_NAME=AI_Gateway_DailyBackup
set SCRIPT=%~dp0backup_db.py
set PYTHON=python

echo ============================================================
echo   网关数据库每日备份 - 定时任务安装
echo ============================================================
echo.

REM 检查 python 是否可用
where %PYTHON% >nul 2>&1
if errorlevel 1 (
    echo [错误] 没找到 python，请先安装 Python 3 并加入 PATH
    pause
    exit /b 1
)

echo [0/3] 检查备份凭据环境变量（值不写入脚本/任务/日志）...
if "%BACKUP_TOKEN%"=="" (
    echo [错误] 未设置环境变量 BACKUP_TOKEN。
    echo   请先在系统环境变量中设置 BACKUP_TOKEN（与服务端同一凭据），
    echo   重开本窗口后再运行。不要把凭据写进任何文件。
    pause
    exit /b 1
)
echo   BACKUP_TOKEN 已设置（值不显示）

echo [1/3] 删除旧的同名任务（如果存在）...
schtasks /Delete /TN "%TASK_NAME%" /F >nul 2>&1

echo [2/3] 创建每日 02:00 自动备份任务（继承当前用户环境变量）...
schtasks /Create /TN "%TASK_NAME%" /TR "\"%PYTHON%\" \"%SCRIPT%\"" /SC DAILY /ST 02:00 /F
if errorlevel 1 (
    echo [错误] 创建任务失败，请确认是否"以管理员身份运行"
    pause
    exit /b 1
)

echo [3/3] 立即测试运行一次...
schtasks /Run /TN "%TASK_NAME%"

echo.
echo ============================================================
echo   安装完成！
echo   - 每天 02:00 自动备份到 backups\ 目录
echo   - 双击 backups\index.html 查看所有备份
echo   - 手动管理：taskschd.msc（任务计划程序）找 %TASK_NAME%
echo   - 卸载命令：schtasks /Delete /TN "%TASK_NAME%" /F
echo ============================================================
pause
