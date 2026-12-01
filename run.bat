@echo off
chcp 65001 >nul
cd /d "%~dp0"

if not exist ".venv\Scripts\python.exe" (
    echo Не найдено окружение .venv в папке программы.
    echo Создайте его командами:
    echo   C:\Anaconda\python.exe -m venv .venv
    echo   .venv\Scripts\python.exe -m pip install yt-dlp imageio-ffmpeg
    goto :wait
)

echo Запускаю youtube_downloader.py. Лог программы: run.log
".venv\Scripts\python.exe" -u youtube_downloader.py
set CODE=%ERRORLEVEL%

echo.
if not "%CODE%"=="0" (
    echo Программа завершилась с ошибкой, код %CODE%. Последние строки run.log:
    echo ------------------------------------------------------------
    powershell -NoProfile -Command "Get-Content -LiteralPath 'run.log' -Tail 25"
    echo ------------------------------------------------------------
) else (
    echo Программа закрыта. Полный вывод: run.log
)

:wait
echo.
echo Окно закроется только по нажатию клавиши.
pause >nul
