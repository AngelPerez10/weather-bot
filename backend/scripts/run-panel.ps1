# Panel de este bot en un puerto propio (5174) para que conviva con otro
# proyecto que use 5173/8000. El backend de este bot va en 8080.
# Uso (desde frontend/):  ..\backend\scripts\run-panel.ps1
param([int]$Port = 5174)
$env:WEATHER_UI_PORT = "$Port"
$env:WEATHER_API_PROXY = "http://127.0.0.1:8080"
Set-Location (Join-Path (Split-Path -Parent $PSScriptRoot) "..\frontend")
Write-Host "Panel en http://127.0.0.1:$Port"
$pnpm = Get-Command pnpm.cmd -ErrorAction SilentlyContinue
if ($pnpm) {
    & $pnpm.Source exec vite --host 127.0.0.1
} elseif (Test-Path -LiteralPath "$env:LOCALAPPDATA\pnpm\bin\pnpm.cmd") {
    & "$env:LOCALAPPDATA\pnpm\bin\pnpm.cmd" exec vite --host 127.0.0.1
} else {
    throw "Se necesita pnpm para iniciar el panel. Revisa la instalación o el PATH."
}
if ($LASTEXITCODE -ne 0) { throw "Vite no pudo iniciar el panel." }
