# T85: riaccende Docker Desktop se si e chiuso (visto l'8/12/2026: due giorni senza scansioni ne email).
# Pianificato ogni 15 minuti da installa-controllo-docker.ps1. Non tocca dati, codice o .env.
$log = Join-Path $env:LOCALAPPDATA "t85\controllo-docker.log"
New-Item -ItemType Directory -Force -Path (Split-Path $log) | Out-Null
function Write-Log($msg) { Add-Content -Path $log -Value ("{0:yyyy-MM-dd HH:mm:ss} {1}" -f (Get-Date), $msg) }

docker info --format "{{.ServerVersion}}" *> $null
if ($LASTEXITCODE -eq 0) { exit 0 }

Write-Log "Docker non risponde: lo riavvio"
docker desktop start *> $null
if ($LASTEXITCODE -ne 0) {
    $exe = Join-Path $env:ProgramFiles "Docker\Docker\Docker Desktop.exe"
    if (Test-Path $exe) { Start-Process -FilePath $exe }
}
for ($i = 0; $i -lt 30; $i++) {
    Start-Sleep -Seconds 10
    docker info --format "{{.ServerVersion}}" *> $null
    if ($LASTEXITCODE -eq 0) { Write-Log "Docker di nuovo acceso"; exit 0 }
}
Write-Log "Docker non si e riacceso entro 5 minuti"
exit 1
