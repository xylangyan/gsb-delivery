# test_continuation_scan.py
#
# Opt-in continuation (chunked) scanning for PLY's Lexer.
#
# This module verifies the work-order scenario of the collection station
# that reads backslash-escaped quoted supplier labels with PLY class-style
# rules.  The same built lexer rules / state machine / error / EOF
# callbacks are driven both:
#   * one-shot over the complete concatenated input (the PLY reference), and
#   * chunk-by-chunk through ply.lex.ContinuationScanner with the exact
#     split plan described by the work order.
#
# Run directly to print the position-accurate cross-chunk / rejection /
# callback trace table:
#     python tests/test_continuation_scan.py
# Or under pytest:
#     pytest tests/test_continuation_scan.py

import os
import sys
from collections import Counter

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
SRC = os.path.join(ROOT, 'src')
if SRC not in sys.path:
    sys.path.insert(0, SRC)

import ply.lex as lex

BS = "\\"  # a single literal backslash


class _QuietLog(object):
    def warning(self, *args, **kwargs):
        pass

    def error(self, *args, **kwargs):
        pass

    def critical(self, *args, **kwargs):
        pass

    info = warning
    debug = warning


class SupplierStation(object):
    """Class-style PLY rules for the supplier-label collection station.

    Supported token forms (the work-order scope):
      * longest literal prefix component codes (t_COMP_LONG / t_COMP,
        which PLY orders by compiled pattern length descending);
      * the two-character start marker ``<<`` whose first character ``<``
        is itself a legal short token via ``literals``;
      * quoted text with backslash escapes inside the exclusive
        ``quote`` state;
      * newlines ``\\r\\n | \\r | \\n`` whose action counts ``\\n`` so a
        split CRLF advances the line exactly once;
      * the explicit terminator ``END``;
      * normal-state and quote-state error recovery plus EOF callbacks.
    """

    tokens = ('COMP_LONG', 'COMP', 'OPEN', 'LABEL', 'NEWLINE', 'TERM')
    states = (('quote', 'exclusive'),)
    literals = '<'

    t_ignore = ' \t'
    t_quote_ignore = ''

    t_COMP_LONG = r'SUPPLIER'
    t_COMP = r'SUP|ORD'
    t_TERM = r'END'

    def __init__(self):
        self.records = []   # (rule, absolute lexpos, lineno, value-first/raw)
        self.eof_calls = []

    def t_OPEN(self, t):
        r'<<'
        self.records.append(('OPEN', t.lexpos, t.lineno, t.value))
        t.lexer.push_state('quote')
        return t

    def t_NEWLINE(self, t):
        r'\r\n|\r|\n'
        self.records.append(('NEWLINE', t.lexpos, t.lineno, t.value))
        t.lexer.lineno += t.value.count('\n')
        return t

    def t_quote_LABEL(self, t):
        r'"(?:\\.|[^"\\])*"'
        self.records.append(('LABEL', t.lexpos, t.lineno, t.value))
        t.lexer.pop_state()
        return t

    def t_error(self, t):
        self.records.append(('error', t.lexpos, t.lineno, t.value[0]))
        t.lexer.skip(1)

    def t_quote_error(self, t):
        self.records.append(('quote_error', t.lexpos, t.lineno, t.value[0]))
        t.lexer.skip(1)

    def t_eof(self, t):
        self.eof_calls.append((t.lexpos, t.lineno))
        self.records.append(('eof', t.lexpos, t.lineno, ''))
        return None

    # The exclusive quote state uses the same EOF callback.
    t_quote_eof = t_eof


