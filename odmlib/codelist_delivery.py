"""
Generate per-client codelist load and reject tables from a Define-XML file.

Data-entry clients receive controlled terminology as a flat load table keyed
by the term's coded value.  The client displays the Decode text in its own
language and supports reverse lookup: a user pastes display text and the
tool offers the matching coded value(s).

For every client this module produces three artefacts:

* a **load table** (``<client>_load.csv``) — one row per coded value with
  the display text resolved for that client;
* a **reject table** (``<client>_reject.csv``) — every term or display text
  that must not be loaded, with the reason;
* a **manifest** (``<client>_manifest.json``) — the upstream definition
  version (``def:DefineVersion`` and MetaDataVersion OID), the external
  dictionary versions, and per-codelist loadability.

Resolution rules
----------------
Language chain
    Each client declares an ordered language chain, e.g.
    ``("fr-CA", "fr", "")`` where ``""`` is the no-language layer (a
    ``TranslatedText`` without ``xml:lang``).  A layer is only consulted
    when every previous layer provided no text at all.

Source definition conflict
    If the same coded value carries different texts for the same language,
    the term is rejected as a source definition conflict and the
    conflicting texts are listed.

Explicit empty text
    An explicitly empty text (e.g. ``<TranslatedText xml:lang="fr-CA"/>``)
    forbids display in that client.  The term is rejected and the chain is
    **not** followed further — no fallback.

Reverse lookup ambiguity
    When two coded values resolve to the same display text, both codes stay
    in the forward load table, but the display text is added to the reject
    table with all candidate codes listed, so reverse lookup refuses it.

External codelists
    An external codelist needs its dictionary name and version.  If the
    version is not provided, the manifest marks the whole table as not
    loadable and states the reason.

Scope
    Only codelists referenced by an ItemDef (``CodeListRef``) are delivered.
    Unreferenced codelists — including ones sharing a name with a delivered
    codelist — are ignored and reported in the manifest, so their
    translations can never leak into a client's tables.

The Define-XML is parsed with ElementTree rather than the odmlib object
model because the delivery semantics depend on distinguishing an explicitly
empty ``TranslatedText`` from an absent one, which the model layer cannot
represent (``_content`` is required).

Only the first MetaDataVersion is considered, consistent with the odmlib
loaders.
"""

from __future__ import annotations

import argparse
import csv
import json
import sys
import xml.etree.ElementTree as ET
from dataclasses import dataclass, field
from datetime import datetime, timezone
from pathlib import Path

ODM_NS = "http://www.cdisc.org/ns/odm/v1.3"
DEF_NAMESPACES = (
    "http://www.cdisc.org/ns/def/v2.1",
    "http://www.cdisc.org/ns/def/v2.0",
)
XML_NS = "http://www.w3.org/XML/1998/namespace"

NO_LANGUAGE = ""
NO_LANGUAGE_LABEL = "<no-language>"

REJECT_EMPTY_TEXT = "empty_text_forbidden"
REJECT_CONFLICT = "source_definition_conflict"
REJECT_NO_TEXT = "no_text_for_client_languages"
REJECT_REVERSE_AMBIGUOUS = "reverse_lookup_ambiguous"

LOAD_HEADER = ["codelist_oid", "codelist_name", "coded_value",
               "display_text", "display_lang"]
REJECT_HEADER = ["codelist_oid", "codelist_name", "reject_kind",
                 "coded_value", "display_text", "detail"]


@dataclass(frozen=True)
class ClientSpec:
    """A data-entry client and its ordered language preference chain.

    Attributes:
        name: Client identifier used in output file names.
        languages: Ordered language tags; ``""`` denotes the no-language
            layer (TranslatedText without xml:lang).
    """
    name: str
    languages: tuple


DEFAULT_CLIENTS = (
    ClientSpec("fr", ("fr-CA", "fr", NO_LANGUAGE)),
    ClientSpec("en", ("en", NO_LANGUAGE)),
    ClientSpec("default", (NO_LANGUAGE,)),
)


@dataclass
class TermText:
    """One Decode text for a term: a language tag and its text.

    ``lang == ""`` is the no-language layer; ``text == ""`` is an
    explicitly empty text (forbidden, no fallback).
    """
    lang: str
    text: str


@dataclass
class Term:
    coded_value: str
    texts: list = field(default_factory=list)


