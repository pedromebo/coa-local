#!/bin/sh
# One-shot: a local CA and TLS certificates for the services COA reaches over verified TLS,
# kept in the coa-certs volume. Existing files are reused.
#   sample-db  COA's PostgreSQL connector insists on verified TLS (pg8000, default context)
#   aoss, neptune  COA clients fixed to managed HTTPS endpoints; OpenSearch client is fixed to https://<host>:443 (Serverless AOSS); the
#              "aoss" proxy serves this certificate in front of opensearch:9200
# coa-api trusts the CA through SSL_CERT_DIR=/certs/trust (Python ssl) and a bundle it builds
# for REQUESTS_CA_BUNDLE (requests); the system roots stay in place.
set -eu
cd /certs
mkdir -p trust
if [ ! -s ca.pem ]; then
  openssl req -x509 -newkey rsa:3072 -nodes -days 3650 -subj "/CN=COA local CA" \
    -keyout ca.key -out ca.pem 2>/dev/null
  chmod 600 ca.key
  echo "created local CA"
fi

issue() {  # name, subjectAltName
  if [ ! -s "$1.crt" ]; then
    openssl req -newkey rsa:2048 -nodes -subj "/CN=$1" -keyout "$1.key" -out "$1.csr" 2>/dev/null
    printf 'subjectAltName=%s\nextendedKeyUsage=serverAuth\n' "$2" > "$1.cnf"
    openssl x509 -req -in "$1.csr" -CA ca.pem -CAkey ca.key -CAcreateserial -days 825 \
      -extfile "$1.cnf" -out "$1.crt" 2>/dev/null
    rm -f "$1.csr" "$1.cnf"
    echo "created $1 certificate"
  fi
  chmod 644 "$1.crt"
}
issue sample-db "DNS:sample-db,DNS:localhost,IP:127.0.0.1"
issue aoss "DNS:aoss"
issue neptune "DNS:neptune"
# AgentCore data plane name, served by tls-proxy inside the compose network only;
# the CA is trusted by the containers, never by the host.
issue agentcore "DNS:bedrock-agentcore.us-east-1.amazonaws.com"

# Postgres (uid/gid 999) accepts a key owned by root and readable by its group only.
chown root:999 sample-db.key && chmod 640 sample-db.key
chmod 600 aoss.key neptune.key agentcore.key
chmod 644 ca.pem
cp ca.pem "trust/$(openssl x509 -hash -noout -in ca.pem).0"