# The exact chunk plan from the work order.  Cuts are placed at:
#   1: after the completed SUP component and the FIRST char of '<<' (abs 4)
#   2: after the backslash that introduces an escape inside the quote (abs 12)
#   3: after the CR of a CRLF that is split between chunks (abs 21)
#   4: the LF completing that CRLF, the '?' rejection and END terminator;
#      this chunk ends on the LF of a second, trailing CRLF (abs 33)
#   5: the final unclosed label, again stopped right after a backslash (abs 46)
#   6: escape continuation with no real closing quote (ends at abs 59)
CHUNKS = [
    "SUP <",                              # abs [0, 5)
    '<"Acme ' + BS,                       # abs [5, 13)
    '"Q' + BS + '" Co"' + "\r",          # abs [13, 22)
    "\nORD ? END\r\n",                    # abs [22, 34)
    'SUP <<"Final' + BS,                  # abs [34, 47)
    'x' + BS + '"still open',             # abs [47, 60)
]
FULL = ''.join(CHUNKS)

LABEL_VALUE = '"Acme ' + BS + '"Q' + BS + '" Co"'
UNCLOSED_START = 40
REJECT_POS = 27
SPLIT_CRLF_POS = 21
EOF_POS = len(FULL)
FINAL_LINENO = 3


def make_lexer(station=None):
    if station is None:
        station = SupplierStation()
    return lex.lex(object=station, errorlog=_QuietLog()), station


def sig(tok):
    return (tok.type, tok.value, tok.lineno, tok.lexpos)


def run_oneshot(data=FULL):
    lx, station = make_lexer()
    lx.input(data)
    tokens = []
    while True:
        tok = lx.token()
        if tok is None:
            break
        tokens.append(sig(tok))
    return tokens, station.records, list(station.eof_calls), lx.lineno


def run_chunked(chunks=CHUNKS, finish=True, scanner_cls=lex.ContinuationScanner):
    lx, station = make_lexer()
    scanner = scanner_cls(lx)
    outputs = []
    for chunk in chunks:
        outputs.append([sig(t) for t in scanner.feed(chunk)])
    finish_tokens = [sig(t) for t in scanner.finish()] if finish else []
    return {
        'lexer': lx,
        'station': station,
        'scanner': scanner,
        'outputs': outputs,
        'finish_tokens': finish_tokens,
        'tokens': [sig(t) for t in scanner.tokens],
    }


def hold_events(scanner):
    return [e for e in scanner.events if e['kind'] == 'hold']


def error_events(scanner):
    return [e for e in scanner.events if e['kind'] == 'error']


# ---------------------------------------------------------------------------
# The work-order beats
# ---------------------------------------------------------------------------

def test_chunk_plan_cuts_are_at_the_required_positions():
    assert len(FULL) == 60
    assert CHUNKS[0] == 'SUP <'
    assert FULL[0:5] == 'SUP <'
    assert FULL[4] == '<' and FULL[5] == '<'          # two-char marker '<<'
    assert CHUNKS[1].endswith(BS) and FULL[12] == BS  # backslash split
    assert FULL[13] == '"'                            # next chunk reveals escape
    assert CHUNKS[2].endswith('\r') and FULL[21] == '\r'
    assert FULL[22] == '\n'                           # CRLF split across 3/4


def test_first_chunk_delivers_component_and_holds_marker_first_char():
    ctx = run_chunked(chunks=[CHUNKS[0]], finish=False)
    sc, st = ctx['scanner'], ctx['station']

    # The completed component token is handed over in the first chunk.
    assert ctx['outputs'][0] == [('COMP', 'SUP', 1, 0)]
    assert ctx['tokens'] == [('COMP', 'SUP', 1, 0)]

    # The lone '<' must NOT be handed as the legal short literal token.
    assert all(t[0] != '<' for t in ctx['tokens'])
    holds = hold_events(sc)
    assert len(holds) == 1
    hold = holds[0]
    assert hold['abs_pos'] == 4
    assert hold['reason'] == 'literal-prefix-pending'
    assert hold['rule'] == 't_OPEN'                   # the real long rule '<<'

    # No marker/quote callback has run yet; the string COMP rule has no action.
    assert st.records == []
    assert sc.pending_text == '<'


