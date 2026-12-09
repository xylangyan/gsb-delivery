"""Reopenable two-version graph archives.

Every archived automaton is emitted in two dialects:

* ``v1`` — the legacy DOT dialect: a genuine epsilon transition and a literal
  ``ɛ`` ticket letter are both rendered as the bare glyph ``ɛ`` with no
  evidence.  Reopening through the legacy port restores the historical
  registration (bare ``ɛ`` => epsilon) and records the edge as
  ``legacy_display``; such an edge is never claimed to be a confirmed literal
  letter.
* ``v2`` — the evidenced DOT dialect: edges carry the ``pyf_sym`` canonical
  marker, so a literal ``ɛ`` (``U+025B``) and an epsilon transition are
  recovered exactly and can be checked separately, together with the empty
  word.

A ``manifest.json`` records dialects, file hashes and the provenance captured
when the v2 files are reopened.
"""

from __future__ import annotations

import hashlib
import os
from dataclasses import dataclass, field
from typing import Any, Dict, List, Mapping, Optional

from networkx.drawing.nx_pydot import write_dot

from pyformlang.finite_automaton import EpsilonNFA, Symbol
from pyformlang.finite_automaton.label_codec import (
    ARCHIVE_FORMAT, LEGACY_ARCHIVE_FORMAT, MARKER_ATTR, READING_ATTR,
    LITERAL_OPEN_E)

from .model import read_json, write_json


@dataclass
class LoadedGraph:
    name: str
    automaton: EpsilonNFA
    port: str
    path: str
    evidence: List[Dict[str, Any]] = field(default_factory=list)

    def accepts(self, word: List[Any]) -> bool:
        return bool(self.automaton.accepts(word))


@dataclass
class GraphArchive:
    root: str
    manifest: Dict[str, Any]
    v1: Dict[str, LoadedGraph] = field(default_factory=dict)
    v2: Dict[str, LoadedGraph] = field(default_factory=dict)


def sha256_file(path: str) -> str:
    digest = hashlib.sha256()
    with open(path, "rb") as handle:
        for chunk in iter(lambda: handle.read(65536), b""):
            digest.update(chunk)
    return digest.hexdigest()


def write_legacy_dot(automaton: EpsilonNFA, filename: str) -> None:
    """ Write the old dialect: bare historical display, no evidence marker. """
    graph = automaton.to_networkx()
    for _source, _target, _key, edge_data in graph.edges(keys=True,
                                                         data=True):
        edge_data.pop(MARKER_ATTR, None)
        edge_data.pop(READING_ATTR, None)
    write_dot(graph, filename)


def write_evidenced_dot(automaton: EpsilonNFA, filename: str) -> None:
    """ Write the current dialect with canonical ``pyf_sym`` markers. """
    automaton.write_as_dot(filename)


def read_graph_dot(filename: str, port: str = "v2",
                   name: Optional[str] = None) -> LoadedGraph:
    """ Reopen a DOT graph through the named reading port.

    ``port="v1"`` uses the legacy glyph convention for unmarked edges;
    ``port="v2"`` honors evidence markers and falls back to the legacy
    convention only for genuinely unmarked edges.
    """
    from pyformlang.finite_automaton.label_codec import read_dot_graph
    graph = read_dot_graph(filename)
    automaton = EpsilonNFA.from_networkx(
        graph, legacy_unmarked_glyph=True)
    port_name = "legacy-v1" if port == "v1" else "evidenced-v2"
    return LoadedGraph(
        name=name or os.path.splitext(os.path.basename(filename))[0],
        automaton=automaton, port=port_name, path=filename,
        evidence=list(automaton.label_evidence))


def write_two_version_archive(root: str,
                             graphs: Mapping[str, EpsilonNFA],
                             *,
                             generated_at: Optional[str] = None,
                             extra_manifest: Optional[Dict[str, Any]] = None
                             ) -> Dict[str, Any]:
    """ Write ``v1/`` and ``v2/`` DOT files plus ``manifest.json``. """
    v1_dir = os.path.join(root, "v1")
    v2_dir = os.path.join(root, "v2")
    os.makedirs(v1_dir, exist_ok=True)
    os.makedirs(v2_dir, exist_ok=True)

    entries: List[Dict[str, Any]] = []
    for name, automaton in graphs.items():
        v1_path = os.path.join(v1_dir, name + ".dot")
        v2_path = os.path.join(v2_dir, name + ".dot")
        write_legacy_dot(automaton, v1_path)
        write_evidenced_dot(automaton, v2_path)

        reopened = read_graph_dot(v2_path, port="v2", name=name)
        entries.append({
            "name": name,
            "v1": {
                "path": os.path.relpath(v1_path, root),
                "dialect": LEGACY_ARCHIVE_FORMAT,
                "glyph_policy": "bare U+025B label is the legacy epsilon "
                                "display; no literal confirmation",
                "sha256": sha256_file(v1_path),
            },
            "v2": {
                "path": os.path.relpath(v2_path, root),
                "dialect": ARCHIVE_FORMAT,
                "marker": MARKER_ATTR,
                "sha256": sha256_file(v2_path),
                "reopened_evidence": reopened.evidence,
            },
        })

    manifest: Dict[str, Any] = {
        "format": "gsb1109-two-version-graph-archive",
        "generated_at": generated_at,
        "ports": {
            "old": {
                "version": "v1",
                "reader": "EpsilonNFA.from_networkx(..., "
                          "legacy_unmarked_glyph=True)",
                "rule": "unmarked ɛ/\"epsilon\" -> Epsilon; edges are "
                        "recorded as legacy_display, never confirmed literal",
            },
            "new": {
                "version": "v2",
                "reader": "EpsilonNFA.from_networkx",
                "rule": "pyf_sym marker decodes the exact symbol; literal "
                        "U+025B stays Symbol('ɛ') distinct from Epsilon",
            },
        },
        "graphs": entries,
    }
    if extra_manifest:
        manifest.update(extra_manifest)
    write_json(os.path.join(root, "manifest.json"), manifest)
    return manifest


