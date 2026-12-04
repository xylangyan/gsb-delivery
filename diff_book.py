"""Read-only diff book between two complete historical .gitignore versions.

The book replays each version through the *frozen* gitignore_parser in this
repository and records, per query request:

* the plain boolean the version's own native matcher returns;
* the single original rule that actually made the decision, or the
  explicit ``no_match`` marker (default allow), which is kept distinct from
  an allow produced by a negation rule;
* a stable registration id for every rule, so a rule that only moved to
  another line is still recognised as the same occurrence across versions.

Safety constraints:

* only relative names inside one explicitly supplied root are accepted;
* user/system directories are never scanned (no ``walk``/``glob``/``iterdir``);
* symlinks are never followed (nothing is ``resolve``-d or ``stat``-ed);
* both inputs are in-memory, full .gitignore texts, so the module never
  writes or mutates anything.

Two native call forms are supported, matching the two historical call
sites: a plain :class:`pathlib.Path` and a raw string (directory names may
carry a trailing ``/``). Each (name, form) pair is a separate request and
is recorded separately.
"""

from dataclasses import dataclass
from pathlib import Path, PurePath
from typing import Dict, Iterator, List, Optional, Sequence, Tuple
import itertools
import os
import re

from gitignore_parser import parse_gitignore_str, rule_from_pattern

FORM_STR = "str"
FORM_PATH = "path"
_FORMS = (FORM_STR, FORM_PATH)

BUCKET_DECISION = "decision_changed"
BUCKET_BASIS = "basis_changed"
BUCKET_UNCHANGED = "unchanged"
BUCKETS = (BUCKET_DECISION, BUCKET_BASIS, BUCKET_UNCHANGED)

NO_MATCH_KIND = "no_match"
RULE_KIND = "rule"


@dataclass(frozen=True)
class QueryTemplate:
    """A name template expanded lazily into concrete relative names.

    Placeholders (no full path list is ever built up front):

    * ``{c}`` expands over the finite ``charset`` (one character each);
    * ``{n}`` expands over the inclusive ``number_range`` and is rendered
      with equal-length zero padding (``width`` defaults to the digit count
      of the range's upper bound).

    Fixed directory components are written literally, e.g.
    ``"seg{n}/sub/{c}.tmp"``.
    """

    name: str
    forms: Sequence[str] = (FORM_STR,)
    charset: str = "ab"
    number_range: Tuple[int, int] = (0, 0)
    width: Optional[int] = None

    def __post_init__(self):
        tokens = re.findall(r"\{[^}]*\}", self.name)
        unknown = set(tokens) - {"{c}", "{n}"}
        if unknown:
            raise ValueError(f"unknown placeholders: {sorted(unknown)}")
        if tokens.count("{n}") > 1:
            raise ValueError("at most one {n} placeholder is supported")
        for form in self.forms:
            if form not in _FORMS:
                raise ValueError(f"unsupported call form: {form!r}")
        if not self.forms:
            raise ValueError("at least one call form is required")
        lo, hi = self.number_range
        if lo < 0 or hi < lo:
            raise ValueError(f"bad number_range: {self.number_range!r}")
        if "{c}" in self.name and not self.charset:
            raise ValueError("charset must be non-empty")
        if len(set(self.charset)) != len(self.charset):
            raise ValueError("charset contains duplicate characters")

    @property
    def number_width(self) -> int:
        if self.width is not None:
            return self.width
        return max(1, len(str(self.number_range[1])))

    def iter_names(self) -> Iterator[str]:
        tokens = list(re.finditer(r"\{[cn]\}", self.name))
        c_count = sum(1 for token in tokens if token.group() == "{c}")
        lo, hi = self.number_range
        width = self.number_width
        c_pick_options = (
            itertools.product(self.charset, repeat=c_count) if c_count else ((),)
        )
        for picks in c_pick_options:
            for number in range(lo, hi + 1):
                rendered = []
                last_end = 0
                c_index = 0
                for token in tokens:
                    rendered.append(self.name[last_end:token.start()])
                    if token.group() == "{c}":
                        rendered.append(picks[c_index])
                        c_index += 1
                    else:
                        rendered.append(f"{number:0{width}d}")
                    last_end = token.end()
                rendered.append(self.name[last_end:])
                yield "".join(rendered)

    def iter_requests(self) -> Iterator[Tuple[str, str]]:
        for name in self.iter_names():
            for form in self.forms:
                yield name, form


