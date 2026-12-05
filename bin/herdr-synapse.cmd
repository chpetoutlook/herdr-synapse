@echo off
rem herdr-synapse launcher (Windows).
rem
rem Resolves a Python interpreter (HERDR_TEAM_PYTHON, then "py -3", then
rem "python"), refuses a MISSING interpreter, puts the plugin root on
rem PYTHONPATH, exports HERDR_TEAM_ROOT, and runs
rem `python -m herdr_team.cli` with the arguments it was given.
rem The interpreter older than 3.9 is refused by the CLI itself, inside the
rem interpreter this launcher starts - see the version gate below.
rem
rem The POSIX launcher (bin/herdr-synapse) is kept untouched for unix; this
rem file is the Windows equivalent and never changes the unix behaviour.

setlocal EnableExtensions EnableDelayedExpansion

rem --- plugin root (the parent of bin\) -----------------------------------------
rem The root is resolved BEFORE the guard on purpose: after a SHIFT, %~dp0
rem stops naming the launcher's own directory and falls back to the current
rem directory, and the guard shifts the arguments to count them. Resolving it
rem after the guard pointed PYTHONPATH at whatever directory the caller was
rem in, and the CLI failed with "No module named herdr_team" (2026-10-21).
set "HERE=%~dp0"
for %%I in ("%HERE%..") do set "ROOT=%%~fI"

rem --- verify the root before anything else --------------------------------------
rem The root comes from the launcher's own location, never from the caller. It is
rem VERIFIED here, before Python is even looked for, so a root that is not the
rem plugin - a moved, half-copied or mis-pointed install - is refused with a
rem NAMED error instead of dying later inside Python with No module named
rem herdr_team (2026-10-21 port fix, W-19).
if not exist "%ROOT%\herdr_team\cli.py" goto :plugin_root_incomplete
if not exist "%ROOT%\vendor\win_curses" goto :plugin_root_incomplete

