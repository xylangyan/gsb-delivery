"""
    Offline transcript reading for PythonConsoleLexer
    ~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~

    Tests for trusted transcript markers that separate genuine operator
    input from terminal echo and cut an input unit off at a trusted
    KeyboardInterrupt boundary.

    :copyright: Copyright 2006-present by the Pygments team, see AUTHORS.
    :license: BSD, see LICENSE for details.
"""

import pytest

from pygments.token import Generic, Name, String
from pygments.lexers.python import (
    PythonConsoleLexer, EchoLine, InputCancelled, TranscriptMarkerError,
)


SCENARIO = ''.join([
    '>>> text = """open\n',
    '>>> meter said\n',
    'KeyboardInterrupt\n',
    '>>> ans = 2\n',
])


def _lex(text, markers):
    lexer = PythonConsoleLexer(transcript_markers=markers)
    return lexer.annotate_transcript(text, markers)


def test_without_markers_matches_native_lexer():
    # No markers: the offline reading must not change the token stream at all.
    native = list(PythonConsoleLexer().get_tokens_unprocessed(SCENARIO))
    offline_lexer = PythonConsoleLexer(transcript_markers=None)
    assert list(offline_lexer.get_tokens_unprocessed(SCENARIO)) == native


def test_echo_marker_alone_does_not_close_open_literal():
    # Only the echo is trusted; without a cancellation credential the open
    # triple-quoted string must not be assumed to have ended, so the next
    # command stays coloured as part of that string.
    entries = _lex(SCENARIO, [EchoLine(1)])

    echo = [entry for entry in entries if entry.echo == 1]
    assert len(echo) == 1
    assert echo[0].ttype in Generic
    assert SCENARIO[echo[0].start:echo[0].end] == '>>> meter said\n'

    ans = [entry for entry in entries
           if SCENARIO[entry.start:entry.end] == 'ans = 2'][0]
    assert ans.ttype in String


def test_echo_and_cancellation_split_units():
    markers = [EchoLine(1), InputCancelled(after_line=2, resume_line=3)]
    entries = _lex(SCENARIO, markers)

    # The echoed line is output and owns no input unit.
    echo = [entry for entry in entries if entry.echo == 1]
    assert len(echo) == 1
    assert echo[0].ttype in Generic

    # The resumed command is a fresh unit; its target is a Name, not a string.
    ans = [entry for entry in entries
           if SCENARIO[entry.start:entry.end] == 'ans'][0]
    assert ans.ttype in Name
    assert ans.unit == 3

    # The interrupted unit's tokens keep their own provenance.
    first_unit = {entry.unit for entry in entries if entry.unit is not None}
    assert first_unit == {0, 3}


def test_echo_without_prompt_keeps_identity():
    text = ''.join([
        '>>> text = """open\n',
        'meter said\n',
        'KeyboardInterrupt\n',
        '>>> ans = 2\n',
    ])
    markers = [EchoLine(1), InputCancelled(after_line=2, resume_line=3)]
    entries = _lex(text, markers)

    echo = [entry for entry in entries if entry.echo == 1]
    assert len(echo) == 1
    assert echo[0].ttype in Generic
    assert text[echo[0].start:echo[0].end] == 'meter said\n'

    ans = [entry for entry in entries
           if text[entry.start:entry.end] == 'ans'][0]
    assert ans.ttype in Name


def test_genuine_continuations_share_one_lexing_context():
    code = '>>> s = """one\n... break\n... two"""\n'
    text = code + 'terminal echo\n'
    # The marker sits on a dedicated later line that forces the offline path.
    entries = _lex(text, [EchoLine(3)])

    # The word "break" inside the literal must remain a string token even
    # though it sits on its own continuation line.
    break_token = [entry for entry in entries
                   if text[entry.start:entry.end] == 'break'][0]
    assert break_token.ttype in String

    # All code lines (>>> and ... alike) belong to the same input unit.
    units = {entry.unit for entry in entries if entry.unit is not None}
    assert units == {0}


def test_ranges_tile_and_match_raw_utf8_bytes():
    markers = [EchoLine(1), InputCancelled(after_line=2, resume_line=3)]
    raw = SCENARIO.encode('utf-8')
    entries = _lex(SCENARIO, markers)

    position = 0
    for entry in entries:
        assert entry.start == position
        position = entry.end
        assert raw[entry.byte_start:entry.byte_end].decode('utf-8') == \
            SCENARIO[entry.start:entry.end]
    assert position == len(SCENARIO)


def test_byte_ranges_for_multibyte_text():
    text = '>>> 你好 = 1\nplain echo\n'
    markers = [EchoLine(1)]
    raw = text.encode('utf-8')
    entries = _lex(text, markers)
    for entry in entries:
        assert raw[entry.byte_start:entry.byte_end].decode('utf-8') == \
            text[entry.start:entry.end]