def iter_template_requests(
    templates: Sequence[QueryTemplate],
) -> Iterator[Tuple[str, str]]:
    """Lazily yield every (relative name, call form) request."""
    for template in templates:
        yield from template.iter_requests()


def validate_relative_name(name: str) -> None:
    """Reject anything that is not a plain name inside the single root."""
    if not isinstance(name, str) or not name:
        raise ValueError("query name must be a non-empty relative string")
    if "\x00" in name:
        raise ValueError("query name contains a NUL byte")
    pure = PurePath(name)
    if pure.is_absolute() or pure.anchor:
        raise ValueError(f"only relative names are accepted, got {name!r}")
    if any(part == ".." for part in pure.parts):
        raise ValueError(f"names escaping the root are rejected, got {name!r}")


def build_argument(root, name: str, form: str):
    """Construct the exact native argument for one request.

    The raw-string form preserves a trailing ``/`` (directory-only negation
    rules rely on it); the Path form naturally has no trailing slash.
    """
    validate_relative_name(name)
    if form == FORM_STR:
        return os.path.join(str(root), name)
    if form == FORM_PATH:
        return Path(root).joinpath(*PurePath(name).parts)
    raise ValueError(f"unsupported call form: {form!r}")


@dataclass(frozen=True)
class RuleRecord:
    reg_id: int
    pattern: str
    negation: bool
    directory_only: bool
    old_line: Optional[int]
    new_line: Optional[int]


@dataclass(frozen=True)
class Decision:
    """The outcome one version produced for one request."""

    ignored: bool
    kind: str  # RULE_KIND or NO_MATCH_KIND
    reg_id: Optional[int]
    line: Optional[int]
    pattern: Optional[str]
    negation: Optional[bool]


@dataclass(frozen=True)
class Entry:
    template: str
    name: str
    form: str
    root: str
    old: Decision
    new: Decision

    @property
    def bucket(self) -> str:
        if self.old.ignored != self.new.ignored:
            return BUCKET_DECISION
        if self.old.kind != self.new.kind or self.old.reg_id != self.new.reg_id:
            return BUCKET_BASIS
        return BUCKET_UNCHANGED


class _VersionContext:
    """One parsed .gitignore version, evaluated via its native dispatch."""

    def __init__(self, text: str, root):
        self.text = text
        self.root = str(root)
        self.matcher = parse_gitignore_str(text, base_dir=self.root)
        base = Path(self.root).absolute()
        self.rules = []
        for line_no, line in enumerate(text.splitlines(), start=1):
            rule = rule_from_pattern(
                line,
                base_path=base,
                source=(os.path.join(self.root, ".gitignore"), line_no),
            )
            if rule is not None:
                self.rules.append(rule)
        self._has_negation = any(rule.negation for rule in self.rules)

    def evaluate(self, name: str, form: str, reg_by_rule: Dict[int, int]) -> Decision:
        argument = build_argument(self.root, name, form)
        ignored = bool(self.matcher(argument))
        ordered = reversed(self.rules) if self._has_negation else self.rules
        deciding = next((rule for rule in ordered if rule.match(argument)), None)
        if deciding is None:
            decision = Decision(
                ignored=False,
                kind=NO_MATCH_KIND,
                reg_id=None,
                line=None,
                pattern=None,
                negation=None,
            )
        else:
            decision = Decision(
                ignored=not deciding.negation,
                kind=RULE_KIND,
                reg_id=reg_by_rule[id(deciding)],
                line=deciding.source[1],
                pattern=deciding.pattern,
                negation=deciding.negation,
            )
        if decision.ignored != ignored:
            raise RuntimeError(
                "traced decision diverges from the frozen native matcher"
            )
        return decision


