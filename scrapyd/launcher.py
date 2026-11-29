import datetime
import multiprocessing
import sys
from itertools import chain
from twisted.application.service import Service
from twisted.internet import defer, error, protocol, reactor
from twisted.logger import Logger

from scrapyd import __version__
from scrapyd.exceptions import LauncherError
from scrapyd.interfaces import IEnvironment, IJobStorage, IPoller

log = Logger()


def get_crawl_args(message):
    """Return the command-line arguments to use for the scrapy crawl process
    that will be started for this message
    """
    copied = message.copy()
    del copied["_project"]

    return [
        copied.pop("_spider"),
        *chain.from_iterable(["-s", f"{key}={value}"] for key, value in copied.pop("settings", {}).items()),
        *chain.from_iterable(["-a", f"{key}={value}"] for key, value in copied.items()),  # spider arguments
    ]


def get_message_claim_id(message):
    """Return the claim token attached to a message, if the queue implementation provides one."""
    if not hasattr(message, "get"):
        return None
    return getattr(message, "claim_id", None) or message.get("_claim")


class Launcher(Service):
    name = "launcher"

    def __init__(self, config, app):
        self.processes = {}
        self.finished = app.getComponent(IJobStorage)
        self.max_proc = self._get_max_proc(config)
        self.runner = config.get("runner", "scrapyd.runner")
        self.app = app

    def startService(self):
        log.info(
            "Scrapyd {version} started: max_proc={max_proc!r}, runner={runner!r}",
            version=__version__,
            max_proc=self.max_proc,
            runner=self.runner,
            log_system="Launcher",
        )
        for slot in range(self.max_proc):
            self._get_message(slot)

    def _get_message(self, slot):
        poller = self.app.getComponent(IPoller)
        poller.next().addCallback(self._spawn_process, slot)
        log.debug("Process slot {slot} ready", slot=slot)

    def _get_queue(self, project):
        poller = self.app.getComponent(IPoller)
        return poller.queues.get(project)

    @staticmethod
    def _claim_id(message):
        return get_message_claim_id(message)

    def _begin_claim(self, message, project):
        claim_id = self._claim_id(message)
        if claim_id is None:
            return True
        queue = self._get_queue(project)
        begin_start = getattr(queue, "begin_start", None)
        if begin_start is None:
            return True
        return begin_start(claim_id)

    def _abort_claim(self, claim_id, project, error):
        if claim_id is None:
            return
        queue = self._get_queue(project)
        abort_start = getattr(queue, "abort_start", None)
        if abort_start is not None and abort_start(claim_id):
            return
        mark_start_uncertain = getattr(queue, "mark_start_uncertain", None)
        if mark_start_uncertain is not None:
            mark_start_uncertain(claim_id, error=error)
            return
        mark_uncertain = getattr(queue, "mark_uncertain", None)
        if mark_uncertain is not None:
            mark_uncertain(claim_id, error=error)

    def _mark_started(self, message, project, start_time):
        claim_id = self._claim_id(message)
        if claim_id is None:
            return True
        queue = self._get_queue(project)
        mark_started = getattr(queue, "mark_started", None)
        if mark_started is None:
            return True
        return mark_started(claim_id, start_time)

    def _finish_claim(self, process, end_time):
        claim_id = getattr(process, "claim_id", None)
        if claim_id is None:
            return
        queue = self._get_queue(process.project)
        finish_claim = getattr(queue, "finish_claim", None)
        if finish_claim is not None:
            finish_claim(claim_id, end_time=end_time, start_time=process.start_time)

    def _spawn_process(self, message, slot):
        project = message["_project"]
        environment = self.app.getComponent(IEnvironment)
        message.setdefault("settings", {})
        message["settings"].update(environment.get_settings(message))

        if not self._begin_claim(message, project):
            log.info(
                "Job canceled before start: project={project!r} job={job!r}",
                project=project,
                job=message.get("_job"),
                log_system="Launcher",
            )
            self._get_message(slot)
            return

        env = environment.get_environment(message, slot)
        args = [sys.executable, "-m", self.runner, "crawl", *get_crawl_args(message)]

        process = ScrapyProcessProtocol(project, message["_spider"], message["_job"], env, args)
        process.claim_id = self._claim_id(message)
        process.deferred.addBoth(self._process_finished, slot)

        try:
            reactor.spawnProcess(process, sys.executable, args=args, env=env)
        except OSError as e:
            self._abort_claim(process.claim_id, project, str(e))
            raise LauncherError(f"{e}: args={args!r}") from e

        started = self._mark_started(message, project, process.start_time)
        self.processes[slot] = process
        if not started:
            # A cancel landed after the spawn gate but before start evidence was recorded.  The
            # process exists, so the stop goes only to it; it is not requeued or duplicated.
            process.transport.signalProcess("INT" if sys.platform != "win32" else 21)
        log.debug("Process slot {slot} occupied", slot=slot)

    def _process_finished(self, _, slot):
        process = self.processes.get(slot)
        if process is None or process is not _:
            # A late callback from a process whose slot has since been reused.  It still gets its
            # own finish time and record, but must not touch the newer occupant.
            if not isinstance(_, ScrapyProcessProtocol):
                return
            process = _
            if getattr(process, "finished", False):
                return
            process.finished = True
            if process.end_time is None:
                process.end_time = datetime.datetime.now()
            self._finish_claim(process, process.end_time)
            if process not in self.finished:
                self.finished.add(process)
            return

        if getattr(process, "finished", False):
            return
        process.finished = True
        self.processes.pop(slot, None)
        process.end_time = datetime.datetime.now()
        self._finish_claim(process, process.end_time)
        self.finished.add(process)
        log.debug("Process slot {slot} vacated", slot=slot)

        self._get_message(slot)

    def _get_max_proc(self, config):
        max_proc = config.getint("max_proc", 0)
        if max_proc:
            return max_proc

        try:
            cpus = multiprocessing.cpu_count()
        except NotImplementedError:  # Windows 17520a3
            cpus = 1
        return cpus * config.getint("max_proc_per_cpu", 4)


