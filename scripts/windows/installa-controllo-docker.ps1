# Registra in Utilita di pianificazione il controllo di Docker ogni 15 minuti (solo con l'utente collegato,
# perche Docker Desktop gira nella sessione dell'utente). Per toglierlo:
#   schtasks /Delete /TN "T85 controllo Docker" /F
$script = Join-Path $PSScriptRoot "t85-controllo-docker.ps1"
$action = "powershell.exe -NoProfile -WindowStyle Hidden -ExecutionPolicy Bypass -File `"$script`""
schtasks /Create /F /SC MINUTE /MO 15 /TN "T85 controllo Docker" /TR $action /RL LIMITED | Out-Null
if ($LASTEXITCODE -eq 0) { Write-Output "Pianificato: T85 controllo Docker (ogni 15 minuti)" } else { exit 1 }
