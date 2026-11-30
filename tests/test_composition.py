from __future__ import annotations

import time
from threading import Condition, Event

import pytest

import dramatiq
from dramatiq import Retry, group, middleware, pipeline
from dramatiq.group_runs import GroupReceipt, is_receipt
from dramatiq.middleware import CurrentMessage, GroupCallbacks
from dramatiq.results import Results, ResultTimeout


def test_messages_can_be_piped(stub_broker):
    # Given an actor that adds two numbers together
    @dramatiq.actor
    def add(x, y):
        return x + y

    # When I pipe some messages intended for that actor together
    pipe = add.message(1, 2) | add.message(3) | add.message(4)

    # Then I should get back a pipeline object
    assert isinstance(pipe, pipeline)

    # And each message in the pipeline should reference the next message in line
    assert pipe.messages[0].options["pipe_target"] == pipe.messages[1].asdict()
    assert pipe.messages[1].options["pipe_target"] == pipe.messages[2].asdict()
    assert "pipe_target" not in pipe.messages[2].options


def test_pipelines_flatten_child_pipelines(stub_broker):
    # Given an actor that adds two numbers together
    @dramatiq.actor
    def add(x, y):
        return x + y

    # When I pipe a message intended for that actor and another pipeline together
    pipe = pipeline([add.message(1, 2), add.message(3) | add.message(4), add.message(5)])

    # Then the inner pipeline should be flattened into the outer pipeline
    assert len(pipe) == 4
    assert pipe.messages[0].args == (1, 2)
    assert pipe.messages[1].args == (3,)
    assert pipe.messages[2].args == (4,)
    assert pipe.messages[3].args == (5,)


def test_pipe_ignore_applies_to_receiving_message(stub_broker, stub_worker, result_backend):
    # Given a result backend
    # And a broker with the results middleware
    stub_broker.add_middleware(Results(backend=result_backend))

    @dramatiq.actor(store_results=True)
    def return_args(*args):
        return args

    # When I compose pipe of three messages with pipe_ignore option on second message
    pipe = (
        return_args.message(1) | return_args.message_with_options(pipe_ignore=True, args=(2,)) | return_args.message(3)
    )

    # And then run and wait for it to complete
    pipe.run()
    stub_broker.join(return_args.queue_name)
    results = list(pipe.get_results())

    # The then result of the first message should NOT be passed as
    # argument to the second message and the result of the second
    # message should be passed as argument to the third message.
    assert results == [[1], [2], [3, [2]]]


def test_pipeline_results_can_be_retrieved(stub_broker, stub_worker, result_backend):
    # Given a result backend
    # And a broker with the results middleware
    stub_broker.add_middleware(Results(backend=result_backend))

    # And an actor that adds two numbers together and stores the result
    @dramatiq.actor(store_results=True)
    def add(x, y):
        return x + y

    # When I pipe some messages intended for that actor together and run the pipeline
    pipe = add.message(1, 2) | (add.message(3) | add.message(4))
    pipe.run()

    # Then the pipeline result should be the sum of 1, 2, 3 and 4
    assert pipe.get_result(block=True) == 10

    # And I should be able to retrieve individual results
    assert list(pipe.get_results()) == [3, 6, 10]


def test_pipeline_results_respect_timeouts(stub_broker, stub_worker, result_backend):
    # Given a result backend
    # And a broker with the results middleware
    stub_broker.add_middleware(Results(backend=result_backend))

    # And an actor that waits some amount of time then doubles that amount
    @dramatiq.actor(store_results=True)
    def wait(n):
        time.sleep(n)
        return n * 2

    # When I pipe some messages intended for that actor together and run the pipeline
    pipe = wait.message(1) | wait.message() | wait.message()
    pipe.run()

    # And get the results with a lower timeout than the tasks can complete in
    # Then a ResultTimeout error should be raised
    with pytest.raises(ResultTimeout):
        for _ in pipe.get_results(block=True, timeout=1000):
            pass


