@echo off
REM Build script for Claude Session Browser
REM ---------------------------------------
REM Builds the app as "onedir" (fast start, nothing unpacked to temp)
REM and packs it into a real installer with Inno Setup.
REM
REM Prerequisites (once):
REM   pip install pyinstaller pywebview pystray Pillow bleak truststore certifi
REM   (bleak, truststore and certifi are imported lazily: without them the
REM   build succeeds but the Clawdmeter link and Windows TLS store are missing)
REM   winget install JRSoftware.InnoSetup

setlocal
REM Only on the machine where this path exists; CI brings its own Tcl/Tk.
if not defined TCL_LIBRARY if exist "%LOCALAPPDATA%\Programs\Python\Python311\tcl\tcl8.6" set TCL_LIBRARY=%LOCALAPPDATA%\Programs\Python\Python311\tcl\tcl8.6
set SETUPTOOLS_USE_DISTUTILS=stdlib
REM ISCC can be preset from outside (CI installs Inno Setup elsewhere).
if not defined ISCC set ISCC="%LOCALAPPDATA%\Programs\Inno Setup 6\ISCC.exe"

echo.
echo [0/5] Uebersetzungen pruefen...
REM Catches missing English sentences and mixed-up placeholders before they
REM end up in a release.
set PYTHONIOENCODING=utf-8
python tools\check_i18n.py
if errorlevel 1 goto :error

echo.
echo [1/5] Alte Builds loeschen...
if exist build rmdir /s /q build
if exist dist rmdir /s /q dist

echo.
echo [2/5] PyInstaller: onedir-Build (fuer Installer)...
pyinstaller ^
  --onedir ^
  --noconsole ^
  --clean ^
  --name ClaudeSessionBrowser ^
  --icon claude_sessions.ico ^
  --add-data "claude_sessions.ico;." ^
  --hidden-import pystray ^
  --hidden-import PIL ^
  claude_sessions.py
if errorlevel 1 goto :error

echo.
echo [3/5] Separater Updater (setup.iss erwartet dist\csb_updater.exe)...
pyinstaller --clean --noconfirm csb_updater.spec
if errorlevel 1 goto :error
REM Status line helper (setup.iss expects dist\csb_statusline.exe). Claude Code
REM runs it after each response and hands it the usage numbers.
pyinstaller --clean --noconfirm csb_statusline.spec
if errorlevel 1 goto :error

echo.
echo [4/5] Inno Setup: Installer bauen...
%ISCC% setup.iss
if errorlevel 1 goto :error

echo.
echo [5/5] PyInstaller: Onefile-Fallback (fuer alte v1.0.x-Auto-Updater)...
REM Second build as onefile - old versions that don't know installer_url yet
REM download it through exe_url like a plain app exe. This build checks at
REM start whether a real installation exists and hands over to the
REM installer otherwise.
pyinstaller ^
  --onefile ^
  --noconsole ^
  --clean ^
  --name ClaudeSessionBrowser-Onefile ^
  --icon claude_sessions.ico ^
  --add-data "claude_sessions.ico;." ^
  --hidden-import pystray ^
  --hidden-import PIL ^
  claude_sessions.py
if errorlevel 1 goto :error
REM Rename for shipping (exe_url in old versions points to this name)
if exist dist\ClaudeSessionBrowser.exe del /f /q dist\ClaudeSessionBrowser.exe
move /y dist\ClaudeSessionBrowser-Onefile.exe dist\ClaudeSessionBrowser.exe

echo.
echo ==============================================
echo Fertig!
echo   Installer:        dist\ClaudeSessionBrowser-Setup.exe  (neuer Weg)
echo   Onefile-Fallback: dist\ClaudeSessionBrowser.exe        (fuer alte v1.0.x)
echo ==============================================
pause
exit /b 0

:error
echo.
echo BUILD FEHLGESCHLAGEN.
pause
exit /b 1
