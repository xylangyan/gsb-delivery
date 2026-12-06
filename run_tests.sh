#!/usr/bin/env bash
# Runs the http-cookie gem suites plus the GSB1109-PERSONAL-60100
# handoff/audit suite with the local bundle gems on the load path.
set -euo pipefail
cd "$(dirname "$0")"

RUBY="${RUBY:-ruby}"
export GEM_HOME="${GEM_HOME:-$PWD/.gems/ruby/4.0.0}"
export PATH="$PWD/.gems/ruby/4.0.0/bin:$PATH"

for f in test/test_http_cookie.rb test/test_http_cookie_jar.rb test/test_gsb_handoff_audit.rb; do
  echo "=== $f ==="
  "$RUBY" -Itest -Ilib "$f"
done

echo "=== acceptance pipeline ==="
"$RUBY" verify.rb verify
