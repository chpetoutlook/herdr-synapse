@echo off
rem herdr-synapse manifest event gate (Windows).
rem
rem The logic lives in hook.ps1 (PowerShell): derive the session dir from
rem HERDR_SOCKET_PATH / HERDR_PLUGIN_STATE_DIR, read <session>/daemon.json,
rem and exit 0 fast when it names a live pid whose recorded process start
rem time still matches. Otherwise the Python reconciler runs through the
rem launcher (`herdr-synapse hook-event`).
rem
rem The POSIX gate (bin/hook) is kept untouched for unix.

setlocal EnableExtensions
powershell -NoProfile -NonInteractive -ExecutionPolicy Bypass -File "%~dp0hook.ps1" %*
rem A hook that dies leaves Herdr's plugin log with a failure and gains
rem nothing: every outcome is a success.
exit /b 0
