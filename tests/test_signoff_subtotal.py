# -*- coding: utf-8 -*-
"""
Regression test for the sign-off subtotal staleness scenario
(GSB1109-PERSONAL-62379).

A station's test session may be backed by several valid proofs, and a proof
may cover several sessions / regions with overlapping usage scopes.  The
grouped count, mean reading and the list of real session identities must all
be derived from the same current basis after proofs are withdrawn and new
independent sessions are approved.
"""
import pytest

from pyDatalog import pyDatalog


PROGRAM = r"""
+ sess('a', 0, 'A')
+ sess('b', 4, 'A')
+ sess('c', 4, 'B')
+ proof('jia', 'a')
+ proof('yi', 'a')
+ proof('yi', 'b')
+ proof('bing', 'c')
+ station_region('A', 'R1')
+ station_region('B', 'R2')
+ scope('jia', 'R1')
+ scope('yi', 'R1')
+ scope('yi', 'R2')
+ scope('bing', 'R2')

(valid_session(Sid, Val, St)) <= sess(Sid, Val, St) & proof(Pid, Sid)

(station_count[St] == len_(Sid)) <= valid_session(Sid, Val, St)
(station_mean[St] == mean_(Val, for_each=Sid)) <= valid_session(Sid, Val, St)
(station_members[St] == tuple_(Sid, order_by=Sid)) <= valid_session(Sid, Val, St)

(overall_count[None] == len_(Sid)) <= valid_session(Sid, Val, St)
(overall_mean[None] == mean_(Val, for_each=Sid)) <= valid_session(Sid, Val, St)
(overall_members[None] == tuple_(Sid, order_by=Sid)) <= valid_session(Sid, Val, St)

(region_session(G, Sid, Val, St)) <= station_region(St, G) & valid_session(Sid, Val, St) \
                                    & proof(Pid, Sid) & scope(Pid, G)
(region_count[G] == len_(Sid)) <= region_session(G, Sid, Val, St)
(region_mean[G] == mean_(Val, for_each=Sid)) <= region_session(G, Sid, Val, St)
(region_members[G] == tuple_(Sid, order_by=Sid)) <= region_session(G, Sid, Val, St)
"""


def ask(code):
    answer = pyDatalog.ask(code)
    return None if answer is None else list(answer.answers)


def basis():
    return {
        'count': dict(ask("station_count[St] == C")),
        'mean': dict(ask("station_mean[St] == M")),
        'members': {station: tuple(members)
                    for station, members in ask("station_members[St] == M")},
        'overall_count': ask("overall_count[None] == C"),
        'overall_mean': ask("overall_mean[None] == M"),
        'overall_members': ask("overall_members[None] == M"),
        'region_count': dict(ask("region_count[G] == C")),
        'region_mean': dict(ask("region_mean[G] == M")),
        'region_members': {region: tuple(members)
                           for region, members in ask("region_members[G] == M")},
    }


@pytest.fixture(autouse=True)
def reset_logic():
    pyDatalog.clear()
    pyDatalog.load(PROGRAM)
    yield
    pyDatalog.clear()


def test_initial_basis_dedups_proofs_and_keeps_identities():
    state = basis()

    assert state['count'] == {'A': 2, 'B': 1}
    assert state['members']['A'] == ('a', 'b')
    assert state['members']['B'] == ('c',)
    assert state['mean']['A'] == pytest.approx(2.0)
    assert state['mean']['B'] == pytest.approx(4.0)

    # a=0, b=4, c=4 -> overall mean over the three distinct sessions is 8/3
    assert state['overall_count'] == [(3,)]
    assert state['overall_mean'][0][0] == pytest.approx(8.0 / 3.0, abs=1e-6)
    assert state['overall_members'] == [(('a', 'b', 'c'),)]

    # overlapping scopes: yi covers both regions; A only belongs to R1
    assert state['region_count'] == {'R1': 2, 'R2': 1}
    assert state['region_members']['R1'] == ('a', 'b')
    assert state['region_members']['R2'] == ('c',)
    assert state['region_mean']['R1'] == pytest.approx(2.0)
    assert state['region_mean']['R2'] == pytest.approx(4.0)

    # per-station query uses the exact same basis as the full query
    assert ask("station_count['A'] == C") == [(2,)]
    assert ask("station_mean['A'] == M")[0][0] == pytest.approx(2.0)
    assert ask("station_members['A'] == M") == [(('a', 'b'),)]
    assert ask("region_members['R1'] == M") == [(('a', 'b'),)]


