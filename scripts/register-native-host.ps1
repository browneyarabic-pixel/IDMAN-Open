<#
.SYNOPSIS
  Registers the IDMAN Open native messaging host for Chrome and/or Edge
  (current user only, HKCU). Run AFTER loading the unpacked extension:
    1. Open chrome://extensions (or edge://extensions), enable Developer mode,
       "Load unpacked" -> select the .\extension folder.
    2. Copy the 32-letter extension ID shown for "IDMAN Open".
    3. .\scripts\register-native-host.ps1 -ExtensionId <ID>
#>
[CmdletBinding()]
param(
    [Parameter(Mandatory = $true)]
    [ValidatePattern('^[a-p]{32}$')]
    [string]$ExtensionId,

    [string]$PythonExe,

    [ValidateSet('Both', 'Chrome', 'Edge')]
    [string]$Browser = 'Both'
)

$ErrorActionPreference = 'Stop'
$root  = Split-Path -Parent $PSScriptRoot           # project root (…\IDMAN)
$hostPy = Join-Path $root 'host\idman_host.py'
if (-not (Test-Path $hostPy)) { throw "Host script not found: $hostPy" }

if (-not $PythonExe) {
    # Prefer console python.exe over pythonw.exe: through a .cmd launcher,
    # cmd.exe does not wait for GUI-subsystem children (pythonw), exits at
    # once, and Chrome/Edge kill the session with "Error when communicating
    # with the native messaging host". Tradeoff: a console window may flash
    # briefly per download in this POC (packaging will fix that properly).
    $cmd = Get-Command python.exe -ErrorAction SilentlyContinue
    if ($cmd) { $PythonExe = $cmd.Source }
    elseif (Test-Path 'C:\Python312\python.exe') { $PythonExe = 'C:\Python312\python.exe' }
    else {
        $cmd = Get-Command pythonw.exe -ErrorAction SilentlyContinue
        if (-not $cmd) { throw 'python.exe/pythonw.exe not found. Pass -PythonExe explicitly.' }
        $PythonExe = $cmd.Source
        Write-Warning 'Falling back to pythonw.exe: downloading via the .cmd launcher will likely fail (see comment above).'
    }
}
Write-Host "Python: $PythonExe"

$installDir = Join-Path $env:LOCALAPPDATA 'IDMAN'
New-Item -ItemType Directory -Force -Path $installDir | Out-Null

# One-shot native hosts receive no arguments from Chrome, so wrap python + script in a .cmd launcher.
# Copy the host script into the (ASCII) install dir first: a .cmd referencing a
# path with non-ASCII characters (e.g. "Projet par défaut") gets mangled by cmd.exe.
$installedHost = Join-Path $installDir 'idman_host.py'
Copy-Item -Force $hostPy $installedHost
Copy-Item -Force (Join-Path $root 'host\idman_gui.py') (Join-Path $installDir 'idman_gui.py')
Copy-Item -Force (Join-Path $root 'host\idman.ico') (Join-Path $installDir 'idman.ico')
Copy-Item -Force -Recurse (Join-Path $root 'host\sv_ttk') $installDir

# Start menu entry, to open the window without a browser download.
$shortcut = (New-Object -ComObject WScript.Shell).CreateShortcut((Join-Path ([Environment]::GetFolderPath('Programs')) 'IDMAN Open.lnk'))
$shortcut.TargetPath = Join-Path (Split-Path -Parent $PythonExe) 'pythonw.exe'
$shortcut.Arguments = "`"$(Join-Path $installDir 'idman_gui.py')`""
$shortcut.IconLocation = Join-Path $installDir 'idman.ico'
$shortcut.Save()

$launcher = Join-Path $installDir 'idman-host.cmd'
$utf8NoBom = New-Object System.Text.UTF8Encoding($false)
[System.IO.File]::WriteAllText($launcher, "@echo off`r`n`"$PythonExe`" `"$installedHost`" %*`r`n", $utf8NoBom)

$manifest = [ordered]@{
    name            = 'com.yassine.idman.open'
    description     = 'IDMAN Open native download host'
    path            = $launcher
    type            = 'stdio'
    allowed_origins = @("chrome-extension://$ExtensionId/")
}
$manifestPath = Join-Path $installDir 'com.yassine.idman.open.json'
[System.IO.File]::WriteAllText($manifestPath, ($manifest | ConvertTo-Json), $utf8NoBom)
Write-Host "Manifest: $manifestPath"

$targets = @{
    Chrome = "HKCU:\Software\Google\Chrome\NativeMessagingHosts\com.yassine.idman.open"
    Edge   = "HKCU:\Software\Microsoft\Edge\NativeMessagingHosts\com.yassine.idman.open"
}
foreach ($name in $targets.Keys) {
    if ($Browser -ne 'Both' -and $Browser -ne $name) { continue }
    New-Item -Path $targets[$name] -Force | Out-Null
    Set-ItemProperty -Path $targets[$name] -Name '(Default)' -Value $manifestPath
    Write-Host "Registered for $name : $($targets[$name])"
}
Write-Host "Done. Restart the browser (or reload the extension), then try a download."
