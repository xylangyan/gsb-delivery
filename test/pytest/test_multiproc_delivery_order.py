"""Regression tests for multiprocessing result handover ordering.

The multiprocess parse path used to drain the results queue in worker
completion order and feed results to the template immediately, without
carrying the original input sequence. With a scripted completion order of
3, 1, 2 the third order's result was delivered as the first item and, for
``results="per_template"``, the last-completed job decided the shared
summary.

These tests drive the real ``ttp.ttp`` multiprocess handover code with a
controllable two-worker double (threads consuming the real
``JoinableQueue``/``Queue`` wiring and running the real parser) so that
completion order is scripted deterministically - no sleeps and no reliance
on CPU speed. A second group of tests exercises the real ``_worker``
process protocol end to end.
"""

import sys
import threading
import traceback

import pytest

from ttp import ttp
from ttp.ttp import _parser_class

# ``ttp/__init__.py`` does ``from ttp.ttp import ttp`` which shadows the
# ``ttp.ttp`` submodule attribute on the package with the ``ttp`` class, so
# resolve the core module through ``sys.modules`` for monkeypatching.
ttp_module = sys.modules["ttp.ttp"]


# ---------------------------------------------------------------------------
# Scenario data: three short warehouse orders, input positions 1, 2, 3.
# Orders 1 and 3 are byte-identical; order 2 carries the distinctive
# "注目" line that only this template produces a field for.
# ---------------------------------------------------------------------------

ORDER_ONE = """出入库单
入件序号 1
单据号 CK-001
物料 内六角螺丝M4
数量 100
"""

ORDER_TWO = """出入库单
入件序号 2
单据号 CK-002
物料 法兰螺母M4
数量 200
注目 加急分拣
"""

ORDER_THREE = ORDER_ONE

WAREHOUSE_TEMPLATE = """
<template>
<group name="order">
出入库单
入件序号 {{ input_seq }}
单据号 {{ doc_no }}
物料 {{ item }}
数量 {{ qty | DIGIT }}
注目 {{ attention | ORPHRASE }}
</group>
</template>
"""

# Simple flat slot template with the null path group: every order writes the
# same top-level slots, so serial per_template keeps the last order's values.
SLOT_TEMPLATE = """
<template results="per_template">
<group name="_">
槽位 {{ slot }}
单号 {{ doc_no }}
</group>
</template>
"""

SLOT_ORDERS = [
    "槽位 A\n单号 D1\n",
    "槽位 A\n单号 D2\n",
    "槽位 A\n单号 D3\n",
]

# Template whose "注目" line runs the built-in raise match function, used to
# verify that a failing work item is contained at its own sequence slot.
ERROR_TEMPLATE = """
<template>
<group name="order">
出入库单
入件序号 {{ input_seq }}
单据号 {{ doc_no }}
注目 {{ attention | ORPHRASE | raise("注目单处理失败") }}
</group>
</template>
"""

ERROR_ORDERS = [
    "出入库单\n入件序号 1\n单据号 CK-001\n数量 100\n",
    "出入库单\n入件序号 2\n单据号 CK-002\n注目 加急分拣\n",
    "出入库单\n入件序号 3\n单据号 CK-003\n数量 300\n",
]


def _build_parser(template, orders):
    parser = ttp(template=template, log_level="critical")
    for position, order in enumerate(orders):
        parser.add_input(order, input_name="order-{:02d}".format(position + 1))
    return parser


def _serial_reference(template, orders):
    parser = _build_parser(template, orders)
    parser.parse(one=True)
    return parser.result(structure="list")


# ---------------------------------------------------------------------------
# Controllable two-worker double
# ---------------------------------------------------------------------------


class _ScriptedHandover:
    """Coordinates scripted completion/publication order for fake workers."""

    def __init__(self, emit_order, fail_seqs=()):
        self.emit_order = list(emit_order)
        self.fail_seqs = set(fail_seqs)
        self.claim_log = []
        self.publish_log = []
        self._outcomes = {}
        self._condition = threading.Condition()
        self._publisher_started = False
        self._claim_counter = 0
        self._claim_lock = threading.Lock()

    def next_claim_seq(self):
        with self._claim_lock:
            seq = self._claim_counter
            self._claim_counter += 1
            return seq

    def record_claim(self, worker_id, seq):
        self.claim_log.append((worker_id, seq))

    def store_outcome(self, seq, kind, payload):
        with self._condition:
            self._outcomes[seq] = (kind, payload)
            self._condition.notify_all()

    def ensure_publisher(self, results_queue):
        with self._condition:
            if self._publisher_started:
                return
            self._publisher_started = True
        thread = threading.Thread(
            target=self._publish, args=(results_queue,), daemon=True
        )
        thread.start()

    def _publish(self, results_queue):
        for seq in self.emit_order:
            with self._condition:
                while seq not in self._outcomes:
                    self._condition.wait()
                kind, payload = self._outcomes[seq]
            self.publish_log.append(seq)
            if kind == "ok":
                handover = {"seq": seq, "result": payload}
            else:
                handover = {"seq": seq, "error": payload}
            results_queue.put(handover)


