# -*- coding: utf-8 -*-
"""
Acceptance tests for the optional two-stage claim priority queue
(``ReplTwoStagePriorityQueue``).

The narrated scenario is verified through the *real* PySyncObj entries:

* replication apply: commands are encoded exactly like the ``@replicated``
  wrapper (type byte + pickle of ``(funcID, args)``), dispatched through the
  real ``SyncObj._methodToID`` registry and applied by the real
  ``SyncObj._SyncObj__doApplyCommand`` entry -- the same function the raft
  apply loop calls after committing a log entry;
* snapshot: a real log-compaction full dump is produced by
  ``SyncObj._SyncObj__tryLogCompaction`` with a real ``fullDumpFile``
  (gzip + pickle via ``Serializer``, ``useFork=False`` for determinism);
* recovery: a brand-new ``SyncObj`` + queue consumer over the same dump
  file runs the real ``SyncObj._SyncObj__loadDumpFile`` entry (the same
  startup recovery path used from ``_onTick``).

A stub transport is injected so the harness needs no loopback socket; the
queue logic, command encoding, method dispatch, snapshot format and restore
code are all the production ones. The legacy ``ReplPriorityQueue``
(two-stage claim not enabled) is checked separately.
"""

import os
import struct
import threading
import time
import queue as queue_mod

import pysyncobj.pickle as pickle
from pysyncobj import SyncObj, SyncObjConf, _COMMAND_TYPE
from pysyncobj.batteries import (
    ReplPriorityQueue,
    ReplTwoStagePriorityQueue,
    ReplReceiptPriorityQueue,
)

_BCHR = lambda value: struct.pack('B', value)  # noqa: E731


class _StubTransport(object):
    """Transport stand-in: SyncObj construction only registers callbacks
    and checks ``ready``; this harness never ticks the network layer."""

    def __init__(self, *args, **kwargs):
        self.ready = True

    def tryGetReady(self):
        return None

    def destroy(self):
        return None

    def __getattr__(self, name):
        def _noop(*args, **kwargs):
            return None
        return _noop


def makeConf(dumpFile=None):
    conf = SyncObjConf(
        autoTick=False,
        appendEntriesUseBatch=True,
        appendEntriesPeriod=0.05,
        pollerType='select',
        raftMinTimeout=0.2,
        raftMaxTimeout=0.5,
        useFork=False,
        logCompactionMinEntries=2,
        logCompactionMinTime=0.01,
    )
    if dumpFile is not None:
        conf.fullDumpFile = dumpFile
    return conf


def startHarness(queue, dumpFile=None, address='stub-node:1'):
    return SyncObj(
        address, [], makeConf(dumpFile),
        consumers=[queue], transport=_StubTransport(),
    )


def applyCommand(node, queue, methodName, *args):
    """Apply one replicated consumer command through the real apply entry."""
    funcName = node._getFuncName((id(queue), methodName))
    funcID = node._methodToID[(id(queue), funcName)]
    rawCommand = _BCHR(_COMMAND_TYPE.REGULAR) + pickle.dumps((funcID, args))

    logIndex = node._SyncObj__getCurrentLogIndex() + 1
    term = node._SyncObj__raftCurrentTerm
    node._SyncObj__raftLog.add(rawCommand, logIndex, term)

    result = node._SyncObj__doApplyCommand(rawCommand)
    node._SyncObj__raftLastApplied = logIndex
    return result


def saveSnapshot(node):
    """Run the real compaction/dump path: first call serializes (synchronous
    with useFork=False), second call observes success and trims the log."""
    node._forceLogCompaction()
    node._SyncObj__tryLogCompaction()
    node._SyncObj__tryLogCompaction()
    assert node._getRaftLogSize() == 2


def restoreHarness(dumpFile, maxsize=2, address='stub-restore:1'):
    queue = ReplTwoStagePriorityQueue(maxsize=maxsize)
    node = SyncObj(
        address, [], makeConf(dumpFile),
        consumers=[queue], transport=_StubTransport(),
    )
    node._SyncObj__loadDumpFile(False)
    return queue, node