@dataclass
class ExternalCodeListInfo:
    dictionary: str = None
    version: str = None
    ref: str = None
    href: str = None


@dataclass
class CodeListInfo:
    oid: str
    name: str
    data_type: str
    terms: list = field(default_factory=list)
    external: ExternalCodeListInfo = None
    referenced: bool = False


@dataclass
class DefineMetadata:
    define_version: str = None
    metadata_version_oid: str = None
    metadata_version_name: str = None
    file_oid: str = None
    odm_version: str = None
    context: str = None


@dataclass
class LoadRow:
    codelist_oid: str
    codelist_name: str
    coded_value: str
    display_text: str
    display_lang: str

    def as_list(self):
        return [self.codelist_oid, self.codelist_name, self.coded_value,
                self.display_text, self.display_lang]


@dataclass
class RejectRow:
    codelist_oid: str
    codelist_name: str
    kind: str
    coded_value: str
    display_text: str
    detail: str

    def as_list(self):
        return [self.codelist_oid, self.codelist_name, self.kind,
                self.coded_value, self.display_text, self.detail]


@dataclass
class ClientTables:
    """Load table, reject table and manifest for one client."""
    client: ClientSpec
    load_rows: list = field(default_factory=list)
    reject_rows: list = field(default_factory=list)
    manifest: dict = field(default_factory=dict)


def _local(tag):
    return tag.rsplit("}", 1)[-1]


def _children(elem, local_name):
    return [c for c in elem if _local(c.tag) == local_name]


def _first(elem, local_name):
    matches = _children(elem, local_name)
    return matches[0] if matches else None


def _def_attr(elem, local_name):
    for ns in DEF_NAMESPACES:
        value = elem.get(f"{{{ns}}}{local_name}")
        if value is not None:
            return value
    return None


def read_define(define_path):
    """Extract codelist metadata and terms from a Define-XML file.

    Args:
        define_path: Path to the Define-XML (2.0 or 2.1) document.

    Returns:
        Tuple of (DefineMetadata, list of CodeListInfo).  Every CodeList in
        the first MetaDataVersion is returned; ``referenced`` marks the ones
        an ItemDef points to via CodeListRef.
    """
    tree = ET.parse(str(define_path))
    root = tree.getroot()
    study = _first(root, "Study")
    mdv = _first(study, "MetaDataVersion") if study is not None else None
    if mdv is None:
        raise ValueError(f"{define_path}: no Study/MetaDataVersion found")

    meta = DefineMetadata(
        define_version=_def_attr(mdv, "DefineVersion")
                       or _def_attr(root, "DefineVersion"),
        metadata_version_oid=mdv.get("OID"),
        metadata_version_name=mdv.get("Name"),
        file_oid=root.get("FileOID"),
        odm_version=root.get("ODMVersion"),
        context=_def_attr(root, "Context"),
    )

    referenced = set()
    for item_def in _children(mdv, "ItemDef"):
        ref = _first(item_def, "CodeListRef")
        if ref is not None and ref.get("CodeListOID"):
            referenced.add(ref.get("CodeListOID"))

    codelists = []
    for cl in _children(mdv, "CodeList"):
        info = CodeListInfo(
            oid=cl.get("OID"),
            name=cl.get("Name"),
            data_type=cl.get("DataType"),
            referenced=cl.get("OID") in referenced,
        )
        for item in _children(cl, "CodeListItem"):
            term = Term(coded_value=item.get("CodedValue"))
            decode = _first(item, "Decode")
            if decode is not None:
                for tt in _children(decode, "TranslatedText"):
                    term.texts.append(TermText(
                        lang=tt.get(f"{{{XML_NS}}}lang") or NO_LANGUAGE,
                        text=tt.text if tt.text is not None else "",
                    ))
            info.terms.append(term)
        for item in _children(cl, "EnumeratedItem"):
            # EnumeratedItems carry no Decode; the coded value itself is
            # the display text at the no-language layer.
            coded_value = item.get("CodedValue")
            info.terms.append(Term(
                coded_value=coded_value,
                texts=[TermText(lang=NO_LANGUAGE, text=coded_value)],
            ))
        ext = _first(cl, "ExternalCodeList")
        if ext is not None:
            info.external = ExternalCodeListInfo(
                dictionary=ext.get("Dictionary"),
                version=ext.get("Version"),
                ref=ext.get("ref"),
                href=ext.get("href"),
            )
        codelists.append(info)
    return meta, codelists


