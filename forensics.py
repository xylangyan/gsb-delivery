"""Local StatsD receiver model + packet-loss history forensics.

Reuses the repo's real UDP client/pipeline to capture the exact packets a
native client emits, then enumerates every whole-packet loss pattern that is
consistent with the ledger (confirmed receipts, loss budget, recorded
readings) and reports, for each observation point, the correlated gauge
values that are still possible and the packet sequences that can be replayed
verbatim.  A minimax solver computes the cheapest worst-case adaptive query
plan for distinguishing a specified write fact.

Receiver semantics (per problem statement):
  * lines inside one received packet are applied in order;
  * an unsigned gauge value assigns the absolute value;
  * a signed gauge value (+/-) is a delta on the current value;
  * a counter line is a delta;
  * packets are atomic: all their lines share the same received/lost fate;
  * lines emitted by one client call may span packets and are NOT forced to
    be accepted together.
"""

from itertools import combinations

from statsd.client.udp import StatsClient


# ---------------------------------------------------------------- packet capture

class CaptureClient(StatsClient):
    """StatsClient whose socket is replaced by an in-memory recorder."""

    def __init__(self, maxudpsize):
        self._prefix = None
        self._maxudpsize = maxudpsize
        self.sent = []

    def _send(self, data):
        self.sent.append(data)

    def close(self):
        pass


def capture(maxudpsize, script):
    """Run `script(pipe)` inside one UDP pipeline, return the packets sent."""
    client = CaptureClient(maxudpsize)
    with client.pipeline() as pipe:
        script(pipe)
    return client.sent


# ---------------------------------------------------------------- receiver model

def apply_packet(state, packet):
    for line in packet.split('\n'):
        stat, payload = line.split(':', 1)
        value, kind = payload.split('|', 1)
        kind = kind[0]
        if kind == 'g':
            if value[0] in '+-':
                state[stat] = state.get(stat, 0) + int(value)
            else:
                state[stat] = int(value)
        elif kind == 'c':
            state[stat] = state.get(stat, 0) + int(value)
        else:
            raise ValueError('unsupported line: %r' % line)


class History:
    """One whole-packet receipt history: which packets arrived, in order."""

    def __init__(self, packets, init, received):
        self.packets = packets
        self.received = tuple(received)          # 0-based packet indices
        self.lost = tuple(i for i in range(len(packets))
                          if i not in self.received)
        # state[j] = warehouse after every received packet with index <= j
        self.state = {}
        current = dict(init)
        for j in range(len(packets)):
            if j in self.received:
                apply_packet(current, packets[j])
            self.state[j] = dict(current)
        self.closing = self.state[len(packets) - 1]

    def reading(self, point, stat):
        return self.state[point].get(stat)

    def replay(self):
        """Packet numbers (1-based) that can be replayed verbatim."""
        return [i + 1 for i in self.received]

    def __repr__(self):
        return 'History(received=%s, lost=%s)' % (
            [i + 1 for i in self.received], [i + 1 for i in self.lost])


def enumerate_histories(packets, init, max_losses, must_receive=(),
                        observations=()):
    """All whole-packet histories matching the ledger.

    observations: list of (point, stat, value); point is a packet index j
    meaning 'after every received packet up to j is processed, before j+1',
    or None for the closing reading.
    """
    n = len(packets)
    found = []
    for drop in range(0, max_losses + 1):
        for lost in combinations(range(n), drop):
            if any(i in lost for i in must_receive):
                continue
            received = [i for i in range(n) if i not in lost]
            hist = History(packets, init, received)
            ok = True
            for point, stat, value in observations:
                at = n - 1 if point is None else point
                if hist.reading(at, stat) != value:
                    ok = False
                    break
            if ok:
                found.append(hist)
    return found


def correlated_values(histories, point, stats):
    """Still-possible correlated warehouse values at one observation point."""
    return sorted({tuple(h.reading(point, s) for s in stats)
                   for h in histories})


# ---------------------------------------------------------------- query planning

