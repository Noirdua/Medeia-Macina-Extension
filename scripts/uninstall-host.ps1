$HostName = "com.medeia.macina"
foreach ($browser in @("Microsoft\Edge", "Google\Chrome")) {
  $key = "HKCU:\Software\$browser\NativeMessagingHosts\$HostName"
  if (Test-Path $key) { Remove-Item -Path $key -Force; Write-Host "Removed $key" }
}