def _resolve_term(texts, languages):
    """Resolve one term's display text for a client language chain.

    Returns:
        Tuple (status, lang, text, conflicts):
        ``("ok", lang, text, None)``, ``("empty", lang, None, None)``,
        ``("conflict", lang, None, [texts])`` or
        ``("no_text", None, None, None)``.
    """
    by_lang = {}
    lang_labels = {}
    for term_text in texts:
        key = term_text.lang.casefold()
        lang_labels.setdefault(key, term_text.lang)
        layer = by_lang.setdefault(key, [])
        if term_text.text not in layer:
            layer.append(term_text.text)
    for lang in languages:
        key = lang.casefold()
        layer = by_lang.get(key)
        if not layer:
            continue
        if len(layer) > 1:
            return "conflict", lang_labels[key], None, layer
        if layer[0] == "":
            return "empty", lang_labels[key], None, None
        return "ok", lang_labels[key], layer[0], None
    return "no_text", None, None, None


def _chain_label(languages):
    return ", ".join(lang if lang else NO_LANGUAGE_LABEL
                     for lang in languages)


def build_client_tables(client, meta, codelists, source_file=None):
    """Build the load table, reject table and manifest for one client.

    Args:
        client: ClientSpec with the ordered language chain.
        meta: DefineMetadata from read_define().
        codelists: List of CodeListInfo from read_define().
        source_file: Optional source path recorded in the manifest.

    Returns:
        ClientTables for this client.
    """
    tables = ClientTables(client=client)
    codelist_entries = []
    for cl in codelists:
        if not cl.referenced:
            continue
        entry = {
            "oid": cl.oid,
            "name": cl.name,
            "data_type": cl.data_type,
            "external": None,
            "loadable": True,
            "not_loadable_reason": None,
        }
        if cl.external is not None:
            entry["external"] = {
                "dictionary": cl.external.dictionary,
                "version": cl.external.version,
                "ref": cl.external.ref,
                "href": cl.external.href,
            }
            missing = []
            if not cl.external.dictionary:
                missing.append("Dictionary")
            if not cl.external.version:
                missing.append("Version")
            if missing:
                entry["loadable"] = False
                entry["not_loadable_reason"] = (
                    f"External codelist '{cl.oid}' does not provide "
                    f"{' and '.join(missing)}; the whole table cannot be "
                    f"loaded without the external dictionary "
                    f"{' and '.join(m.lower() for m in missing)}."
                )
            entry.update(term_count=0, loaded=0, rejected=0,
                         reverse_lookup_rejects=0)
            codelist_entries.append(entry)
            continue

        merged = {}
        for term in cl.terms:
            merged.setdefault(term.coded_value, []).extend(term.texts)

        text_to_codes = {}
        loaded = rejected = 0
        for coded_value, texts in merged.items():
            status, lang, text, conflicts = _resolve_term(
                texts, client.languages)
            if status == "ok":
                tables.load_rows.append(LoadRow(
                    cl.oid, cl.name, coded_value, text, lang))
                text_to_codes.setdefault(text, []).append(coded_value)
                loaded += 1
            elif status == "empty":
                tables.reject_rows.append(RejectRow(
                    cl.oid, cl.name, REJECT_EMPTY_TEXT, coded_value, "",
                    f"explicit empty text for language '{lang}' forbids "
                    f"display in client '{client.name}'; the language "
                    f"chain is not followed further (no fallback)"))
                rejected += 1
            elif status == "conflict":
                shown = " | ".join(f"'{c}'" for c in conflicts)
                tables.reject_rows.append(RejectRow(
                    cl.oid, cl.name, REJECT_CONFLICT, coded_value, "",
                    f"source definition conflict: language '{lang}' gives "
                    f"{len(conflicts)} different texts for this code: "
                    f"{shown}"))
                rejected += 1
            else:
                tables.reject_rows.append(RejectRow(
                    cl.oid, cl.name, REJECT_NO_TEXT, coded_value, "",
                    f"no text provided for any language in the client "
                    f"chain: {_chain_label(client.languages)}"))
                rejected += 1

        reverse_rejects = 0
        for text, codes in text_to_codes.items():
            if len(codes) > 1:
                tables.reject_rows.append(RejectRow(
                    cl.oid, cl.name, REJECT_REVERSE_AMBIGUOUS, "", text,
                    f"display text '{text}' resolves to multiple codes: "
                    f"{', '.join(codes)}; reverse lookup must reject it "
                    f"and list all candidate codes"))
                reverse_rejects += 1

        entry.update(term_count=len(merged), loaded=loaded,
                     rejected=rejected,
                     reverse_lookup_rejects=reverse_rejects)
        codelist_entries.append(entry)

    tables.manifest = {
        "client": client.name,
        "languages": list(client.languages),
        "source_file": str(source_file) if source_file else None,
        "generated_at": datetime.now(timezone.utc).isoformat(
            timespec="seconds"),
        "define_version": meta.define_version,
        "metadata_version_oid": meta.metadata_version_oid,
        "metadata_version_name": meta.metadata_version_name,
        "file_oid": meta.file_oid,
        "odm_version": meta.odm_version,
        "context": meta.context,
        "codelists": codelist_entries,
        "ignored_codelists": [
            {"oid": cl.oid, "name": cl.name,
             "reason": "codelist is not referenced by any ItemDef in the "
                       "Define-XML; its terms are excluded from every "
                       "client table"}
            for cl in codelists if not cl.referenced
        ],
    }
    return tables


