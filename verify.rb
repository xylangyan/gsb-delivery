# Verifies revised.xml against both sign-off sheets using the two existing
# Nori calls:
#   old program:      Nori.new(strip_namespaces: true)   -> type="array" position lists
#   archive interface: Nori.new(standards: true, serializable: true) -> prefixed keys/values
#
# Run: ruby -Ilib verify.rb

require "nori"

XML = File.read(File.join(__dir__, "revised.xml"))

$failures = []
def check(label, ok, detail)
  puts format("%-72s %s  %s", label, ok ? "PASS" : "FAIL", detail)
  $failures << label unless ok
end

old = Nori.new(strip_namespaces: true).parse(XML)
archive = Nori.new(standards: true, serializable: true).parse(XML)

# ---------------------------------------------------------------- old sheet
batch = old["collection"]["batch"]
check("old: batch is one flat position list", batch == [40, 50, 7, 8, 7], batch.inspect)

# Actual positions in the effective outer array (NOT inner coordinates 0,1,2:
# the coexisting same-named `slot` sibling contributes positions 0..1 first).
pos_a = 2 # p:line  007 -> 7
pos_m = 3 # q:fee   8   -> 8
pos_b = 4 # q:audit 007 -> 7
check("old: A (p:line 007)  at effective position #{pos_a}", batch[pos_a] == 7, "batch[#{pos_a}]=#{batch[pos_a].inspect}")
check("old: M (q:fee 8)      at effective position #{pos_m}", batch[pos_m] == 8, "batch[#{pos_m}]=#{batch[pos_m].inspect}")
check("old: B (q:audit 007) at effective position #{pos_b}", batch[pos_b] == 7, "batch[#{pos_b}]=#{batch[pos_b].inspect}")
check("old: required sequence A, M, B holds", pos_a < pos_m && pos_m < pos_b, "#{pos_a} < #{pos_m} < #{pos_b}")

# ------------------------------------------------------------ archive sheet
slot = archive["collection"]["batch"]["slot"][1]

fee = slot["q:fee"]
check("archive: q:fee holds only the M entry (single, not an array)",
      fee.is_a?(Hash) && fee == { "#text" => "8", "@type" => "integer" }, fee.inspect)

audit = slot["q:audit"]
check("archive: B reopens at new path q:audit with original string and type",
      audit == { "#text" => "007", "@type" => "integer" }, audit.inspect)
check("archive: B string kept as \"007\" (standards: no bare-type typecasting)",
      audit["#text"].is_a?(String) && audit["#text"] == "007", audit["#text"].inspect)

keys = slot.keys - ["@type"]
check("archive: original keys and same-key order p:line, q:fee, q:audit",
      keys == ["p:line", "q:fee", "q:audit"], keys.inspect)

# ------------------------------------------------------- occurrence identity
# A and B share the value 007; the occurrence number must follow the node.
# All three stripped names (line, fee, audit) are distinct, so the old
# array's group order equals document order, and archive key order pins
# index 2 to p:line (A) and index 4 to q:audit (B) -- not the same-valued twin.
stripped = keys.map { |k| k.split(":").last }
check("identity: stripped names distinct, old group order == document order",
      stripped.uniq == stripped, stripped.inspect)
check("identity: position #{pos_a} is node A (p:line), position #{pos_b} is node B (q:audit)",
      keys[0] == "p:line" && keys[2] == "q:audit" && batch[pos_a] == 7 && batch[pos_b] == 7,
      "A=#{keys[0]}@#{pos_a}, B=#{keys[2]}@#{pos_b}")

# Unrelated containers (ledger) stay out of both checks.
check("unrelated container ledger untouched and isolated",
      old["collection"]["ledger"] == [9] &&
      archive["collection"]["ledger"]["q:fee"] == { "#text" => "9", "@type" => "integer" },
      old["collection"]["ledger"].inspect)

puts
if $failures.empty?
  puts "ALL CHECKS PASS - one XML satisfies both sign-off sheets."
else
  puts "#{$failures.size} CHECK(S) FAILED"
  exit 1
end