def test_pipelines_expose_completion_stats(stub_broker, stub_worker, result_backend):
    # Given a result backend
    # And a broker with the results middleware
    stub_broker.add_middleware(Results(backend=result_backend))

    # And an actor that waits some amount of time
    condition = Condition()

    @dramatiq.actor(store_results=True)
    def wait(n):
        time.sleep(n)
        with condition:
            condition.notify_all()
            return n

    # When I pipe some messages intended for that actor together and run the pipeline
    pipe = wait.message(1) | wait.message()
    pipe.run()

    # Then every time a job in the pipeline completes, the completed_count should increase
    for count in range(1, len(pipe) + 1):
        with condition:
            condition.wait(2)
            time.sleep(0.1)  # give the worker time to set the result
            assert pipe.completed_count == count

    # Finally, completed should be true
    assert pipe.completed


def test_pipelines_can_be_incomplete(stub_broker, result_backend):
    # Given that I am not running a worker
    # And I have a result backend
    stub_broker.add_middleware(Results(backend=result_backend))

    # And I have an actor that does nothing
    @dramatiq.actor(store_results=True)
    def do_nothing():
        return None

    # And I've run a pipeline
    pipe = do_nothing.message() | do_nothing.message_with_options(pipe_ignore=True)
    pipe.run()

    # When I check if the pipeline has completed
    # Then it should return False
    assert not pipe.completed


def test_groups_execute_jobs_in_parallel(stub_broker, stub_worker, result_backend):
    # Given that I have a result backend
    stub_broker.add_middleware(Results(backend=result_backend))

    # And I have an actor that sleeps for 100ms
    @dramatiq.actor(store_results=True)
    def wait():
        time.sleep(0.1)

    # When I group multiple of these actors together and run them
    t = time.monotonic()
    g = group([wait.message() for _ in range(5)])
    g.run()

    # And wait on the group to complete
    results = list(g.get_results(block=True))

    # Then the total elapsed time should be less than 500ms
    assert time.monotonic() - t <= 0.5

    # And I should get back as many results as there were jobs in the group
    assert len(results) == len(g)

    # And the group should be completed
    assert g.completed


def test_groups_execute_inner_groups(stub_broker, stub_worker, result_backend):
    # Given that I have a result backend
    stub_broker.add_middleware(Results(backend=result_backend))

    # And I have an actor that sleeps for 100ms
    @dramatiq.actor(store_results=True)
    def wait():
        time.sleep(0.1)

    # When I group multiple groups inside one group and run it
    t = time.monotonic()
    g = group(group(wait.message() for _ in range(2)) for _ in range(3))
    g.run()

    # And wait on the group to complete
    results = list(g.get_results(block=True))

    # Then the total elapsed time should be less than 500ms
    assert time.monotonic() - t <= 0.5

    # And I should get back 3 results each with 2 results inside it
    assert results == [[None, None]] * 3

    # And the group should be completed
    assert g.completed


def test_groups_can_time_out(stub_broker, stub_worker, result_backend):
    # Given that I have a result backend
    stub_broker.add_middleware(Results(backend=result_backend))

    # And I have an actor that sleeps for 300ms
    @dramatiq.actor(store_results=True)
    def wait():
        time.sleep(0.3)

    # When I group a few jobs together and run it
    g = group(wait.message() for _ in range(2))
    g.run()

    # And wait for the group to complete with a timeout
    # Then a ResultTimeout error should be raised
    with pytest.raises(ResultTimeout):
        g.wait(timeout=100)

    # And the group should not be completed
    assert not g.completed


