import datetime
from unittest import mock

import pytest
from twisted.internet import defer, error
from twisted.python import failure

from scrapyd.config import Config
from scrapyd.environ import Environment
from scrapyd.launcher import Launcher
from scrapyd.poller import QueuePoller
from scrapyd.spiderqueue import SqliteSpiderQueue
from scrapyd.webservice import Cancel, Schedule, Status


class Request:
    def __init__(self, **args):
        self.args = {key.encode(): [str(value).encode()] for key, value in args.items()}


class Root:
    def __init__(self, poller, launcher, finished=None):
        self.poller = poller
        self.launcher = launcher
        self.finished = finished if finished is not None else []
        self.runner = "scrapyd.runner"
        self.eggstorage = mock.Mock()
        self.eggstorage.get.return_value = ("v", object())
        self.scheduler = None


class Finished(list):
    def add(self, job):
        self.append(job)

    def __contains__(self, job):
        return any(other is job for other in self)


class ControlledPoller(QueuePoller):
    """A poller whose capacity / messages are released explicitly by a test."""

    def __init__(self, config):
        super().__init__(config)
        self.deferreds = []

    def next(self):
        deferred = defer.Deferred()
        self.deferreds.append(deferred)
        return deferred


class ControlledLauncher(Launcher):
    def __init__(self, config, app):
        super().__init__(config, app)
        self.spawned = []
        self.hold_spawn = False

    def _spawn_process(self, message, slot):
        if self.hold_spawn:
            self.spawned.append((message, slot))
            return
        super()._spawn_process(message, slot)


@pytest.fixture
def config(tmpdir):
    return Config(values={"dbs_dir": str(tmpdir), "max_proc": "1"})


@pytest.fixture
def queue(config):
    return SqliteSpiderQueue(config, "p1")


@pytest.fixture
def root(config, queue):
    poller = ControlledPoller(config)
    poller.queues = {"p1": queue}
    app = Netloc(poller, Environment(config), Finished())
    launcher = ControlledLauncher(config, app)
    result = Root(poller, launcher, app.finished)
    result.scheduler = FakeScheduler(queue)
    return result


class FakeScheduler:
    def __init__(self, queue):
        self.queue = queue

    def schedule(self, project, spider, priority=0.0, **spider_args):
        claim_id = spider_args.pop("_claim", None)
        if claim_id is None:
            self.queue.add(spider, priority=priority, **spider_args)
        else:
            self.queue.add_claimed(spider, claim_id, priority=priority, **spider_args)


class Netloc:
    def __init__(self, poller, environment, finished):
        self.poller = poller
        self.environment = environment
        self.finished = finished

    def getComponent(self, interface):
        if interface.__name__ == "IEnvironment":
            return self.environment
        if interface.__name__ == "IJobStorage":
            return self.finished
        return self.poller


def status(root, job, **args):
    request = Request(job=job, **{key: value for key, value in args.items() if value is not None})
    return Status(root).render_GET(request)


def cancel(root, job, **args):
    request = Request(project="p1", job=job, **args)
    return Cancel(root).render_POST(request)


def schedule(root, jobid, claim):
    request = Request(project="p1", spider="s1", jobid=jobid, claim=claim)
    root.eggstorage.get = lambda project, version: ("v", object())
    with mock.patch("scrapyd.webservice.spider_list.get", return_value=["s1"]):
        return Schedule(root).render_POST(request)


def put(root, job, claim_id):
    root.poller.queues["p1"].add_claimed("s1", claim_id, _job=job)


def poll_once(root):
    """Deliver one already-popped message, as QueuePoller.poll does after capacity is available."""
    poller = root.poller
    deferred = poller.next()
    queue = poller.queues["p1"]
    message = queue.pop(owner=poller.owner)
    if message is None:
        deferred.callback(None)
        return None
    message["_project"] = "p1"
    message["_spider"] = message.pop("name")
    deferred.callback(message)
    return message


def test_cancel_after_pop_before_start_intent_blocks_spawn(root, queue):
    """Even if the cancel lands after pop, no spawn may happen unless start intent was persisted."""
    put(root, "j1", "A")
    deferred = root.poller.next()
    message = _message(queue, root)
    assert queue.claim("A")["state"] == "claimed"

    cancel(root, "j1", claim="A")
    root.launcher._spawn_process(message, 0)
    assert root.launcher.processes == {}
    assert deferred is not None


