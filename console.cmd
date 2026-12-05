@echo off
rem Wrapper for the console plugin pane (Windows).
rem
rem A fresh plugin pane closes when its process exits, so a console crash
rem would take the pane with it and hide the error. Run the console; on a
rem non-zero exit print the relaunch hint and wait for a key before the
rem pane closes.
rem
rem The POSIX wrapper (console.sh) is kept untouched for unix.

setlocal EnableExtensions
set "HERE=%~dp0"
call "%HERE%bin\herdr-synapse.cmd" console %*
set "RC=%ERRORLEVEL%"
if not "%RC%"=="0" (
  echo.
  echo herdr-synapse console exited with status %RC%.
  echo Relaunch with: herdr-synapse ui console   (or: herdr plugin action invoke herdr-synapse.console)
  echo Logs: herdr-synapse doctor; herdr plugin log list --plugin herdr-synapse
  echo Press any key to close this pane.
  pause >nul
)
exit /b %RC%