def callSyncThroughReplicatedWrapper(node, method, *args):
    """Invoke a decorated consumer method with ``sync=True`` exactly as a
    real client would, while pumping the stub node's real command queue,
    commit index and apply loop from this thread (no network)."""
    if node._SyncObj__raftLeader is None:
        # Real single-node leadership transition (sets raftLeader/state and
        # appends the leader no-op); the stub transport absorbs sends.
        node._SyncObj__onBecomeLeader()

    outcome = queue_mod.Queue()

    def worker():
        try:
            outcome.put(('ok', method(*args, sync=True, timeout=10.0)))
        except BaseException as exc:  # noqa: BLE001 - reported to the test
            outcome.put(('err', exc))

    workerThread = threading.Thread(target=worker)
    workerThread.daemon = True
    workerThread.start()

    deadline = time.time() + 15.0
    while time.time() < deadline:
        node._checkCommandsToApply()
        currentIndex = node._SyncObj__getCurrentLogIndex()
        node._SyncObj__raftCommitIndex = currentIndex
        node._SyncObj__raftLog.setRaftCommitIndex(currentIndex)
        node._SyncObj__applyLogEntries()
        try:
            kind, value = outcome.get_nowait()
        except queue_mod.Empty:
            time.sleep(0.01)
            continue
        workerThread.join(timeout=5.0)
        if kind == 'err':
            raise value
        return value
    workerThread.join(timeout=5.0)
    raise AssertionError('sync replicated call did not complete')


# ---------------------------------------------------------------------------
# Direct consumer-apply checks (the raw _doApply path used by the decorator).
# ---------------------------------------------------------------------------

def test_direct_apply_ordering_two_stage_and_idempotency():
    q = ReplTwoStagePriorityQueue(maxsize=2)

    p = q.enqueue('甲', 1, 0, 'P', _doApply=True)
    qb = q.enqueue('乙', 1, 0, 'Q', _doApply=True)
    assert p['code'] == 'ACCEPTED' and qb['code'] == 'ACCEPTED'
    assert [item['item'] for item in q.queuedOrder()] == ['P', 'Q']

    first = q.claim('甲', 2, _doApply=True)
    assert first['code'] == 'CLAIMED'
    assert first['ticket'] == 't1' and first['item'] == 'P'
    # Claimed item still occupies capacity.
    assert q.occupied() == 2 and q.claimedCount() == 1 and q.qsize() == 1

    # Same unsettled order re-sent replays the original voucher.
    again = q.claim('甲', 2, _doApply=True)
    assert again['code'] == 'CLAIMED' and again['ticket'] == 't1'

    # Same order number with a different action is a conflict.
    conflict = q.sign('甲', 2, 't1', _doApply=True)
    assert conflict['code'] == ReplTwoStagePriorityQueue.CODE_ORDER_CONFLICT
    assert conflict['originalAction'] == 'claim'
    assert q.occupied() == 2  # conflict changed nothing

    # Alias entries route to the same replicated state machine.
    qa = ReplTwoStagePriorityQueue()
    aliasEnq = qa.put('丙', 1, 5, 'R', _doApply=True)
    assert aliasEnq['code'] == 'ACCEPTED'
    aliasClaim = qa.pickup('丙', 2, _doApply=True)
    assert aliasClaim['code'] == 'CLAIMED' and aliasClaim['ticket'] == 't1'
    aliasSign = qa.signOff('丙', 3, 't1', _doApply=True)
    assert aliasSign['code'] == 'SIGNED'
    assert qa.occupied() == 0
    assert qa.reportReceipts('丙', [1], _doApply=True)['reclaimed'] == [1]