def test_cancel_after_start_intent_but_before_spawn_blocks_spawn(root, queue):
    put(root, "j1", "A")
    message = _message(queue, root)
    assert queue.begin_start("A")
    cancel(root, "j1", claim="A")
    root.launcher._spawn_process(message, 0)
    assert root.launcher.processes == {}
    assert queue.claim("A")["state"] == "canceled"


def test_cancel_between_pop_and_spawn(root, queue):
    """甲 is claimed and its callback is held; cancel must not say "not found"."""
    put(root, "j1", "A")
    deferred = root.poller.next()
    message = queue.pop(owner=root.poller.owner)
    message["_project"] = "p1"
    message["_spider"] = message.pop("name")

    response = cancel(root, "j1", claim="A")
    assert response["prevstate"] == "pending"
    assert response["state"] == "canceled"

    # A later submission of the same business job ID is a different generation.
    put(root, "j1", "B")
    assert status(root, "j1", claim="A")["currstate"] == "canceled"
    assert status(root, "j1", claim="B")["currstate"] == "pending"
    assert queue.count() == 1

    root.launcher._spawn_process(message, 0)
    assert root.launcher.processes == {}
    assert queue.claim("A")["state"] == "canceled"


def test_started_signal_stops_only_its_own_process(root, queue):
    put(root, "j1", "A")
    root.launcher._spawn_process(_message(queue, root), 0)
    process_a = root.launcher.processes[0]
    process_a.transport = type("Transport", (), {"signalProcess": lambda self, signal: setattr(self, "signal", signal)})()

    put(root, "j1", "B")
    response = cancel(root, "j1", claim="A")
    assert response["prevstate"] == "running"
    assert process_a.transport.signal == "INT"

    # Cancelling 甲's generation must not remove 乙's queued record.
    assert queue.count() == 1
    assert [message["_job"] for message in queue.list()] == ["j1"]
    assert queue.claim("B")["state"] == "queued"


def test_late_callback_does_not_release_new_slot(root, queue):
    put(root, "j1", "A")
    root.launcher._spawn_process(_message(queue, root), 0)
    process_a = root.launcher.processes[0]

    put(root, "j1", "B")
    message_b = _message(queue, root)
    # Simulate B occupying slot 0 while A's completion callback is still held.
    root.launcher.processes[0] = None
    root.launcher._spawn_process(message_b, 0)
    process_b = root.launcher.processes[0]
    assert process_b is not process_a

    process_a.end_time = datetime.datetime.now()
    root.launcher._process_finished(process_a, 0)
    assert root.launcher.processes[0] is process_b
    assert process_a.end_time is not None
    claim_a = queue.claim("A")
    assert claim_a["state"] == "finished"
    assert claim_a["start_time"] is not None
    assert claim_a["end_time"] == process_a.end_time
    assert queue.claim("B")["state"] == "started"


def test_empty_pop_does_not_consume_capacity(root, queue):
    deferred = root.poller.next()
    assert queue.pop(owner=root.poller.owner) is None
    assert not deferred.called
    assert root.launcher.processes == {}


def test_token_query_is_stable_across_reuse(root, queue):
    put(root, "j1", "A")
    assert status(root, "j1", claim="A")["currstate"] == "pending"
    cancel(root, "j1", claim="A")
    put(root, "j1", "B")
    assert status(root, "j1", claim="A")["currstate"] == "canceled"
    assert status(root, "j1", claim="B")["currstate"] == "pending"


def test_restart_requeues_unstarted_claim_with_same_token(config, queue):
    queue.add_claimed("s1", "A", _job="j1")
    message = queue.pop(owner="same-host")
    message["_project"] = "p1"
    message["_spider"] = message.pop("name")

    recovered = queue.recover_claims(owner="same-host")
    assert recovered["requeued"] == ["A"]
    remaining = queue.pop(owner="same-host")
    assert remaining.claim_id == "A"