def _build_registry(
    old_rules, new_rules
) -> Tuple[Dict[int, RuleRecord], Dict[int, int], Dict[int, int]]:
    """Assign stable registration ids, tolerating line-number shifts."""
    records: Dict[int, RuleRecord] = {}
    old_key_to_id: Dict[Tuple[str, int], int] = {}
    old_id_by_rule: Dict[int, int] = {}
    occurrence_counts: Dict[str, int] = {}
    next_id = 1
    for rule in old_rules:
        occurrence = occurrence_counts.get(rule.pattern, 0) + 1
        occurrence_counts[rule.pattern] = occurrence
        reg_id = next_id
        next_id += 1
        old_key_to_id[(rule.pattern, occurrence)] = reg_id
        old_id_by_rule[id(rule)] = reg_id
        records[reg_id] = RuleRecord(
            reg_id=reg_id,
            pattern=rule.pattern,
            negation=rule.negation,
            directory_only=rule.directory_only,
            old_line=rule.source[1],
            new_line=None,
        )

    new_id_by_rule: Dict[int, int] = {}
    new_counts: Dict[str, int] = {}
    for rule in new_rules:
        occurrence = new_counts.get(rule.pattern, 0) + 1
        new_counts[rule.pattern] = occurrence
        key = (rule.pattern, occurrence)
        if key in old_key_to_id:
            reg_id = old_key_to_id[key]
            existing = records[reg_id]
            records[reg_id] = RuleRecord(
                reg_id=reg_id,
                pattern=existing.pattern,
                negation=existing.negation,
                directory_only=existing.directory_only,
                old_line=existing.old_line,
                new_line=rule.source[1],
            )
        else:
            reg_id = next_id
            next_id += 1
            records[reg_id] = RuleRecord(
                reg_id=reg_id,
                pattern=rule.pattern,
                negation=rule.negation,
                directory_only=rule.directory_only,
                old_line=None,
                new_line=rule.source[1],
            )
        new_id_by_rule[id(rule)] = reg_id
    return records, old_id_by_rule, new_id_by_rule


class DiffBook:
    """The read-only diff book: registry plus three change buckets."""

    def __init__(self, root: str, cap: int = 100):
        self.root = root
        self.cap = cap
        self.registry: Dict[int, RuleRecord] = {}
        self.entries: Dict[str, List[Entry]] = {
            bucket: [] for bucket in BUCKETS
        }
        self.counts: Dict[str, int] = {bucket: 0 for bucket in BUCKETS}
        self.overflow: Dict[str, int] = {bucket: 0 for bucket in BUCKETS}
        self._old_context: Optional[_VersionContext] = None
        self._new_context: Optional[_VersionContext] = None

    def _add(self, entry: Entry) -> None:
        bucket = entry.bucket
        self.counts[bucket] += 1
        retained = self.entries[bucket]
        if len(retained) < self.cap:
            retained.append(entry)
        else:
            self.overflow[bucket] += 1

    def replay(self, entry: Entry) -> Tuple[bool, bool]:
        """Re-run both versions' native matchers for one stored entry."""
        old_arg = build_argument(entry.root, entry.name, entry.form)
        new_arg = build_argument(entry.root, entry.name, entry.form)
        return (
            bool(self._old_context.matcher(old_arg)),
            bool(self._new_context.matcher(new_arg)),
        )

    @property
    def added_reg_ids(self) -> List[int]:
        return sorted(
            reg_id
            for reg_id, record in self.registry.items()
            if record.old_line is None
        )

    @property
    def removed_reg_ids(self) -> List[int]:
        return sorted(
            reg_id
            for reg_id, record in self.registry.items()
            if record.new_line is None
        )

    def to_dict(self) -> dict:
        def decision_dict(decision: Decision) -> dict:
            return {
                "ignored": decision.ignored,
                "kind": decision.kind,
                "reg_id": decision.reg_id,
                "line": decision.line,
                "pattern": decision.pattern,
                "negation": decision.negation,
            }

        def entry_dict(entry: Entry) -> dict:
            return {
                "template": entry.template,
                "name": entry.name,
                "form": entry.form,
                "old": decision_dict(entry.old),
                "new": decision_dict(entry.new),
            }

        return {
            "root": self.root,
            "registry": [
                {
                    "reg_id": record.reg_id,
                    "pattern": record.pattern,
                    "negation": record.negation,
                    "directory_only": record.directory_only,
                    "old_line": record.old_line,
                    "new_line": record.new_line,
                }
                for record in sorted(self.registry.values(), key=lambda r: r.reg_id)
            ],
            "added_reg_ids": self.added_reg_ids,
            "removed_reg_ids": self.removed_reg_ids,
            "buckets": {
                bucket: {
                    "count": self.counts[bucket],
                    "retained": [entry_dict(entry) for entry in self.entries[bucket]],
                    "overflow": self.overflow[bucket],
                }
                for bucket in BUCKETS
            },
        }