def test_gap_free_receipt_prefix_and_customer_isolation_direct():
    q = ReplReceiptPriorityQueue()  # descriptive class alias

    q.enqueue('甲', 1, 0, 'J1', _doApply=True)
    q.enqueue('甲', 2, 0, 'J2', _doApply=True)
    q.enqueue('甲', 3, 0, 'J3', _doApply=True)
    q.enqueue('乙', 1, 0, 'Y1', _doApply=True)
    q.enqueue('乙', 2, 0, 'Y2', _doApply=True)
    q.enqueue('乙', 3, 0, 'Y3', _doApply=True)

    confirmed = q.confirmReceipts('甲', [1, 3], _doApply=True)
    assert confirmed['prefix'] == 1
    assert confirmed['reclaimed'] == [1]
    assert q.readReceiptBody('甲', 1) is None
    assert q.readReceiptBody('甲', 2)['item'] == 'J2'
    third = q.readReceiptBody('甲', 3)
    assert third is not None and third['item'] == 'J3' and third['receiptNo'] == 3

    # 乙 reporting its own number 3 (gap at 1-2) reclaims nothing and
    # must not touch 甲's receipts.
    yi = q.ackReceipts('乙', [3], _doApply=True)
    assert yi['reclaimed'] == []
    assert q.readReceiptBody('甲', 3)['item'] == 'J3'
    assert q.readReceiptBody('乙', 3)['item'] == 'Y3'

    # After reclaim, the order key still blocks re-execution: replay of
    # 甲-1 (body reclaimed) only reports settled; 甲-2/甲-3 bodies are
    # behind the gap and their replays return the original results.
    replay1 = q.enqueue('甲', 1, 0, 'J1', _doApply=True)
    assert replay1['code'] == 'ALREADY_SETTLED'
    assert replay1['receiptNo'] == 1
    replay2 = q.enqueue('甲', 2, 0, 'J2', _doApply=True)
    assert replay2['code'] == 'ACCEPTED' and replay2['item'] == 'J2'
    replay3 = q.enqueue('甲', 3, 0, 'J3', _doApply=True)
    assert replay3['code'] == 'ACCEPTED' and replay3['item'] == 'J3'


def test_rejected_enqueue_never_succeeds_on_resend_direct():
    q = ReplTwoStagePriorityQueue(maxsize=1)
    assert q.enqueue('甲', 1, 1, 'A', _doApply=True)['code'] == 'ACCEPTED'
    rejected = q.enqueue('乙', 1, 1, 'B', _doApply=True)
    assert rejected['code'] == 'QUEUE_FULL'
    assert q.full()

    claimed = q.claim('甲', 2, _doApply=True)
    signed = q.sign('甲', 3, claimed['ticket'], _doApply=True)
    assert signed['code'] == 'SIGNED'
    assert q.occupied() == 0 and not q.full()

    # Re-sending the previously rejected order after capacity freed still
    # returns the original rejection and does not place the item.
    replay = q.enqueue('乙', 1, 1, 'B', _doApply=True)
    assert replay['code'] == 'QUEUE_FULL'
    assert q.qsize() == 0 and q.occupied() == 0

    # A brand-new order can use the freed slot.
    accepted = q.enqueue('丙', 1, 1, 'C', _doApply=True)
    assert accepted['code'] == 'ACCEPTED'
    assert q.peek()['item'] == 'C'


def test_invalidate_keeps_original_acceptance_order_and_ticket_generation():
    q = ReplTwoStagePriorityQueue()
    q.enqueue('甲', 1, 0, 'P', _doApply=True)   # acceptSeq 1
    q.enqueue('乙', 1, 0, 'Q', _doApply=True)   # acceptSeq 2

    t1 = q.claim('甲', 2, _doApply=True)
    assert t1['ticket'] == 't1' and t1['item'] == 'P'

    invalidated = q.invalidate('值班员', 'INV-1', 't1', _doApply=True)
    assert invalidated['code'] == 'INVALIDATED'
    assert invalidated['acceptSeq'] == 1
    assert [item['item'] for item in q.queuedOrder()] == ['P', 'Q']

    t2 = q.claim('乙', 2, _doApply=True)
    assert t2['ticket'] == 't2' and t2['item'] == 'P'
    assert t2['ticket'] != t1['ticket']

    # Old voucher late sign with a fresh request number is rejected and
    # cannot affect t2.
    late = q.sign('甲', 9, 't1', _doApply=True)
    assert late['code'] == 'STALE_TICKET'
    assert q.ticketInfo('t2')['status'] == 'active'
    assert q.occupied() == 2

    # Signing the new voucher releases the slot once.
    done = q.sign('乙', 3, 't2', _doApply=True)
    assert done['code'] == 'SIGNED'
    assert q.occupied() == 1
    assert q.peek()['item'] == 'Q'


