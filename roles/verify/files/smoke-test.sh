#!/bin/bash
# Uses a throwaway mc config, so no credentials stay on the server.
set -euo pipefail
work=$(mktemp -d); bucket="smoke-test-$(date +%s)-$RANDOM"
mc=(/usr/local/bin/mc --config-dir "$work/mc" --quiet)
trap '"${mc[@]}" rb --force "lab/$bucket" >/dev/null 2>&1 || true; rm -rf "$work"' EXIT
mkdir -p "$work/mc/certs/CAs"
[ -z "$CA_FILE" ] || cp "$CA_FILE" "$work/mc/certs/CAs/"

printf '%s\n%s\n' "$MINIO_USER" "$MINIO_PASS" | "${mc[@]}" alias set lab "$ENDPOINT" >/dev/null
"${mc[@]}" --json admin info lab > "$work/info.json"
python3=$(command -v python3 || echo /usr/libexec/platform-python)
"$python3" - "$work/info.json" <<'PY'
import json, os, sys
info = json.load(open(sys.argv[1]))['info']
drives = [d for s in info['servers'] for d in s.get('drives', [])]
online = [d for d in drives if d.get('state') == 'ok']
backend = info['backend']
got = (len(online), ','.join(map(str, backend['totalDrivesPerSet'])), backend['standardSCParity'])
want = (int(os.environ['EXPECT_DRIVES']), os.environ['EXPECT_SET_SIZES'], int(os.environ['EXPECT_PARITY']))
print('drives online=%d, set size per pool=%s, parity=EC:%d' % got)
if got != want:
    sys.exit('expected drives=%d, set size per pool=%s, parity=EC:%d' % want)
PY
head -c 67108864 /dev/urandom > "$work/in"
"${mc[@]}" mb --ignore-existing "lab/$bucket" >/dev/null
"${mc[@]}" cp "$work/in" "lab/$bucket/object" >/dev/null
"${mc[@]}" cp "lab/$bucket/object" "$work/out" >/dev/null
[ "$(sha256sum < "$work/in")" = "$(sha256sum < "$work/out")" ] || { echo "object read back differs" >&2; exit 1; }
echo "64 MiB object written, read back and matched"
