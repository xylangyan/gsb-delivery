from __future__ import annotations

import datetime
import functools
import json
import os
import sys
import traceback
import uuid
import zipfile
from collections import defaultdict
from io import BytesIO
from subprocess import PIPE, Popen
from typing import ClassVar

from twisted.logger import Logger
from twisted.web import error, http, resource

from scrapyd.exceptions import EggNotFoundError, ProjectNotFoundError, RunnerError

log = Logger()


def get_claim_fields(txrequest):
    """Return claim-scoped identifiers from a request, if present.

    These parameters are optional so that existing clients that only know about ``project`` and
    ``job`` keep working.  The claim token disambiguates two submissions that reuse a job ID.
    """
    fields = {}
    for name in (b"claim", b"claim_id", b"_claim", b"lease", b"lease_id"):
        if name in txrequest.args:
            fields["claim_id"] = txrequest.args.pop(name)[0].decode()
            break
    for name in (b"owner", b"claim_owner"):
        if name in txrequest.args:
            fields["owner"] = txrequest.args.pop(name)[0].decode()
            break
    return fields


def param(
    decoded: str,
    *,
    dest: str | None = None,
    required: bool = True,
    default=None,
    multiple: bool = False,
    type=str,  # noqa: A002 like Click
):
    encoded = decoded.encode()
    if dest is None:
        dest = decoded

    def decorator(func):
        @functools.wraps(func)
        def wrapper(self, txrequest, *args, **kwargs):
            default_value = default() if callable(default) else default

            if encoded not in txrequest.args:
                if required:
                    raise error.Error(code=http.OK, message=b"'%b' parameter is required" % encoded)

                value = default_value
            else:
                values = (value.decode() if type is str else type(value) for value in txrequest.args.pop(encoded))
                try:
                    value = list(values) if multiple else next(values)
                except (UnicodeDecodeError, ValueError) as e:
                    raise error.Error(code=http.OK, message=b"%b is invalid: %b" % (encoded, str(e).encode())) from e

            kwargs[dest] = value

            return func(self, txrequest, *args, **kwargs)

        return wrapper

    return decorator


class SpiderList:
    cache: ClassVar = defaultdict(dict)

    def get(self, project, version, *, runner):
        """Return the ``scrapy list`` output for the project and version, using a cache if possible."""
        try:
            return self.cache[project][version]
        except KeyError:
            return self.set(project, version, runner=runner)

    def set(self, project, version, *, runner):
        """Calculate, cache and return the ``scrapy list`` output for the project and version, bypassing the cache."""

        env = os.environ.copy()
        env["PYTHONIOENCODING"] = "UTF-8"
        env["SCRAPY_PROJECT"] = project
        # If the version is not provided, then the runner uses the default version, determined by egg storage.
        if version:
            env["SCRAPYD_EGG_VERSION"] = version

        args = [sys.executable, "-m", runner, "list", "-s", "LOG_STDOUT=0"]
        process = Popen(args, stdout=PIPE, stderr=PIPE, env=env)
        stdout, stderr = process.communicate()
        if process.returncode:
            raise RunnerError((stderr or stdout or b"").decode())

        spiders = stdout.decode().splitlines()

        # Note: If the cache is empty, that doesn't mean that this is the project's only version; it simply means that
        # this is the first version called in this Scrapyd process.

        # Evict the return value of version=None calls, since we can't determine whether this version is the default
        # version (in which case we would overwrite it) or not (in which case we would keep it).
        self.cache[project].pop(None, None)
        self.cache[project][version] = spiders
        return spiders

    def delete(self, project, version=None):
        if version is None:
            self.cache.pop(project, None)
        else:
            # Evict the return value of version=None calls, since we can't determine whether this version is the
            # default version (in which case we would pop it) or not (in which case we would keep it).
            self.cache[project].pop(None, None)
            self.cache[project].pop(version, None)


spider_list = SpiderList()


