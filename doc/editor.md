# Incremental Editor Session (`ParseConfig::Editor`)

The stock `ParseConfig.new(path)` reader re-reads and re-parses the whole
file on every call.  A configuration editor that previews syntax on every
keystroke therefore pays a full file read + full parse for each line change,
and a large template flickers when the edit is at the end of the file.

`ParseConfig::Editor` is the text-change driven entry point.  It keeps the
current buffer in memory, localizes each edit to the scope segment(s) it can
affect, re-parses only those segments, and replays the resulting event stream
through the **same** `ParseConfig#add` / `ParseConfig#add_to_group` methods
the native reader uses.  A candidate that passes is order/type/value
identical to a complete native re-read of the new buffer.

The original reader is unchanged: `ParseConfig.new('/path/to/file.conf')`
still reads any complete file exactly as before.

## Quick start

```ruby
require 'parseconfig'          # also loads ParseConfig::Editor

session = ParseConfig.editor(buffer_text)          # or ParseConfig::Editor.new(text)
session = ParseConfig::Editor.for_file('/etc/device/config.conf')  # read once

# Apply a line edit (1-based line numbers).  Every call returns an UpdateResult.
result = session.replace_line(42, 'listen_port = 9999')
result.ok?            # => true
session['listen_port']          # => "9999" (Editor delegates to the candidate)
session.groups                  # => ["sys", "net", "svc", "tail"]  (order preserved)

# Other edit entries:
session.replace_range(10, 12, "new = value\n[group]")
session.insert_line_after(42, 'bare_flag')
session.insert_line_before(1, '# a comment')
session.append_line('[new_group]')
session.delete_line(7)
session.update_text(full_new_buffer)   # prefix/suffix line-diff localization

session.undo
session.redo
```

The result object is `ParseConfig::Editor::UpdateResult` and doubles as a
`ParseConfig`-compatible view (`#[]`, `#params`, `#groups`, `#get_params`,
`#get_groups`).  On a rejected candidate `result.config` is `nil` and
`result.diagnostic` carries the error; `session.last_good` remains the most
recent successful snapshot.

## What the update report tells you

`result.report` (`ParseConfig::Editor::ChangeReport`) exposes the impact
analysis for the change:

- `affected_scopes` — the scope segments touched by the change (or the segment
  where the fold rejected).  Each `SegmentInfo` has `scope` (`nil` for the
  top-level preamble), `header_line`, `start_line`/`end_line`, `line_count`,
  `reread` and `reason`.
- `reread_segments` / `reused_segments` — the segments whose lines were fully
  re-tokenized versus served from the content-addressed segment cache.
  `read_ledger` gives `total_lines`, `lines_reread`, `lines_reused` and
  segment counts.  A tail edit in an otherwise unchanged large template
  re-reads only the tail segment.
- `declared_changes` — every binding event on a changed source line with its
  qualified key (`top:<name>` or `group:<group>:<key>`), declared value/type,
  the effective winner and source line, and `later_declarations` /
  `shadowed_by`: the later duplicate assignments (or repeated group members,
  or a same-name bare flag) that still mask the edited value.
- `affected_top_level` / `affected_group_keys` — the same descriptors grouped
  by top-level keys and by group.
- `effective_changes` — an order-sensitive diff against the previous
  successful model (`value_changed`, `key_added`, `key_removed`,
  `type_changed`, `key_order_changed`, `group_order_changed`).
- `diagnostic_scope` — the segment in which the fold stopped.

## Diagnostics and version history

A fold failure produces a `Diagnostic` with the exact native rejection:

- `code` (`:type_conflict` for the native
  `"<name> already exists, and is of different type!"`, otherwise
  `:native_parse_error`), `native_error_class` and `native_message`.