_PARSE_LOCK = threading.Lock()


def _make_scripted_worker_class(script):
    class _ScriptedWorker:
        _next_worker_id = 0
        _id_lock = threading.Lock()

        def __init__(
            self,
            task_queue,
            results_queue,
            lookups,
            vars,
            groups,
            macro_text,
            custom_functions,
            dynamic_path_key_to_int,
        ):
            self.task_queue = task_queue
            self.results_queue = results_queue
            with _ScriptedWorker._id_lock:
                self.worker_id = _ScriptedWorker._next_worker_id
                _ScriptedWorker._next_worker_id += 1
            self._ttp_ = ttp_module.lazy_import_functions()
            self._ttp_.update(custom_functions or {})
            self._ttp_["dynamic_path_key_to_int"] = dynamic_path_key_to_int
            self.parser_obj = _parser_class(
                lookups, vars, groups, _ttp_=self._ttp_
            )

        def start(self):
            script.ensure_publisher(self.results_queue)
            thread = threading.Thread(target=self._run, daemon=True)
            thread.start()

        def _run(self):
            while True:
                task = self.task_queue.get()
                if task is None:
                    self.task_queue.task_done()
                    return
                seq = task.get("seq")
                if seq is None:
                    # Backward-compatible path when driving an unpatched
                    # parent that does not tag tasks.
                    seq = script.next_claim_seq()
                script.record_claim(self.worker_id, seq)
                try:
                    if seq in script.fail_seqs:
                        raise RuntimeError("scripted work item failure at seq {}".format(seq))
                    with _PARSE_LOCK:
                        self.parser_obj.set_data(
                            task["data"],
                            main_results={},
                            input_functions=task["input_functions"],
                        )
                        self.parser_obj.parse(
                            groups_indexes=task["groups_indexes"]
                        )
                    outcome = ("ok", self.parser_obj.main_results)
                except Exception as exc:  # noqa: BLE001 - worker must contain
                    outcome = (
                        "error",
                        {
                            "error_type": type(exc).__name__,
                            "message": str(exc),
                            "traceback": "".join(
                                traceback.format_exc()
                            ),
                        },
                    )
                finally:
                    self.task_queue.task_done()
                script.store_outcome(seq, outcome[0], outcome[1])

    return _ScriptedWorker


@pytest.fixture
def scripted_two_workers(monkeypatch):
    monkeypatch.setattr(ttp_module, "cpu_count", lambda: 2)

    def _install(emit_order, fail_seqs=()):
        script = _ScriptedHandover(emit_order, fail_seqs=fail_seqs)
        worker_class = _make_scripted_worker_class(script)
        monkeypatch.setattr(ttp_module, "_worker", worker_class)
        return script

    return _install


# ---------------------------------------------------------------------------
# Scenario 1: per_input, three orders with identical 1/3 bodies, scripted
# completion order 3, 1, 2.
# ---------------------------------------------------------------------------


def test_per_input_positions_follow_input_order_not_completion(scripted_two_workers):
    orders = [ORDER_ONE, ORDER_TWO, ORDER_THREE]
    script = scripted_two_workers(emit_order=[2, 0, 1])

    parser = _build_parser(WAREHOUSE_TEMPLATE, orders)
    parser.parse(multi=True)
    multi_res = parser.result(structure="list")
    serial_res = _serial_reference(WAREHOUSE_TEMPLATE, orders)

    # The double really forced completion/publication order 3 (seq 2),
    # 1 (seq 0), 2 (seq 1).
    assert script.publish_log == [2, 0, 1]

    # Two workers claimed all three jobs from the real queue; dequeue order
    # is the original enqueue sequence 1, 2, 3.
    claimed_seqs = [seq for _, seq in script.claim_log]
    assert sorted(claimed_seqs) == [0, 1, 2]
    assert claimed_seqs == [0, 1, 2]
    assert len({worker_id for worker_id, _ in script.claim_log}) == 2

    # per_input list caliber: one result item per input, in original order.
    assert len(multi_res) == 1
    items = multi_res[0]
    assert len(items) == 3
    assert multi_res == serial_res

    first = items[0]["order"]
    second = items[1]["order"]
    third = items[2]["order"]

    # Orders 1 and 3 are literally identical and stay at positions 0 and 2.
    assert first == third
    assert first["doc_no"] == "CK-001"
    assert first["input_seq"] == "1"
    assert "attention" not in first
    assert "attention" not in third

    # The distinctive 注目 produced only by order 2 stays at position 1 and
    # is not shifted to the last slot by the 3-first completion schedule.
    assert second["doc_no"] == "CK-002"
    assert second["input_seq"] == "2"
    assert second["attention"] == "加急分拣"


