# Shared PGN redaction result

- Joint optimum found: total registration fee = 2
- Assignments explored (leaf evaluations): 4
- Tie-break: approval-sheet order (variables and actions enumerated in slip order)

## Actually modified annotations (original positions)

| 原发生号 | approval | action | fee | original whole annotation | source span | replacement |
|---:|---|---|---:|---|---|---|
| 1 | A-clock-e4-e5 | replace (clock_empty) | 1 | `{[%clk 0:01:00]}` | 116:132 | `{}` |
| | | | | _enclosing real move: 1w e4 path=[]_ | | |
| 2 | A-wrap-note | replace (wrap_short) | 1 | `{[%clk 2:34:56]}` | 232:248 | `{[%redacted 0]}` |
| | | | | _enclosing real move: 9w h3 path=[]_ | | |

## Verification with pgn-read

- Fresh native re-read of `shared.pgn`: parse error = None
- Move/RAV/termination token sequence preserved: True
- Signed tag pairs preserved: {'Result': True, 'Event': True, 'Site': True, 'Date': True, 'White': True, 'Black': True}
- All ticket checks passed: True