def write_client_tables(tables, out_dir):
    """Write one client's load table, reject table and manifest to disk.

    Returns:
        List of Paths written.
    """
    out_dir = Path(out_dir)
    out_dir.mkdir(parents=True, exist_ok=True)
    name = tables.client.name

    load_path = out_dir / f"{name}_load.csv"
    with open(load_path, "w", newline="", encoding="utf-8") as fh:
        writer = csv.writer(fh)
        writer.writerow(LOAD_HEADER)
        for row in tables.load_rows:
            writer.writerow(row.as_list())

    reject_path = out_dir / f"{name}_reject.csv"
    with open(reject_path, "w", newline="", encoding="utf-8") as fh:
        writer = csv.writer(fh)
        writer.writerow(REJECT_HEADER)
        for row in tables.reject_rows:
            writer.writerow(row.as_list())

    manifest_path = out_dir / f"{name}_manifest.json"
    with open(manifest_path, "w", encoding="utf-8") as fh:
        json.dump(tables.manifest, fh, ensure_ascii=False, indent=2)
        fh.write("\n")

    return [load_path, reject_path, manifest_path]


def generate(define_path, clients=DEFAULT_CLIENTS, out_dir=None):
    """Generate load/reject tables and manifests for every client.

    Args:
        define_path: Path to the Define-XML document.
        clients: Iterable of ClientSpec; defaults to DEFAULT_CLIENTS.
        out_dir: Optional output directory; when given, the CSV tables and
            JSON manifests are written there.

    Returns:
        Dict mapping client name to ClientTables.
    """
    meta, codelists = read_define(define_path)
    results = {}
    for client in clients:
        tables = build_client_tables(client, meta, codelists,
                                     source_file=define_path)
        if out_dir is not None:
            write_client_tables(tables, out_dir)
        results[client.name] = tables
    return results


def _parse_client(spec):
    name, sep, langs = spec.partition(":")
    if not sep or not name:
        raise argparse.ArgumentTypeError(
            f"invalid client spec '{spec}'; expected name:lang1,lang2,..."
            " (use a trailing comma for the no-language layer)")
    return ClientSpec(name=name, languages=tuple(langs.split(",")))


def main(argv=None):
    parser = argparse.ArgumentParser(
        prog="odmlib.codelist_delivery",
        description="Generate per-client codelist load and reject tables "
                    "from a Define-XML file.")
    parser.add_argument("define_xml", help="path to the Define-XML file")
    parser.add_argument("--out", default="client_tables",
                        help="output directory (default: client_tables)")
    parser.add_argument("--client", action="append", type=_parse_client,
                        dest="clients", metavar="NAME:LANG1,LANG2,...",
                        help="client name and ordered language chain; "
                             "repeatable, defaults to fr/en/default")
    args = parser.parse_args(argv)
    clients = args.clients if args.clients else DEFAULT_CLIENTS
    results = generate(args.define_xml, clients=clients, out_dir=args.out)
    for name, tables in results.items():
        print(f"{name}: {len(tables.load_rows)} load rows, "
              f"{len(tables.reject_rows)} reject rows "
              f"(written to {args.out}/{name}_*.csv/json)")
    return 0


if __name__ == "__main__":
    sys.exit(main())
