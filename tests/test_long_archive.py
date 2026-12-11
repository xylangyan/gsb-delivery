import copy
import pickle
import traceback
import tracemalloc

import pytest

from tblib import Inbox
from tblib import Traceback
from tblib import TracebackCycleError
from tblib import TracebackParseError

DEPTH = 20_000
BATCH_SIZE = 128


def make_chain(n, *, shared_list=None, shuffled=False):
    node = None
    for index in range(n - 1, -1, -1):
        f_locals = {'i': index}
        if index == 0 and shared_list is not None:
            f_locals['shared_list'] = shared_list

        code = {
            'co_filename': f'/archive/frame_{index}.py',
            'co_name': f'func_{index}',
        }
        frame = {
            'f_globals': {'__name__': 'archive', '__file__': '/archive/tail.py'},
            'f_locals': f_locals,
            'f_code': code,
            'f_lineno': 5000 + index,
        }
        node = {
            'tb_frame': frame,
            'tb_lineno': 5000 + index,
            'tb_next': node,
        }

        if shuffled:
            # Emit the same data with a non-canonical field order at every level.
            code = {
                'co_name': f'func_{index}',
                'co_filename': f'/archive/frame_{index}.py',
            }
            frame = {
                'f_lineno': 5000 + index,
                'f_code': code,
                'f_locals': f_locals,
                'f_globals': {'__name__': 'archive', '__file__': '/archive/tail.py'},
            }
            node = {
                'tb_next': node['tb_next'],
                'tb_lineno': 5000 + index,
                'tb_frame': frame,
            }
    return node


def make_header(index, tail):
    return {
        'tb_frame': {
            'f_globals': {'__name__': f'ticket_{index}', '__file__': f'/inbox/header_{index}.py'},
            'f_locals': {'ticket_id': index},
            'f_code': {
                'co_filename': f'/inbox/header_{index}.py',
                'co_name': f'header_{index}',
            },
            'f_lineno': 100 + index,
        },
        'tb_lineno': 100 + index,
        'tb_next': tail,
    }


def iter_dict_chain(node):
    while node is not None:
        yield node
        node = node['tb_next']


def iter_traceback_chain(tb):
    while tb is not None:
        yield tb
        tb = tb.tb_next


