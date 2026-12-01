#!/bin/bash
# =============================================================================
# setup_murmullo.sh — Configura Nginx + SSL para murmullo.gotealoayza.com
# Idempotente: se puede correr múltiples veces sin romper nada.
#
# Fase A (sin certificado): HTTP temporal → certbot obtiene cert → SSL completo
# Fase B (con certificado): SSL completo directamente → certbot renew
#
# Uso: bash install/setup_murmullo.sh
# =============================================================================
set -euo pipefail

DOMINIO="murmullo.gotealoayza.com"
EMAIL="miguelgotea.1@gmail.com"
NGINX_AVAILABLE="/etc/nginx/sites-available/$DOMINIO"
NGINX_ENABLED="/etc/nginx/sites-enabled/$DOMINIO"
REPO_NGINX="$(cd "$(dirname "$0")/.." && pwd)/install/nginx/$DOMINIO.conf"
CERT_DIR="/etc/letsencrypt/live/$DOMINIO"
HEALTH_URL="https://$DOMINIO/health"

RED='\033[0;31m'
GREEN='\033[0;32m'
YELLOW='\033[1;33m'
NC='\033[0m'

echo -e "${YELLOW}━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━${NC}"
echo -e "${YELLOW}  Setup Nginx + SSL: $DOMINIO${NC}"
echo -e "${YELLOW}━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━${NC}"

if [ ! -f "$REPO_NGINX" ]; then
    echo -e "${RED}❌ No se encontró: $REPO_NGINX${NC}"
    exit 1
fi

if [ ! -d "$CERT_DIR" ]; then
    echo "[1/5] Sin certificado aún — escribiendo config HTTP temporal..."
    cat > "$NGINX_AVAILABLE" <<HTTPEOF
server {
    listen 80;
    server_name $DOMINIO;

    location /.well-known/acme-challenge/ {
        root /var/www/html;
    }

    location / {
        proxy_pass http://127.0.0.1:8888;
        proxy_http_version 1.1;
        proxy_set_header Host \$host;
        proxy_set_header X-Real-IP \$remote_addr;
        proxy_set_header X-Forwarded-For \$proxy_add_x_forwarded_for;
        proxy_set_header X-Forwarded-Proto \$scheme;
        proxy_read_timeout 300s;
        client_max_body_size 200M;
    }
}
HTTPEOF
else
    echo "[1/5] Certificado existe — aplicando config SSL completa..."
    cp "$REPO_NGINX" "$NGINX_AVAILABLE"
fi

echo "[2/5] Verificando symlink en sites-enabled..."
if [ ! -L "$NGINX_ENABLED" ]; then
    ln -s "$NGINX_AVAILABLE" "$NGINX_ENABLED"
fi

echo "[3/5] Validando y recargando Nginx..."
nginx -t
systemctl reload nginx

echo "[4/5] Obteniendo / verificando certificado SSL con Certbot..."
if [ ! -d "$CERT_DIR" ]; then
    certbot certonly --nginx \
        -d "$DOMINIO" \
        --non-interactive \
        --agree-tos \
        -m "$EMAIL"

    cp "$REPO_NGINX" "$NGINX_AVAILABLE"
    nginx -t
    systemctl reload nginx
else
    certbot renew --quiet
fi

echo "[5/5] Verificando servicio ($HEALTH_URL)..."
RESPONSE=$(curl -s -o /dev/null -w "%{http_code}" --max-time 15 "$HEALTH_URL" || echo "000")
if [ "$RESPONSE" = "200" ]; then
    echo -e "${GREEN}✅ $DOMINIO funcionando con HTTPS — HTTP $RESPONSE${NC}"
else
    echo -e "${RED}❌ Falló health check (HTTP $RESPONSE). Revisa DNS y logs de Nginx.${NC}"
    exit 1
fi