# https://docs.twisted.org/en/stable/api/twisted.internet.protocol.ProcessProtocol.html
class ScrapyProcessProtocol(protocol.ProcessProtocol):  # noqa: PLW1641 missing __hash__ method
    def __init__(self, project, spider, job, env, args):
        self.project = project
        self.spider = spider
        self.job = job
        self.pid = None
        self.start_time = datetime.datetime.now()
        self.end_time = None
        self.args = args
        self.env = env
        self.deferred = defer.Deferred()

    # For equality assertions in tests.
    def __eq__(self, other):
        return (
            self.project == other.project
            and self.spider == other.spider
            and self.job == other.job
            and self.pid == other.pid
            and self.start_time == other.start_time
            and self.end_time == other.end_time
            and self.args == other.args
            and self.env == other.env
        )

    # For error messages in tests.
    def __repr__(self):
        return (
            f"ScrapyProcessProtocol(project={self.project} spider={self.spider} job={self.job} pid={self.pid} "
            f"start_time={self.start_time} end_time={self.end_time} args={self.args} env={self.env})"
        )

    def outReceived(self, data):
        log.info(data.rstrip(), log_system=f"Launcher,{self.pid}/stdout")

    def errReceived(self, data):
        log.error(data.rstrip(), log_system=f"Launcher,{self.pid}/stderr")

    def connectionMade(self):
        self.pid = self.transport.pid
        self.log("info", "Process started:")

    # https://docs.twisted.org/en/stable/core/howto/process.html#things-that-can-happen-to-your-processprotocol
    def processEnded(self, status):
        if isinstance(status.value, error.ProcessDone):
            self.log("info", "Process finished:")
        else:
            self.log("error", f"Process died: exitstatus={status.value.exitCode!r}")
        self.deferred.callback(self)

    def log(self, level, action):
        getattr(log, level)(
            "{action} project={project!r} spider={spider!r} job={job!r} pid={pid!r} args={args!r}",
            action=action,
            project=self.project,
            spider=self.spider,
            job=self.job,
            pid=self.pid,
            args=self.args,
        )