# ---------------------------------------------------------------------------
# End-to-end scenario through the real apply / snapshot / recovery entries.
# ---------------------------------------------------------------------------

def test_narrated_scenario_real_apply_snapshot_recovery(tmp_path):
    dumpFile = str(tmp_path / 'dispatch-snapshot.dump')

    q = ReplTwoStagePriorityQueue(maxsize=2)
    node = startHarness(q, dumpFile)

    # 容量 2：甲 1 与乙 1 依次以同优先入件 P、Q。
    rP = applyCommand(node, q, 'enqueue', '甲', 1, 0, 'P')
    rQ = applyCommand(node, q, 'enqueue', '乙', 1, 0, 'Q')
    assert rP['code'] == 'ACCEPTED' and rQ['code'] == 'ACCEPTED'
    assert [item['item'] for item in q.queuedOrder()] == ['P', 'Q']
    assert q.capacityInfo() == {
        'maxsize': 2, 'used': 2, 'queued': 2, 'claimed': 0, 'free': 0,
    }

    # 甲 2 领取，实际先拿到 P 的凭条 t1。
    t1 = applyCommand(node, q, 'claim', '甲', 2)
    assert t1['code'] == 'CLAIMED'
    assert t1['ticket'] == 't1' and t1['item'] == 'P'
    # 领件成功先给有效凭条，原件仍占一个容量。
    assert q.capacityUsed() == 2
    assert q.claimedCount() == 1 and q.queuedCount() == 1
    assert q.ticketInfo('t1')['status'] == 'active'
    assert q.peek()['item'] == 'Q'  # Q 仍在队列

    # 续班证：确认甲 1、甲 2 已持久保存的回条（收条号 1、2）。
    cert = applyCommand(node, q, 'confirmReceipts', '甲', [1, 2])
    assert cert['code'] == 'RECEIPTS_CONFIRMED'
    assert cert['reclaimed'] == [1, 2]
    assert q.readReceiptBody('甲', 1) is None
    assert q.readReceiptBody('甲', 2) is None
    # 回收领取回条不等于凭条已签收/失效：t1 仍有效，P 仍占位。
    assert q.ticketInfo('t1')['status'] == 'active'
    assert q.capacityUsed() == 2

    # 第一次保存（真实快照）后恢复（真实 dump 恢复入口）。
    saveSnapshot(node)
    assert os.path.isfile(dumpFile) and os.path.getsize(dumpFile) > 0

    q2, node2 = restoreHarness(dumpFile, maxsize=2, address='stub-restore-a:1')
    assert q2.getOrderResult('甲', 2) is not None  # 状态确已恢复

    # 快照恢复后重发甲 2：只报已结清，不重新领取、不发新凭条。
    replayJia2 = applyCommand(node2, q2, 'claim', '甲', 2)
    assert replayJia2['code'] == ReplTwoStagePriorityQueue.CODE_ALREADY_SETTLED
    assert replayJia2['settled'] is True
    assert replayJia2['receiptNo'] == 2
    assert 'ticket' not in replayJia2
    assert q2.ticketInfo('t1')['status'] == 'active'
    # P 仍占位，Q 仍可领。
    assert q2.capacityUsed() == 2
    assert [item['item'] for item in q2.queuedOrder()] == ['Q']
    assert q2.peek()['item'] == 'Q'

    # 应用 t1 的已批准失效命令；先后以已应用复制命令为准（无机器时间）。
    invalid = applyCommand(node2, q2, 'invalidate', '值班员', 'INV-1', 't1')
    assert invalid['code'] == 'INVALIDATED'
    assert invalid['ticket'] == 't1'
    assert invalid['acceptSeq'] == 1  # 保住首次接受顺序
    assert [item['item'] for item in q2.queuedOrder()] == ['P', 'Q']

    # 乙首次请求领件拿到 P 的新凭条 t2，不会越过 P 先发 Q。
    t2 = applyCommand(node2, q2, 'claim', '乙', 2)
    assert t2['code'] == 'CLAIMED'
    assert t2['item'] == 'P'
    assert t2['ticket'] == 't2'
    assert t2['ticket'] != t1['ticket']
    assert q2.ticketInfo('t1')['status'] == 'invalidated'
    assert q2.ticketInfo('t2')['status'] == 'active'
    assert q2.peek()['item'] == 'Q'
    assert q2.capacityUsed() == 2

    # 甲随后拿旧 t1 签收，即使请求单号是新的（甲 3）也必须拒；
    # 旧凭条迟到签收不能影响后来发出的 t2。
    lateSign = applyCommand(node2, q2, 'sign', '甲', 3, 't1')
    assert lateSign['ok'] is False
    assert lateSign['code'] == ReplTwoStagePriorityQueue.CODE_STALE_TICKET
    lateSignReplay = applyCommand(node2, q2, 'sign', '甲', 3, 't1')
    assert lateSignReplay['code'] == ReplTwoStagePriorityQueue.CODE_STALE_TICKET
    assert q2.ticketInfo('t2')['status'] == 'active'
    assert q2.capacityUsed() == 2

    # 紧接着保存再恢复。
    saveSnapshot(node2)

    q3, node3 = restoreHarness(dumpFile, maxsize=2, address='stub-restore-b:1')
    assert q3.ticketInfo('t2') is not None
    assert q3.ticketInfo('t2')['status'] == 'active'
    assert q3.capacityUsed() == 2
    assert [item['item'] for item in q3.queuedOrder()] == ['Q']
    assert q3.ticketInfo('t1')['status'] == 'invalidated'

    # 让乙的 t2 真正签收，并重发同一签收单号；容量只能释放一次。
    signed = applyCommand(node3, q3, 'sign', '乙', 3, 't2')
    assert signed['code'] == 'SIGNED' and signed['item'] == 'P'
    assert q3.ticketInfo('t2')['status'] == 'signed'
    assert q3.capacityUsed() == 1

    signedReplay = applyCommand(node3, q3, 'sign', '乙', 3, 't2')
    assert signedReplay['code'] == 'SIGNED'
    assert q3.capacityUsed() == 1  # 重发不重复释放
    assert [item['item'] for item in q3.queuedOrder()] == ['Q']
    assert q3.full() is False


