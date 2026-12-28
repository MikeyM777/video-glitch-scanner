@echo off
chcp 65001 >nul
cd /d "%~dp0"
title Video Glitch Scanner
if not exist scanner.py (echo [X] Extract the ZIP first: right click the ZIP, "Extract All", then run START.bat from the new folder. & pause & exit /b 1)
set "PATH=%LOCALAPPDATA%\Microsoft\WinGet\Links;%LOCALAPPDATA%\Programs\Python\Python312;%LOCALAPPDATA%\Programs\Python\Python312\Scripts;%PATH%"

rem ================= first run: install what is missing =================
python -c "import sys; sys.exit(sys.version_info[:2] < (3, 8))" >nul 2>nul
if errorlevel 1 call :need winget & echo Installing Python... & winget install -e --id Python.Python.3.12 --scope user --silent --accept-package-agreements --accept-source-agreements
python -c "import sys; sys.exit(sys.version_info[:2] < (3, 8))" >nul 2>nul
if errorlevel 1 (echo [X] Python install failed. Install from python.org, tick "Add to PATH", run START.bat again. & pause & exit /b 1)

where ffprobe >nul 2>nul
if errorlevel 1 call :need winget & echo Installing ffmpeg... & winget install -e --id Gyan.FFmpeg --silent --accept-package-agreements --accept-source-agreements
where ffprobe >nul 2>nul
if errorlevel 1 for /d %%D in ("%LOCALAPPDATA%\Microsoft\WinGet\Packages\Gyan.FFmpeg*" "%ProgramFiles%\WinGet\Packages\Gyan.FFmpeg*") do for /d %%E in ("%%D\*") do set "PATH=%%E\bin;%PATH%"
where ffprobe >nul 2>nul
if errorlevel 1 (echo [X] ffmpeg install failed. Close this window and run START.bat again. & pause & exit /b 1)

rem ================= run =================
echo.
echo  Video Glitch Scanner is running.
echo  The page opens in your browser by itself.
echo  Keep this window open while you use it. Close it to stop.
echo.
python scanner.py
if %errorlevel%==3 exit /b
echo.
echo The program stopped. Press a key to close.
pause >nul
exit /b

:need
where %1 >nul 2>nul || (echo [X] winget missing. Open Microsoft Store, update "App Installer", run START.bat again. & pause & exit 1)
exit /b
