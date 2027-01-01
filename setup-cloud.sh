#!/usr/bin/env bash
# Asks for the Cloudflare Tunnel token, makes one API key per agent, and writes them to .env.
set -euo pipefail
cd "$(dirname "$0")"
umask 077
touch .env

old() { sed -n "s/^$1=//p" .env | tail -n 1; }

read -rsp "Cloudflare Tunnel token (or the whole command; Enter keeps the current one): " input
echo
token=$(grep -oE 'eyJ[A-Za-z0-9_=-]{40,}' <<< "$input" | head -n 1 || true)
if [ -n "$input" ] && [ -z "$token" ]; then
  echo "That does not contain a tunnel token. Nothing was changed." >&2
  exit 1
fi
token=${token:-$(old TUNNEL_TOKEN)}
if [ -z "$token" ]; then
  echo "A token is needed. Nothing was changed." >&2
  exit 1
fi

keys=$(old API_KEYS)
if [ -z "$keys" ]; then
  cloud=$(od -An -tx1 -N32 /dev/urandom | tr -d ' \n')
  pc=$(od -An -tx1 -N32 /dev/urandom | tr -d ' \n')
  keys="cloud:$cloud,pc:$pc"
fi

{
  grep -vE '^(API_KEYS|TUNNEL_TOKEN)=' .env || true
  echo "API_KEYS=$keys"
  echo "TUNNEL_TOKEN=$token"
} > .env.tmp
mv .env.tmp .env

echo "Saved. API keys, one per agent:"
tr ',' '\n' <<< "$keys" | sed 's/:/:  /; s/^/  /'
