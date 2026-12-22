@echo off
chcp 65001 >nul
cd /d "%~dp0"
setlocal enabledelayedexpansion

if not exist ".venv\Scripts\python.exe" (
    echo Не найдено окружение .venv в папке программы.
    echo Создайте его командами:
    echo   python -m venv .venv
    echo   .venv\Scripts\python.exe -m pip install -r requirements.txt
    goto :fail
)

set "PYINSTALLER=.venv\Scripts\pyinstaller.exe"
if not exist "%PYINSTALLER%" (
    echo PyInstaller не установлен, ставлю окружение из requirements.txt...
    ".venv\Scripts\python.exe" -m pip install --disable-pip-version-check -r requirements.txt
    if errorlevel 1 goto :fail
)

rem Базовый Python окружения: из него берутся DLL Tcl/Tk и libffi (в Anaconda они в Library).
".venv\Scripts\python.exe" -c "import sys; print(sys.base_prefix)" > "%TEMP%\ytdl_base.txt"
set /p BASE=<"%TEMP%\ytdl_base.txt"
del "%TEMP%\ytdl_base.txt" >nul 2>&1
echo Базовый Python: %BASE%

set PYI_ARGS=--noconfirm --clean --onefile --windowed --name YouTubeDownloader --collect-all yt_dlp --collect-all imageio_ffmpeg

set "BIN=%BASE%\Library\bin"
set "LIBR=%BASE%\Library\lib"
if exist "%BIN%" (
    for %%D in (tcl86t.dll tk86t.dll zlib.dll zlib-ng2.dll ffi.dll ffi-7.dll ffi-8.dll libssl-3-x64.dll libcrypto-3-x64.dll libexpat.dll libbz2.dll liblzma.dll libzstd.dll brotlicommon.dll brotlidec.dll brotlienc.dll) do (
        if exist "%BIN%\%%D" set PYI_ARGS=!PYI_ARGS! --add-binary "%BIN%\%%D;."
    )
)
for %%D in (tcl8.6 tk8.6) do (
    if exist "%LIBR%\%%D" set PYI_ARGS=!PYI_ARGS! --add-data "%LIBR%\%%D;tcl/%%D"
)

echo Собираю YouTubeDownloader.exe — обычно 1-2 минуты, окно не закрывайте...
"%PYINSTALLER%" %PYI_ARGS% youtube_downloader.py
if errorlevel 1 goto :fail

if exist build rmdir /s /q build
if exist YouTubeDownloader.spec del /q YouTubeDownloader.spec

echo.
echo Готово: "%~dp0dist\YouTubeDownloader.exe"
if exist README.md (
    copy /y README.md "dist\README.md" >nul
    echo Памятка: "%~dp0dist\README.md"
) else (
    echo Памятка README.md не найдена — положите её в dist вручную.
)
for %%F in ("dist\YouTubeDownloader.exe") do echo Размер: %%~zF байт
echo Скопируйте этот файл на другой компьютер — Python там не нужен.
goto :wait

:fail
echo.
echo Сборка не удалась. Причина в сообщениях выше.

:wait
echo.
echo Окно закроется по нажатию клавиши.
pause >nul