def test_withdrawing_one_proof_keeps_session_valid():
    pyDatalog.retract_fact('proof', 'jia', 'a')

    for _ in range(5):
        state = basis()
        assert state['count']['A'] == 2
        assert state['mean']['A'] == pytest.approx(2.0)
        assert state['members']['A'] == ('a', 'b')
        assert ask("station_members['A'] == M") == [(('a', 'b'),)]
        assert state['region_members']['R1'] == ('a', 'b')
        assert state['region_count']['R1'] == 2


def test_full_withdrawal_and_independent_replacement():
    pyDatalog.retract_fact('proof', 'jia', 'a')
    pyDatalog.retract_fact('proof', 'yi', 'a')

    # the independent session d with reading 0 is genuinely approved
    pyDatalog.assert_fact('sess', 'd', 0, 'A')
    pyDatalog.assert_fact('proof', 'ding', 'd')
    pyDatalog.assert_fact('scope', 'ding', 'R1')

    for _ in range(5):
        state = basis()
        # numeric aggregate for A is unchanged (two sessions, mean 2) ...
        assert state['count']['A'] == 2
        assert state['mean']['A'] == pytest.approx(2.0)
        # ... but the evidenced identities are now b and d, never a
        assert state['members']['A'] == ('b', 'd')
        assert ask("station_members['A'] == M") == [(('b', 'd'),)]
        assert state['overall_members'] == [(('b', 'c', 'd'),)]
        # readings 4 (b), 4 (c), 0 (d): duplicate metric 4 stays two identities
        assert state['overall_mean'][0][0] == pytest.approx(8.0 / 3.0, abs=1e-6)
        assert state['region_members']['R1'] == ('b', 'd')
        assert state['region_members']['R2'] == ('c',)
        assert state['region_mean']['R1'] == pytest.approx(2.0)


def test_partial_region_resign_keeps_other_side_complete():
    pyDatalog.retract_fact('proof', 'jia', 'a')
    pyDatalog.retract_fact('proof', 'yi', 'a')
    pyDatalog.assert_fact('sess', 'd', 0, 'A')
    pyDatalog.assert_fact('proof', 'ding', 'd')
    pyDatalog.assert_fact('scope', 'ding', 'R1')

    # only one side of the R1 re-sign is completed: yi's R1 issuance removed
    pyDatalog.retract_fact('scope', 'yi', 'R1')
    for _ in range(5):
        state = basis()
        # d is the only R1 session still covered; the R2 issuance (yi/bing) intact
        assert state['region_members']['R1'] == ('d',)
        assert state['region_count']['R1'] == 1
        assert state['region_mean']['R1'] == pytest.approx(0.0)
        assert state['region_members']['R2'] == ('c',)
        # station basis is unaffected by the region-scope correction
        assert state['members']['A'] == ('b', 'd')

    # completing the re-sign restores the full R1 basis
    pyDatalog.assert_fact('scope', 'yi', 'R1')
    for _ in range(5):
        state = basis()
        assert state['region_members']['R1'] == ('b', 'd')
        assert state['region_count']['R1'] == 2


def test_local_correction_is_constant_in_station_count():
    n_stations = 200
    for index in range(n_stations):
        station = 'ST%04d' % index
        session = 's%04d' % index
        proof = 'p%04d' % index
        pyDatalog.assert_fact('sess', session, index % 7, station)
        pyDatalog.assert_fact('proof', proof, session)
        pyDatalog.assert_fact('station_region', station, 'R9')
        pyDatalog.assert_fact('scope', proof, 'R9')

    target = 'ST0123'
    assert ask("station_count['%s'] == C" % target) == [(1,)]
    pyDatalog.retract_fact('proof', 'p0123', 's0123')

    for _ in range(3):
        assert ask("station_count['%s'] == C" % target) is None
        assert ask("station_members['%s'] == M" % target) is None
        assert ask("station_count['ST0124'] == C") == [(1,)]
        assert ask("station_members['ST0124'] == M") == [(('s0124',),)]

    full = dict(ask("station_count[St] == C"))
    assert target not in full
    assert len(full) == n_stations - 1 + 2  # new stations minus one + A and B
