"""On-disk versioned archive of snapshots and correction sheets.

A version is an immutable combination of one signed snapshot plus an ordered
list of correction sheets.  Snapshots and corrections are stored as separate
JSON documents and never rewritten, so every signed version stays queryable
with its original ratios and pruning results.
"""

import json
import os

from .model import Correction, RawProfile, apply_corrections, ComputedProfile


INDEX_FILENAME = "index.json"
SNAPSHOT_DIR = "snapshots"
CORRECTION_DIR = "corrections"


class Archive:
    """A directory holding raw snapshots, correction sheets and an index."""

    def __init__(self, directory):
        self.directory = os.path.abspath(directory)
        self.index_path = os.path.join(self.directory, INDEX_FILENAME)
        os.makedirs(os.path.join(self.directory, SNAPSHOT_DIR), exist_ok=True)
        os.makedirs(os.path.join(self.directory, CORRECTION_DIR), exist_ok=True)
        if not os.path.exists(self.index_path):
            self._write_index({"next_snapshot": 1, "next_correction": 1, "versions": []})

    @classmethod
    def open(cls, directory):
        archive = cls.__new__(cls)
        archive.directory = os.path.abspath(directory)
        archive.index_path = os.path.join(archive.directory, INDEX_FILENAME)
        if not os.path.exists(archive.index_path):
            raise FileNotFoundError("not an archive (missing %s): %s" % (INDEX_FILENAME, directory))
        return archive

    def _read_index(self):
        with open(self.index_path, "r", encoding="utf-8") as fp:
            return json.load(fp)

    def _write_index(self, index):
        tmp_path = self.index_path + ".tmp"
        with open(tmp_path, "w", encoding="utf-8") as fp:
            json.dump(index, fp, indent=2, sort_keys=True)
            fp.write("\n")
        os.replace(tmp_path, self.index_path)

    def add_snapshot(self, raw, label=""):
        """Sign and store a raw snapshot; returns its snapshot id."""

        index = self._read_index()
        snapshot_id = "snap-%04d" % index["next_snapshot"]
        index["next_snapshot"] += 1
        record = {"id": snapshot_id, "label": label, "raw": raw.to_dict()}
        path = os.path.join(self.directory, SNAPSHOT_DIR, snapshot_id + ".json")
        with open(path, "w", encoding="utf-8") as fp:
            json.dump(record, fp, indent=2, sort_keys=True)
            fp.write("\n")
        self._write_index(index)
        return snapshot_id

    def add_correction(self, correction, label=""):
        """Store a correction sheet; returns its correction id."""

        index = self._read_index()
        correction_id = "corr-%04d" % index["next_correction"]
        index["next_correction"] += 1
        record = {
            "id": correction_id,
            "label": label,
            "correction": correction.to_dict(),
        }
        path = os.path.join(self.directory, CORRECTION_DIR, correction_id + ".json")
        with open(path, "w", encoding="utf-8") as fp:
            json.dump(record, fp, indent=2, sort_keys=True)
            fp.write("\n")
        self._write_index(index)
        return correction_id

    def commit_version(self, snapshot_id, correction_ids=(), label=""):
        """Freeze a snapshot plus an ordered list of sheets as a new version."""

        index = self._read_index()
        known_snapshots = {record["id"] for record in self._snapshot_records()}
        if snapshot_id not in known_snapshots:
            raise KeyError("unknown snapshot: %r" % snapshot_id)
        known_corrections = {record["id"] for record in self._correction_records()}
        for correction_id in correction_ids:
            if correction_id not in known_corrections:
                raise KeyError("unknown correction: %r" % correction_id)
        version = len(index["versions"]) + 1
        index["versions"].append({
            "version": version,
            "label": label,
            "snapshot": snapshot_id,
            "corrections": list(correction_ids),
        })
        self._write_index(index)
        return version

    def list_versions(self):
        return [dict(record) for record in self._read_index()["versions"]]

    def _snapshot_records(self):
        directory = os.path.join(self.directory, SNAPSHOT_DIR)
        records = []
        for name in sorted(os.listdir(directory)):
            if name.endswith(".json"):
                with open(os.path.join(directory, name), "r", encoding="utf-8") as fp:
                    records.append(json.load(fp))
        return records

    def _correction_records(self):
        directory = os.path.join(self.directory, CORRECTION_DIR)
        records = []
        for name in sorted(os.listdir(directory)):
            if name.endswith(".json"):
                with open(os.path.join(directory, name), "r", encoding="utf-8") as fp:
                    records.append(json.load(fp))
        return records

    def _load_snapshot(self, snapshot_id):
        path = os.path.join(self.directory, SNAPSHOT_DIR, snapshot_id + ".json")
        with open(path, "r", encoding="utf-8") as fp:
            record = json.load(fp)
        return record.get("label", ""), RawProfile.from_dict(record["raw"])

    def _load_correction(self, correction_id):
        path = os.path.join(self.directory, CORRECTION_DIR, correction_id + ".json")
        with open(path, "r", encoding="utf-8") as fp:
            record = json.load(fp)
        return record.get("label", ""), Correction.from_dict(record["correction"])

    def view(self, version):
        """Return an immutable, queryable view of a signed version."""

        records = self._read_index()["versions"]
        if not 1 <= version <= len(records):
            raise KeyError("unknown version: %r" % version)
        record = records[version - 1]
        snapshot_label, snapshot_raw = self._load_snapshot(record["snapshot"])
        corrections = []
        correction_labels = []
        for correction_id in record["corrections"]:
            correction_label, correction = self._load_correction(correction_id)
            corrections.append(correction)
            correction_labels.append((correction_id, correction_label))
        effective_raw = apply_corrections(snapshot_raw, corrections)
        return VersionView(
            archive=self,
            version=version,
            label=record.get("label", ""),
            snapshot_id=record["snapshot"],
            snapshot_label=snapshot_label,
            snapshot_raw=snapshot_raw,
            corrections=corrections,
            correction_labels=correction_labels,
            raw=effective_raw,
        )