# WebserviceResource
class WsResource(resource.Resource):
    """
    .. versionchanged:: 1.1.0
       Add ``node_name`` to the response in all subclasses.
    """

    json_encoder = json.JSONEncoder()

    def __init__(self, root):
        super().__init__()
        self.root = root

    def render(self, txrequest):
        try:
            data = super().render(txrequest)
        except Exception as e:  # noqa: BLE001
            log.failure("")

            if isinstance(e, error.Error):
                txrequest.setResponseCode(int(e.status))

            if self.root.debug:
                return traceback.format_exc().encode()

            message = e.message.decode() if isinstance(e, error.Error) else f"{type(e).__name__}: {e}"
            data = {"status": "error", "message": message}
        else:
            if data is not None:
                data["status"] = "ok"

        if data is None:  # render_OPTIONS
            content = b""
        else:
            data["node_name"] = self.root.node_name
            content = self.json_encoder.encode(data).encode() + b"\n"
            txrequest.setHeader("Content-Type", "application/json")

        # https://developer.mozilla.org/en-US/docs/Web/HTTP/CORS#preflighted_requests
        txrequest.setHeader("Access-Control-Allow-Origin", "*")
        txrequest.setHeader("Access-Control-Allow-Methods", self.methods)
        txrequest.setHeader("Access-Control-Allow-Headers", "X-Requested-With")
        txrequest.setHeader("Content-Length", str(len(content)))
        return content

    def render_OPTIONS(self, txrequest):
        txrequest.setHeader("Allow", self.methods)
        txrequest.setResponseCode(http.NO_CONTENT)

    @functools.cached_property
    def methods(self):
        methods = ["OPTIONS", "HEAD"]
        if hasattr(self, "render_GET"):
            methods.append("GET")
        if hasattr(self, "render_POST"):
            methods.append("POST")
        return ", ".join(methods)


class DaemonStatus(WsResource):
    """
    .. versionadded:: 1.2.0
    """

    def render_GET(self, txrequest):
        return {
            "pending": sum(queue.count() for queue in self.root.poller.queues.values()),
            "running": len(self.root.launcher.processes),
            "finished": len(self.root.launcher.finished),
        }


class Schedule(WsResource):
    """
    .. versionchanged:: 1.2.0
       Add ``_version`` and ``jobid`` parameters.
    .. versionchanged:: 1.3.0
       Add ``priority`` parameter.
    """

    @param("project")
    @param("spider")
    @param("_version", dest="version", required=False, default=None)
    # See https://github.com/scrapy/scrapyd/pull/215
    @param("jobid", required=False, default=lambda: uuid.uuid1().hex)
    @param("priority", required=False, default=0, type=float)
    @param("setting", required=False, default=list, multiple=True)
    def render_POST(self, txrequest, project, spider, version, jobid, priority, setting):
        claim_fields = get_claim_fields(txrequest)
        if project not in self.root.poller.queues:
            raise error.Error(code=http.OK, message=b"project '%b' not found" % project.encode())

        if version and self.root.eggstorage.get(project, version) == (None, None):
            raise error.Error(code=http.OK, message=b"version '%b' not found" % version.encode())

        spiders = spider_list.get(project, version, runner=self.root.runner)
        if spider not in spiders:
            raise error.Error(code=http.OK, message=b"spider '%b' not found" % spider.encode())

        args = {key.decode(): values[0].decode() for key, values in txrequest.args.items()}
        if version is not None:
            args["_version"] = version

        claim_id = claim_fields.get("claim_id")
        self.root.scheduler.schedule(
            project,
            spider,
            priority=priority,
            settings=dict(s.split("=", 1) for s in setting),
            _job=jobid,
            _claim=claim_id,
            **args,
        )

        log.debug(
            "Job scheduled: project={project!r} spider={spider!r} job={job!r}",
            project=project,
            spider=spider,
            job=jobid,
        )

        result = {"jobid": jobid}
        if claim_id is not None:
            result["claim"] = claim_id
        return result