- `lineno`, `column`, `source_line` and `source_location` — the actual error
  line in the current buffer (the native reader itself gives no line number;
  the editor's line walk supplies it).
- `depends_on` / `declaration_chain` — the earlier top-level declaration that
  created the conflicting scalar (a bare flag such as `svc`, or an assignment
  such as `ledger = ok`), with its line, source text, kind, value and type.

Every applied edit (including rejected candidates and undo/redo) is retained
as a version:

```ruby
session.versions          # [{version:, status:, kind:, line_count:,
                         #   diagnostic_line:, diagnostic_message:, text_digest:}, ...]
session.result_at(2)     # full UpdateResult for version 2 (or session.snapshot(2))
session.result_at(1).source_map   # every effective key -> source line/kind/value
session.result_at(3).params       # restored successful model after undo
session.last_good                 # newest successful UpdateResult
```

Version numbers increase monotonically across undo/redo, so a failed version
and the restored successful version can both be inspected with their source
positions.

## Faithfulness to ParseConfig syntax

The per-line classifier mirrors `ParseConfig#import_config` precedence and
quirks exactly:

1. strip + BOM handling on line 1;
2. comment lines (`#`, `;` by default, configurable) skipped before anything else;
3. assignment test first — the separator regex is unanchored and built from
   the same `'\s*' + separator + '\s*'` pattern (separator characters are
   inserted raw, as in the native reader), split with limit 2;
4. group header `[name]` with optional trailing comment built through
   `ParseConfig#escaped_comment_regex`;
5. bare word → `add(<whole stripped line>, true)` at **top level**, even when
   the line physically sits inside a group run;
6. quoted values are unquoted only when the whole stripped value matches
   `/^['"](.*)['"]$/`; trailing comments on assignments are kept literally.

Semantics preserved by replaying events through the real model:

- repeated same-name groups accumulate members; repeated keys keep their first
  insertion position while taking the last value;
- `groups` records each group name at its first header and never reorders;
- a bare flag (or top-level scalar) over a same-named group replaces
  `params[name]` with the scalar while the group order slot remains;
- a later `[name]` header over that scalar makes the real `ParseConfig#add`
  raise `ArgumentError`; the editor captures it as a diagnostic with the
  error line and the earlier declaration;
- rarer native crashes (e.g. an assignment into a group whose hash was just
  overwritten by a same-name bare flag inside the same run) are reproduced
  with the same exception class/message and line.

Segments are the scope runs between headers.  Entries are cached by a hash of
the segment's raw lines plus parser options and stored with relative offsets,
so a shifted but unchanged segment reuses its parsed events while every
absolute source line is remapped to the current buffer.  When an edit changes
a line's syntactic identity (header → bare flag, assignment → comment,
separator moved inside quotes), resegmentation naturally re-predicts the
scope for the following lines until an unchanged later segment reconnects.

## Differential verification

The suite `tests/test_editor_session.rb` covers the required scenarios and
randomized edits, comparing every candidate with a fresh native
`ParseConfig.new` on a temp file (order-sensitive):

```bash
./utils/run-tests.sh          # original 4 specs + editor specs (22 examples)
bundle exec rspec tests/test_editor_session.rb   # if rspec is on PATH
```

A standalone, self-checking walkthrough of the exact requested workflow
(repeated same-name groups with a middle bare-flag override, the two key
edits cross-checked with native accessors, the tail
separator/quote/comment edit proving only the tail segment is re-read, and
the early-edit → late-conflict → undo/version review sequence) is here:

```bash
ruby utils/editor_demo.rb
```

It prints the affected scopes, reread ledger, shadowing declarations,
diagnostic source line and dependency, version table and source maps, and
exits non-zero if any of its 38 checks fails.

## API surface summary

- `ParseConfig.editor(text, separator:, comments:)` — session factory.
- `ParseConfig::Editor.new(text, separator:, comments:)` / `.for_file(path, ...)`.
- Edits: `replace_line`, `replace_range`, `insert_line_before`,
  `insert_line_after`, `append_line`, `delete_line`, `delete_range`,
  `update_text`, `undo`, `redo`.
- State: `current`/`result`, `last_good`, `version`, `text`, `lines`,
  `params`, `groups`, `[]`, `diagnostic`, `report`, `versions`,
  `result_at`/`snapshot`, `can_undo?`, `can_redo?`.
- Verification helpers: `ParseConfig::Editor.native_parse(text, ...)`,
  `ParseConfig::Editor.discrepancies(result, native)`.
- Value objects: `UpdateResult`, `ChangeReport`, `Change`, `Diagnostic`,
  `SegmentInfo`, `Declaration`, `Entry`, `OriginMap`.
