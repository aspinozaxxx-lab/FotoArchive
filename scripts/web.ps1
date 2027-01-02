[CmdletBinding()]
param(
    [ValidateSet('Start','Stop','Restart','Status','Autostart','DisableAutostart','Firewall')]
    [string]$Action = 'Status',
    [string]$InterfaceAlias = 'Ethernet'
)
$ErrorActionPreference = 'Stop'
$root = (Resolve-Path -LiteralPath (Join-Path $PSScriptRoot '..')).Path
$folder = Join-Path $env:LOCALAPPDATA 'FotoArchive\web'
$config = Get-Content -LiteralPath (Join-Path $folder 'account.json') -Raw | ConvertFrom-Json
$address = [ipaddress]::Parse($config.host).ToString()
$python = (Resolve-Path -LiteralPath (Join-Path $root '.venv\Scripts\pythonw.exe')).Path
$shortcut = Join-Path ([Environment]::GetFolderPath('Startup')) 'FotoArchive Web.lnk'
$pidFile = Join-Path $folder 'server.pid'
$signal = Join-Path $folder 'stop'

function Get-FotoArchiveWebProcess {
    if (Test-Path -LiteralPath $pidFile) {
        $serviceId = [int](Get-Content -LiteralPath $pidFile -Raw)
        $p = Get-CimInstance Win32_Process -Filter "ProcessId=$serviceId"
        if ($p -and $p.Name -eq 'pythonw.exe' -and $p.CommandLine.TrimEnd() -match ' -m webapp\.server$') {
            return (Get-Process -Id $serviceId)
        }
    }
}

if ($Action -eq 'Autostart') {
    $link = (New-Object -ComObject WScript.Shell).CreateShortcut($shortcut)
    $link.TargetPath = $python
    $link.Arguments = '-m webapp.server'
    $link.WorkingDirectory = $root
    $link.WindowStyle = 7
    $link.Description = 'FotoArchive HTTPS'
    $link.Save()
}
if ($Action -eq 'DisableAutostart' -and (Test-Path -LiteralPath $shortcut)) {
    Remove-Item -LiteralPath $shortcut
}
$service = Get-FotoArchiveWebProcess
if ($Action -eq 'Firewall') {
    if (-not $service) { throw 'Start the web service first' }
    $network = (Get-NetIPAddress -IPAddress $address -InterfaceAlias $InterfaceAlias)
    if (-not $network -or (Get-NetConnectionProfile -InterfaceAlias $InterfaceAlias).NetworkCategory -ne 'Private') {
        throw 'A matching private network is required'
    }
    $listen = Get-NetTCPConnection -LocalAddress $address -LocalPort 8743 -State Listen
    if ($listen.OwningProcess -ne $service.Id) { throw 'Unexpected listener' }
    if (-not (Get-NetFirewallRule -Name 'FotoArchive-HTTPS' -ErrorAction SilentlyContinue)) {
        New-NetFirewallRule -Name FotoArchive-HTTPS -DisplayName FotoArchive-HTTPS -Profile Private -Direction Inbound -Action Allow -Protocol TCP -LocalPort 8743 -LocalAddress $address -RemoteAddress $config.network -InterfaceAlias $InterfaceAlias -Program $service.Path | Out-Null
    }
}
if ($Action -in 'Stop','Restart' -and $service) {
    New-Item -Path $signal -ItemType File -Force | Out-Null
    if (-not $service.WaitForExit(60000)) { throw 'Service is still stopping' }
    $service = $null
}
if ($Action -in 'Start','Restart' -and -not $service) {
    $launcher = Start-Process -FilePath $python -WorkingDirectory $root -WindowStyle Hidden -ArgumentList @('-m','webapp.server') -PassThru
    for ($i=0; $i -lt 40 -and -not $service; $i++) {
        Start-Sleep -Milliseconds 500
        $service = Get-FotoArchiveWebProcess
        if ($launcher.HasExited) { break }
    }
    if (-not $service) { throw 'Check the LAN address, port and service.log' }
}
[pscustomobject]@{
    Url = "https://$address" + ':8743/'
    Process = $service.Id
    Autostart = Test-Path -LiteralPath $shortcut
    Firewall = [bool](Get-NetFirewallRule -Name FotoArchive-HTTPS -ErrorAction SilentlyContinue | Where-Object Enabled -eq 'True')
    CertificateSHA256 = (Get-FileHash -LiteralPath (Join-Path $folder 'FotoArchive.cer')).Hash
}
