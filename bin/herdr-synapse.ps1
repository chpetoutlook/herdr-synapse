<#
.SYNOPSIS
  herdr-synapse launcher (Windows, PowerShell).

.DESCRIPTION
  The PowerShell twin of bin/herdr-synapse.cmd. It resolves a Python
  interpreter (HERDR_TEAM_PYTHON, then "py -3", then "python"), refuses a
  MISSING interpreter, puts the plugin root on PYTHONPATH, exports
  HERDR_TEAM_ROOT, and runs `python -m herdr_team.cli` with the arguments it
  was given. An interpreter older than 3.9 is refused by the CLI itself,
  inside the interpreter this launcher starts - see the version gate below.

  The POSIX launcher (bin/herdr-synapse) is kept untouched for unix; this
  file is the Windows equivalent.
#>
[CmdletBinding()]
param(
  [Parameter(ValueFromRemainingArguments = $true)]
  [string[]]$Rest
)

$ErrorActionPreference = 'Stop'

# --- the double-quote guard ---------------------------------------------------
# A double-quote character in an argument can be stripped by the Windows command
# line before the CLI sees it, so the text would arrive altered - the reviewer
# measured it: a post whose body carried a quote lost it, and the options after
# it were lost too, silently. The launcher is the only place that can still see
# the raw argument, so it refuses the unsafe shapes HERE, loudly, naming the
# character and the argument index (2026-10-21 port fix, W-13).
#
# THE RULE, exactly, and it is the SAME rule the .cmd twin applies: an argument
# is SAFE when it carries no double-quote character at all, or when it is
# exactly ONE well-formed bare outer pair over the whole value - the first
# character is a quote, the last character is a quote, and the text between
# them carries no quote. Anything else is refused.
#
# Why the pair is safe, measured on this machine: a two-word body in one bare
# outer pair arrives at the CLI INTACT - the C runtime strips the pair as a
# unit - so the pair is not a hazard, and refusing it would break every
# multi-word text a shell passes, which is how every program passes one. The
# hazard is a quote that is NOT a whole-value pair: the runtime drops it and
# the text arrives changed, or the argument splits and the options after it are
# lost.
#
# A NEWLINE is deliberately NOT refused here: cmd.exe consumes it before the
# launcher is entered, so the launcher cannot see it at all - that guard
# belongs at the caller, in the stack-side wrapper. A single quote and an
# unquoted parenthesis were measured harmless and are not refused.
for ($i = 0; $i -lt $Rest.Count; $i++) {
  $value = $Rest[$i]
  if ($value.Contains('"')) {
    $safe = $false
    if ($value.Length -ge 2) {
      $first = $value.Substring(0, 1)
      $last = $value.Substring($value.Length - 1, 1)
      $inner = $value.Substring(1, $value.Length - 2)
      if ($first -eq '"' -and $last -eq '"' -and -not $inner.Contains('"')) { $safe = $true }
    }
    if (-not $safe) {
      $payload = [ordered]@{
        code = 'unsafe_argument'
        message = ('argument {0} contains a double-quote character, which the Windows command line strips before the CLI sees it; send the text without double quotes, or put a long body in a file and use --spill' -f ($i + 1))
        character = '"'
        argument_index = ($i + 1)
      }
      [Console]::Error.WriteLine(($payload | ConvertTo-Json -Compress))
      exit 2
    }
  }
}

$root = Split-Path -Parent $PSScriptRoot

# --- verify the root before anything else ---------------------------------------
# The root comes from the launcher's own location, never from the caller. It is
# VERIFIED here, before Python is even looked for, so a root that is not the
# plugin - a moved, half-copied or mis-pointed install - is refused with a
# NAMED error instead of dying later inside Python with No module named
# herdr_team (2026-10-21 port fix, W-19).
if (-not (Test-Path (Join-Path $root 'herdr_team\cli.py'))) {
  $payload = [ordered]@{
    code = 'plugin_root_incomplete'
    message = 'the herdr-synapse plugin root does not hold the herdr_team package; the launcher resolved a directory that is not the plugin'
    missing = 'herdr_team'
  }
  [Console]::Error.WriteLine(($payload | ConvertTo-Json -Compress))
  exit 1
}
if (-not (Test-Path (Join-Path $root 'vendor\win_curses'))) {
  $payload = [ordered]@{
    code = 'plugin_root_incomplete'
    message = 'the herdr-synapse plugin root does not hold the vendor runtime, so the curses panes cannot draw'
    missing = 'vendor/win_curses'
  }
  [Console]::Error.WriteLine(($payload | ConvertTo-Json -Compress))
  exit 1
}

