param(
    [string]$SignInUserSid,
    [switch]$ShowErrorDialog
)

$ErrorActionPreference = 'Stop'

function New-ProtectedDirectory([string]$Path) {
    $acl = [Security.AccessControl.DirectorySecurity]::new()
    $acl.SetAccessRuleProtection($true, $false)
    $acl.SetOwner([Security.Principal.SecurityIdentifier]::new('S-1-5-32-544'))
    $permissions = @{
        'S-1-5-18' = 'FullControl'       # SYSTEM
        'S-1-5-32-544' = 'FullControl'   # Administrators
        'S-1-5-32-545' = 'ReadAndExecute' # Users
        'S-1-3-4' = 'ReadAndExecute'     # Owner Rights, excluding implicit ACL changes
    }
    foreach ($entry in $permissions.GetEnumerator()) {
        $sid = [Security.Principal.SecurityIdentifier]::new($entry.Key)
        $acl.AddAccessRule([Security.AccessControl.FileSystemAccessRule]::new(
            $sid, $entry.Value, 'ContainerInherit,ObjectInherit', 'None', 'Allow'
        ))
    }
    [void][IO.Directory]::CreateDirectory($Path, $acl)
}

function Install-RGBController {
    $identity = [Security.Principal.WindowsIdentity]::GetCurrent()
    $principal = [Security.Principal.WindowsPrincipal]::new($identity)
    $userSid = $identity.User.Value
    if (-not $principal.IsInRole([Security.Principal.WindowsBuiltInRole]::Administrator)) {
        $arguments = '-NoProfile -ExecutionPolicy RemoteSigned -File "{0}" -SignInUserSid {1} -ShowErrorDialog' -f $PSCommandPath, $userSid
        $powershell = Join-Path ([Environment]::SystemDirectory) 'WindowsPowerShell\v1.0\powershell.exe'
        $setup = Start-Process -FilePath $powershell -ArgumentList $arguments `
            -Verb RunAs -Wait -PassThru
        return $setup.ExitCode
    }
    if ($SignInUserSid -and $SignInUserSid -ne $userSid) {
        throw 'Approve setup as the Windows account that will run RGBController at sign-in.'
    }

    $source = Join-Path $PSScriptRoot 'rgbctl'
    if (-not (Test-Path -LiteralPath (Join-Path $source 'rgbctl.exe') -PathType Leaf) -or
        -not (Test-Path -LiteralPath (Join-Path $source '_internal') -PathType Container)) {
        throw "The Windows bundle is missing from $source."
    }
    $session = (Get-Process -Id $PID).SessionId
    if (Get-Process -Name rgbctl -ErrorAction SilentlyContinue | Where-Object SessionId -eq $session) {
        throw 'Quit RGBController from its tray menu, then run setup again.'
    }

    $programFiles = [Environment]::GetFolderPath('ProgramFiles')
    $installDir = Join-Path $programFiles 'RGBController'
    $tempDir = Join-Path $programFiles ("RGBController-setup-" + [guid]::NewGuid())
    $backupDir = "$tempDir-previous"
    $exe = Join-Path $installDir 'rgbctl.exe'
    $taskName = "RGBController-$userSid"
    $action = New-ScheduledTaskAction -Execute $exe -Argument '--minimized' -WorkingDirectory $installDir
    $trigger = New-ScheduledTaskTrigger -AtLogOn -User $identity.Name
    $taskUser = New-ScheduledTaskPrincipal -UserId $identity.Name -LogonType Interactive -RunLevel Highest
    $taskSettings = New-ScheduledTaskSettingsSet -ExecutionTimeLimit ([TimeSpan]::Zero) `
        -MultipleInstances IgnoreNew -AllowStartIfOnBatteries -DontStopIfGoingOnBatteries

    $placed = $false
    $savedPrevious = $false
    try {
        New-ProtectedDirectory $tempDir
        foreach ($item in Get-ChildItem -LiteralPath $source -Force) {
            Copy-Item -LiteralPath $item.FullName -Destination $tempDir -Recurse
        }
        if (Test-Path -LiteralPath $installDir) {
            $existing = Get-Item -LiteralPath $installDir -Force
            if (-not $existing.PSIsContainer -or ($existing.Attributes -band [IO.FileAttributes]::ReparsePoint)) {
                throw "Setup expected a normal directory at $installDir."
            }
            Move-Item -LiteralPath $installDir -Destination $backupDir
            $savedPrevious = $true
        }
        Move-Item -LiteralPath $tempDir -Destination $installDir
        $placed = $true
        Register-ScheduledTask -TaskName $taskName -Action $action -Trigger $trigger `
            -Principal $taskUser -Settings $taskSettings -Force | Out-Null
    } catch {
        if ($placed) {
            Remove-Item -LiteralPath $installDir -Recurse -Force
        }
        if ($savedPrevious) {
            Move-Item -LiteralPath $backupDir -Destination $installDir
        }
        throw
    } finally {
        if (Test-Path -LiteralPath $tempDir) {
            Remove-Item -LiteralPath $tempDir -Recurse -Force
        }
    }
    if ($savedPrevious) {
        Remove-Item -LiteralPath $backupDir -Recurse -Force -ErrorAction Continue
    }

    $oldShortcut = Join-Path ([Environment]::GetFolderPath('Startup')) 'rgbctl.lnk'
    if (Test-Path -LiteralPath $oldShortcut) {
        Remove-Item -LiteralPath $oldShortcut
    }
    $shell = New-Object -ComObject WScript.Shell
    $shortcutPath = Join-Path ([Environment]::GetFolderPath('Programs')) 'RGBController.lnk'
    $shortcut = $shell.CreateShortcut($shortcutPath)
    $shortcut.TargetPath = $exe
    $shortcut.WorkingDirectory = $installDir
    $shortcut.Save()

    Start-ScheduledTask -TaskName $taskName
    return 0
}

try {
    exit (Install-RGBController)
} catch {
    $message = $_.Exception.Message
    if ($ShowErrorDialog) {
        Add-Type -AssemblyName System.Windows.Forms
        [void][Windows.Forms.MessageBox]::Show($message, 'RGBController setup', 'OK', 'Error')
    } else {
        Write-Error -Message $message -ErrorAction Continue
    }
    exit 1
}