def test_groups_expose_completion_stats(stub_broker, stub_worker, result_backend):
    # Given that I have a result backend
    stub_broker.add_middleware(Results(backend=result_backend))

    # And an actor that waits some amount of time
    condition = Condition()

    @dramatiq.actor(store_results=True)
    def wait(n):
        time.sleep(n)
        with condition:
            condition.notify_all()
            return n

    # When I group messages of varying durations together and run the group
    g = group(wait.message(n) for n in range(1, 4))
    g.run()

    # Then every time a job in the group completes, the completed_count should increase
    for count in range(1, len(g) + 1):
        with condition:
            condition.wait(5)
            time.sleep(0.1)  # give the worker time to set the result
            assert g.completed_count == count

    # Finally, completed should be true
    assert g.completed


def test_groups_completion_count_works_for_tasks_finishing_out_of_order(stub_broker, stub_worker, result_backend):
    # Regression test for https://github.com/Bogdanp/dramatiq/issues/452

    # Given that I have a result backend
    stub_broker.add_middleware(Results(backend=result_backend))

    # And an actor that waits some amount of time, before notifying the Condition
    condition = Condition()

    @dramatiq.actor(store_results=True)
    def wait(n):
        time.sleep(n)
        with condition:
            condition.notify_all()
            return n

    # When I group messages of varying durations together and run the group.
    # NOTE the durations ensure the jobs finish in a different order to what they are in the group.
    g = group(wait.message(t) for t in [3.5, 1, 2.2])
    g.run()

    # Then every time a job in the group completes, the completed_count should increase by 1
    for count in [1, 2, 3]:
        with condition:
            condition.wait(5)
            time.sleep(0.1)  # give the worker time to set the result
            assert g.completed_count == count

    # Finally, completed should be true
    assert g.completed


def test_pipeline_does_not_continue_to_next_actor_when_message_is_marked_as_failed(stub_broker, stub_worker):
    # Given that I have an actor that fails messages
    class FailMessageMiddleware(middleware.Middleware):
        def after_process_message(self, broker, message, *, result=None, exception=None):
            message.fail()

    stub_broker.add_middleware(FailMessageMiddleware())

    has_run = False

    @dramatiq.actor
    def do_nothing():
        pass

    @dramatiq.actor
    def should_never_run():
        nonlocal has_run
        has_run = True

    # When I pipe some messages intended for that actor together and run the pipeline
    pipe = do_nothing.message_with_options(pipe_ignore=True) | should_never_run.message()
    pipe.run()

    stub_broker.join(should_never_run.queue_name, timeout=10 * 1000, fail_fast=False)
    stub_worker.join()

    # Then the second message in the pipe should never have run
    assert not has_run


def test_pipeline_respects_own_delay(stub_broker, stub_worker, result_backend):
    # Given a result backend
    # And a broker with the results middleware
    stub_broker.add_middleware(Results(backend=result_backend))

    # And an actor that adds two numbers together
    @dramatiq.actor(store_results=True)
    def add(x, y):
        return x + y

    # When I pipe some messages intended for that actor together and run the pipeline with a delay
    pipe = add.message(1, 2) | add.message(3)
    pipe.run(delay=10000)

    # And get the results with a lower timeout than the the pipeline is delayed by
    # Then a ResultTimeout error should be raised
    with pytest.raises(ResultTimeout):
        for _ in pipe.get_results(block=True, timeout=100):
            pass


def test_pipeline_respects_delay_of_first_message(stub_broker, stub_worker, result_backend):
    # Given a result backend
    # And a broker with the results middleware
    stub_broker.add_middleware(Results(backend=result_backend))

    # And an actor that adds two numbers together
    @dramatiq.actor(store_results=True)
    def add(x, y):
        return x + y

    # When I pipe some messages intended for that actor together, where first message is delayed and run the pipeline
    pipe = add.message_with_options(args=(1, 2), delay=10000) | add.message(3)
    pipe.run()

    # And get the results with a lower timeout than the first message's delay
    # Then a ResultTimeout error should be raised
    with pytest.raises(ResultTimeout):
        for _ in pipe.get_results(block=True, timeout=100):
            pass


