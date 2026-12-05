<#
.SYNOPSIS
  herdr-synapse manifest event gate (Windows).

.DESCRIPTION
  Herdr runs this for pane.agent_detected, pane.closed, and pane.exited.
  The notifier daemon already watches those events over its own
  subscription, so when a live daemon serves this session the hook exits 0
  fast without starting Python. Only when no daemon is alive does the hook
  run the Python reconciler through the launcher (`herdr-synapse
  hook-event`).

  Liveness is `<session>/daemon.json` naming a pid that is alive and whose
  process start time still matches the recorded one. On Windows the
  recorded start time is the process creation time as
  `YYYY-MM-DDTHH:MM:SSZ` (UTC, second precision) - the same value
  `herdr_team.platform_compat.process_start_time` computes in Python and
  writes into daemon.json. A wrong "alive" verdict is the only unsafe
  outcome, and it needs both a live pid and an identical start time in a
  file only the daemon writes.

  If the session dir cannot be derived here, the hook falls through to
  Python, which always computes the right answer.
#>
[CmdletBinding()]
param(
  [Parameter(Position = 0)]
  [string]$Event = ''
)

$ErrorActionPreference = 'SilentlyContinue'
$root = Split-Path -Parent $PSScriptRoot

# --- derive the session dir ------------------------------------------------
$stateRoot = $env:HERDR_TEAM_STATE_DIR
if (-not $stateRoot) { $stateRoot = $env:HERDR_PLUGIN_STATE_DIR }
$sock = $env:HERDR_SOCKET_PATH
$slug = ''
if ($sock) {
  $leaf = Split-Path -Leaf $sock
  if ($leaf -eq 'herdr.sock') {
    $dir = Split-Path -Parent $sock
    $parent = Split-Path -Parent $dir
    if ((Split-Path -Leaf $parent) -eq 'sessions') {
      $slug = Split-Path -Leaf $dir
    } else {
      $slug = 'default'
    }
  }
}

if ($stateRoot -and $slug) {
  $daemonJson = Join-Path (Join-Path (Join-Path $stateRoot 'sessions') $slug) 'daemon.json'
  if (Test-Path -LiteralPath $daemonJson) {
    $raw = Get-Content -LiteralPath $daemonJson -Raw -ErrorAction SilentlyContinue
    if ($raw) {
      try { $doc = $raw | ConvertFrom-Json } catch { $doc = $null }
      if ($doc -and $doc.pid -and $doc.start_time) {
        $proc = Get-Process -Id ([int]$doc.pid) -ErrorAction SilentlyContinue
        if ($proc) {
          # The same token the daemon recorded: the process creation time
          # in UTC, truncated to the second.
          $live = $proc.StartTime.ToUniversalTime().ToString('yyyy-MM-ddTHH:mm:ss') + 'Z'
          if ($live -eq [string]$doc.start_time) {
            exit 0
          }
        }
      }
    }
  }
}

# --- slow path: the Python reconciler ---------------------------------------
# The hook exits 0 in every case that is not a bug in the plugin: when the
# launcher itself cannot run its JSON error stays on stderr for the plugin
# log, but the event hook still succeeds.
$launcher = Join-Path $root 'bin\herdr-synapse.cmd'
if (Test-Path -LiteralPath $launcher) {
  & $launcher 'hook-event' $Event | Out-Null
}
exit 0
