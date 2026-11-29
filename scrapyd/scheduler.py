from zope.interface import implementer

from scrapyd.interfaces import ISpiderScheduler
from scrapyd.utils import get_spider_queues


@implementer(ISpiderScheduler)
class SpiderScheduler:
    def __init__(self, config):
        self.config = config
        self.update_projects()

    def schedule(self, project, spider_name, priority=0.0, **spider_args):
        queue = self.queues[project]
        claim_id = spider_args.pop("_claim", None)
        if claim_id is None:
            queue.add(spider_name, priority=priority, **spider_args)
        else:
            add_claimed = getattr(queue, "add_claimed", None)
            if add_claimed is None:
                queue.add(spider_name, priority=priority, **spider_args)
            else:
                add_claimed(spider_name, claim_id, priority=priority, **spider_args)

    def list_projects(self):
        return list(self.queues)

    def update_projects(self):
        self.queues = get_spider_queues(self.config)
