#!/bin/bash
# Instala o Node.js (versão 24, a mesma testada) em /opt/node, SEM mexer nos pacotes do sistema
# (o apt do Ubuntu 24.04 só tem o Node 18, velho demais pra biblioteca do WhatsApp).
# Baixa direto do nodejs.org e confere a assinatura SHA-256 antes de instalar.
set -euo pipefail

MAJOR=24
DESTINO=/opt/node
BASE="https://nodejs.org/dist/latest-v${MAJOR}.x"

command -v curl >/dev/null || { echo "ERRO: precisa do curl (apt install curl)"; exit 1; }
command -v xz   >/dev/null || { echo "ERRO: precisa do xz (apt install xz-utils)"; exit 1; }

cd /tmp
curl -fsSL "$BASE/SHASUMS256.txt" -o SHASUMS256.txt
ARQ=$(grep -o "node-v[0-9.]*-linux-x64.tar.xz" SHASUMS256.txt | head -1)
[ -n "$ARQ" ] || { echo "ERRO: não achei o arquivo do Node ${MAJOR} para Linux x64"; exit 1; }

echo "baixando $ARQ ..."
curl -fsSL "$BASE/$ARQ" -o "$ARQ"
grep " ${ARQ}\$" SHASUMS256.txt | sha256sum -c -        # para aqui se o arquivo estiver adulterado/corrompido

mkdir -p "$DESTINO"
tar -xJf "$ARQ" -C "$DESTINO" --strip-components=1
ln -sf "$DESTINO/bin/node" /usr/local/bin/node
ln -sf "$DESTINO/bin/npm"  /usr/local/bin/npm
ln -sf "$DESTINO/bin/npx"  /usr/local/bin/npx
rm -f "$ARQ" SHASUMS256.txt

echo "instalado:"
node -v
npm -v