def test_pipeline_respects_delay_of_second_message(stub_broker, stub_worker, result_backend):
    # Given a result backend
    # And a broker with the results middleware
    stub_broker.add_middleware(Results(backend=result_backend))

    # And an actor that adds two numbers together
    @dramatiq.actor(store_results=True)
    def add(x, y):
        return x + y

    # When I pipe some messages intended for that actor together, where second message is delayed and run the pipeline
    pipe = add.message(1, 2) | add.message_with_options(args=(3,), delay=10000)
    pipe.run()

    # And get the results with a lower timeout than the second message's delay
    # Then a ResultTimeout error should be raised
    with pytest.raises(ResultTimeout):
        for _ in pipe.get_results(block=True, timeout=100):
            pass


def test_pipeline_respects_bigger_of_first_messages_and_pipelines_delay(stub_broker, stub_worker, result_backend):
    # Given a result backend
    # And a broker with the results middleware
    stub_broker.add_middleware(Results(backend=result_backend))

    # And an actor that adds two numbers together
    @dramatiq.actor(store_results=True)
    def add(x, y):
        return x + y

    # When I pipe some messages intended for that actor together, first of which is delayed
    # And the pipeline is delayed with a bigger value than the first message, and run the pipeline
    pipe = add.message_with_options(args=(1, 2), delay=100) | add.message(3)
    pipe.run(delay=10000)

    # And get the results with a higher timeout than first message's delay, but lower than pipeline's delay
    # Then a ResultTimeout error should be raised
    with pytest.raises(ResultTimeout):
        for _ in pipe.get_results(block=True, timeout=300):
            pass


def test_groups_can_have_completion_callbacks(stub_broker, stub_worker, rate_limiter_backend):
    # Given that I have a rate limiter backend
    # And I've added the GroupCallbacks middleware to my broker
    stub_broker.add_middleware(GroupCallbacks(rate_limiter_backend))

    do_nothing_times = []
    finalize_times = []
    finalized = Event()

    @dramatiq.actor
    def do_nothing():
        do_nothing_times.append(time.monotonic())

    @dramatiq.actor
    def finalize(n):
        assert n == 42
        finalize_times.append(time.monotonic())
        finalized.set()

    # When I group together some messages with a completion callback
    g = group(do_nothing.message() for n in range(5))
    g.add_completion_callback(finalize.message(42))
    g.run()

    # And wait for the callback to be callled
    finalized.wait(timeout=30)

    # Then all the messages in the group should run
    assert len(do_nothing_times) == 5

    # And the callback
    assert len(finalize_times) == 1

    # And the callback should run after all the messages
    assert sorted(do_nothing_times)[-1] <= finalize_times[0]


def test_groups_with_completion_callbacks_fail_unless_group_callbacks_is_set_up(stub_broker, stub_worker):
    # Given that I haven't set up GroupCallbacks
    @dramatiq.actor
    def do_nothing():
        pass

    @dramatiq.actor
    def finalize(n):
        pass

    # When I group together some messages with a completion callback
    g = group(do_nothing.message() for n in range(5))
    g.add_completion_callback(finalize.message(42))

    # And run the group
    # Then a RuntimeError should be raised
    with pytest.raises(RuntimeError):
        g.run()


def test_groups_of_pipelines_can_have_completion_callbacks(stub_broker, stub_worker, rate_limiter_backend):
    # Given that I have a rate limiter backend
    # And I've added the GroupCallbacks middleware to my broker
    stub_broker.add_middleware(GroupCallbacks(rate_limiter_backend))

    do_nothing_times = []
    finalize_times = []
    finalized = Event()

    @dramatiq.actor
    def do_nothing(_):
        do_nothing_times.append(time.monotonic())

    @dramatiq.actor
    def finalize(n):
        assert n == 42
        finalize_times.append(time.monotonic())
        finalized.set()

    # When I group together some messages with a completion callback
    g = group([do_nothing.message(1) | do_nothing.message(), do_nothing.message(1)])
    g.add_completion_callback(finalize.message(42))
    g.run()

    # And wait for the callback to be callled
    finalized.wait(timeout=30)

    # Then all the messages in the group should run
    assert len(do_nothing_times) == 3

    # And the callback
    assert len(finalize_times) == 1

    # And the callback should run after all the messages
    assert sorted(do_nothing_times)[-1] <= finalize_times[0]