rem --- the double-quote guard -------------------------------------------------
rem A double-quote character in an argument can be stripped by the Windows
rem command line before the CLI sees it, so the text would arrive altered -
rem the reviewer measured it: a post whose body carried a quote lost it, and
rem the options after it were lost too, silently. The launcher is the only
rem place that can still see the raw argument, so it refuses the unsafe
rem shapes HERE, loudly, naming the character and the argument index
rem (2026-10-21 port fix, W-13).
rem
rem THE RULE, exactly: an argument is SAFE when it carries no double-quote
rem character at all, or when it is exactly ONE well-formed bare outer pair
rem over the whole value - the first character is a quote, the last character
rem is a quote, and the text between them carries no quote. Anything else is
rem refused.
rem
rem Why the pair is safe, measured on this machine: a two-word body in one
rem bare outer pair arrives at the CLI INTACT - the C runtime strips the pair
rem as a unit - so the pair is not a hazard, and refusing it would break
rem every multi-word text a shell passes, which is how every program passes
rem one. The hazard is a quote that is NOT a whole-value pair: the runtime
rem drops it and the text arrives changed, or the argument splits and the
rem options after it are lost.
rem
rem The index is the ARGUMENT index, not a whitespace-token count: the
rem arguments are walked one at a time with SHIFT, so a body that contains a
rem space does not shift the numbering. The PowerShell twin
rem (bin/herdr-synapse.ps1) applies the same rule to the same raw value, and
rem the two name the same index for the same input.
rem
rem A NEWLINE is deliberately NOT refused here: cmd.exe consumes it before
rem this launcher is entered, so the launcher cannot see it at all - that
rem guard belongs at the caller, in the stack-side wrapper. A single quote and
rem an unquoted parenthesis were measured harmless and are not refused.
rem
rem The scan runs with delayed expansion OFF while the argument is captured,
rem so a '!' in the text is not eaten by it; the expansion is turned back on
rem for the comparison.
rem
rem The capture is written WITHOUT the usual wrapper quotes, and that is the
rem whole of the safety: with them, the argument's own first quote would
rem close the wrapper, and a metacharacter behind it would become a command
rem separator, so the text after it would run as a command in this
rem launcher's context (measured 2026-10-21, W-13). Without them the
rem argument's own quote structure governs the line: a metacharacter the
rem argument carries was inside a quoted region at the CALLER, and it stays
rem inside one here, so it cannot act. The value keeps its quotes and its
rem trailing spaces either way, so the rule below reads the same text.
set "HERDR_ARG_INDEX=0"
:herdr_guard_next
rem The counter lives OUTSIDE the two scopes below, because a variable set
rem inside a setlocal is discarded when that scope ends - and this is the
rem index the refusal names, so it has to survive the argument it counts.
set /a HERDR_ARG_INDEX+=1
rem The capture happens with the delayed expansion OFF, so a '!' in the text
rem is not eaten by it; the comparisons below need the expansion ON.
rem
rem BOTH scopes are ENDED at the end of the argument (W-28). The guard used to
rem leak two levels per argument and never ended either, and cmd.exe refuses
rem past 32 levels: a create with four members, a charter, four briefs and a
rem leader carries more than twenty arguments, so the launcher died on the way
rem to the argument it meant to name - "Maximum setlocal recursion level
rem reached" - and it named the index as the LITERAL text !HERDR_ARG_INDEX!,
rem because the leaked scope had the expansion switched off. The guard's whole
rem contract is to name WHICH argument is unsafe, and at the moment it fired
rem it could not.
setlocal DisableDelayedExpansion
if [%1]==[] goto :herdr_guard_empty
set HERDR_CUR=%1
setlocal EnableDelayedExpansion
rem a quote is found by REPLACING it with a marker and comparing: cmd.exe has
rem no escape for a quote inside an IF comparison.
set "HERDR_MARK=!HERDR_CUR:"=@Q@!"
if "!HERDR_MARK!"=="!HERDR_CUR!" goto :herdr_guard_next_arg
rem a quote is present: it must be ONE well-formed outer pair over the whole
rem value. A lone quote is not a pair.
if "!HERDR_MARK!"=="@Q@" goto :unsafe_argument
set "HERDR_FIRST=!HERDR_CUR:~0,1!"
set "HERDR_FIRSTMARK=!HERDR_FIRST:"=@Q@!"
if not "!HERDR_FIRSTMARK!"=="@Q@" goto :unsafe_argument
set "HERDR_LAST=!HERDR_CUR:~-1!"
set "HERDR_LASTMARK=!HERDR_LAST:"=@Q@!"
if not "!HERDR_LASTMARK!"=="@Q@" goto :unsafe_argument
rem the text BETWEEN the pair is read from the RAW argument, not from the
rem marked copy: in the marked copy the quotes are already the marker @Q@, so
rem a comparison could never pass, and every argument carrying a space was
rem refused.
set "HERDR_INNER=!HERDR_CUR:~1,-1!"
set "HERDR_INNERMARK=!HERDR_INNER:"=@Q@!"
if not "!HERDR_INNERMARK!"=="!HERDR_INNER!" goto :unsafe_argument
:herdr_guard_next_arg
endlocal
endlocal
shift
goto :herdr_guard_next
rem The list is empty: the scope the emptiness was checked in is ended here,
rem so the launcher carries ONE setlocal level from the guard to the end.
:herdr_guard_empty
endlocal
:herdr_guard_done


rem --- interpreter ---------------------------------------------------------------
rem The interpreter is found by TRYING it, not by searching PATH first. The
rem `where` probe this section used to run cost 1.5-3.5 s per call on this
rem machine (measured 2026-10-21 - every PATH entry is a directory to scan)
rem and every CLI call paid it: the daemon, the hook, the pane entrypoints,
rem the UI popups. The ORDER is unchanged: HERDR_TEAM_PYTHON, then "py -3",
rem then "python".
rem
rem A name that is not there is refused BY NAME, from the exit code: cmd.exe
rem answers 9009 for a command it cannot find, and the CLI's own exit codes
rem are 0-5, so the two can never be confused. The refusal is the same JSON
rem and the same exit code (1) this launcher always used.
set "PYEXE="
set "PYARGS="

if defined HERDR_TEAM_PYTHON goto :have_named_python

set "PYEXE=py"
set "PYARGS=-3"
goto :have_python

:have_named_python
set "PYEXE=%HERDR_TEAM_PYTHON%"
set "PYARGS="
rem A named interpreter that is a PATH is refused by a file test, which costs
rem nothing and starts no process; a named interpreter that is a COMMAND is
rem tried, and refused below if it turns out not to be there.
if exist "%HERDR_TEAM_PYTHON%" goto :have_python
rem A name with a separator in it is a PATH; one without is a COMMAND. Both
rem separators are tested, because a Windows path is written with a backslash.
set "HERDR_NOSLASH=%HERDR_TEAM_PYTHON:/=%"
set "HERDR_NOSLASH=%HERDR_NOSLASH:\=%"
if "%HERDR_NOSLASH%"=="%HERDR_TEAM_PYTHON%" goto :have_python
goto :python_missing

