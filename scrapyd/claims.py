"""Durable claims for jobs taken from a shared spider queue.

A spider queue is shared by every Scrapyd instance that points at the same database.  Taking a
message from that queue and starting a process are two separate steps, so a message can be in a
state where it is no longer in the queue but has no process yet.  The claim table in this module
records that state durably and gives every submission its own token, so a later submission that
reuses the same job ID is not confused with the earlier one.
"""

QUEUED = "queued"
CLAIMED = "claimed"
REQUEUED = "requeued"
STARTING = "starting"
STARTED = "started"
CANCEL_REQUESTED = "cancel_requested"
CANCELED = "canceled"
FINISHED = "finished"
UNCERTAIN = "uncertain"
FAILED = "failed"

ACTIVE_STATES = frozenset({QUEUED, CLAIMED, REQUEUED, STARTING, STARTED, CANCEL_REQUESTED})
UNSTARTED_STATES = frozenset({QUEUED, CLAIMED, REQUEUED})
TERMINAL_STATES = frozenset({CANCELED, FINISHED, FAILED, UNCERTAIN})


class ClaimedMessage(dict):
    """A queue message that also carries the token of this particular claim.

    It deliberately behaves like the original ``dict`` (including comparing equal to it), because
    existing queue and launcher integrations consume messages as dictionaries.  The claim fields
    are available as attributes and, for convenience, through the usual claim keys, without adding
    them to the dictionary that is turned into ``scrapy crawl`` arguments.
    """

    _CLAIM_KEYS = frozenset({"_claim", "_claim_id", "claim", "claim_id", "claim_token", "lease", "lease_id"})

    def __init__(self, message, claim_id, owner=None, state=CLAIMED):
        super().__init__(message)
        self.claim_id = claim_id
        self.claim = claim_id
        self.claim_token = claim_id
        self.lease = claim_id
        self.claim_owner = owner
        self.claim_state = state

    def __getitem__(self, key):
        if key in self._CLAIM_KEYS and not super().__contains__(key):
            return self.claim_id
        if key == "_claim_owner" and not super().__contains__(key):
            return self.claim_owner
        if key == "_claim_state" and not super().__contains__(key):
            return self.claim_state
        return super().__getitem__(key)

    def get(self, key, default=None):
        try:
            return self[key]
        except KeyError:
            return default

    def copy(self):
        return type(self)(self, self.claim_id, owner=self.claim_owner, state=self.claim_state)

    def __contains__(self, key):
        return super().__contains__(key) or key in self._CLAIM_KEYS or key in {"_claim_owner", "_claim_state"}


def is_internal_key(key):
    """Whether a message key is Scrapyd bookkeeping, rather than a spider argument."""
    return key in ClaimedMessage._CLAIM_KEYS or key in {
        "_claim_owner",
        "_claim_state",
        "_project",
        "_spider",
        "_version",
        "settings",
        "name",
        "_job",
    }


def public_state(claim):
    """Return the externally visible state for a claim record."""
    state = claim["state"]
    if state in (QUEUED, CLAIMED, REQUEUED, STARTING):
        return "pending"
    if state == STARTED:
        return "running"
    if state == CANCEL_REQUESTED:
        return "running" if claim.get("started_at") else "cancel_requested"
    if state == FINISHED:
        return "finished"
    if state == CANCELED:
        return "canceled"
    if state == UNCERTAIN:
        return "unknown"
    if state == FAILED:
        return "failed"
    return state