# The interpreter is found by TRYING it, not by searching PATH first. The
# Get-Command probe this section used to run cost 1.5-3.5 s per call on this
# machine (measured 2026-10-21 - every PATH entry is a directory to scan) and
# every CLI call paid it: the daemon, the hook, the pane entrypoints, the UI
# popups. The ORDER is unchanged: HERDR_TEAM_PYTHON, then "py -3", then
# "python".
$exe = $null
$exeArgs = @()
if ($env:HERDR_TEAM_PYTHON) {
  $exe = $env:HERDR_TEAM_PYTHON
} else {
  $exe = 'py'
  $exeArgs = @('-3')
}

# A named interpreter that is a PATH is refused by a file test, which costs
# nothing and starts no process; a named interpreter that is a COMMAND is tried,
# and refused below if it turns out not to be there.
if ($env:HERDR_TEAM_PYTHON) {
  $named = $env:HERDR_TEAM_PYTHON
  if (-not (Test-Path -LiteralPath $named) -and ($named.Contains('/') -or $named.Contains('\'))) {
    [Console]::Error.WriteLine('{"code":"python_missing","message":"herdr-synapse needs Python 3.9 or newer: set HERDR_TEAM_PYTHON or put python on PATH"}')
    exit 1
  }
}

# --- version gate (3.9 or newer) -------------------------------------------------
# The gate is the CLI's own, and it runs INSIDE the interpreter this launcher
# starts. The launcher used to probe the version with a SECOND interpreter
# (--version) before it started the CLI, and that fork cost 2.7 s on this
# machine (measured 2026-10-21) - every CLI call paid it, so a call took ~12 s
# where the CLI itself takes ~2 s. One interpreter now does both: the CLI
# refuses an interpreter older than 3.9 by name, in the same JSON and with the
# same exit code (1) this launcher used (herdr_team/cli.py: _require_python).
#
# The launcher still refuses a MISSING interpreter by name: it is refused from
# the failure of the attempt itself, so the refusal costs no extra process.

$env:HERDR_TEAM_ROOT = $root
# UTF-8 everywhere: a Windows console defaults to a legacy code page, and the
# CLI prints glyphs it cannot encode (the roster's state icons), which turned
# `herdr-synapse who` into a UnicodeEncodeError instead of a roster. These two
# variables cover stdout AND the curses TUI panes.
$env:PYTHONUTF8 = '1'
$env:PYTHONIOENCODING = 'utf-8'
$env:PYTHONPATH = if ($env:PYTHONPATH) { "$root;$env:PYTHONPATH" } else { $root }
$vendor = Join-Path $root 'vendor\win_curses'
if (Test-Path $vendor) { $env:PYTHONPATH = "$vendor;$env:PYTHONPATH" }

# A name that is not there is refused BY NAME: PowerShell raises
# CommandNotFoundException when the command cannot be started, and the order
# is walked the same way the .cmd twin walks it (named, then "py -3", then
# "python"). The refusal is the same JSON and the same exit code (1) this
# launcher always used.
$missing = $false
$exitCode = 1
while ($true) {
  try {
    & $exe @exeArgs -m herdr_team.cli @Rest
    $exitCode = $LASTEXITCODE
    break
  } catch [System.Management.Automation.CommandNotFoundException] {
    if ($env:HERDR_TEAM_PYTHON) { $missing = $true; break }
    if ($exe -eq 'python') { $missing = $true; break }
    $exe = 'python'
    $exeArgs = @()
  }
}
if ($missing) {
  [Console]::Error.WriteLine('{"code":"python_missing","message":"herdr-synapse needs Python 3.9 or newer: set HERDR_TEAM_PYTHON or put python on PATH"}')
  exit 1
}
exit $exitCode
