"""
Persistent three-way reconciliation ledger.

Two reviewers branch off the same manuscript.  One may detach a specimen from
one list and re-attach it on another path, while the other adds a measurement
through another, still valid reference.  A merge that reconciles by visible
index or by display name can attach that measurement to the next specimen with
the same name.  Everything in this module is therefore keyed on a stable entity
identity, never on position or on an equal-valued name.

All state is built from :mod:`pyrsistent` persistent collections.  Every commit
and every ledger snapshot is immutable and stays queryable forever: removing a
mount only touches that one mount, withdrawing a local decision never erases
signed work made elsewhere, and long branches that only touch a few identities
pay for the changed nodes instead of copying the whole manuscript.
"""

from pyrsistent import PClass, field, pmap_field, pset_field, pmap, pset, v
from pyrsistent._pmap import PMap
from pyrsistent._pvector import PVector


class ReconciliationError(Exception):
    """Raised when a ledger operation references unknown history."""


class Commit(PClass):
    """One signed revision in a reviewer branch."""
    id = field(type=str, mandatory=True)
    parent = field(type=(str, type(None)), initial=None)
    author = field(type=str, mandatory=True)
    message = field(type=str, initial='')


class MountChange(PClass):
    """A decision about one named mount of an entity.

    ``kind`` is one of ``add``, ``remove`` or ``move``.  ``path`` is the path
    in effect after the commit and ``old_path`` records where the mount used to
    live, so a directory move never rewrites the history of another branch.
    ``name`` optionally records the entity's display name at first insertion.
    """
    kind = field(type=str, mandatory=True)
    path = field(type=(tuple, type(None)), initial=None)
    old_path = field(type=(tuple, type(None)), initial=None)
    name = field(type=str, initial='')


class MeasurementChange(PClass):
    """A measurement fact, carrying the commit that authored it."""
    name = field(type=str, mandatory=True)
    value = field(mandatory=True)
    source_commit = field(type=str, mandatory=True)
    author = field(type=str, mandatory=True)


class CommitDiff(PClass):
    """Everything a single commit changes, keyed by stable entity id.

    ``mounts`` maps an entity id to the ordered mount changes applied in this
    commit (a single commit may detach one reference and attach another).
    """
    mounts = pmap_field(str, PVector)
    measurements = pmap_field(str, MeasurementChange)
    tombstones = pset_field(str)


class MeasurementRecord(PClass):
    """A measurement as seen in an entity snapshot, with full provenance."""
    name = field(type=str, mandatory=True)
    value = field(mandatory=True)
    source_commit = field(type=str, mandatory=True)
    author = field(type=str, mandatory=True)


class EntityState(PClass):
    """An entity's state at one particular commit.

    Identity is the stable ``entity_id``; two entities sharing a display name
    stay distinct.  ``alive`` is false once the entity itself is withdrawn, but
    the withdrawn state is retained for audit instead of being destroyed.
    """
    entity_id = field(type=str, mandatory=True)
    name = field(type=str, initial='')
    alive = field(type=bool, initial=True)
    mounts = pset_field(tuple)
    measurements = pmap_field(str, MeasurementRecord)
    disputed = field(type=bool, initial=False)


class EntityConflict(PClass):
    """A disagreement the three-way merge cannot decide automatically."""
    entity_id = field(type=str, mandatory=True)
    reason = field(type=str, mandatory=True)
    left = field(type=(PClass, type(None)), initial=None)
    right = field(type=(PClass, type(None)), initial=None)


class ReconciliationReport(PClass):
    """Result of a three-way reconciliation between two branches."""
    base = field(type=str, mandatory=True)
    left = field(type=str, mandatory=True)
    right = field(type=str, mandatory=True)
    entities = pmap_field(str, EntityState)
    conflicts = pmap_field(str, EntityConflict)
    merged_diffs = pmap_field(str, CommitDiff)


def _empty_diff():
    return CommitDiff(mounts=pmap(), measurements=pmap(), tombstones=pset())


def _as_mount_changes(changes):
    """Normalize a MountChange or an iterable of them into an ordered vector."""
    if changes is None:
        return None
    if isinstance(changes, MountChange):
        return v(changes)
    return v(*changes)