:have_python

rem --- version gate (3.9 or newer) ----------------------------------------------
rem The gate is the CLI's own, and it runs INSIDE the interpreter this
rem launcher starts. The launcher used to probe the version with a SECOND
rem interpreter (py -3 --version) before it started the CLI, and that fork
rem cost 2.7 s on this machine (measured 2026-10-21) - every CLI call paid
rem it, so a call took ~12 s where the CLI itself takes ~2 s. One interpreter
rem now does both: the CLI refuses an interpreter older than 3.9 by name, in
rem the same JSON and with the same exit code (1) this launcher used
rem (herdr_team/cli.py: _require_python).
rem
rem The launcher still refuses a MISSING interpreter by name: it is refused
rem from the exit code of the attempt, so the refusal costs no extra process.

rem --- environment ---------------------------------------------------------------
rem UTF-8 everywhere: a Windows console defaults to a legacy code page, and the
rem CLI prints glyphs it cannot encode (the roster's state icons), which turned
rem `herdr-synapse who` into a UnicodeEncodeError instead of a roster. These two
rem variables cover stdout AND the curses TUI panes.
set "PYTHONUTF8=1"
set "PYTHONIOENCODING=utf-8"
if defined PYTHONPATH (
  set "PYTHONPATH=%ROOT%;%PYTHONPATH%"
) else (
  set "PYTHONPATH=%ROOT%"
)
set "HERDR_TEAM_ROOT=%ROOT%"
if exist "%ROOT%\vendor\win_curses" set "PYTHONPATH=%ROOT%\vendor\win_curses;%PYTHONPATH%"

rem --- run ----------------------------------------------------------------------
rem The delegation runs with DELAYED EXPANSION OFF. With it on, cmd's delayed
rem phase scans the whole line, and an exclamation pair in the body would be
rem replaced with the LAUNCHER's own environment: !PATH! would arrive as the
rem launcher's PATH, and the body would be rewritten rather than truncated
rem (2026-10-21, W-13). The guard above needs the expansion for its own
rem comparisons, which is why it is turned back on there; the body does not.
setlocal DisableDelayedExpansion
"%PYEXE%" %PYARGS% -m herdr_team.cli %*
set "HERDR_EXIT=%ERRORLEVEL%"
setlocal EnableDelayedExpansion
rem 9009 is cmd.exe's answer for a command it cannot find. The CLI's own exit
rem codes are 0-5, so this can never be confused with a real answer.
if not "%HERDR_EXIT%"=="9009" goto :run_done
rem The interpreter named could not be started: try the next one in the order,
rem and refuse BY NAME when there is none left.
if "%PYEXE%"=="python" goto :python_missing
if defined HERDR_TEAM_PYTHON goto :python_missing
set "PYEXE=python"
set "PYARGS="
goto :run

:run_done
exit /b %HERDR_EXIT%

rem --- failures -----------------------------------------------------------------
:plugin_root_incomplete
if not exist "%ROOT%\herdr_team\cli.py" (
  1>&2 echo {"code":"plugin_root_incomplete","message":"the herdr-synapse plugin root does not hold the herdr_team package; the launcher resolved a directory that is not the plugin","missing":"herdr_team"}
  exit /b 1
)
1>&2 echo {"code":"plugin_root_incomplete","message":"the herdr-synapse plugin root does not hold the vendor runtime, so the curses panes cannot draw","missing":"vendor/win_curses"}
exit /b 1
rem The redirect goes FIRST: the JSON carries quotes, and cmd.exe's quote
rem parsing would otherwise swallow a trailing 1>&2 and print it as text.
:unsafe_argument
1>&2 echo {"code":"unsafe_argument","message":"argument !HERDR_ARG_INDEX! contains a double-quote character, which the Windows command line strips before the CLI sees it; send the text without double quotes, or put a long body in a file and use --spill","character":"\"","argument_index":!HERDR_ARG_INDEX!}
exit /b 2

:python_missing
1>&2 echo {"code":"python_missing","message":"herdr-synapse needs Python 3.9 or newer: set HERDR_TEAM_PYTHON or put python on PATH"}
exit /b 1

