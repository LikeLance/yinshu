@echo off
setlocal
chcp 65001 >nul
cd /d "%~dp0"
echo ============================================
echo   银枢 YinShu - 可信银行智能体
echo   首次运行会自动生成模拟数据，约需 5 秒
echo ============================================
set "PYTHON_CMD=python"
if exist ".venv\Scripts\python.exe" set "PYTHON_CMD=.venv\Scripts\python.exe"
"%PYTHON_CMD%" --version >nul 2>nul
if errorlevel 1 (
  echo [错误] 未找到 python，请先安装 Python 3.11+ 并加入 PATH
  pause
  exit /b 1
)
"%PYTHON_CMD%" -c "import fastapi, httpx, openpyxl, uvicorn" >nul 2>nul
if errorlevel 1 (
  echo [提示] 正在补齐运行依赖...
  "%PYTHON_CMD%" -m pip install -r requirements.txt
)
"%PYTHON_CMD%" start.py
pause