class ReconciliationLedger(PClass):
    """Persistent ledger of reviewer branches and their revisions.

    Do not instantiate directly; use :func:`reconciliation_ledger`.  Every
    mutating method returns a new ledger while the previous snapshot stays
    valid, so any earlier manuscript or accepted product can be reopened.
    """
    commits = field(type=PMap, mandatory=True)
    diffs = field(type=PMap, mandatory=True)
    heads = field(type=PMap, mandatory=True)
    root = field(type=str, mandatory=True)

    def _require_commit(self, commit_id):
        if commit_id not in self.commits:
            raise ReconciliationError('unknown commit: {0}'.format(commit_id))
        return self.commits[commit_id]

    def _require_branch(self, branch):
        if branch not in self.heads:
            raise ReconciliationError('unknown branch: {0}'.format(branch))
        return self.heads[branch]

    def branch(self, name, start=None):
        """Open a new branch at ``start`` (default: the root commit).

        ``start`` may be a commit id or the name of an existing branch.
        """
        if name in self.heads:
            raise ReconciliationError('branch already exists: {0}'.format(name))
        if start is None:
            start = self.root
        elif start in self.heads:
            start = self.heads[start]
        else:
            start = self._require_commit(start).id
        return self.set(heads=self.heads.set(name, start))

    def commit(self, branch, commit_id, author, message='',
               mounts=None, measurements=None, tombstones=None):
        """Record a new revision on ``branch`` and return the new ledger.

        ``mounts`` maps a stable entity id to a :class:`MountChange`,
        ``measurements`` maps it to a :class:`MeasurementChange` and
        ``tombstones`` is the set of entities whose complete withdrawal is
        requested.  All keys are stable entity ids, so equal-named entities can
        never be confused with each other.
        """
        parent = self._require_branch(branch)
        if commit_id in self.commits:
            raise ReconciliationError('commit already exists: {0}'.format(commit_id))

        normalized_mounts = {}
        for entity_id, changes in (mounts or {}).items():
            normalized_mounts[entity_id] = _as_mount_changes(changes)

        diff = CommitDiff(
            mounts=pmap(normalized_mounts),
            measurements=pmap(measurements or {}),
            tombstones=pset(tombstones or ()))
        commit = Commit(id=commit_id, parent=parent, author=author, message=message)
        return self.set(
            commits=self.commits.set(commit_id, commit),
            diffs=self.diffs.set(commit_id, diff),
            heads=self.heads.set(branch, commit_id))

    def _ancestry(self, commit_id):
        """Return the commit chain root-first, including ``commit_id``."""
        chain = []
        current = commit_id
        while current is not None:
            self._require_commit(current)
            chain.append(current)
            current = self.commits[current].parent
        chain.reverse()
        return chain

    def _depth(self, commit_id):
        return len(self._ancestry(commit_id)) - 1

    def entity_at(self, commit_id, entity_id):
        """Replay history to obtain one entity's auditable state."""
        mounts = pset()
        measurements = pmap()
        name = ''
        alive = True
        for cid in self._ancestry(commit_id):
            diff = self.diffs.get(cid)
            if diff is None:
                continue

            for change in diff.mounts.get(entity_id, v()):
                if not name and change.name:
                    name = change.name
                if change.kind == 'add':
                    mounts = mounts.add(change.path)
                elif change.kind == 'remove':
                    mounts = mounts.discard(change.old_path or change.path)
                elif change.kind == 'move':
                    mounts = mounts.discard(change.old_path).add(change.path)
                else:
                    raise ReconciliationError(
                        'unknown mount change kind: {0}'.format(change.kind))

            measured = diff.measurements.get(entity_id)
            if measured is not None:
                record = MeasurementRecord(
                    name=measured.name, value=measured.value,
                    source_commit=measured.source_commit, author=measured.author)
                measurements = measurements.set(measured.name, record)

            if entity_id in diff.tombstones:
                alive = False

        return EntityState(entity_id=entity_id, name=name, alive=alive,
                           mounts=mounts, measurements=measurements)

    def entities_at(self, commit_id):
        """Every entity visible at a commit, mapped by stable identity."""
        entity_ids = set()
        for cid in self._ancestry(commit_id):
            diff = self.diffs.get(cid)
            if diff is None:
                continue
            entity_ids.update(diff.mounts.keys())
            entity_ids.update(diff.measurements.keys())
            entity_ids.update(diff.tombstones)
        return pmap({eid: self.entity_at(commit_id, eid) for eid in sorted(entity_ids)})

    def history(self, entity_id):
        """Provenance of one entity: every commit that touched it, oldest first."""
        touching = []
        for cid, diff in self.diffs.items():
            if (entity_id in diff.mounts or entity_id in diff.measurements
                    or entity_id in diff.tombstones):
                touching.append(cid)
        ordered = sorted(touching, key=lambda cid: (self._depth(cid), cid))
        return v(*(self.commits[cid] for cid in ordered))

    def reconcile(self, left_branch, right_branch, base=None):
        """Three-way reconciliation that keeps identity, provenance and conflicts.

        A mount withdrawn on one side only removes that one mount; independent
        references the other side kept remain valid.  Measurement edits made on
        both sides against the same base are reported as conflicts with both
        values retained for verification instead of being applied by index.
        A full-entity withdrawal that meets new independent facts on the other
        side is likewise reported, with both sides' work retained.
        """
        left_id = self._require_branch(left_branch)
        right_id = self._require_branch(right_branch)
        if base is None:
            base = self._merge_base(left_id, right_id)
        else:
            self._require_commit(base)

        base_entities = self.entities_at(base)
        left_entities = self.entities_at(left_id)
        right_entities = self.entities_at(right_id)
        ids = sorted(set(base_entities) | set(left_entities) | set(right_entities))

        merged = {}
        conflicts = {}
        for entity_id in ids:
            state, conflict = self._reconcile_entity(
                entity_id,
                base_entities.get(entity_id),
                left_entities.get(entity_id),
                right_entities.get(entity_id))
            merged[entity_id] = state
            if conflict is not None:
                conflicts[entity_id] = conflict

        return ReconciliationReport(
            base=base, left=left_id, right=right_id,
            entities=pmap(merged), conflicts=pmap(conflicts),
            merged_diffs=pmap({'reconciliation': self._diff_vs_base(base_entities, merged)}))

    def accept(self, branch, report, commit_id, author, message=''):
        """Record an accepted reconciliation as a new commit on ``branch``.

        The stored diff is recomputed against the branch head the commit is
        actually attached to, so accepting works on any branch while replaying
        to exactly the reconciled entity states.
        """
        parent = self._require_branch(branch)
        if commit_id in self.commits:
            raise ReconciliationError('commit already exists: {0}'.format(commit_id))
        diff = self._diff_vs_base(self.entities_at(parent), report.entities)
        commit = Commit(id=commit_id, parent=parent, author=author, message=message)
        return self.set(
            commits=self.commits.set(commit_id, commit),
            diffs=self.diffs.set(commit_id, diff),
            heads=self.heads.set(branch, commit_id))

    def _reconcile_entity(self, entity_id, base_state, left_state, right_state):
        base_mounts = base_state.mounts if base_state else pset()
        left_mounts = left_state.mounts if left_state else pset()
        right_mounts = right_state.mounts if right_state else pset()
        base_meas = base_state.measurements if base_state else pmap()
        left_meas = left_state.measurements if left_state else pmap()
        right_meas = right_state.measurements if right_state else pmap()

        mounts = pset(base_mounts)
        conflict = None
        for path in sorted(set(base_mounts) | set(left_mounts) | set(right_mounts)):
            present_base = path in base_mounts
            present_left = path in left_mounts
            present_right = path in right_mounts
            if present_left == present_right:
                present = present_left
            elif present_left == present_base:
                present = present_right
            elif present_right == present_base:
                present = present_left
            else:
                conflict = EntityConflict(
                    entity_id=entity_id,
                    reason='mount {0!r} changed on both branches'.format(path),
                    left=MountChange(kind='add' if present_left else 'remove', path=path),
                    right=MountChange(kind='add' if present_right else 'remove', path=path))
                present = present_left
            if present:
                mounts = mounts.add(path)
            else:
                mounts = mounts.discard(path)

        measurements = pmap(base_meas)
        for key in sorted(set(base_meas) | set(left_meas) | set(right_meas)):
            b, l, r = base_meas.get(key), left_meas.get(key), right_meas.get(key)
            if l == r:
                chosen = l
            elif l == b:
                chosen = r
            elif r == b:
                chosen = l
            elif l is None or r is None:
                chosen = l or r
            else:
                conflict = EntityConflict(
                    entity_id=entity_id,
                    reason='measurement {0!r} edited on both branches'.format(key),
                    left=l, right=r)
                chosen = l
            if chosen is None:
                measurements = measurements.discard(key)
            else:
                measurements = measurements.set(key, chosen)

        alive, tombstone_conflict = self._reconcile_liveness(
            entity_id, base_state, left_state, right_state)
        if tombstone_conflict is not None:
            conflict = tombstone_conflict

        state = EntityState(
            entity_id=entity_id,
            name=(left_state or right_state or base_state).name,
            alive=alive, mounts=mounts, measurements=measurements,
            disputed=conflict is not None)
        return state, conflict

    def _reconcile_liveness(self, entity_id, base_state, left_state, right_state):
        left_dead = left_state is not None and not left_state.alive
        right_dead = right_state is not None and not right_state.alive
        if not left_dead and not right_dead:
            return True, None
        if left_dead and right_dead:
            return False, None

        if self._has_new_facts(base_state, left_state) or self._has_new_facts(base_state, right_state):
            return True, EntityConflict(
                entity_id=entity_id,
                reason='entity withdrawn on one branch while the other keeps adding facts',
                left=left_state, right=right_state)
        return False, None

    @staticmethod
    def _has_new_facts(base_state, other_state):
        if other_state is None or not other_state.alive:
            return False
        if base_state is None:
            return bool(other_state.mounts or other_state.measurements)
        return (other_state.measurements != base_state.measurements
                or other_state.mounts != base_state.mounts)

    def _diff_vs_base(self, base_entities, merged):
        mounts = {}
        measurements = {}
        tombstones = []
        for entity_id, state in merged.items():
            base_state = base_entities.get(entity_id)
            base_mounts = base_state.mounts if base_state else pset()
            base_meas = base_state.measurements if base_state else pmap()

            mount_changes = []
            for path in sorted(set(base_mounts) | set(state.mounts)):
                present_base = path in base_mounts
                present_merged = path in state.mounts
                if present_base == present_merged:
                    continue
                if present_merged:
                    mount_changes.append(MountChange(kind='add', path=path, name=state.name))
                else:
                    mount_changes.append(MountChange(kind='remove', old_path=path))
            if mount_changes:
                mounts[entity_id] = v(*mount_changes)

            for key in sorted(set(base_meas) | set(state.measurements)):
                record = state.measurements.get(key)
                if record is not None and record != base_meas.get(key):
                    measurements[entity_id] = MeasurementChange(
                        name=record.name, value=record.value,
                        source_commit=record.source_commit, author=record.author)

            if not state.alive and (base_state is None or base_state.alive):
                tombstones.append(entity_id)

        return CommitDiff(mounts=pmap(mounts),
                          measurements=pmap(measurements),
                          tombstones=pset(tombstones))

    def _merge_base(self, left_id, right_id):
        right_set = set(self._ancestry(right_id))
        for cid in reversed(self._ancestry(left_id)):
            if cid in right_set:
                return cid
        raise ReconciliationError('branches have no common ancestor')


def reconciliation_ledger(root_commit='root', author='curator',
                          message='initial manuscript'):
    """Create an empty ledger with one root commit and its ``main`` branch."""
    commit = Commit(id=root_commit, parent=None, author=author, message=message)
    return ReconciliationLedger(
        commits=pmap({root_commit: commit}),
        diffs=pmap({root_commit: _empty_diff()}),
        heads=pmap({'main': root_commit}),
        root=root_commit)