def test_gap_confirmation_result_readable_after_reopen_real(tmp_path):
    dumpFile = str(tmp_path / 'gap-snapshot.dump')
    q = ReplTwoStagePriorityQueue(maxsize=0)
    node = startHarness(q, dumpFile)

    # 甲的三个单号产生收条号 1、2、3；乙也有自己的同号序列。
    assert applyCommand(node, q, 'enqueue', '甲', 1, 0, 'J1')['code'] == 'ACCEPTED'
    assert applyCommand(node, q, 'enqueue', '甲', 2, 0, 'J2')['code'] == 'ACCEPTED'
    assert applyCommand(node, q, 'enqueue', '甲', 3, 0, 'J3')['code'] == 'ACCEPTED'
    assert applyCommand(node, q, 'enqueue', '乙', 1, 0, 'Y1')['code'] == 'ACCEPTED'
    assert applyCommand(node, q, 'enqueue', '乙', 2, 0, 'Y2')['code'] == 'ACCEPTED'
    assert applyCommand(node, q, 'enqueue', '乙', 3, 0, 'Y3')['code'] == 'ACCEPTED'

    # 甲确认 1 和 3、缺 2：只有无缺口前缀 1 的正文被回收。
    confirmed = applyCommand(node, q, 'confirmReceipts', '甲', [1, 3])
    assert confirmed['prefix'] == 1
    assert confirmed['reclaimed'] == [1]
    assert q.readReceiptBody('甲', 3)['item'] == 'J3'

    # 乙自己的同号确认不影响甲。
    yi = applyCommand(node, q, 'confirmReceipts', '乙', [1, 2, 3])
    assert yi['reclaimed'] == [1, 2, 3]
    assert q.readReceiptBody('甲', 3)['item'] == 'J3'

    saveSnapshot(node)

    q2, node2 = restoreHarness(dumpFile, maxsize=0, address='stub-gap-restore:1')
    # 3 的原结果在重开后仍可读。
    body3 = q2.readReceiptBody('甲', 3)
    assert body3 is not None
    assert body3['code'] == 'ACCEPTED'
    assert body3['item'] == 'J3'
    assert body3['receiptNo'] == 3
    assert q2.readReceiptBody('甲', 2)['item'] == 'J2'
    assert q2.readReceiptBody('甲', 1) is None  # 已回收且持久化

    # 重发甲 3 沿用原结果（正文未回收）。
    replay3 = applyCommand(node2, q2, 'enqueue', '甲', 3, 0, 'J3')
    assert replay3['code'] == 'ACCEPTED'
    assert replay3['item'] == 'J3'
    assert replay3['receiptNo'] == 3

    # 乙的回条在乙自己的确认中已回收，按客户隔离互不干扰。
    assert q2.readReceiptBody('乙', 3) is None
    assert q2.getOrderResult('乙', 3)['code'] == 'ALREADY_SETTLED'


