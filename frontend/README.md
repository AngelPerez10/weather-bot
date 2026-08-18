# Weather Trader Dashboard

Panel Vite + React para consultar el servicio `weather-trader` del VPS. Es un
panel paper/shadow: muestra la banca simulada, órdenes, posiciones y cierres sin
contener credenciales ni controles de dinero real.

## Desarrollo conectado al VPS

Terminal 1 — deja abierto el túnel SSH:

```powershell
$sshKey = "$env:USERPROFILE\.ssh\quantvps_polymarket"
ssh -i $sshKey -N -L 8080:127.0.0.1:8080 root@85.137.171.163
```

Terminal 2 — instala y ejecuta el panel:

```powershell
cd C:\Users\angee\Documents\GitHub\Weather-bot\frontend
corepack pnpm install
corepack pnpm exec vite --host 127.0.0.1
```

Abra [http://127.0.0.1:5173](http://127.0.0.1:5173). Vite envía
`/healthz`, `/v1` y `/metrics` a `http://127.0.0.1:8080`, que corresponde
al túnel del VPS.

Para usar otro puerto local para el túnel:

```powershell
ssh -i $sshKey -N -L 18080:127.0.0.1:8080 root@85.137.171.163
$env:WEATHER_API_PROXY = "http://127.0.0.1:18080"
corepack pnpm exec vite --host 127.0.0.1
```

## Validación

```powershell
corepack pnpm typecheck
corepack pnpm build
```
