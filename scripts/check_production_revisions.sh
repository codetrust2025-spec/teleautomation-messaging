#!/usr/bin/env bash
# Read-only release gate. Pass the reviewed commit of each service.
set -euo pipefail
[ "$#" -eq 4 ] || { echo "Usage: $0 MARKETING_URL MARKETING_SHA OPERATIONS_URL OPERATIONS_SHA" >&2; exit 2; }
mismatch=0
check() {
    local service=$1 url=${2%/} expected=$3 actual
    if [[ ! $expected =~ ^[0-9a-f]{40}$ ]]; then
        echo "Expected a full reviewed SHA for $service" >&2
        exit 2
    fi
    if ! actual=$(curl --fail --silent --show-error --max-time 15 "$url/version" |
        python3 -c 'import json, sys; d=json.load(sys.stdin); assert d["service"] == sys.argv[1]; print(d["sha"])' "$service"); then
        echo "$service version could not be verified" >&2
        mismatch=1
        return
    fi
    printf '%s expected=%s served=%s\n' "$service" "$expected" "$actual"
    if [ "$actual" != "$expected" ]; then mismatch=1; fi
}
check teleautomation-messaging "$1" "$2"
check teleautomation-operations "$3" "$4"
exit "$mismatch"