def read_archive(root: str) -> GraphArchive:
    """ Reopen a two-version archive written by :func:`write_two_version_archive`. """
    manifest = read_json(os.path.join(root, "manifest.json"))
    archive = GraphArchive(root=root, manifest=manifest)
    for entry in manifest["graphs"]:
        name = entry["name"]
        v1_rel = entry["v1"]["path"]
        v2_rel = entry["v2"]["path"]
        archive.v1[name] = read_graph_dot(os.path.join(root, v1_rel),
                                          port="v1", name=name)
        archive.v2[name] = read_graph_dot(os.path.join(root, v2_rel),
                                          port="v2", name=name)
    return archive


def verify_three_way(archive: GraphArchive) -> Dict[str, Any]:
    """ Check ordinary literal ``ɛ``, real epsilon and the empty word apart.

    Returns a structured report with one check group per concept; every check
    is replayed through the reopened archive ports.
    """
    checks: List[Dict[str, Any]] = []

    def record(check_id: str, description: str, ok: bool,
               details: Optional[Dict[str, Any]] = None) -> None:
        checks.append({"id": check_id, "description": description,
                       "ok": bool(ok), "details": details or {}})

    lit = archive.v2["small_entry_ok"]
    lit_evidence = [edge for edge in lit.evidence
                    if edge.get("display_label") is not None]
    literal_edge = next(
        (edge for edge in lit_evidence
         if not edge["is_epsilon"] and edge["symbol"] == LITERAL_OPEN_E),
        None)
    record(
        "literal-open-e",
        "v2 small_entry_ok keeps the printed ɛ (U+025B) as a confirmed "
        "literal Symbol, not as an epsilon transition",
        literal_edge is not None and literal_edge["basis"] == "evidence_marker",
        {"edge": literal_edge,
         "accepts_empty": lit.accepts([]),
         "accepts_literal_glyph": lit.accepts([LITERAL_OPEN_E]),
         "accepts_symbol_object": lit.accepts([Symbol(LITERAL_OPEN_E)])})
    record(
        "literal-open-e-word",
        "The literal-only graph accepts exactly the single symbol ɛ and "
        "rejects the empty string after reopen",
        lit.accepts([LITERAL_OPEN_E]) and not lit.accepts([]),
        {"accepts_['ɛ']": lit.accepts([LITERAL_OPEN_E]),
         "accepts_[]": lit.accepts([]),
         "accepts_['a']": lit.accepts(["a"])})

    eps_v2 = archive.v2["legacy_epsilon"]
    eps_edge = next((edge for edge in eps_v2.evidence
                     if edge["is_epsilon"]), None)
    record(
        "epsilon-transition-v2",
        "v2 legacy_epsilon recovers a genuine Epsilon edge from its marker "
        "and closes over it",
        eps_edge is not None and eps_edge["basis"] == "evidence_marker"
        and eps_v2.accepts(["a"]),
        {"epsilon_edge": eps_edge, "accepts_['a']": eps_v2.accepts(["a"]),
         "accepts_[]": eps_v2.accepts([])})

    eps_v1 = archive.v1["legacy_epsilon"]
    legacy_edge = next((edge for edge in eps_v1.evidence
                         if edge["is_epsilon"]), None)
    record(
        "legacy-glyph-still-epsilon",
        "The v1 legacy file with a bare ɛ is reopened by the old port as an "
        "epsilon transition and tagged legacy_display (not confirmed "
        "literal)",
        legacy_edge is not None and legacy_edge["basis"] == "legacy_display"
        and eps_v1.accepts(["a"]),
        {"edge": legacy_edge, "accepts_['a']": eps_v1.accepts(["a"])})

    empty_graph = archive.v2["epsilon_to_final"]
    record(
        "empty-string-accepted-via-real-epsilon",
        "A real epsilon edge into a final state makes the empty word accepted; "
        "this is distinct from a literal ɛ edge",
        empty_graph.accepts([])
        and any(edge["is_epsilon"] for edge in empty_graph.evidence),
        {"accepts_[]": empty_graph.accepts([]),
         "accepts_['ɛ']": empty_graph.accepts([LITERAL_OPEN_E])})

    record(
        "empty-string-contrast",
        "The literal ɛ graph rejects the empty string while the epsilon-to-"
        "final graph accepts it",
        not lit.accepts([]) and empty_graph.accepts([]),
        {"literal_graph_accepts_empty": lit.accepts([]),
         "epsilon_graph_accepts_empty": empty_graph.accepts([])})

    ok = all(check["ok"] for check in checks)
    return {"ok": ok, "checks": checks,
            "ports_checked": ["legacy-v1", "evidenced-v2"]}


def verify_fst_paper(path: str) -> Dict[str, Any]:
    """ Reopen the two-rule FST paper graph and replay its translation. """
    from pyformlang.fst import FST
    from pyformlang.finite_automaton.label_codec import read_dot_graph
    fst = FST.from_networkx(read_dot_graph(path))
    translation = [list(result)
                   for result in fst.translate(["I", "am", "alone"])]
    expected = [["Je", "suis", "seul"], ["Je", "suis", "tout", "seul"]]
    return {"path": path, "translation": translation,
            "expected": expected, "ok": translation == expected}