def minimax_plan(histories, queries, fact):
    """Cheapest worst-case adaptive query plan deciding `fact`.

    queries: {name: (cost, reader)} with reader(history) -> reading.
    fact:    history -> fact label; the plan only needs to separate labels.
    Returns (worst_case_cost, plan_tree) or (inf, None) if undecidable.
    """
    cache = {}

    def solve(subset):
        subset = frozenset(subset)
        if subset in cache:
            return cache[subset]
        labels = {fact(h) for h in subset}
        if len(labels) == 1:
            cache[subset] = (0, ('decided', labels.pop()))
            return cache[subset]
        best = (float('inf'), None)
        for name, (cost, reader) in queries.items():
            groups = {}
            for h in subset:
                groups.setdefault(reader(h), []).append(h)
            if len(groups) == 1:
                continue  # query cannot split this subset
            subplans = {outcome: solve(group) for outcome, group in groups.items()}
            if any(plan is None for _, plan in subplans.values()):
                continue
            worst = cost + max(c for c, _ in subplans.values())
            if worst < best[0]:
                best = (worst, (name, {outcome: plan
                                       for outcome, (c, plan)
                                       in subplans.items()}))
        cache[subset] = best
        return best

    return solve(list(histories))


def show_plan(plan, indent=''):
    if plan[0] == 'decided':
        print('%s-> fact: %s' % (indent, plan[1]))
        return
    name, branches = plan
    print('%squery %s:' % (indent, name))
    for outcome in sorted(branches, key=str):
        print('%s  if %r:' % (indent, outcome))
        show_plan(branches[outcome], indent + '    ')


# ---------------------------------------------------------------- scenarios

def scenario1():
    print('=' * 72)
    print('SCENARIO 1  (rx=7, c=0; maxudpsize=14; '
          'gauge(rx,-4), incr(c,2), gauge(rx,0))')
    print('=' * 72)
    packets = capture(14, lambda p: (p.gauge('rx', -4),
                                     p.incr('c', 2),
                                     p.gauge('rx', 0)))
    print('packets sent by the native client:')
    for i, pkt in enumerate(packets, 1):
        print('  P%d: %r' % (i, pkt))
    assert packets == ['rx:0|g', 'rx:-4|g\nc:2|c', 'rx:0|g']

    histories = enumerate_histories(
        packets, init={'rx': 7, 'c': 0},
        max_losses=1, must_receive=(2,),
        observations=[(None, 'rx', 0), (None, 'c', 2)])
    print('\nhistories consistent with the ledger '
          '(last packet confirmed, <=1 lost, closing rx=0 c=2):')
    for h in histories:
        print('  %s  replay packets %s' % (h, h.replay()))

    print('\nobservation point T2 (after P2 processed, before P3):')
    print('  correlated (rx, c) still possible: %s'
          % correlated_values(histories, 1, ('rx', 'c')))

    fact = lambda h: 'P1 received' if 0 in h.received else 'P1 lost'
    queries = {
        'rx@T2': (1, lambda h: h.reading(1, 'rx')),
        'c@T2': (1, lambda h: h.reading(1, 'c')),
    }
    cost, plan = minimax_plan(histories, queries, fact)
    print('\nquery plan deciding "was P1 (rx:0|g) received?" '
          '(worst-case cost %d):' % cost)
    show_plan(plan, '  ')
    print('  note: c@T2 reads 2 in every surviving history, '
          'so re-checking c cannot separate them.')

    print('\nMTU control -- same calls with maxudpsize=20:')
    packets20 = capture(20, lambda p: (p.gauge('rx', -4),
                                       p.incr('c', 2),
                                       p.gauge('rx', 0)))
    print('  packets: %s' % [repr(p) for p in packets20])
    h20 = enumerate_histories(
        packets20, init={'rx': 7, 'c': 0},
        max_losses=1, must_receive=(len(packets20) - 1,),
        observations=[(None, 'rx', 0), (None, 'c', 2)])
    print('  consistent histories: %s' % h20)
    print('  rx after first packet: %s'
          % correlated_values(h20, 0, ('rx',)))
    print('  -> the rx=3 history exists only because the 14-byte MTU '
          'splits rx:0|g from rx:-4|g.')
    return histories


