from zope.interface import implementer

from scrapyd import sqlite
from scrapyd.interfaces import ISpiderQueue


@implementer(ISpiderQueue)
class SqliteSpiderQueue:
    def __init__(self, config, project, table="spider_queue"):
        self.project = project
        self.q = sqlite.initialize(sqlite.JsonSqlitePriorityQueue, config, project, table)
        self.q.project = project

    def add(self, name, priority=0.0, **spider_args):
        message = spider_args.copy()
        message["name"] = name
        self.q.put(message, priority=priority)

    def add_claimed(self, name, claim_id, priority=0.0, **spider_args):
        message = spider_args.copy()
        message["name"] = name
        self.q.put_claimed(claim_id, message, priority=priority)

    def pop(self, claim_id=None, owner=None):
        return self.q.pop(claim_id=claim_id, owner=owner)

    def count(self):
        return len(self.q)

    def list(self):
        return [message for message, _ in self.q]

    def remove(self, func):
        return self.q.remove(func)

    def clear(self):
        self.q.clear()

    def claims(self, job=None, states=None):
        return self.q.list_claims(project=self.project, job=job, states=states)

    def claim(self, claim_id):
        return self.q.get_claim(claim_id)

    def cancel_claim(self, claim_id, signal=None):
        return self.q.cancel_claim(claim_id, signal=signal)

    def begin_start(self, claim_id):
        return self.q.begin_start(claim_id)

    def mark_started(self, claim_id, start_time=None):
        return self.q.mark_started(claim_id, start_time)

    def abort_start(self, claim_id):
        return self.q.abort_start(claim_id)

    def mark_start_uncertain(self, claim_id, error=None):
        return self.q.mark_start_uncertain(claim_id, error=error)

    def finish_claim(self, claim_id, end_time=None, start_time=None, error=None):
        return self.q.finish_claim(claim_id, end_time=end_time, start_time=start_time, error=error)

    def mark_uncertain(self, claim_id, error=None):
        return self.q.mark_uncertain(claim_id, error=error)

    def requeue_claim(self, claim_id, message=None):
        return self.q.requeue_claim(claim_id, message=message)

    def remove_claim(self, claim_id):
        return self.q.remove_queued_claim(claim_id)

    def recover_claims(self, owner=None):
        return self.q.recover_claims(owner=owner)
