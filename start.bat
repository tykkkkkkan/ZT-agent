@echo off
chcp 65001 >nul
title 中渔天下 · AI 客服后台
REM 无论从哪里调用，都切到脚本所在目录，保证下面的相对路径可用
cd /d "%~dp0"

REM 优先用项目虚拟环境里的 Python，避免 PATH 指向系统 Python 导致依赖缺失
set "PY=python"
if exist ".venv\Scripts\python.exe" set "PY=.venv\Scripts\python.exe"
echo.
echo  ╔══════════════════════════════════════╗
echo  ║     中渔天下 · Django 开发服务器      ║
echo  ╚══════════════════════════════════════╝
echo.
echo  启动中，首次启动较慢请稍候...
echo.

REM 迁移闸：代码已引用新字段而数据库未更新时，直接启动会让订单等功能 500。
REM 发现未应用迁移就自动执行，避免"改了代码没改库"这类故障。
%PY% manage.py migrate --check >nul 2>&1
if errorlevel 1 (
    echo  [迁移] 检测到未应用的数据库迁移，正在自动执行...
    %PY% manage.py migrate --noinput
    if errorlevel 1 (
        echo  [错误] 迁移失败，请手动执行：%PY% manage.py migrate
        pause
        exit /b 1
    )
    echo  [迁移] 完成
)

REM 检测端口是否已被占用
netstat -ano | findstr ":8000" | findstr "LISTENING" >nul
if %errorlevel%==0 (
    echo  [提示] 8000 端口已被占用，直接打开浏览器
    start "" http://127.0.0.1:8000/
    exit /b 0
)

REM 启动服务器（后台运行）
start "ZTYServer" /min cmd /c "%PY% manage.py runserver 127.0.0.1:8000"

REM 等待服务器就绪
echo  等待服务器就绪...
setlocal enabledelayedexpansion
for /L %%i in (1,1,15) do (
    timeout /t 1 /nobreak >nul
    curl.exe -s -o NUL -w "%%{http_code}" http://127.0.0.1:8000/ 2>nul | findstr "200" >nul
    if !errorlevel!==0 (
        echo  [OK] 服务器已就绪，正在打开浏览器...
        start "" http://127.0.0.1:8000/
        echo.
        echo  ╔══════════════════════════════════════╗
        echo  ║  首页: http://127.0.0.1:8000/        ║
        echo  ║  后台: http://127.0.0.1:8000/admin/  ║
        echo  ║  关闭此窗口不会停止服务器            ║
        echo  ║  停止服务器请运行 stop.bat           ║
        echo  ╚══════════════════════════════════════╝
        pause
        exit /b 0
    )
)

echo  [错误] 服务器启动超时，请检查 Python 和依赖是否安装
pause
