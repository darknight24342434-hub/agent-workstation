# register_BotForgeTeamRuns.ps1 - registers the BotForgeTeamRuns scheduled task (run it by hand after acceptance).
# Runs scripts\teamrun_tick.py every minute through HiddenRun (pythonw + hiddenrun.pyw) so no console window
# ever flashes on the desktop. Python is resolved at registration time via the toolpath.py rules
# (Resolve-ToolPath); nothing is hardcoded. Safe to re-run: it refuses to overwrite.
# Needs BOTFORGE_HOME\System\Resolve-ToolPath.ps1 and BOTFORGE_HOME\System\HiddenRun.ps1.
# ASCII on purpose. This file only registers; tests never execute it.
$ErrorActionPreference = "Stop"
if (-not $env:BOTFORGE_HOME) { throw "Set BOTFORGE_HOME first" }
$system = Join-Path $env:BOTFORGE_HOME "System"
. (Join-Path $system "Resolve-ToolPath.ps1")
. (Join-Path $system "HiddenRun.ps1")
$root = Split-Path -Parent $PSScriptRoot
$tick = Join-Path $PSScriptRoot "teamrun_tick.py"
if (-not (Test-Path -LiteralPath $tick -PathType Leaf)) { throw "Missing teamrun_tick.py" }
if ($null -ne (Get-ScheduledTask -TaskName "BotForgeTeamRuns" -ErrorAction SilentlyContinue)) { throw "BotForgeTeamRuns already exists; unregister it first" }
$python = Resolve-ToolPath -Name python
$arg = "-X utf8 `"$tick`""
$action = New-HiddenTaskAction -Execute ([string]$python) -Argument $arg -WorkingDirectory $root
if (-not (Test-HiddenTaskAction -Action $action)) { throw "Action is not routed through hiddenrun" }
$trigger = New-ScheduledTaskTrigger -Once -At (Get-Date).AddMinutes(1) -RepetitionInterval (New-TimeSpan -Minutes 1)
$settings = New-ScheduledTaskSettingsSet -MultipleInstances IgnoreNew -ExecutionTimeLimit (New-TimeSpan -Minutes 30)
Register-ScheduledTask -TaskName "BotForgeTeamRuns" -Action $action -Trigger $trigger -Settings $settings -Description "BotForge team run tick every minute" -ErrorAction Stop