class Cancel(WsResource):
    @param("project")
    @param("job")
    # Instead of os.name, use sys.platform, which disambiguates Cygwin, which implements SIGINT not SIGBREAK.
    # https://cygwin.com/cygwin-ug-net/kill.html
    # https://github.com/scrapy/scrapy/blob/06f9c28/tests/test_crawler.py#L886
    #
    # Use the number 21 for SIGBREAK, because Twisted doesn't recognize "BREAK".
    # https://docs.twistedmatrix.com/en/stable/api/twisted.internet.process._BaseProcess.html#signalProcess
    # https://github.com/twisted/twisted/blob/b3a4d85/src/twisted/internet/process.py#L340
    @param("signal", required=False, default="INT" if sys.platform != "win32" else "21")
    def render_POST(self, txrequest, project, job, signal):
        claim_fields = get_claim_fields(txrequest)
        if project not in self.root.poller.queues:
            raise error.Error(code=http.OK, message=b"project '%b' not found" % project.encode())

        if signal.isdigit():
            signal = int(signal)

        queue = self.root.poller.queues[project]
        claim_id = claim_fields.get("claim_id")
        prevstate = None
        claim_receipt = None

        if claim_id is not None:
            claim_receipt = self._cancel_claim(queue, claim_id, signal)
            if claim_receipt is None:
                # A token that this queue doesn't know must not turn into a job-wide legacy
                # cancellation that could hit a different round of the same business ID.
                log.debug(
                    "Unknown claim: project={project!r} job={job!r} claim={claim_id!r}",
                    project=project,
                    job=job,
                    claim_id=claim_id,
                )
                return {"prevstate": None, "claim": claim_id, "state": None}
        else:
            # Without a token, prefer this instance's newest active claim for the job.  This keeps
            # a canceled-but-not-yet-registered job from looking "not found" to the operator.
            claim_receipt = self._cancel_unclaimed(queue, project, job, signal)

        if claim_receipt is not None:
            prevstate = claim_receipt.get("prevstate")

        if claim_receipt is None or claim_receipt.get("state") in ("finished", "failed", "uncertain"):
            # Legacy cancellation path, for compatibility with clients that don't send a claim.
            # A canceled claim found by job ID is already terminal, so it likewise avoids a
            # job-wide removal that could hit a later round with the same business ID.
            if queue.remove(lambda message: message["_job"] == job):
                if prevstate is None:
                    prevstate = "pending"
        elif claim_receipt.get("state") in ("canceled", "cancel_requested"):
            remove_claim = getattr(queue, "remove_claim", None)
            if remove_claim is not None:
                remove_claim(claim_id or claim_receipt.get("claim_id"))

        for process in self.root.launcher.processes.values():
            if process.project != project or process.job != job:
                continue
            process_claim_id = getattr(process, "claim_id", None)
            if claim_id is not None and process_claim_id not in (None, claim_id):
                continue
            if claim_receipt is not None:
                receipt_claim_id = claim_id or claim_receipt.get("claim_id")
                if receipt_claim_id is not None and process_claim_id not in (None, receipt_claim_id):
                    continue
            process.transport.signalProcess(signal)
            prevstate = "running"

        log.debug(
            "Job canceled: project={project!r} job={job!r} prevstate={prevstate!r}",
            project=project,
            job=job,
            prevstate=prevstate,
        )

        result = {"prevstate": prevstate}
        if claim_receipt is not None:
            result["claim"] = claim_id or claim_receipt.get("claim_id")
            result["state"] = claim_receipt.get("state")
            for key in ("canceled_at", "cancel_requested_at", "end_time", "started"):
                value = claim_receipt.get(key)
                if isinstance(value, datetime.datetime):
                    value = str(value)
                result[key] = value
        return result

    @staticmethod
    def _cancel_claim(queue, claim_id, signal):
        cancel_claim = getattr(queue, "cancel_claim", None)
        if cancel_claim is None:
            return None
        changed, claim = cancel_claim(claim_id, signal=signal)
        if claim is None:
            return None
        if claim.get("started_at") is not None:
            prevstate = "running"
        elif claim.get("state") == "canceled":
            prevstate = "pending"
        else:
            prevstate = None
        return {
            "claim_id": claim.get("claim_id", claim_id),
            "state": claim.get("state"),
            "prevstate": prevstate,
            "canceled_at": claim.get("canceled_at"),
            "cancel_requested_at": claim.get("cancel_requested_at"),
            "end_time": claim.get("end_time"),
            "started": bool(claim.get("started_at")),
            "changed": bool(changed),
        }

    @staticmethod
    def _cancel_unclaimed(queue, project, job, signal):
        claims = getattr(queue, "claims", None)
        if claims is None:
            return None

        candidates = claims(job=job)
        for claim in reversed(candidates):
            if claim.get("state") in ("claimed", "requeued", "starting", "started", "cancel_requested"):
                return Cancel._cancel_claim(queue, claim["claim_id"], signal)
        return None