def test_restart_finishes_claim_with_start_evidence(config, queue):
    queue.add_claimed("s1", "A", _job="j1")
    message = queue.pop(owner="same-host")
    message["_project"] = "p1"
    message["_spider"] = message.pop("name")
    queue.begin_start("A")
    queue.mark_started("A", datetime.datetime(2001, 2, 3, 4, 5, 6, 7))

    recovered = queue.recover_claims(owner="same-host")
    assert recovered["finished"] == ["A"]
    claim = queue.claim("A")
    assert claim["state"] == "finished"
    assert claim["start_time"] == datetime.datetime(2001, 2, 3, 4, 5, 6, 7)
    assert claim["end_time"] is not None


def test_restart_leaves_ambiguous_start_uncertain(config, queue):
    queue.add_claimed("s1", "A", _job="j1")
    message = queue.pop(owner="same-host")
    message["_project"] = "p1"
    message["_spider"] = message.pop("name")
    # Start was attempted, but the process never reported that it started.
    queue.begin_start("A")

    recovered = queue.recover_claims(owner="same-host")
    assert recovered["uncertain"] == ["A"]
    assert queue.count() == 0
    assert queue.claim("A")["state"] == "uncertain"


def test_poll_sees_row_taken_by_another_instance(root, queue):
    """Non-empty queue, but the row vanished under another poller: no slot, no process."""
    put(root, "j1", "A")
    deferred = root.poller.next()
    other = SqliteSpiderQueue(root.poller.config, "p1")
    other_message = other.pop(owner="other")
    assert other_message is not None

    result = root.poller.poll()
    assert result.called
    assert not deferred.called
    assert queue.count() == 0
    assert root.launcher.processes == {}

    # The token still identifies the winner's claim; the loser never invented a process.
    assert status(root, "j1", claim="A")["currstate"] == "pending"


def test_legacy_submission_without_token_still_works(root, queue):
    queue.add("s1", _job="j1")
    assert status(root, "j1", claim=None)["currstate"] == "pending"
    response = cancel(root, "j1")
    assert response["prevstate"] == "pending"
    assert queue.count() == 0


def test_schedule_returns_unique_claim_and_token_query(root, queue):
    first = schedule(root, jobid="j1", claim="A")
    second = schedule(root, jobid="j1", claim="B")
    assert first["claim"] == "A"
    assert second["claim"] == "B"

    assert status(root, "j1", claim="A")["currstate"] == "pending"
    assert status(root, "j1", claim="B")["currstate"] == "pending"


def test_cancel_receipt_is_stable_and_token_scoped(root, queue):
    put(root, "j1", "A")
    message = _message(queue, root)
    first = cancel(root, "j1", claim="A")
    second = cancel(root, "j1", claim="A")
    assert first["claim"] == "A"
    assert first["state"] == "canceled"
    assert second["state"] == "canceled"
    assert first["end_time"] is not None
    assert status(root, "j1", claim="A")["currstate"] == "canceled"

    put(root, "j1", "B")
    assert status(root, "j1", claim="B")["currstate"] == "pending"
    root.launcher._spawn_process(message, 0)
    assert root.launcher.processes == {}


def test_stop_after_start_marks_canceled_on_completion(root, queue):
    put(root, "j1", "A")
    root.launcher._spawn_process(_message(queue, root), 0)
    process_a = root.launcher.processes[0]
    process_a.transport = type("Transport", (), {"signalProcess": lambda self, signal: None})()

    response = cancel(root, "j1", claim="A")
    assert response["state"] == "cancel_requested"
    assert queue.claim("A")["state"] == "cancel_requested"

    process_a.processEnded(failure.Failure(error.ProcessTerminated(1)))
    claim = queue.claim("A")
    assert claim["state"] == "canceled"
    assert claim["start_time"] == process_a.start_time
    assert claim["end_time"] == process_a.end_time
    assert root.launcher.processes == {}


def _message(queue, root):
    message = queue.pop(owner=root.poller.owner)
    message["_project"] = "p1"
    message["_spider"] = message.pop("name")
    return message


def _spawn_b(root, queue):
    message = _message(queue, root)
    root.launcher._spawn_process(message, 0)
    return root.launcher.processes[0]
