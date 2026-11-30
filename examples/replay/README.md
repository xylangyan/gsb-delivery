# InfluxDB incident-replay planner

Replays the minimum-byte subset of archived InfluxDB write batches onto a duty
machine while preserving two kinds of evidence:

- the exact query value at every declared checkpoint, and
- the signed accept/reject outcome of every per-line receipt.

Approval only permits deleting whole batches. Kept batches are emitted in their
original order with their bodies and request precision untouched.

## Write rules reproduced

Within one target and measurement, a point is identified by its complete tag
set together with its nanosecond timestamp (points written at `s`, `ms`, `us`,
or `ns` precision collapse onto the same point when they resolve to the same
nanosecond). Field kinds of each shard are fixed by the first valid write.
Later writes only overwrite the fields they carry; a field whose type conflicts
with the shard is rejected, and a rejected field never cancels a field that was
accepted earlier in the same request.

## Input archive

A single JSON document (see `archive.json` in this directory):

- `defaults`: fallback `bucket`, `org`, and `precision` for batches.
- `byte_budget`: optional maximum total body bytes for the kept batches.
- `shard_boundaries`: half-open `[start_ns, stop_ns)` intervals per target that
  map timestamps to shard ids.
- `batches`: each has an `id`, optional target/precision overrides, and the
  verbatim line-protocol `body`.
- `checkpoints`: `bucket`, `org`, `measurement`, `tags`, `time_ns` (or `time`
  plus `time_precision`), `field`, expected `type`, and expected `value`.
- `receipts`: `batch_id`, `line_no`, and `expect` (`rejected` or `accepted`),
  optionally narrowed to specific `fields`.

## Outputs

- `replay.json`: feasible flag, byte totals, kept/dropped batches in order, and
  any affected positions when the facts cannot fit the budget.
- `reconciliation.json` / `reconciliation.txt`: per-checkpoint and per-receipt
  status, including the supplier batch/line for each checkpoint value.
- `bodies/<id>.lp`: the verbatim body of every kept batch, ready to resend.

## Usage

```sh
# Plan, replay through a local endpoint, and write the manifests.
bundle exec ruby bin/replay.rb -o out examples/replay/archive.json

# Skip the live replay and only emit the planning reconciliation.
bundle exec ruby bin/replay.rb --no-live examples/replay/archive.json
```

The live replay sends every kept body through the unmodified
`influxdb-client` gem (`WriteApi#write_raw`) using the archived precision and
target. A socket transport (`InfluxDB2::Replay::ReplayServer`) is used by
default; environments that forbid `bind(2)` fall back automatically, or opt in
explicitly with `--in-process`, to a WebMock transport that routes the same
gem calls to `InfluxDB2::Replay::ReplayEndpoint`.

## Library entry points

- `InfluxDB2::Replay::Archive` loads the case.
- `InfluxDB2::Replay::Planner` returns the minimum-byte fact-preserving `Plan`.
- `InfluxDB2::Replay::ReplayEndpoint` applies the write rules without sockets.
- `InfluxDB2::Replay::Runner` drives the stock gem against an endpoint.
- `InfluxDB2::Replay::Report` writes the manifests and reconciliation.
