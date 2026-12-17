param([switch]$SessionWatchdog)
$ErrorActionPreference = 'Stop'
$root = Split-Path -Parent $PSScriptRoot
$deployment = Join-Path $env:LOCALAPPDATA 'OMS-RAG-Public'
$python = Join-Path $root 'var\web-venv\Scripts\python.exe'
$pythonw = Join-Path $root 'var\web-venv\Scripts\pythonw.exe'
$controller = Join-Path $PSScriptRoot 'windows_service.py'
$identity = [Security.Principal.WindowsIdentity]::GetCurrent()
if (-not (Test-Path -LiteralPath $pythonw)) { throw 'Create var/web-venv first.' }
New-Item -ItemType Directory -Force -Path $deployment | Out-Null
$dir = Get-Item -LiteralPath $deployment
if ($dir.Attributes -band [IO.FileAttributes]::ReparsePoint) { throw 'Deployment directory is a reparse point.' }
$acl = New-Object Security.AccessControl.DirectorySecurity
$acl.SetOwner($identity.User)
$acl.SetAccessRuleProtection($true, $false)
foreach ($sid in @($identity.User.Value,'S-1-5-18','S-1-5-32-544')) {
    $principal = [Security.Principal.SecurityIdentifier]::new($sid)
    $rule = [Security.AccessControl.FileSystemAccessRule]::new($principal,'FullControl','ContainerInherit,ObjectInherit','None','Allow')
    $acl.AddAccessRule($rule)
}
$currentAcl = Get-Acl -LiteralPath $deployment
function RuleList($security) {
    $security.GetAccessRules($true, $true, [Security.Principal.SecurityIdentifier]) | ForEach-Object {
        "$($_.IdentityReference)|$($_.AccessControlType)|$($_.FileSystemRights)|$($_.InheritanceFlags)|$($_.PropagationFlags)"
    } | Sort-Object
}
if (-not $currentAcl.AreAccessRulesProtected -or $currentAcl.GetOwner([Security.Principal.SecurityIdentifier]) -ne $identity.User -or
    (Compare-Object @(RuleList $acl) @(RuleList $currentAcl))) {
    Set-Acl -LiteralPath $deployment -AclObject $acl
}
if ($env:OMS_RAG_HTTPS -eq '1') {
    & $python $controller provision
    if ($LASTEXITCODE) { throw 'Provisioning failed.' }
}

$name = 'OMS RAG Public HTTPS 8113 Watchdog'
$action = New-ScheduledTaskAction -Execute $pythonw -Argument ('"' + $controller + '" check') -WorkingDirectory $root
$prior = Get-ScheduledTask -TaskName $name -ErrorAction SilentlyContinue
if ($prior -and ($prior.Actions.Execute -ne $action.Execute -or $prior.Actions.Arguments -ne $action.Arguments)) {
    throw "Task name already in use: $name"
}
$startup = [Environment]::GetFolderPath('Startup')
$shortcutPath = Join-Path $startup 'OMS RAG Public 8113 Watchdog.lnk'
$watchArgs = '"' + $controller + '" watch-session'
$enabled = Join-Path $deployment 'session-watchdog.enabled'
$shell = New-Object -ComObject WScript.Shell
if (Test-Path -LiteralPath $shortcutPath) {
    $existing = $shell.CreateShortcut($shortcutPath)
    if ($existing.TargetPath -ne $pythonw -or $existing.Arguments -ne $watchArgs) {
        throw "Startup shortcut name already in use: $shortcutPath"
    }
}
if ($SessionWatchdog) {
    $shortcut = $shell.CreateShortcut($shortcutPath)
    $shortcut.TargetPath = $pythonw
    $shortcut.Arguments = $watchArgs
    $shortcut.WorkingDirectory = $root
    $shortcut.Description = 'Check the OMS RAG service on 8113 every five minutes in the signed-in session'
    $shortcut.Save()
    New-Item -Type File -Force -Path $enabled | Out-Null
    $watcher = Start-Process -FilePath $pythonw -ArgumentList $watchArgs -WorkingDirectory $root -WindowStyle Hidden -PassThru
    if ($watcher.WaitForExit(1500) -and $watcher.ExitCode -ne 0) { throw 'Session watchdog failed to start.' }
    if ($prior) { Disable-ScheduledTask -TaskName $name | Out-Null }
    Write-Output "Installed session watchdog for $($identity.Name). Startup shortcut: $shortcutPath"
    return
}
$logon = New-ScheduledTaskTrigger -AtLogOn -User $identity.Name
$timer = New-ScheduledTaskTrigger -Once -At (Get-Date).AddMinutes(5) -RepetitionInterval (New-TimeSpan -Minutes 5)
$principal = New-ScheduledTaskPrincipal -UserId $identity.Name -LogonType Interactive -RunLevel Limited
$settings = New-ScheduledTaskSettingsSet -MultipleInstances IgnoreNew -StartWhenAvailable -AllowStartIfOnBatteries -DontStopIfGoingOnBatteries -ExecutionTimeLimit (New-TimeSpan -Minutes 1)
Register-ScheduledTask -TaskName $name -Action $action -Trigger @($logon,$timer) -Principal $principal -Settings $settings -Force | Out-Null
Start-ScheduledTask -TaskName $name
if (Test-Path -LiteralPath $enabled) { Remove-Item -LiteralPath $enabled }
if (Test-Path -LiteralPath $shortcutPath) { Remove-Item -LiteralPath $shortcutPath }
Write-Output "Scheduled $name for $($identity.Name). Runtime files: $deployment"
