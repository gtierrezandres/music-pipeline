#!/usr/bin/env bash
# Diagnose connectivity while ProtonVPN is connected.
# Usage: scripts/diagnose-vpn.sh
# Safe: never starts the music pipeline or Soulseek searches.

set -u
cd "$(dirname "$0")/.."

section() { printf '\n=== %s ===\n' "$1"; }

section "VPN / network state"
scutil --nc list | grep -E 'ProtonVPN|Tailscale' || true
printf 'default route: '
route -n get default 2>/dev/null | awk '/gateway|interface/ {printf "%s ", $2}'
printf '\n'
echo "DNS resolvers:"
scutil --dns | grep 'nameserver' | head -4
echo "Route to tailnet peer 100.77.10.47:"
route -n get 100.77.10.47 2>/dev/null | grep -E 'interface|gateway' || true

test_url() {
  local label="$1"
  local flags="$2"
  local url="$3"
  local out
  # shellcheck disable=SC2086
  out=$(curl -m 8 -sS -o /dev/null -w 'HTTP %{http_code} in %{time_total}s' $flags "$url" 2>&1)
  printf '%-34s %s\n' "$label" "$out"
}

section "IPv4 HTTPS"
test_url "models.dev (v4)" "-4" "https://models.dev/api.json"
test_url "google.com (v4)" "-4" "https://www.google.com"
test_url "archive.org (v4)" "-4" "https://archive.org"

section "IPv6 HTTPS"
test_url "models.dev (v6)" "-6" "https://models.dev/api.json"
test_url "google.com (v6)" "-6" "https://www.google.com"

section "DNS lookups"
for name in models.dev www.google.com archive.org; do
  echo "$name:"
  dscacheutil -q host -a name "$name" | grep -E 'ip_address|ipv6_address' | head -4
done

section "slskd API on localhost"
API_KEY=$(grep '^SLSKD_API_KEY=' .env | cut -d= -f2-)
curl -m 8 -sS -o /dev/null -w 'slskd api: HTTP %{http_code} in %{time_total}s\n' \
  -H "X-API-Key: $API_KEY" http://localhost:5030/api/v0/application

section "container -> internet (same path slskd uses)"
docker compose run --rm --entrypoint python app -c "
import time, requests
for label, url in (('models.dev', 'https://models.dev/api.json'), ('google', 'https://www.google.com'), ('archive.org', 'https://archive.org')):
    t = time.time()
    try:
        r = requests.get(url, timeout=8)
        print(f'{label}: HTTP {r.status_code} in {time.time()-t:.2f}s')
    except Exception as error:
        print(f'{label}: FAILED after {time.time()-t:.2f}s: {error}')
" 2>&1 | grep -E '^(models\.dev|google|archive\.org):'

section "Tailscale"
export PATH="$PATH:/Applications/Tailscale.app/Contents/MacOS"
tailscale status 2>&1 | grep -E '^100\.' | head -5 || true
tailscale ping -c 1 100.77.10.47 2>&1 | head -2 || true
nc -vz -G 5 100.77.10.47 22 2>&1 | head -2 || true
