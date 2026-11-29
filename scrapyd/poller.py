import socket

from twisted.internet.defer import DeferredQueue, inlineCallbacks, maybeDeferred
from zope.interface import implementer

from scrapyd.interfaces import IPoller
from scrapyd.utils import get_spider_queues


def get_owner_id(config):
    """Return a stable identity for this Scrapyd instance's claim records.

    The default is the host name, so that claims left by a previous process on the same host can
    be recovered after a restart.  Set ``claim_owner`` to distinguish multiple instances that
    deliberately share a host and a queue.
    """
    return config.get("claim_owner", "") or socket.gethostname()


@implementer(IPoller)
class QueuePoller:
    def __init__(self, config):
        self.config = config
        self.owner = get_owner_id(config)
        self.update_projects()
        self.recover()
        self.dq = DeferredQueue()

    @inlineCallbacks
    def poll(self):
        for project, queue in self.queues.items():
            while (yield maybeDeferred(queue.count)):
                # If the "waiting" backlog is empty (that is, if the maximum number of Scrapy processes are running):
                if not self.dq.waiting:
                    return
                message = yield maybeDeferred(queue.pop, owner=self.owner)
                # The queue can report rows that another Scrapyd instance has already claimed.  The
                # pop then returns None, and this pass must not consume capacity or report a process.
                if message is None:
                    break
                message["_project"] = project
                message["_spider"] = message.pop("name")
                # Pop a dummy item from the "waiting" backlog. and fire the message's callbacks.
                self.dq.put(message)

    def next(self):
        """
        Add a dummy item to the "waiting" backlog (based on Twisted's implementation of DeferredQueue).
        """
        return self.dq.get()

    def update_projects(self):
        self.queues = get_spider_queues(self.config)

    def recover(self):
        """Recover durable claims left behind by a previous Scrapyd process.

        Recovery is scoped to this instance's stable owner identity, so one instance sharing a
        queue with another live instance does not requeue that instance's in-flight claims.
        """
        for queue in self.queues.values():
            recover_claims = getattr(queue, "recover_claims", None)
            if recover_claims is not None:
                recover_claims(owner=self.owner)

    def claims(self, project, job=None):
        queue = self.queues.get(project)
        if queue is None:
            return []
        claims = getattr(queue, "claims", None)
        return claims(job=job) if claims is not None else []

    def claim(self, project, claim_id):
        queue = self.queues.get(project)
        if queue is None:
            return None
        claim = getattr(queue, "claim", None)
        return claim(claim_id) if claim is not None else None
