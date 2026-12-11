Recovering Worn Envelopes
=========================

Some incoming envelopes arrive with worn segments whose original bytes cannot
be read. The segment boundaries, separators, and every un-worn byte are still
trustworthy, and each worn position comes with the approved substitute
materials and their approval fees. `Stupidedi::Recovery` turns such a stream
into a single, deterministic archive of complete, readable envelopes.

The Local Transaction Definition
--------------------------------

An envelope is bounded by a header segment (`ST`) and footer segment (`SE`).
Inside, two optional loops may appear in fixed order; each occurs at most once
and starts with the same mandatory anchor shape (`CC*7`):

* `LA` may contain the loop-specific segment `PA`
* `LB` may contain the loop-specific segment `PB`

A worn segment may only be filled with a substitute the current definition
permits at that position, and each substitute carries its own fee.

    definition = Stupidedi::Recovery::Definition.new(
      fees: { PA: 2, PB: 1 })

Ambiguous Prefixes
------------------

Because both loops are optional and begin with the same anchor, a prefix of
`ST CC*7 <worn>` has two viable readings:

* the anchor opens `LA`, so the worn segment is filled with `PA` (fee 2)
* the anchor opens `LB`, so the worn segment is filled with `PB` (fee 1)

Both readings are retained. The cheaper one is never published early, since the
first `CC` cannot be confirmed until the tail arrives.

    ingestor = Stupidedi::Recovery::Ingestor.new(
      definition, worn: [worn_offset])
    ingestor.receive_prefix("ST*1~CC*7~ZZ*?~", :envelope)

    ingestor.viable_prefixes #=> two hypotheses, fees 2 and 1

Tail Adjudication
-----------------

The tail decides which readings survive.

* A tail of `CC*7 PB*END SE` kills the cheaper single-`LB` reading (the new
  anchor must open `LB`, which is already occupied) and completes the `LA`+`LB`
  reading using `PA` at the worn spot.
* A tail of `CC*7 PA*END SE` completes neither reading.
* A tail of only `SE` keeps the cheaper single-`LB` reading.

    archive = ingestor.receive_tail("CC*7~PB*END~SE~", :envelope)
    archive.rolls.first.fee    #=> 2
    archive.rolls.first.to_x12 #=> "ST*1~CC*7~PA~CC*7~PB*END~SE~"

Minimum Fee and Tied Attributions
---------------------------------

Only minimum-fee complete readings are released. If a different approval sheet
prices `PA` and `PB` equally and the tail is only `SE`, two distinct loop
attributions tie. A readable roll is then kept for each attribution as
evidence; the archive never guesses one. Both rolls point at the same physical
first `CC` position.

Sealed Prefixes
---------------

A prefix can be sealed while its tail is out for delivery. The sealed
hypotheses settle later without re-reading any source byte. An unrelated,
complete envelope is still released immediately and is never delayed by a
pending one.

    ingestor.receive_prefix(prefix, :parked)
    # ...the prefix source is no longer available...
    ingestor.receive_tail("SE~", :parked)

Positions, Bytes, and Determinism
---------------------------------

Every roll records the true source offset of each segment, including the
original position of every worn segment, and the archive reports the number of
source bytes actually read. Receiving the same complete source directly yields
the same published archive (the same content `version`) as receiving it as a
prefix plus a tail.
