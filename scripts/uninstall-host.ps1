$HostName = "com.medeia.macina"
$ProtocolKey = "HKCU:\Software\Classes\medeia-macina"
if (Test-Path $ProtocolKey) { Remove-Item -Path $ProtocolKey -Recurse -Force; Write-Host "Removed $ProtocolKey" }
foreach ($browser in @("Microsoft\Edge", "Google\Chrome")) {
  $key = "HKCU:\Software\$browser\NativeMessagingHosts\$HostName"
  if (Test-Path $key) { Remove-Item -Path $key -Force; Write-Host "Removed $key" }
}
