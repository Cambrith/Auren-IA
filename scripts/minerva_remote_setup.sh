#!/usr/bin/env bash
# Setup idempotente do Minerva Remote (Tailscale HTTPS privado para PWA Android).
# Uso:
#   1) Ative o Modo Administrador (`sudo-temp on 2h`) ou execute com sudo quando solicitado.
#   2) bash scripts/minerva_remote_setup.sh
set -euo pipefail

echo "=== Minerva Remote: Setup Tailscale HTTPS privado (Gentoo) ==="

if [[ -x /usr/local/bin/sudo-temp ]]; then
  /usr/local/bin/sudo-temp verify || true
fi

if ! command -v tailscale >/dev/null 2>&1; then
  echo "[1/3] Instalando net-vpn/tailscale via Portage..."
  sudo emerge --noreplace net-vpn/tailscale
else
  echo "[1/3] Tailscale já instalado."
fi

echo "[2/3] Ativando tailscaled e conectando à sua tailnet..."
sudo systemctl enable --now tailscaled.service
if ! tailscale status >/dev/null 2>&1; then
  sudo tailscale up
fi

echo "[3/3] Expondo Minerva (127.0.0.1:8080) via HTTPS privado (tailscale serve)..."
sudo tailscale serve --bg --https=443 http://127.0.0.1:8080

TS_DNS="$(tailscale status --json 2>/dev/null | python3 -c 'import json,sys; d=json.load(sys.stdin); print((d.get("Self") or {}).get("DNSName","").rstrip("."))' 2>/dev/null || true)"
echo ""
echo "Pronto! URL segura (acessível apenas pelos seus dispositivos na tailnet):"
if [[ -n "$TS_DNS" ]]; then
  echo "  https://${TS_DNS}/minerva-remote/"
else
  echo "  Execute 'tailscale serve status' para ver sua URL HTTPS."
fi
echo ""
echo "No app Minerva (/voice -> Config & Remoto), gere o link de pareamento para o"
echo "Motorola Edge 60 Pro, abra usando a URL HTTPS acima (/minerva-remote/?remote_token=...)"
echo "e toque em 'Instalar aplicativo' no Chrome."
