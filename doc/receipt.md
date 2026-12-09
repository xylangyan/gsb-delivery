# 称重机收件器 (`ply.receipt`)

`ply/receipt.py` implements the branch-isolated receipt receiver described by
the GSB1109-PERSONAL-62402 scenario.  It is a dependency-free Python module
(standard library only); the PLY lexer in `ply/lex.py` additionally gained
UTF-8 token spans and clone-safe state stacks for the same nested-quote
grammar.

## Record shape

Every sample record has the form

```text
编号:«"物料"»<LF>
```

where:

- `编号` is the record label (for example `甲`);
- `:` (`U+003A`) separates the label from the payload;
- `«` (`U+00AB`) and `»` (`U+00BB`) are the **outer** quote layer;
- `"` (`U+0022`) is the **inner** quote layer around the material;
- `\n` terminates the canonical record.

Note that `«`/`»` are two bytes in UTF-8 while Han characters are three bytes,
so character offsets and UTF-8 byte offsets diverge.  Every marker stores both
intervals in a [`Span`](#span).

## Core model

- `Span(char_start, char_end, byte_start, byte_end)` — half-open intervals in
  the original Unicode string and its UTF-8 encoding.
- `Marker(kind, span, text)` — one positioned piece of a record
  (`id`, `separator`, `outer_open`, `inner_open`, `material`,
  `inner_close`, `outer_close`, `newline`).
- `Record` — an accepted record with `record_id`, `material`, `raw`, the
  whole-record `span`, and all `markers`.
- `ErrorReceipt` — an error slip with a stable `code`, `reason`, optional
  `open_layer`, `span`, `fragment`, and the owning `recorder`/`branch`/
  `roll_id`.
- `Roll` — one source volume (卷).  It owns an incremental scanner, its own
  nested-quote stack and its append-only `records`/`errors` ledgers.  Chunks
  may be `str` or UTF-8 `bytes` (a byte chunk may split a multi-byte
  character).
- `Branch` — an isolated lane bound to exactly one recorder; it holds a dict
  of rolls and aggregates their ledgers.
- `Recorder` — the ownership root for branches and error routing.
- `ReceiptReceiver` — the registry/facade.  There is no global "current
  recorder", so switching recorders can never route a later slip to an
  earlier recorder.

## Statuses and results

| Code / status | Chinese meaning | When produced |
| --- | --- | --- |
| `waiting` (`WAITING`) | 分卷等待 | An open roll's tail is a valid but incomplete record (quotes/lines not finished); more chunks may complete it. |
| `accepted` (`KIND_ACCEPTED`) | 认收 | A complete canonical record was finalized. |
| `sealed_unclosed` (`SEALED_UNCLOSED`) | 封卷未闭 | `Roll.seal()` ends the volume while a quote layer (typically the inner `"`) is still open. |
| `illegal_label` (`ILLEGAL_LABEL`) | 非法标签 | Malformed nesting, including `»` appearing while the inner `"` has not closed (`outer_quote_before_inner_close`). The scanner resynchronizes at the next newline and the branch keeps working. |
| `withdrawn` (`WITHDRAWN`) | 撤回 | A branch was withdrawn; further input is a `withdrawn` outcome and never mutates the ledger. |
| `complete` (`COMPLETE`) | 完整本卷 | A sealed roll finalized without a terminal quote error. |

A processing call (`Roll.feed`, `Branch.submit`, `ReceiptReceiver.submit`,
or the matching `seal`) returns an `Outcome` carrying the newly emitted
`records`/`errors`, the roll `status`, pending sizes and `quote_depth`.

## Querying by original recorder and branch

```python
from ply.receipt import ReceiptReceiver, story_scenario

receiver = story_scenario()          # exact narrative fixtures
receiver.accepted(recorder="记录人甲", branch="分卷支")
receiver.errors(recorder="记录人乙")
receiver.progress(recorder="记录人甲", branch="封卷支")
receiver.reopen("记录人乙", "支三")   # preserved ledger of an old branch
receiver.formal_records()             # records of sealed (complete) rolls only
```

The convenience helpers `parse_record(text)` and `parse_record_text(text)`
parse one record/roll text outside the registry.

## Invariants enforced

- **Branch isolation.** Each `Roll` has its own scanner mode and quote stack;
  interleaved branches cannot consume or pop each other's layers.  The PLY
  analogue is fixed in `Lexer.clone()`: clones now get an independent copy of
  `lexstatestack` instead of sharing the original's mutable list.
- **Recorder routing.** Every receipt is stamped with the recorder bound when
  the branch was opened; a recorder switch changes only new branches.
- **Source identity.** Chunks are addressed to `(recorder, branch, roll_id)`;
  a late chunk of roll A and a complete item with another `编号` on roll B
  never mix.  A `Record` is only emitted from a fully finalized line of its
  own roll.
- **Positions.** All markers carry character and UTF-8 byte intervals measured
  against the original stream; the PLY tokens additionally expose
  `lexendpos`, `bytelexpos`, `bytelexendpos`.
- **Residency.** Consumed complete lines are trimmed from the roll buffer;
  sealed/withdrawn rolls release their working text (terminal receipts retain
  `raw`/`fragment` and spans).  `ReceiptReceiver.resident_bytes()` reports
  exactly the bytes held in unfinished tails of active, unsealed rolls, so a
  tenfold growth of confirmed body does not increase resident working state.
  Receipt ledgers are append-only and remain available through
  `reopen(...)` for every old branch.

## Running

```bash
# Executable scenario with 14 self-checks (exit code reflects the checks)
python example/receipt_scenario.py
python example/receipt_scenario.py --json

# Tests (pytest collects tests/test_*.py)
.venv/bin/pytest tests/test_story_receipt.py tests/test_ply_span_clone.py

# Upstream PLY suites
PYTHONPATH=src python tests/testlex.py
PYTHONPATH=src python tests/testyacc.py

# CLI for a file containing record lines
python -m ply.receipt --file records.txt
python -m ply.receipt --demo
```

The exact narrative data lives in `ply/receipt.py` as
`PREFIX_SHARED`, `RECORD_JIA_XIANG` (`甲:«"米箱"»\n`),
`RECORD_YI_DAI` (`甲:«"米袋"»\n`), `SEALED_UNCLOSED_TEXT`
(`甲:«"米`), `SHARD_PREFIX`/`SHARD_TAIL`, `ILLEGAL_OLD_LINE`
(`甲:«"米»\n`) and `OTHER_NUMBER_ITEM` (`丙:«"豆油"»\n`).
