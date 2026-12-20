<#
Registers the Medeia-Macina native messaging host for Edge and Chrome (current user).

  powershell -ExecutionPolicy Bypass -File scripts\install-host.ps1 -MedeiaPath "C:\path\to\Medeia-Macina-CLI"

Optional: -ApiPath <Medeia-Macina-API>   (default: auto-detect the CLI folder or its sibling Medeia-Macina-API)
          -PythonPath <python.exe>      (default: <API>\.venv\Scripts\python.exe, then <CLI>\.venv, then py/python on PATH)
          -ExtensionId <id>             (default: the fixed id from extension\manifest.json "key")
#>
param(
  [Parameter(Mandatory = $true)][string]$MedeiaPath,
  [string]$PythonPath = "",
  [string]$ApiPath = "",
  [string]$ExtensionId = "mkocmimaopednlkdnfdedaaphnkhijab"
)
$ErrorActionPreference = "Stop"
$HostName = "com.medeia.macina"
$RepoRoot = Split-Path -Parent $PSScriptRoot
$HostDir = Join-Path $RepoRoot "host"

$MedeiaPath = (Resolve-Path $MedeiaPath).Path
if (-not (Test-Path (Join-Path $MedeiaPath "scripts\cli_entry.py"))) { throw "Not a Medeia-Macina CLI checkout: $MedeiaPath (scripts\cli_entry.py missing)" }

if (-not $ApiPath) {
  $apiCandidates = @($MedeiaPath, (Join-Path (Split-Path -Parent $MedeiaPath) "Medeia-Macina-API"))
  foreach ($candidate in $apiCandidates) {
    if ((Test-Path (Join-Path $candidate "SYS")) -and (Test-Path (Join-Path $candidate "PluginCore"))) {
      $ApiPath = (Resolve-Path $candidate).Path
      break
    }
  }
} else {
  $ApiPath = (Resolve-Path $ApiPath).Path
}
if ($ApiPath -and (-not ((Test-Path (Join-Path $ApiPath "SYS")) -and (Test-Path (Join-Path $ApiPath "PluginCore"))))) {
  throw "Not a Medeia-Macina-API checkout: $ApiPath"
}
$CorePath = if ($ApiPath) { $ApiPath } else { $MedeiaPath }
if (-not (Test-Path (Join-Path $CorePath "plugins\mpv\mpv_ipc.py"))) {
  Write-Warning "Medeia mpv plugin not found under $CorePath\plugins\mpv (install it with .plugin -add mpv)"
}

if (-not $PythonPath) {
  $venvCandidates = @()
  if ($ApiPath) { $venvCandidates += (Join-Path $ApiPath ".venv\Scripts\python.exe") }
  $venvCandidates += (Join-Path $MedeiaPath ".venv\Scripts\python.exe")
  foreach ($venv in $venvCandidates) {
    if (Test-Path $venv) { $PythonPath = $venv; break }
  }
  if (-not $PythonPath) {
    if (Get-Command py -ErrorAction SilentlyContinue) { $PythonPath = (& py -3 -c "import sys; print(sys.executable)").Trim() }
    else { $PythonPath = (Get-Command python -ErrorAction Stop).Source }
  }
}
if (-not (Test-Path $PythonPath)) { throw "Python not found: $PythonPath" }

# Host settings (read by host\medeia_host.py; the extension's Settings override them).
function Write-NoBom([string]$Path, [string]$Text) { [IO.File]::WriteAllText($Path, $Text, (New-Object Text.UTF8Encoding $false)) }
$hostConfig = @{ medeia_path = $MedeiaPath; python_path = $PythonPath }
if ($ApiPath) { $hostConfig.api_path = $ApiPath }
Write-NoBom (Join-Path $HostDir "host_config.json") ($hostConfig | ConvertTo-Json)

# Launcher: browsers start this with stdin/stdout as the message pipe.
$bat = Join-Path $HostDir "medeia_host.bat"
Set-Content -Encoding ASCII -Path $bat -Value @('@echo off', ('"{0}" -u "%~dp0medeia_host.py" %*' -f $PythonPath))

$manifestPath = Join-Path $HostDir "$HostName.json"
@{
  name = $HostName
  description = "Medeia-Macina native host (mpv + Medeia commands)"
  path = $bat
  type = "stdio"
  allowed_origins = @("chrome-extension://$ExtensionId/")
} | ConvertTo-Json | ForEach-Object { Write-NoBom $manifestPath $_ }

# Lets a remote API Media Player page open mpv on this machine.
$Protocol = "medeia-macina"
$ProtocolKey = "HKCU:\Software\Classes\$Protocol"
New-Item -Path $ProtocolKey -Force | Out-Null
Set-ItemProperty -Path $ProtocolKey -Name "(default)" -Value "URL:Medeia-Macina Protocol"
Set-ItemProperty -Path $ProtocolKey -Name "URL Protocol" -Value ""
$CommandKey = Join-Path $ProtocolKey "shell\open\command"
New-Item -Path $CommandKey -Force | Out-Null
$HostPy = Join-Path $HostDir "medeia_host.py"
$PythonW = Join-Path (Split-Path -Parent $PythonPath) "pythonw.exe"
if (-not (Test-Path $PythonW)) { $PythonW = $PythonPath }
Set-ItemProperty -Path $CommandKey -Name "(default)" -Value ("`"{0}`" -u `"{1}`" --open `"%1`"" -f $PythonW, $HostPy)
Write-Host "Registered $ProtocolKey"

foreach ($browser in @("Microsoft\Edge", "Google\Chrome")) {
  $key = "HKCU:\Software\$browser\NativeMessagingHosts\$HostName"
  New-Item -Path $key -Force | Out-Null
  Set-ItemProperty -Path $key -Name "(default)" -Value $manifestPath
  Write-Host "Registered $key -> $manifestPath"
}
Write-Host "Python: $PythonPath"
Write-Host "Medeia CLI: $MedeiaPath"
if ($ApiPath) { Write-Host "Medeia API: $ApiPath" }
Write-Host "Extension id: $ExtensionId"
Write-Host "Done. Restart Edge/Chrome."
