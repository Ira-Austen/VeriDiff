#!/usr/bin/env bash
set -euo pipefail

# Offline Root CA + Pure-IP SAN Server Certificate Generator for Air-Gapped LAN (§7.1)
# Usage: ./tools/gen_lan_cert.sh <LAN_IP> [OUTPUT_DIR]
# Example: ./tools/gen_lan_cert.sh 192.168.10.25 ./config/certs

if [[ $# -lt 1 ]]; then
  echo "Usage: $0 <LAN_IP> [OUTPUT_DIR]" >&2
  exit 2
fi

LAN_IP="$1"
OUT_DIR="${2:-./config/certs}"
CA_DAYS=3650
SRV_DAYS=825

if ! command -v openssl >/dev/null 2>&1; then
  echo "Error: openssl is required to generate offline LAN certificates." >&2
  exit 1
fi

mkdir -p "$OUT_DIR"
chmod 700 "$OUT_DIR"

CA_KEY="${OUT_DIR}/veridiff-ca.key"
CA_CRT="${OUT_DIR}/veridiff-ca.crt"
SRV_KEY="${OUT_DIR}/server.key"
SRV_CSR="${OUT_DIR}/server.csr"
SRV_CRT="${OUT_DIR}/server.crt"
EXT_CFG="${OUT_DIR}/server_san.ext"

if [[ ! -f "$CA_KEY" || ! -f "$CA_CRT" ]]; then
  echo "[1/3] Generating offline local Root CA..."
  openssl req -x509 -newkey rsa:4096 -sha256 -days "$CA_DAYS" -nodes \
    -keyout "$CA_KEY" -out "$CA_CRT" \
    -subj "/CN=VeriDiff Local Offline Root CA/O=VeriDiff/OU=OfflineLAN"
  chmod 600 "$CA_KEY"
else
  echo "[1/3] Reusing existing Root CA at ${CA_CRT}"
fi

echo "[2/3] Generating server key and CSR for IP=${LAN_IP}..."
openssl req -newkey rsa:2048 -nodes \
  -keyout "$SRV_KEY" -out "$SRV_CSR" \
  -subj "/CN=${LAN_IP}/O=VeriDiff/OU=OfflineService"
chmod 600 "$SRV_KEY"

cat > "$EXT_CFG" <<EOF
authorityKeyIdentifier=keyid,issuer
basicConstraints=CA:FALSE
keyUsage = digitalSignature, nonRepudiation, keyEncipherment, dataEncipherment
extendedKeyUsage = serverAuth
subjectAltName = @alt_names

[alt_names]
IP.1 = ${LAN_IP}
IP.2 = 127.0.0.1
EOF

echo "[3/3] Signing server certificate with IP SAN..."
openssl x509 -req -in "$SRV_CSR" -CA "$CA_CRT" -CAkey "$CA_KEY" -CAcreateserial \
  -out "$SRV_CRT" -days "$SRV_DAYS" -sha256 -extfile "$EXT_CFG"

rm -f "$SRV_CSR" "$EXT_CFG"

cat <<EOF

========================================================================
VeriDiff 离线内网纯 IP 证书已生成完成：
  根证书 (分发至客户端浏览器导入): ${CA_CRT}
  服务端证书 (填入 config/lan.yaml): ${SRV_CRT}
  服务端私钥 (权限 600，禁止外泄):   ${SRV_KEY}

国产浏览器导入指南（仅需在客户端导入 ${CA_CRT}）：
  1. 统信浏览器 / 奇安信 / 360 / Chromium 内核：
     设置 -> 隐私与安全 -> 安全 -> 管理证书 -> “授权机构 (Authorities)” -> 导入 ${CA_CRT}
     -> 勾选“信任此证书以标识网站”。
  2. Firefox：
     设置 -> 隐私与安全 -> 证书 -> 查看证书 -> “证书机构” -> 导入 ${CA_CRT}。
  3. 银河麒麟 / 统信 UOS 系统级信任（可选）：
     sudo cp ${CA_CRT} /usr/local/share/ca-certificates/veridiff-ca.crt
     sudo update-ca-certificates
========================================================================
EOF