class VersionView:
    """Queryable snapshot of one signed version."""

    def __init__(self, archive, version, label, snapshot_id, snapshot_label,
                 snapshot_raw, corrections, correction_labels, raw):
        self.archive = archive
        self.version = version
        self.label = label
        self.snapshot_id = snapshot_id
        self.snapshot_label = snapshot_label
        self.snapshot_raw = snapshot_raw
        self.corrections = corrections
        self.correction_labels = correction_labels
        self.raw = raw
        self._computed = None

    @property
    def computed(self):
        if self._computed is None:
            self._computed = ComputedProfile(self.raw)
        return self._computed

    def pruned_view(self, node_thres, edge_thres):
        return self.computed.pruned_view(node_thres, edge_thres)

    def diff(self, other):
        """Raw integer cell changes and derived ratio changes between views.

        ``other`` is typically a newer view.  Every changed cell carries its
        old and new integer values, which are the original counts supporting
        the old/new ratio difference.
        """

        old_raw = self.raw
        new_raw = other.raw
        self_time_changes = []
        for fid in sorted(old_raw.self_time.keys() | new_raw.self_time.keys()):
            old_value = old_raw.self_time.get(fid, 0)
            new_value = new_raw.self_time.get(fid, 0)
            if old_value != new_value:
                self_time_changes.append({"id": fid, "old": old_value, "new": new_value})

        edge_changes = []
        for pair in sorted(old_raw.edge_counts.keys() | new_raw.edge_counts.keys()):
            old_value = old_raw.edge_counts.get(pair, 0)
            new_value = new_raw.edge_counts.get(pair, 0)
            if old_value != new_value:
                if old_value and not new_value:
                    kind = "removed"
                elif new_value and not old_value:
                    kind = "added"
                else:
                    kind = "changed"
                edge_changes.append({
                    "caller": pair[0],
                    "callee": pair[1],
                    "old": old_value,
                    "new": new_value,
                    "kind": kind,
                })

        ratio_changes = self._ratio_changes(other)
        return VersionDiff(
            old_version=self.version,
            new_version=other.version,
            old_total=old_raw.total,
            new_total=new_raw.total,
            self_time_changes=self_time_changes,
            edge_changes=edge_changes,
            ratio_changes=ratio_changes,
        )

    def _ratio_changes(self, other):
        changes = []
        old_computed = self.computed
        new_computed = other.computed
        for fid in sorted(old_computed.raw.function_ids() | new_computed.raw.function_ids()):
            old_self = old_computed.function_self_ratio(fid) if fid in old_computed.raw.function_ids() else 0.0
            new_self = new_computed.function_self_ratio(fid) if fid in new_computed.raw.function_ids() else 0.0
            old_total = old_computed.function_total_ratio(fid) if fid in old_computed.raw.function_ids() else 0.0
            new_total = new_computed.function_total_ratio(fid) if fid in new_computed.raw.function_ids() else 0.0
            if old_self != new_self or old_total != new_total:
                changes.append({
                    "id": fid,
                    "old_self_ratio": old_self,
                    "new_self_ratio": new_self,
                    "old_total_ratio": old_total,
                    "new_total_ratio": new_total,
                })
        for pair in sorted(old_computed.raw.edge_counts.keys() | new_computed.raw.edge_counts.keys()):
            old_edge = old_computed.edge_ratio(*pair) if pair in old_computed.raw.edge_counts else 0.0
            new_edge = new_computed.edge_ratio(*pair) if pair in new_computed.raw.edge_counts else 0.0
            if old_edge != new_edge:
                changes.append({
                    "caller": pair[0],
                    "callee": pair[1],
                    "old_edge_ratio": old_edge,
                    "new_edge_ratio": new_edge,
                })
        return changes


class VersionDiff:
    """Structured old/new comparison of two signed versions."""

    def __init__(self, old_version, new_version, old_total, new_total,
                 self_time_changes, edge_changes, ratio_changes):
        self.old_version = old_version
        self.new_version = new_version
        self.old_total = old_total
        self.new_total = new_total
        self.self_time_changes = self_time_changes
        self.edge_changes = edge_changes
        self.ratio_changes = ratio_changes

    def to_dict(self):
        return {
            "old_version": self.old_version,
            "new_version": self.new_version,
            "old_total": self.old_total,
            "new_total": self.new_total,
            "self_time": self.self_time_changes,
            "edges": self.edge_changes,
            "ratios": self.ratio_changes,
        }