def test_second_chunk_completes_marker_and_enters_quote_state():
    ctx = run_chunked(chunks=CHUNKS[:2], finish=False)
    sc, st = ctx['scanner'], ctx['station']

    # Feed 2 head completes '<<'; the OPEN action runs once and enters quote.
    assert ctx['outputs'][1] == [('OPEN', '<<', 1, 4)]
    assert ctx['lexer'].current_state() == 'quote'
    assert [r for r in st.records if r[0] == 'OPEN'] == [('OPEN', 4, 1, '<<')]

    # The partial quoted text (stopped right after the backslash at abs 12)
    # is held at the quote opening abs 6 rather than rejected or emitted.
    holds = hold_events(sc)
    assert [h['abs_pos'] for h in holds] == [4, 6]
    quote_hold = holds[-1]
    assert quote_hold['reason'] == 'partial-rule-pending'
    assert quote_hold['rule'] == 't_quote_LABEL'
    assert quote_hold['text'] == '"Acme ' + BS

    assert not [r for r in st.records if r[0] == 'LABEL']
    assert not [e for e in error_events(sc)]


def test_backslash_split_waits_for_next_chunk_then_closes():
    ctx = run_chunked(chunks=CHUNKS[:3], finish=False)
    sc, st = ctx['scanner'], ctx['station']

    # Chunk 3 reveals the escaped quote ('\"' across the boundary) and the
    # real closing quote; the complete LABEL is delivered in feed 3.
    assert ctx['outputs'][2] == [('LABEL', LABEL_VALUE, 1, 6)]
    label_records = [r for r in st.records if r[0] == 'LABEL']
    assert label_records == [('LABEL', 6, 1, LABEL_VALUE)]

    # After the label, the trailing CR of the split CRLF reaches the buffer
    # frontier and is held as the shorter '\r' alternative must not fire.
    holds = hold_events(sc)
    assert holds[-1]['abs_pos'] == SPLIT_CRLF_POS
    assert holds[-1]['reason'] == 'frontier-match'
    assert holds[-1]['rule'] == 't_NEWLINE'
    assert holds[-1]['text'] == '\r'

    # The backslash at abs 12 produced no error and no duplicate callback.
    assert not [r for r in st.records if r[1] in (12, 15, 46, 48)]


def test_split_crlf_advances_lineno_exactly_once():
    ctx4 = run_chunked(chunks=CHUNKS[:4], finish=False)
    st4, lx4, sc4 = ctx4['station'], ctx4['lexer'], ctx4['scanner']

    # Feed 4 starts with the LF that completes the CRLF split at chunks 3/4.
    assert ctx4['outputs'][3] == [
        ('NEWLINE', '\r\n', 1, SPLIT_CRLF_POS),
        ('COMP', 'ORD', 2, 23),
        ('TERM', 'END', 2, 29),
    ]

    # The split pair is one NEWLINE callback and advanced the line by one.
    newline_records = [r for r in st4.records if r[0] == 'NEWLINE']
    assert newline_records == [('NEWLINE', SPLIT_CRLF_POS, 1, '\r\n')]
    assert lx4.lineno == 2

    # The '?' rejection is reported at its absolute position exactly once.
    assert [r for r in st4.records if r[0] == 'error'] == [
        ('error', REJECT_POS, 2, '?')]
    err = error_events(sc4)
    assert [e['lexpos'] for e in err] == [REJECT_POS]
    assert err[0]['handler'] == 't_error'

    # The trailing complete-but-at-frontier CRLF (abs 32) is still held.
    assert hold_events(sc4)[-1]['abs_pos'] == 32

    # Feed 5 releases the held trailing CRLF: exactly one more line advance,
    # and the final record's COMP/OPEN are delivered on line 3.
    lx, st = make_lexer()
    sc = lex.ContinuationScanner(lx)
    outputs = []
    for chunk in CHUNKS[:5]:
        outputs.append([sig(t) for t in sc.feed(chunk)])
    assert outputs[4] == [
        ('NEWLINE', '\r\n', 2, 32),
        ('COMP', 'SUP', 3, 34),
        ('OPEN', '<<', 3, 38),
    ]
    assert lx.lineno == FINAL_LINENO
    assert [r for r in st.records if r[0] == 'NEWLINE'] == [
        ('NEWLINE', SPLIT_CRLF_POS, 1, '\r\n'),
        ('NEWLINE', 32, 2, '\r\n'),
    ]