def test_deep_dictionary_roundtrip_preserves_order_and_lines():
    tail = make_chain(DEPTH)
    root = make_header(0, tail)

    tb = Traceback.from_dict(root)
    frames = list(iter_traceback_chain(tb))
    assert len(frames) == DEPTH + 1
    assert frames[0].tb_frame.f_code.co_filename == '/inbox/header_0.py'
    assert frames[0].tb_lineno == 100
    assert frames[0].tb_frame.f_code.co_name == 'header_0'

    middle = frames[DEPTH // 2 + 1].tb_frame
    assert middle.f_code.co_filename == f'/archive/frame_{DEPTH // 2}.py'
    assert middle.f_code.co_name == f'func_{DEPTH // 2}'
    assert middle.f_lineno == 5000 + DEPTH // 2
    assert frames[DEPTH // 2 + 1].tb_lineno == 5000 + DEPTH // 2

    exported = tb.as_dict()
    exported_nodes = list(iter_dict_chain(exported))
    source_nodes = list(iter_dict_chain(root))
    assert len(exported_nodes) == len(source_nodes) == DEPTH + 1

    for exported_node, source_node in zip(exported_nodes, source_nodes):
        assert exported_node['tb_lineno'] == source_node['tb_lineno']
        exported_frame = exported_node['tb_frame']
        source_frame = source_node['tb_frame']
        assert exported_frame['f_lineno'] == source_frame['f_lineno']
        assert exported_frame['f_code']['co_filename'] == source_frame['f_code']['co_filename']
        assert exported_frame['f_code']['co_name'] == source_frame['f_code']['co_name']
        assert list(exported_node) == list(source_node)
        assert list(exported_frame) == list(source_frame)
        assert list(exported_frame['f_code']) == list(source_frame['f_code'])

    native = tb.as_traceback()
    file_lines = [line for line in traceback.format_tb(native) if line.startswith('  File')]
    assert len(file_lines) == DEPTH + 1
    assert file_lines[0].strip() == ('File "/inbox/header_0.py", line 100, in header_0')
    middle_line = file_lines[DEPTH // 2 + 1].strip()
    assert middle_line == (f'File "/archive/frame_{DEPTH // 2}.py", line {5000 + DEPTH // 2}, in func_{DEPTH // 2}')
    assert file_lines[-1].strip() == (f'File "/archive/frame_{DEPTH - 1}.py", line {5000 + DEPTH - 1}, in func_{DEPTH - 1}')


@pytest.mark.parametrize('protocol', [pickle.HIGHEST_PROTOCOL, 2])
def test_deep_traceback_pickle_roundtrip(protocol):
    root = make_header(3, make_chain(DEPTH))
    tb = Traceback.from_dict(root)

    restored = pickle.loads(pickle.dumps(tb, protocol=protocol))
    frames = list(iter_traceback_chain(restored))
    assert len(frames) == DEPTH + 1
    middle = frames[DEPTH // 2 + 1]
    assert middle.tb_frame.f_code.co_name == f'func_{DEPTH // 2}'
    assert middle.tb_lineno == 5000 + DEPTH // 2
    assert restored.as_dict()['tb_frame']['f_code']['co_name'] == 'header_3'


def test_missing_f_locals_and_explicit_null_keep_legacy_behaviour():
    def ticket(f_locals_present, f_locals_value):
        frame = {
            'f_globals': {'__name__': 'module', '__file__': '/module.py'},
            'f_code': {'co_filename': '/module.py', 'co_name': 'function'},
            'f_lineno': 7,
        }
        if f_locals_present:
            frame['f_locals'] = f_locals_value
        return {'tb_frame': frame, 'tb_lineno': 7, 'tb_next': None}

    missing = Traceback.from_dict(ticket(False, None))
    assert missing.tb_frame.f_locals == {}
    assert missing.as_dict()['tb_frame']['f_locals'] == {}

    with pytest.raises(TypeError, match='NoneType'):
        Traceback.from_dict(ticket(True, None))

    deep_with_null = make_chain(50)
    nodes = list(iter_dict_chain(deep_with_null))
    nodes[25]['tb_frame']['f_locals'] = None
    with pytest.raises(TypeError, match='NoneType'):
        Traceback.from_dict(make_header(1, deep_with_null))


def test_shuffled_archive_field_order_is_preserved():
    root = make_chain(20, shuffled=True)
    exported = Traceback.from_dict(root).as_dict()
    assert list(exported) == list(root)
    assert list(exported['tb_frame']) == list(root['tb_frame'])
    assert list(exported['tb_frame']['f_code']) == list(root['tb_frame']['f_code'])


def test_cyclic_tail_is_reported_and_other_tickets_continue():
    cyclic_tail = make_chain(20)
    nodes = list(iter_dict_chain(cyclic_tail))
    nodes[10]['tb_next'] = cyclic_tail

    cyclic_root = make_header(1, cyclic_tail)
    with pytest.raises(TracebackCycleError):
        Traceback.from_dict(cyclic_root)
    assert issubclass(TracebackCycleError, TracebackParseError)

    good_first = make_header(10, make_chain(20))
    good_second = make_header(11, make_chain(20))
    inbox = Inbox.open([good_first, cyclic_root, good_second])
    reports = inbox.inspect_all()

    assert reports[0].ok
    assert reports[0].length == 21
    assert not reports[1].ok
    assert isinstance(reports[1].error, TracebackCycleError)
    assert reports[2].ok
    assert reports[2].first.co_name == 'header_11'

    statuses = [status for status, _ in inbox.process(lambda ticket: ticket.chain_length())]
    assert statuses == ['ok', 'error', 'ok']


def test_shared_tail_ab_and_independent_c_shallow_semantics():
    shared_list = [10, 20, 30]
    shared_tail = make_chain(40, shared_list=shared_list)
    input_a = make_header(101, shared_tail)
    input_b = make_header(202, shared_tail)
    input_c = copy.deepcopy(make_header(303, make_chain(40, shared_list=[10, 20, 30])))

    ticket_a = Traceback.from_dict(input_a)
    ticket_b = Traceback.from_dict(input_b)
    ticket_c = Traceback.from_dict(input_c)

    export_a = ticket_a.as_dict()
    tail_locals_a = export_a['tb_next']['tb_frame']['f_locals']
    assert tail_locals_a['shared_list'] is shared_list

    # Adding a new top-level local to A's export aliases A's shallow locals mapping and
    # therefore shows up on A's next export, but never on B, C or the raw input.
    tail_locals_a['new_top_level_local'] = {'value': 1}
    assert ticket_a.as_dict()['tb_next']['tb_frame']['f_locals']['new_top_level_local'] == {'value': 1}
    assert 'new_top_level_local' not in ticket_b.as_dict()['tb_next']['tb_frame']['f_locals']
    assert 'new_top_level_local' not in ticket_c.as_dict()['tb_next']['tb_frame']['f_locals']
    assert 'new_top_level_local' not in shared_tail['tb_frame']['f_locals']

    # The nested list was genuinely shared through the shallow convention.
    shared_list.append(40)
    assert ticket_b.as_dict()['tb_next']['tb_frame']['f_locals']['shared_list'] == [
        10,
        20,
        30,
        40,
    ]
    assert shared_tail['tb_frame']['f_locals']['shared_list'] == [10, 20, 30, 40]
    assert ticket_c.as_dict()['tb_next']['tb_frame']['f_locals']['shared_list'] == [
        10,
        20,
        30,
    ]


def test_batch_of_128_shared_tail_keeps_memory_small():
    tail = make_chain(DEPTH)
    roots = [make_header(index, tail) for index in range(BATCH_SIZE)]

    tracemalloc.start()
    try:
        inbox = Inbox.open(roots)
        # Duty check: the first (distinct header) frame of every ticket plus one
        # middle frame of the shared 20,000-frame tail.
        first_summaries = [ticket.first_summary() for ticket in inbox]
        middle = inbox[0].summary_at(DEPTH // 2 + 1)
        _, peak = tracemalloc.get_traced_memory()
    finally:
        tracemalloc.stop()

    assert len(inbox) == BATCH_SIZE
    assert all(summary.co_name == f'header_{index}' for index, summary in enumerate(first_summaries))
    assert middle.co_name == f'func_{DEPTH // 2}'
    assert middle.tb_lineno == 5000 + DEPTH // 2
    # Opening and spot-checking 128 tickets must not resident 128 full tails: the
    # post-fixture Python allocation peak stays well under the 16 MiB budget.
    assert peak < 16 * 1024 * 1024, f'batch inspection peak was {peak / 1024 / 1024:.1f} MiB'


def test_batch_ticket_exports_complete_frames_on_demand():
    tail = make_chain(DEPTH)
    inbox = Inbox.from_headers_and_tail(
        [make_header(0, tail), make_header(1, tail)],
        tail,
    )
    first, second = list(inbox)

    dictionary = first.as_dict()
    assert len(list(iter_dict_chain(dictionary))) == DEPTH + 1
    native = first.as_traceback()
    assert len([line for line in traceback.format_tb(native) if line.startswith('  File')]) == DEPTH + 1

    second_dict = second.as_dict()
    assert len(list(iter_dict_chain(second_dict))) == DEPTH + 1
    assert second_dict['tb_frame']['f_code']['co_name'] == 'header_1'
