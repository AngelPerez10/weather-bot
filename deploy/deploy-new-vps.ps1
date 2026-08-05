param(
    [string]$VpsHost = "85.137.171.163",
    [string]$KeyPath = "$env:USERPROFILE\.ssh\quantvps_polymarket"
)

$ErrorActionPreference = "Stop"
$projectRoot = Split-Path -Parent $PSScriptRoot
$archive = Join-Path $env:TEMP "certainty-snipe-bot.tar.gz"

if (-not (Test-Path -LiteralPath $KeyPath)) {
    throw "No se encontró la llave SSH: $KeyPath"
}

Write-Host "Comprobando SSH y geobloqueo..."
$geoblockRaw = ssh -o BatchMode=yes -o ConnectTimeout=10 -i $KeyPath "root@$VpsHost" `
    "curl -fsS --max-time 5 https://polymarket.com/api/geoblock"
if ($LASTEXITCODE -ne 0) {
    throw "No se pudo conectar al VPS con la llave indicada."
}
$geoblock = $geoblockRaw | ConvertFrom-Json
if ($geoblock.blocked) {
    Write-Warning "Polymarket reporta blocked:true para $($geoblock.ip). Se desplegará únicamente paper/shadow."
} else {
    Write-Host "Polymarket reporta blocked:false. Live continuará deshabilitado por seguridad."
}

if (Test-Path -LiteralPath $archive) {
    Remove-Item -LiteralPath $archive -Force
}

Write-Host "Empaquetando versión validada..."
Push-Location $projectRoot
try {
    tar.exe -czf $archive `
        backend/src `
        backend/tests `
        backend/scripts `
        backend/pyproject.toml `
        backend/.env.example `
        deploy/certainty-snipe-bot.service `
        deploy/install-new-vps.sh
    if ($LASTEXITCODE -ne 0) {
        throw "No se pudo crear el paquete."
    }
} finally {
    Pop-Location
}

Write-Host "Subiendo paquete..."
scp -o BatchMode=yes -o ConnectTimeout=10 -i $KeyPath $archive "root@${VpsHost}:/tmp/certainty-snipe-bot.tar.gz"
if ($LASTEXITCODE -ne 0) {
    throw "Falló la subida del paquete."
}

Write-Host "Instalando y ejecutando las pruebas en el VPS..."
ssh -o BatchMode=yes -o ConnectTimeout=10 -i $KeyPath "root@$VpsHost" `
    "tar -xOzf /tmp/certainty-snipe-bot.tar.gz deploy/install-new-vps.sh | tr -d '\r' | bash"
if ($LASTEXITCODE -ne 0) {
    throw "El instalador remoto falló. La versión anterior, si existía, no se elimina permanentemente."
}

Write-Host "Despliegue paper/shadow completado en $VpsHost."
Write-Host "Túnel: ssh -N -L 8787:127.0.0.1:8787 -i `"$KeyPath`" root@$VpsHost"