def build_diff_book(
    old_text: str,
    new_text: str,
    root,
    templates: Sequence[QueryTemplate],
    cap: int = 100,
) -> DiffBook:
    """Build the diff book by streaming every template request once."""
    root_text = str(root)
    old_context = _VersionContext(old_text, root_text)
    new_context = _VersionContext(new_text, root_text)
    registry, old_id_by_rule, new_id_by_rule = _build_registry(
        old_context.rules, new_context.rules
    )

    book = DiffBook(root_text, cap=cap)
    book.registry = registry
    book._old_context = old_context
    book._new_context = new_context

    for template in templates:
        for name, form in template.iter_requests():
            validate_relative_name(name)
            old_decision = old_context.evaluate(name, form, old_id_by_rule)
            new_decision = new_context.evaluate(name, form, new_id_by_rule)
            book._add(
                Entry(
                    template=template.name,
                    name=name,
                    form=form,
                    root=root_text,
                    old=old_decision,
                    new=new_decision,
                )
            )
    return book


def _format_decision(decision: Decision) -> str:
    if decision.kind == NO_MATCH_KIND:
        return f"{decision.ignored} (no-match, default allow)"
    return (
        f"{decision.ignored} via line {decision.line}: "
        f"{decision.pattern} (reg #{decision.reg_id})"
    )


def render_report(book: DiffBook) -> str:
    """Render a human-readable copy of the diff book."""
    lines = ["rule registry:"]
    for record in sorted(book.registry.values(), key=lambda r: r.reg_id):
        old = "-" if record.old_line is None else record.old_line
        new = "-" if record.new_line is None else record.new_line
        lines.append(
            f"  #{record.reg_id}: {record.pattern} "
            f"[old line {old}, new line {new}]"
        )
    lines.append(
        f"added reg ids: {book.added_reg_ids or '-'}; "
        f"removed reg ids: {book.removed_reg_ids or '-'}"
    )

    titles = {
        BUCKET_DECISION: "decision changed",
        BUCKET_BASIS: "decision unchanged, basis rule changed",
        BUCKET_UNCHANGED: "fully inherited (same decision, same rule)",
    }
    for bucket in BUCKETS:
        lines.append(
            f"\n{titles[bucket]}: {book.counts[bucket]} request(s)"
        )
        for entry in book.entries[bucket]:
            lines.append(
                f"  {entry.name} [{entry.form}]"
            )
            lines.append(f"    old: {_format_decision(entry.old)}")
            lines.append(f"    new: {_format_decision(entry.new)}")
        if book.overflow[bucket]:
            lines.append(
                f"  ... {book.overflow[bucket]} more beyond cap {book.cap}"
            )
    return "\n".join(lines)


if __name__ == "__main__":
    sample_root = "/proj"

    sample_old = "*.tmp\na.tmp\n"
    sample_new = "*.tmp\na.tmp\n!unrelated.txt\n"
    sample_book = build_diff_book(
        sample_old,
        sample_new,
        sample_root,
        [
            QueryTemplate("a.tmp", forms=(FORM_STR, FORM_PATH)),
            QueryTemplate("b.tmp", forms=(FORM_STR, FORM_PATH)),
        ],
    )
    print("=== sample 1: appended negation elsewhere ===")
    print(render_report(sample_book))

    bin_text = "bin/\n!bin/\n"
    bin_book = build_diff_book(
        bin_text,
        bin_text,
        sample_root,
        [QueryTemplate("bin/", forms=(FORM_STR, FORM_PATH))],
    )
    print("\n=== sample 2: bin/ directory, two native call forms ===")
    print(render_report(bin_book))

    allow_old = "*.log\n!keep.tmp\n"
    allow_new = "*.log\n"
    allow_book = build_diff_book(
        allow_old,
        allow_new,
        sample_root,
        [QueryTemplate("keep.tmp", forms=(FORM_STR,))],
    )
    print("\n=== sample 3: explicit allow withdrawn, default allow remains ===")
    print(render_report(allow_book))
