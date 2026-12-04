#!/usr/bin/env bash
# Read-only verification for the generated forensic-review package.
# It does not regenerate artifacts and does not touch any original business volume.
set -euo pipefail

SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
WORKSPACE="$(cd "${SCRIPT_DIR}/.." && pwd)"
REVIEW="${WORKSPACE}/forensic-review"

cd "${REVIEW}"
shasum -a 256 -c SHA256SUMS

cmp -s "exhibits/E1a-new-prefix-A-[0-9141).bin" "exhibits/canonical-P1-A.marshal"
cmp -s "exhibits/E1-formal-fast-prefix-copy.bin" "runs/p1-fast/formal.pstore"
cmp -s "exhibits/E2-ultra-temp-complete-copy.bin" "runs/p2-ultra/formal.pstore.tmp."*
cmp -s "exhibits/E2-formal-still-original-old-tail.bin" "exhibits/00-original-ledger-O.pstore"
cmp -s "exhibits/E6-ultra-completed-B-after-rename.pstore" "exhibits/canonical-P2-B.marshal"
cmp -s "exhibits/E6-ultra-completed-B-after-rename.pstore" "exhibits/E2-ultra-temp-complete-copy.bin"
cmp -s "exhibits/E6-ultra-completed-B-after-rename.pstore" "runs/ultra-complete/formal.pstore"
cmp -s "exhibits/E3-control-prefix-C-extracted.bin" "exhibits/E3-control-completed-C.pstore"
cmp -s "exhibits/E4-S-after-real-fast-write.pstore" "exhibits/E5-S-second-transaction-skip-write.pstore"
cmp -s "exhibits/claimed-pair/formal-path-copy-E1-state.bin" "exhibits/E1-formal-fast-prefix-copy.bin"
cmp -s "exhibits/claimed-pair/temp-copy-E2-state.bin" "exhibits/E2-ultra-temp-complete-copy.bin"

ruby -rjson -e '
manifest = JSON.parse(File.read("evidence-manifest.json"))
failed = manifest["phase_results"].each_with_object([]) do |(name, result), errors|
  (result["assertions"] || {}).each { |key, value| errors << "#{name}:#{key}" if value == false }
end
pair = manifest["phase_results"]["pair"]
legal = pair["legal_order_P2_interrupted_then_P1_interrupted_with_lock_release"]
conflict = pair["conflicting_order_P1_first_then_P2_same_path"]
raise "failed assertions: #{failed.join(", ")}" unless failed.empty?
raise "legal P2->P1 pair reconstruction failed" unless legal["compatible_with_exhibits"] == true
raise "P1->P2 conflict conclusion changed" unless conflict["compatible_with_E2_B_alone"] == false
raise "lock audit failed" unless manifest["lock_identity_audit"]["all_passed"] == true
puts "Ruby assertions: OK"
puts "Pair compatibility: legal P2-boundary -> P1-boundary = OK; same-path P1-first = byte-conflicting"
puts "Lock/inode audit: OK"
'

echo "forensic-review verification: OK"
