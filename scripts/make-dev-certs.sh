#!/bin/sh
# Make a private CA, a Guide Server certificate and a client certificate, for testing or a small LAN setup.
#   scripts/make-dev-certs.sh [OUT_DIR] [EXTRA_SAN ...]
#   e.g. scripts/make-dev-certs.sh ~/.config/guide-server/tls DNS:trader-mac.local IP:192.168.1.20
# The server certificate always covers localhost, 127.0.0.1 and ::1. Keys are created 0600.
# Clients trust ca.crt (curl --cacert); with --tls-client-ca ca.crt they also present client.crt/client.key.
set -eu
OUT=${1:-"$HOME/.config/guide-server/tls"}
[ $# -gt 0 ] && shift
SAN="DNS:localhost,IP:127.0.0.1,IP:::1"
for s in "$@"; do SAN="$SAN,$s"; done
mkdir -p "$OUT" && chmod 700 "$OUT" && cd "$OUT"
umask 077
[ -e ca.key ] && { echo "$OUT/ca.key exists; refusing to overwrite" >&2; exit 1; }

openssl req -x509 -newkey ec -pkeyopt ec_paramgen_curve:P-256 -nodes -days 825 \
  -keyout ca.key -out ca.crt -subj "/CN=Guide Server dev CA" \
  -addext "basicConstraints=critical,CA:TRUE" -addext "keyUsage=critical,keyCertSign,cRLSign" 2>/dev/null

issue() {  # name, CN, extendedKeyUsage, extra -addext
  openssl req -newkey ec -pkeyopt ec_paramgen_curve:P-256 -nodes -keyout "$1.key" -out "$1.csr" \
    -subj "/CN=$2" 2>/dev/null
  openssl x509 -req -in "$1.csr" -CA ca.crt -CAkey ca.key -CAcreateserial -days 397 -out "$1.crt" \
    -extfile /dev/stdin 2>/dev/null <<EOF
basicConstraints=critical,CA:FALSE
keyUsage=critical,digitalSignature
extendedKeyUsage=$3
$4
EOF
  rm -f "$1.csr"
}
issue server "guide-server" serverAuth "subjectAltName=$SAN"
issue client "guide-client" clientAuth ""
chmod 644 ca.crt server.crt client.crt
echo "wrote $OUT: ca.crt, server.crt/key (SAN $SAN), client.crt/key"