class AddVersion(WsResource):
    @param("project")
    @param("version")
    @param("egg", type=bytes)
    def render_POST(self, txrequest, project, version, egg):
        if not zipfile.is_zipfile(BytesIO(egg)):
            raise error.Error(
                code=http.OK, message=b"egg is not a ZIP file (if using curl, use egg=@path not egg=path)"
            )

        self.root.eggstorage.put(BytesIO(egg), project, version)
        self.root.update_projects()

        spiders = spider_list.set(project, version, runner=self.root.runner)
        return {"project": project, "version": version, "spiders": len(spiders)}


class ListProjects(WsResource):
    def render_GET(self, txrequest):
        return {"projects": self.root.scheduler.list_projects()}


class ListVersions(WsResource):
    @param("project")
    def render_GET(self, txrequest, project):
        return {"versions": self.root.eggstorage.list(project)}


class ListSpiders(WsResource):
    """
    .. versionchanged:: 1.2.0
       Add ``_version`` parameter.
    """

    @param("project")
    @param("_version", dest="version", required=False, default=None)
    def render_GET(self, txrequest, project, version):
        if project not in self.root.poller.queues:
            raise error.Error(code=http.OK, message=b"project '%b' not found" % project.encode())

        if version and self.root.eggstorage.get(project, version) == (None, None):
            raise error.Error(code=http.OK, message=b"version '%b' not found" % version.encode())

        return {"spiders": spider_list.get(project, version, runner=self.root.runner)}


class Status(WsResource):
    """
    .. versionadded:: 1.5.0
    """

    @param("job")
    @param("project", required=False)
    def render_GET(self, txrequest, job, project):
        claim_fields = get_claim_fields(txrequest)
        claim_id = claim_fields.get("claim_id")
        queues = self.root.poller.queues
        if project is not None and project not in queues:
            raise error.Error(code=http.OK, message=b"project '%b' not found" % project.encode())

        result = {"currstate": None}

        if claim_id is not None:
            claim = self._find_claim(queues, project, claim_id)
            if claim is None:
                # A token-scoped query must not fall back to another round's job record.
                result["claim"] = claim_id
                return result
            result["currstate"] = self._claim_state(claim)
            result["claim"] = claim_id
            return result

        for finished in self.root.launcher.finished:
            if (project is None or finished.project == project) and finished.job == job:
                result["currstate"] = "finished"
                return result

        for process in self.root.launcher.processes.values():
            if (project is None or process.project == project) and process.job == job:
                result["currstate"] = "running"
                return result

        for queue_name in queues if project is None else [project]:
            for message in queues[queue_name].list():
                if message["_job"] == job:
                    result["currstate"] = "pending"
                    return result

        # Checked last, so that a repeat query doesn't count a queued row from another round.
        if claim_id is None:
            claim = self._find_latest_claim(queues, project, job)
            if claim is not None:
                result["currstate"] = self._claim_state(claim)
                result["claim"] = claim["claim_id"]
                return result

        return result

    @staticmethod
    def _find_claim(queues, project, claim_id):
        for queue in queues.values():
            get_claim = getattr(queue, "claim", None)
            if get_claim is None:
                continue
            claim = get_claim(claim_id)
            if claim is not None and (project is None or claim["project"] == project):
                return claim
        return None

    @staticmethod
    def _find_latest_claim(queues, project, job):
        candidates = []
        for queue in queues.values():
            claims = getattr(queue, "claims", None)
            if claims is not None:
                candidates.extend(claims(job=job))
        if project is not None:
            candidates = [claim for claim in candidates if claim["project"] == project]
        if not candidates:
            return None
        return max(candidates, key=lambda claim: (claim.get("claimed_at") or claim.get("created_at"), claim["claim_id"]))

    @staticmethod
    def _claim_state(claim):
        state = claim["state"]
        if state in ("queued", "claimed", "requeued", "starting"):
            return "pending"
        if state in ("started", "cancel_requested"):
            return "running"
        if state == "finished":
            return "finished"
        if state == "canceled":
            return "canceled"
        if state == "uncertain":
            return "unknown"
        if state == "failed":
            return "failed"
        return state