def test_rejected_enqueue_stays_rejected_after_capacity_frees_real():
    q = ReplTwoStagePriorityQueue(maxsize=1)
    node = startHarness(q, dumpFile=None)

    accepted = applyCommand(node, q, 'enqueue', '甲', 1, 1, 'A')
    rejected = applyCommand(node, q, 'enqueue', '乙', 1, 1, 'B')
    assert accepted['code'] == 'ACCEPTED'
    assert rejected['code'] == 'QUEUE_FULL'
    assert q.full()

    claimed = applyCommand(node, q, 'claim', '甲', 2)
    signed = applyCommand(node, q, 'sign', '甲', 3, claimed['ticket'])
    assert signed['code'] == 'SIGNED'
    assert q.capacityUsed() == 0

    # 容量腾出后，已拒入件的重发仍沿用原拒绝结果。
    replay = applyCommand(node, q, 'enqueue', '乙', 1, 1, 'B')
    assert replay['code'] == 'QUEUE_FULL'
    assert q.qsize() == 0 and q.capacityUsed() == 0

    fresh = applyCommand(node, q, 'enqueue', '丙', 1, 1, 'C')
    assert fresh['code'] == 'ACCEPTED'
    assert q.peek()['item'] == 'C'


def test_public_sync_replicated_wrapper_path():
    """The normal client entry (``sync=True`` through the @replicated
    wrapper -> command queue -> log -> apply -> callback) works with the
    new consumer, not only the direct __doApplyCommand harness."""
    q = ReplTwoStagePriorityQueue(maxsize=2)
    node = startHarness(q, dumpFile=None)

    accepted = callSyncThroughReplicatedWrapper(
        node, q.enqueue, '甲', 1, 0, 'P',
    )
    assert accepted['code'] == 'ACCEPTED' and accepted['receiptNo'] == 1

    claimed = callSyncThroughReplicatedWrapper(node, q.claim, '甲', 2)
    assert claimed['code'] == 'CLAIMED' and claimed['ticket'] == 't1'

    # Same order re-sent through the public sync entry returns the same
    # voucher via the request ledger.
    replayed = callSyncThroughReplicatedWrapper(node, q.claim, '甲', 2)
    assert replayed['code'] == 'CLAIMED' and replayed['ticket'] == 't1'

    signed = callSyncThroughReplicatedWrapper(node, q.sign, '甲', 3, 't1')
    assert signed['code'] == 'SIGNED'
    assert q.capacityUsed() == 0
    node.destroy()


def test_legacy_repl_priority_queue_entry_unchanged():
    q = ReplPriorityQueue()
    q.put(42, _doApply=True)
    q.put(14, _doApply=True)
    q.put(33, _doApply=True)
    assert q.get(_doApply=True) == 14
    assert q.qsize() == 2 and len(q) == 2
    assert q.get(_doApply=True) == 33
    assert q.get(-1, _doApply=True) == 42
    assert q.get(_doApply=True) is None
    assert q.get(-1, _doApply=True) == -1
    assert q.empty()

    bounded = ReplPriorityQueue(3)
    assert bounded.put(42, _doApply=True) is True
    assert bounded.put(33, _doApply=True) is True
    assert bounded.put(14, _doApply=True) is True
    assert bounded.full() is True
    assert bounded.put(19, _doApply=True) is False
    assert bounded.get(_doApply=True) == 14