def test_chunk_boundaries_never_call_eof_until_finish():
    ctx = run_chunked(chunks=CHUNKS, finish=False)
    st, sc = ctx['station'], ctx['scanner']

    assert st.eof_calls == []
    assert not [e for e in sc.events if e['kind'] == 'eof']

    ctx['scanner'].finish()
    assert st.eof_calls == [(EOF_POS, FINAL_LINENO)]
    eof_events = [e for e in sc.events if e['kind'] == 'eof']
    assert len(eof_events) == 1
    assert eof_events[0]['lexpos'] == EOF_POS
    assert eof_events[0]['lineno'] == FINAL_LINENO

    # finish() is idempotent: the user EOF callback stays single-shot.
    assert sc.finish() == []
    assert st.eof_calls == [(EOF_POS, FINAL_LINENO)]


def test_unclosed_token_reports_original_position_and_no_duplicate():
    ctx = run_chunked(chunks=CHUNKS, finish=True)
    st, sc = ctx['station'], ctx['scanner']

    quote_errors = [r for r in st.records if r[0] == 'quote_error']
    assert quote_errors[0] == ('quote_error', UNCLOSED_START, FINAL_LINENO, '"')
    assert [pos for (_kind, pos, _line, _ch) in quote_errors] == list(
        range(UNCLOSED_START, EOF_POS))

    # The valid previous token (OPEN at abs 38) is delivered exactly once and
    # remains the last real token; the unclosed tail produces no token.
    open_at_38 = [t for t in sc.tokens if t.type == 'OPEN' and t.lexpos == 38]
    assert len(open_at_38) == 1
    assert sig(sc.tokens[-1]) == ('OPEN', '<<', 3, 38)
    assert not [t for t in sc.tokens if t.lexpos >= UNCLOSED_START]

    # The two final chunks both held the same unclosed construct at abs 40
    # instead of firing callbacks early.
    final_holds = [h for h in hold_events(sc) if h['abs_pos'] == UNCLOSED_START]
    assert len(final_holds) == 2
    assert all(h['reason'] in ('partial-rule-pending',) for h in final_holds)


def test_chunked_scan_matches_one_shot_over_full_input():
    ref_tokens, ref_records, ref_eof, ref_lineno = run_oneshot()
    ctx = run_chunked()

    assert ctx['tokens'] == ref_tokens
    assert ctx['station'].records == ref_records
    assert ctx['station'].eof_calls == ref_eof
    assert ctx['lexer'].lineno == ref_lineno == FINAL_LINENO


def test_exhaustive_single_cuts_all_match_one_shot():
    ref_tokens, ref_records, ref_eof, ref_lineno = run_oneshot()
    for cut in range(len(FULL) + 1):
        parts = [part for part in (FULL[:cut], FULL[cut:]) if part]
        ctx = run_chunked(chunks=parts, finish=True)
        assert ctx['tokens'] == ref_tokens, f'token mismatch at cut {cut}'
        assert ctx['station'].records == ref_records, f'record mismatch at cut {cut}'
        assert ctx['station'].eof_calls == ref_eof, f'eof mismatch at cut {cut}'
        assert ctx['lexer'].lineno == ref_lineno, f'lineno mismatch at cut {cut}'