def test_byte_ranges_handle_crlf_and_bom():
    raw = '﻿>>> ans = 2\r\n'.encode('utf-8')
    markers = [EchoLine(0)]
    entries = _lex(raw, markers)

    # The BOM is three bytes; the first reported token starts after it.
    assert entries[0].byte_start == 3
    # CRLF normalization does not corrupt the original byte range.
    assert b'>>> ans = 2\r\n' == \
        raw[entries[0].byte_start:entries[0].byte_end]


def test_traceback_still_lexed_natively():
    text = ''.join([
        '>>> 1 / 0\n',
        'Traceback (most recent call last):\n',
        '  File "<stdin>", line 1, in <module>\n',
        'ZeroDivisionError: division by zero\n',
        'terminal echo\n',
    ])
    entries = _lex(text, [EchoLine(4)])

    traceback = [entry for entry in entries
                 if entry.ttype in Generic and 'Traceback' in
                 text[entry.start:entry.end]]
    assert traceback
    # Traceback and output lines carry no input-unit attribution.
    assert all(entry.unit is None for entry in traceback)


def test_echo_between_code_and_traceback_keeps_traceback_state():
    # Marking a genuine output line must not split the native pass; the
    # following traceback has to keep its specialized token types rather than
    # collapsing into Generic.Output.
    text = ''.join([
        '>>> 1 / 0\n',
        'some output\n',
        'Traceback (most recent call last):\n',
        '  File "<stdin>", line 1, in <module>\n',
        'ZeroDivisionError: division by zero\n',
    ])
    entries = _lex(text, [EchoLine(1)])

    traceback_line = [entry for entry in entries
                      if text[entry.start:entry.end].startswith('Traceback')][0]
    assert traceback_line.ttype == Generic.Traceback
    # The marked line is still output, and the traceback keeps its detail.
    file_token = [entry for entry in entries
                  if '"<stdin>"' in text[entry.start:entry.end]]
    assert file_token


def test_marking_a_native_output_line_is_token_identical():
    text = ''.join([
        '>>> from multiprocessing import Pool\n',
        'Process PoolWorker-1:\n',
        'Traceback (most recent call last):\n',
        'AttributeError: boom\n',
    ])
    native = list(PythonConsoleLexer().get_tokens_unprocessed(text))
    # Line 1 is plain Generic.Output in the native token stream.
    offline = list(PythonConsoleLexer(transcript_markers=[EchoLine(1)])
                   .get_tokens_unprocessed(text))
    assert offline == native


def test_get_tokens_unprocessed_reconstructs_text():
    markers = [EchoLine(1), InputCancelled(after_line=2, resume_line=3)]
    lexer = PythonConsoleLexer(transcript_markers=markers)
    tokens = list(lexer.get_tokens_unprocessed(SCENARIO))
    assert all(len(token) == 3 for token in tokens)
    assert ''.join(value for _, _, value in tokens) == SCENARIO


def test_annotate_requires_markers():
    with pytest.raises(ValueError):
        PythonConsoleLexer().annotate_transcript(SCENARIO)


@pytest.mark.parametrize('marker', [
    EchoLine(99),
    InputCancelled(after_line=0, resume_line=99),
])
def test_marker_referencing_unknown_line(marker):
    with pytest.raises(TranscriptMarkerError) as excinfo:
        _lex(SCENARIO, [marker])
    assert excinfo.value.line == 99


def test_cancellation_resume_must_be_a_prompt_line():
    with pytest.raises(TranscriptMarkerError) as excinfo:
        _lex(SCENARIO, [InputCancelled(after_line=0, resume_line=2)])
    assert excinfo.value.line == 2


def test_genuine_prompt_inside_cancellation_window_conflicts():
    text = '>>> a = 1\n>>> b = 2\n>>> c = 3\n'
    with pytest.raises(TranscriptMarkerError) as excinfo:
        _lex(text, [InputCancelled(after_line=0, resume_line=2)])
    assert excinfo.value.line == 1


def test_resume_must_follow_after_line():
    with pytest.raises(TranscriptMarkerError) as excinfo:
        _lex(SCENARIO, [InputCancelled(after_line=3, resume_line=3)])
    assert excinfo.value.line == 3


def test_duplicate_cancellation_rejected():
    with pytest.raises(TranscriptMarkerError) as excinfo:
        _lex(SCENARIO, [
            InputCancelled(after_line=2, resume_line=3),
            InputCancelled(after_line=2, resume_line=3),
        ])
    assert excinfo.value.line == 3


def test_unknown_marker_type_rejected():
    with pytest.raises(TranscriptMarkerError):
        _lex(SCENARIO, [object()])