def scenario2():
    print()
    print('=' * 72)
    print('SCENARIO 2  (g1=10, g2=20, k1=0, k2=0; maxudpsize=14;')
    print('  gauge(g1,-3), incr(k1,5), incr(k2,4), gauge(g2,-7), gauge(g1,8))')
    print('=' * 72)
    packets = capture(14, lambda p: (p.gauge('g1', -3),
                                     p.incr('k1', 5),
                                     p.incr('k2', 4),
                                     p.gauge('g2', -7),
                                     p.gauge('g1', 8)))
    print('packets sent by the native client:')
    for i, pkt in enumerate(packets, 1):
        print('  P%d: %r' % (i, pkt))
    assert packets == ['g1:0|g', 'g1:-3|g', 'k1:5|c\nk2:4|c',
                       'g2:0|g', 'g2:-7|g', 'g1:8|g']
    print('  (the two counters share P3; the two negative gauge calls are')
    print('   interleaved around them; each negative call spans two packets)')

    init = {'g1': 10, 'g2': 20, 'k1': 0, 'k2': 0}
    ledger = [(1, 'g1', 7),          # report A: early gauge reading, T2
              (None, 'g1', 8),       # report B: closing readings
              (None, 'k1', 5),
              (None, 'k2', 4)]
    histories = enumerate_histories(
        packets, init, max_losses=2, must_receive=(5,), observations=ledger)
    print('\nledger: P6 confirmed, <=2 packets lost; report A records '
          'g1=7 at T2 (after P2, before P3); closing g1=8, k1=5, k2=4.')
    print('consistent histories (g2 was never recorded):')
    for h in histories:
        print('  %-40s closing g2=%s  replay %s'
              % (h, h.closing['g2'], h.replay()))
    print('  report A (g1=7 at T2) forces P1 lost + P2 received: only then')
    print('  does the -3 delta land on the original 10.  Each history above')
    print('  differs from the others by whole packets only.')

    print('\nobservation points, correlated values still possible:')
    for point, label in ((1, 'T2 (after P2, before P3)'),
                         (3, 'T4 (after P4, before P5)'),
                         (4, 'T5 (after P5, before P6)'),
                         (5, 'closing')):
        print('  %-28s (g1, g2, k1, k2) in %s'
              % (label + ':',
                 correlated_values(histories, point, ('g1', 'g2', 'k1', 'k2'))))

    # The specified write: did the g2:-7|g delta (P5) actually get applied?
    fact = lambda h: ('g2 negative write APPLIED' if 4 in h.received
                      else 'g2 negative write LOST')
    queries = {
        'g2@T5': (5, lambda h: h.reading(4, 'g2')),
        'g2@T4': (2, lambda h: h.reading(3, 'g2')),
        'g1@T5': (1, lambda h: h.reading(4, 'g1')),
    }
    print('\nspecified write: did the g2:-7|g delta (P5) take effect?')
    print('queryable positions: g2@T5 cost 5, g2@T4 cost 2, g1@T5 cost 1')
    cost, plan = minimax_plan(histories, queries, fact)
    print('minimax adaptive plan (worst-case cost %d):' % cost)
    show_plan(plan, '  ')
    print('  (going cheap-first via g2@T4 costs 2+5=7 in the worst case,')
    print('   so the minimax plan queries g2@T5 directly.)')

    restricted = {'g2@T4': queries['g2@T4'], 'g1@T5': queries['g1@T5']}
    cost, plan = minimax_plan(histories, restricted, fact)
    print('\nif the ledger only allows g2@T4 and g1@T5: '
          'the fact is UNDECIDABLE (cost %s).' % cost)
    print('two real receipt histories with identical readings on these '
          'queries (and on both reports):')
    pair = [h for h in histories if h.lost == (0,)] + \
           [h for h in histories if h.lost == (0, 4)]
    for h in pair:
        print('  received %s lost %s -> g2@T4=%s g1@T5=%s closing g2=%s'
              % ([i + 1 for i in h.received], [i + 1 for i in h.lost],
                 h.reading(3, 'g2'), h.reading(4, 'g1'), h.closing['g2']))

    print('\nMTU control -- same calls with maxudpsize=20:')
    packets20 = capture(20, lambda p: (p.gauge('g1', -3),
                                       p.incr('k1', 5),
                                       p.incr('k2', 4),
                                       p.gauge('g2', -7),
                                       p.gauge('g1', 8)))
    print('  packets: %s' % [repr(p) for p in packets20])
    h20 = enumerate_histories(
        packets20, init, max_losses=2,
        must_receive=(len(packets20) - 1,),
        observations=[(0, 'g1', 7)] + ledger[1:])
    print('  histories matching report A (g1=7 after packet 1): %s' % h20)
    print('  g1 after packet 1 can only be %s, never 7:'
          % correlated_values(
              enumerate_histories(packets20, init, max_losses=2,
                                  must_receive=(len(packets20) - 1,)),
              0, ('g1',)))
    print('  -> the g1=7 report is only explainable because the 14-byte')
    print('     MTU splits g1:0|g from g1:-3|g; the counters still share')
    print('     one packet under both MTUs.')
    return histories


if __name__ == '__main__':
    scenario1()
    scenario2()