def test_long_fragmented_stream_has_no_replay_and_bounded_buffer():
    record = 'SUP <<"Acme Co"\r\nORD END\r\n'
    stream = record * 80

    lx, st = make_lexer()
    sc = lex.ContinuationScanner(lx)
    chunks = []
    i = 0
    step = 0
    while i < len(stream):
        width = 1 + (i * 7 + len(chunks)) % 3   # deterministic 1..3 char pieces
        chunks.append(stream[i:i + width])
        i += width
        step += 1
    for chunk in chunks:
        sc.feed(chunk)
    sc.finish()

    ref_tokens, ref_records, _ref_eof, ref_lineno = run_oneshot(stream)
    assert [sig(t) for t in sc.tokens] == ref_tokens
    assert st.records == ref_records
    assert lx.lineno == ref_lineno

    # Every visible callback happened exactly as many times as in one-shot:
    # no replayed confirmed callbacks, no missed ones.
    assert Counter(r[0] for r in st.records) == Counter(
        r[0] for r in ref_records)
    max_hold_text = max(
        (len(e.get('text', '')) for e in sc.events if e['kind'] == 'hold'),
        default=0)
    assert max_hold_text <= len(record) + 4
    assert sc.pending_length <= len(record) + 4


def test_public_api_variants():
    # scan_chunks generator with an externally supplied scanner for the trace.
    lx, _st = make_lexer()
    scanner = lex.ContinuationScanner(lx)
    gen_tokens = list(lex.scan_chunks(lx, CHUNKS, scanner=scanner))
    ref_tokens, _r, _e, _l = run_oneshot()
    assert [sig(t) for t in gen_tokens] == ref_tokens
    assert len(scanner.events) > 0

    # Lexer.feed()/finish() convenience path.
    lx2, _st2 = make_lexer()
    collected = []
    for chunk in CHUNKS:
        collected.extend(lx2.feed(chunk))
    collected.extend(lx2.finish())
    assert [sig(t) for t in collected] == ref_tokens

    # Alias is the same implementation.
    assert lex.ContinuationScan is lex.ContinuationScanner

    # Feeding after finish is an explicit usage error.
    lx3, _st3 = make_lexer()
    sc3 = lx3.continuation()
    sc3.finish()
    try:
        sc3.feed('x')
    except RuntimeError:
        pass
    else:
        raise AssertionError('feed() after finish() must raise RuntimeError')


def test_ordinary_oneshot_input_token_path_still_works():
    tokens, records, eof, lineno = run_oneshot()
    assert tokens[0] == ('COMP', 'SUP', 1, 0)
    assert tokens[-1] == ('OPEN', '<<', 3, 38)
    assert eof == [(EOF_POS, FINAL_LINENO)]
    assert lineno == FINAL_LINENO
    # The legacy iterator interface on a fresh one-shot lexer is unchanged.
    lx, _st = make_lexer()
    lx.input('A' if False else 'SUP')
    assert sig(next(iter(lx))) == ('COMP', 'SUP', 1, 0)


def _print_report():
    ctx = run_chunked(chunks=CHUNKS, finish=True)
    sc = ctx['scanner']
    print('=' * 78)
    print('Supplier-label continuation scan — position-accurate trace')
    print('Full input (%d chars): %r' % (len(FULL), FULL))
    print('Chunk plan:')
    pos = 0
    for i, chunk in enumerate(CHUNKS, 1):
        print(f'  chunk {i}: [{pos}:{pos + len(chunk)}) {chunk!r}')
        pos += len(chunk)
    print('-' * 78)
    print(sc.render_trace())
    print('-' * 78)
    print('Per-chunk delivered tokens:')
    for i, outs in enumerate(ctx['outputs'], 1):
        print(f'  feed {i}: {outs}')
    print(f'  finish: {ctx["finish_tokens"]}')
    print('One-shot vs continuation token streams identical:',
          ctx['tokens'] == run_oneshot()[0])
    print('=' * 78)


if __name__ == '__main__':
    _print_report()
    failures = 0
    test_funcs = [(n, f) for n, f in sorted(globals().items())
                  if n.startswith('test_') and callable(f)]
    for name, fn in test_funcs:
        try:
            fn()
        except Exception as exc:  # noqa: BLE001 - report any failure
            failures += 1
            print(f'FAIL {name}: {type(exc).__name__}: {exc}')
        else:
            print(f'PASS {name}')
    if failures:
        print(f'\n{failures} test(s) failed')
        sys.exit(1)
    print(f'\nAll {len(test_funcs)} continuation-scan checks passed.')