class ListJobs(WsResource):
    """
    .. versionchanged:: 1.1.0
       Add ``start_time`` to running jobs in the response.
    .. versionchanged:: 1.2.0
       Add ``pid`` to running jobs in the response.
    .. versionchanged:: 1.3.0
       The ``project`` parameter is optional. Add ``project`` to all jobs in the response.
    .. versionchanged:: 1.4.0
       Add ``log_url`` and ``items_url`` to finished jobs in the response.
    .. versionchanged:: 1.5.0
       Add ``version``, ``settings`` and ``args`` to pending jobs in the response.
    """

    @param("project", required=False)
    def render_GET(self, txrequest, project):
        queues = self.root.poller.queues
        if project is not None and project not in queues:
            raise error.Error(code=http.OK, message=b"project '%b' not found" % project.encode())

        return {
            "pending": [
                {
                    "id": message["_job"],
                    "project": queue_name,
                    "spider": message["name"],
                    "version": message.get("_version"),
                    "settings": message.get("settings", {}),
                    "args": {k: v for k, v in message.items() if k not in ("name", "_job", "_version", "settings")},
                }
                for queue_name in (queues if project is None else [project])
                for message in queues[queue_name].list()
            ],
            "running": [
                {
                    "id": process.job,
                    "project": process.project,
                    "spider": process.spider,
                    "pid": process.pid,
                    "start_time": str(process.start_time),
                    "log_url": self.root.get_log_url(process),
                    "items_url": self.root.get_item_url(process),
                }
                for process in self.root.launcher.processes.values()
                if project is None or process.project == project
            ],
            "finished": [
                {
                    "id": finished.job,
                    "project": finished.project,
                    "spider": finished.spider,
                    "start_time": str(finished.start_time),
                    "end_time": str(finished.end_time),
                    "log_url": self.root.get_log_url(finished),
                    "items_url": self.root.get_item_url(finished),
                }
                for finished in self.root.launcher.finished
                if project is None or finished.project == project
            ],
        }


class DeleteProject(WsResource):
    @param("project")
    def render_POST(self, txrequest, project):
        self._delete_version(project)
        spider_list.delete(project)
        return {}

    def _delete_version(self, project, version=None):
        try:
            self.root.eggstorage.delete(project, version)
        except ProjectNotFoundError as e:
            raise error.Error(code=http.OK, message=b"project '%b' not found" % project.encode()) from e
        except EggNotFoundError as e:
            raise error.Error(code=http.OK, message=b"version '%b' not found" % version.encode()) from e
        else:
            self.root.update_projects()


class DeleteVersion(DeleteProject):
    @param("project")
    @param("version")
    def render_POST(self, txrequest, project, version):
        self._delete_version(project, version)
        spider_list.delete(project, version)
        return {}