def test_per_input_scripted_order_repeated(scripted_two_workers):
    for _ in range(3):
        orders = [ORDER_ONE, ORDER_TWO, ORDER_THREE]
        scripted_two_workers(emit_order=[2, 0, 1])
        parser = _build_parser(WAREHOUSE_TEMPLATE, orders)
        parser.parse(multi=True)
        items = parser.result(structure="list")[0]
        assert [item["order"]["doc_no"] for item in items] == [
            "CK-001",
            "CK-002",
            "CK-001",
        ]
        assert items[1]["order"]["attention"] == "加急分拣"


# ---------------------------------------------------------------------------
# Scenario 2: per_template shared overwrite slot, order 3 completes first.
# The shared summary must equal the serial result (serially last order 3).
# ---------------------------------------------------------------------------


def test_per_template_overwrite_slot_follows_serial_last_order(
    scripted_two_workers,
):
    script = scripted_two_workers(emit_order=[2, 0, 1])

    parser = _build_parser(SLOT_TEMPLATE, SLOT_ORDERS)
    parser.parse(multi=True)
    multi_res = parser.result(structure="list")
    serial_res = _serial_reference(SLOT_TEMPLATE, SLOT_ORDERS)

    assert script.publish_log == [2, 0, 1]
    assert sorted(seq for _, seq in script.claim_log) == [0, 1, 2]

    assert serial_res == [{"doc_no": "D3", "slot": "A"}]
    assert multi_res == serial_res
    assert multi_res == [{"doc_no": "D3", "slot": "A"}]


# ---------------------------------------------------------------------------
# Error clause: a failed work item keeps its own original slot and does not
# shift the next item into its position.
# ---------------------------------------------------------------------------


def test_failed_work_item_occupies_own_original_slot(scripted_two_workers):
    orders = [ORDER_ONE, ORDER_TWO, ORDER_THREE]
    script = scripted_two_workers(emit_order=[2, 0, 1], fail_seqs={1})

    parser = _build_parser(WAREHOUSE_TEMPLATE, orders)
    parser.parse(multi=True)
    items = parser.result(structure="list")[0]

    # completion/publication stayed scripted as 3, 1, 2 and the two workers
    # claimed every job in original queue order
    assert script.publish_log == [2, 0, 1]
    assert [seq for _, seq in script.claim_log] == [0, 1, 2]
    assert len({worker_id for worker_id, _ in script.claim_log}) == 2

    assert len(items) == 3
    assert items[0]["order"]["doc_no"] == "CK-001"
    assert items[2]["order"]["doc_no"] == "CK-001"

    error_slot = items[1]["_ttp_error_"]
    assert error_slot["seq"] == 1
    assert error_slot["error_type"] == "RuntimeError"
    assert "scripted work item failure" in error_slot["message"]
    assert error_slot["traceback"]

    # The error at position 1 did not push order 3 into position 1.
    assert "order" not in items[1]
    assert items[2]["order"]["doc_no"] == "CK-001"
    assert "attention" not in items[2]["order"]


# ---------------------------------------------------------------------------
# Real _worker processes: validate the tagged envelope protocol end to end
# (two worker processes, short orders, no sleeps).
# ---------------------------------------------------------------------------


def test_real_worker_per_input_matches_serial(monkeypatch):
    monkeypatch.setattr(ttp_module, "cpu_count", lambda: 2)
    orders = [ORDER_ONE, ORDER_TWO, ORDER_THREE]

    parser = _build_parser(WAREHOUSE_TEMPLATE, orders)
    parser.parse(multi=True)
    multi_res = parser.result(structure="list")
    serial_res = _serial_reference(WAREHOUSE_TEMPLATE, orders)

    assert multi_res == serial_res
    items = multi_res[0]
    assert [item["order"]["doc_no"] for item in items] == [
        "CK-001",
        "CK-002",
        "CK-001",
    ]
    assert items[1]["order"]["attention"] == "加急分拣"


def test_real_worker_error_is_contained_at_original_slot(monkeypatch):
    monkeypatch.setattr(ttp_module, "cpu_count", lambda: 2)

    parser = _build_parser(ERROR_TEMPLATE, ERROR_ORDERS)
    parser.parse(multi=True)
    items = parser.result(structure="list")[0]

    assert len(items) == 3
    assert items[0]["order"]["doc_no"] == "CK-001"
    assert items[2]["order"]["doc_no"] == "CK-003"

    error_slot = items[1]["_ttp_error_"]
    assert error_slot["seq"] == 1
    assert error_slot["error_type"] == "RuntimeError"
    assert "注目单处理失败" in error_slot["message"]


def test_single_input_per_input_multiproc_reading_unchanged(monkeypatch):
    monkeypatch.setattr(ttp_module, "cpu_count", lambda: 2)
    order = ORDER_TWO

    parser = _build_parser(WAREHOUSE_TEMPLATE, [order])
    parser.parse(multi=True)
    multi_res = parser.result(structure="list")
    serial_res = _serial_reference(WAREHOUSE_TEMPLATE, [order])

    assert multi_res == serial_res
    assert multi_res == [
        [
            {
                "order": {
                    "input_seq": "2",
                    "doc_no": "CK-002",
                    "item": "法兰螺母M4",
                    "qty": "200",
                    "attention": "加急分拣",
                }
            }
        ]
    ]