def test_group_receipts_are_independent_for_concurrent_runs(
    stub_broker, stub_worker, result_backend, rate_limiter_backend
):
    # Given a broker with results, current message and group callback middleware
    stub_broker.add_middleware(Results(backend=result_backend))
    stub_broker.add_middleware(CurrentMessage())
    stub_broker.add_middleware(GroupCallbacks(rate_limiter_backend, barrier_ttl=60_000))

    # And gates that let us control the order in which positions finish
    a1_gate = Event()
    a1_started = Event()
    b_positions_reversed = Event()
    duplicates_done = Condition()
    callback_condition = Condition()
    callbacks = []
    callback_options = []
    deliveries = {}
    samples = {}
    runs = {}

    def run_name(message):
        return "A" if message.options["group_run_id"] == runs["A"] else "B"

    @dramatiq.actor(store_results=True, max_retries=3, min_backoff=100, max_backoff=100)
    def sample(position):
        message = CurrentMessage.get_current_message()
        key = message.message_id
        deliveries[key] = deliveries.get(key, 0) + 1
        run = run_name(message)

        if run == "A" and position == 0:
            if deliveries[key] == 1:
                raise Retry("temporary", delay=100)
            a1_started.set()
            a1_gate.wait(30)
            return 12

        if run == "A" and position == 1:
            samples["A2"] = message.copy()
            if deliveries[key] > 1:
                with duplicates_done:
                    duplicates_done.notify_all()
                return 99
            return 17

        if run == "B" and position == 0:
            b_positions_reversed.wait(10)
            return 41

        if run == "B" and position == 1:
            b_positions_reversed.set()
            return 42

        raise AssertionError((run, position))

    @dramatiq.actor(store_results=True)
    def accept(position, value):
        message = CurrentMessage.get_current_message()
        key = message.message_id
        deliveries[key] = deliveries.get(key, 0) + 1
        run = run_name(message)

        if run == "A" and position == 1 and deliveries[key] == 1:
            samples["A2_accept"] = message.copy()
        if run == "A" and position == 1 and deliveries[key] > 1:
            with duplicates_done:
                duplicates_done.notify_all()
            return 98
        return value if deliveries[key] == 1 else 98

    @dramatiq.actor
    def on_complete(receipt=None):
        message = CurrentMessage.get_current_message()
        with callback_condition:
            callbacks.append(receipt)
            callback_options.append(is_receipt(message.options.get("group_receipt")))
            callback_condition.notify_all()

    g = group([sample.message(0) | accept.message(0), sample.message(1) | accept.message(1)])
    g.add_completion_callback(on_complete.message())

    # When I run the group and its first position fails and waits to retry
    a_receipt = g.run()
    runs["A"] = a_receipt.run_id
    assert a1_started.wait(10)

    # Then only the second position should be completed
    assert a_receipt.get_result(1, block=True, timeout=5000) == 17
    assert a_receipt.completed_count == 1
    assert a_receipt.completed_positions == [1]
    assert a_receipt.completed_indices == [1]
    assert a_receipt.pending_positions == [0]
    assert a_receipt.get_completed_results() == {1: 17}
    assert a_receipt.results == [17]
    assert list(a_receipt.get_results(skip_pending=True)) == [17]
    assert a_receipt[1] == 17
    assert a_receipt.is_completed(1)
    assert not a_receipt.is_completed(0)
    assert g.completed_count == 1
    assert g.completed_positions == [1]
    assert g.pending_positions == [0]
    assert isinstance(a_receipt, GroupReceipt)
    assert callbacks == []

    # When I start a second run of the same group while the first is in progress
    b_receipt = g.run()
    runs["B"] = b_receipt.run_id

    # Then the second run finishes in reverse order and its callback sees
    # both of its results as soon as it is delivered
    b_receipt.wait(timeout=10_000)
    assert [b_receipt.get_result(p) for p in range(2)] == [41, 42]
    with callback_condition:
        callback_condition.wait_for(lambda: len(callbacks) == 1, timeout=5)
    assert len(callbacks) == 1
    assert callbacks[0].run_id == b_receipt.run_id
    assert isinstance(callbacks[0], GroupReceipt)
    assert callback_options == [True]
    assert [callbacks[0].get_result(p) for p in range(2)] == [41, 42]
    assert g.get_result(0) == 41
    assert g.get_receipt(b_receipt.run_id) is b_receipt
    assert g.get_receipt("missing-run") is None

    # When the first run's second position is redelivered after the second run
    # and both duplicates return before the original delivery's result
    a2_sample_key = samples["A2"].message_id
    a2_accept_key = samples["A2_accept"].message_id
    stub_broker.enqueue(samples["A2"])  # sample retry, would return 99
    stub_broker.enqueue(samples["A2_accept"])  # accept redelivery, would return 98
    with duplicates_done:
        assert duplicates_done.wait_for(
            lambda: deliveries.get(a2_sample_key, 0) == 2 and deliveries.get(a2_accept_key, 0) == 2,
            timeout=5,
        )
    time.sleep(0.2)

    # Then the original result is kept, no extra acceptance runs for 99,
    # and the first run's callback still has not fired
    assert a_receipt.get_result(1) == 17
    assert a_receipt.completed_count == 1
    assert deliveries[a2_sample_key] == 2
    assert deliveries[a2_accept_key] == 2
    assert len(callbacks) == 1

    # When the first position finally retries successfully
    a1_gate.set()
    a_receipt.wait(timeout=10_000)
    with callback_condition:
        callback_condition.wait_for(lambda: len(callbacks) == 2, timeout=5)

    # Then the first run fires exactly one callback with results in original order
    assert [a_receipt.get_result(p) for p in range(2)] == [12, 17]
    assert len(callbacks) == 2
    assert callbacks[1].run_id == a_receipt.run_id
    assert [callbacks[1].get_result(p) for p in range(2)] == [12, 17]

    # And the second run's receipt is unchanged
    assert [b_receipt.get_result(p) for p in range(2)] == [41, 42]
    assert callback_options == [True, True]


def test_group_callback_can_receive_receipt_as_required_argument(
    stub_broker, stub_worker, result_backend, rate_limiter_backend
):
    # Given a broker with results and group callback middleware
    stub_broker.add_middleware(Results(backend=result_backend))
    stub_broker.add_middleware(CurrentMessage())
    stub_broker.add_middleware(GroupCallbacks(rate_limiter_backend))

    received = Event()
    receipts = []

    @dramatiq.actor(store_results=True)
    def add(x, y):
        return x + y

    @dramatiq.actor
    def finish(receipt):
        receipts.append(receipt)
        received.set()

    # When I group two additions with a callback that requires a receipt
    g = group([add.message(1, 2), add.message(3, 4)])
    g.add_completion_callback(finish.message())
    receipt = g.run()

    # Then the callback receives that run's receipt and can read both results
    assert received.wait(10)
    assert receipts == [receipt]
    assert [receipt.get_result(p) for p in range(2)] == [3, 7]


def test_groups_without_callbacks_keep_returning_the_group(stub_broker):
    # Given an actor
    @dramatiq.actor
    def do_nothing():
        pass

    # When I run a group without completion callbacks
    g = group([do_nothing.message()])

    # Then run returns the group itself, as before
    assert g.run() is g
