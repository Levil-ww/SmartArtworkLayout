@echo off
chcp 65001 >nul
cd /d "%~dp0"
python main.py
if errorlevel 1 (
  echo.
  echo 程序异常退出，请把上面的错误信息截图反馈。
  pause
)
