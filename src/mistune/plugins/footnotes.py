import re
from typing import TYPE_CHECKING, Any, Dict, Iterable, List, Mapping, Match, Tuple, Union

from ..core import BlockState
from ..util import unikey

if TYPE_CHECKING:
    from ..block_parser import BlockParser
    from ..core import BaseRenderer, InlineState
    from ..inline_parser import InlineParser
    from ..markdown import Markdown

__all__ = [
    "footnotes",
    "begin_volume",
    "end_volume",
    "permit_footnote_borrow",
    "merge_volumes",
    "footnote_statuses",
    "footnote_definition",
    "footnote_anchor",
    "cite_ref_anchor",
    "footnote_ref_anchor",
    "STATUS_LOCAL",
    "STATUS_BORROWED",
    "STATUS_UNAPPROVED",
    "STATUS_UNDEFINED",
]

_PARAGRAPH_SPLIT = re.compile(r"\n{2,}")
# Like LINK_LABEL but disallows whitespace in footnote identifiers
# https://michelf.ca/projects/php-markdown/extra/#footnotes
_FOOTNOTE_LABEL = r"(?:[^\\\[\]\s]|\\.){1,500}"
REF_FOOTNOTE = (
    r"^(?P<footnote_lead> {0,4})"
    r"\[\^(?P<footnote_key>" + _FOOTNOTE_LABEL + r")]:[ \t\n]"
    r"(?P<footnote_text>[^\n]*(?:\n+|$)"
    r"(?:(?P=footnote_lead) {1,4}(?! )[^\n]*\n+)*"
    r")"
)

INLINE_FOOTNOTE = r"\[\^(?P<footnote_key>" + _FOOTNOTE_LABEL + r")\]"

# Environment keys
REF_ENV = "ref_footnotes"
SCOPE_ENV = "footnote_scopes"
INDEX_ENV = "footnote_indexes"
ORDER_ENV = "footnotes"
STATUS_ENV = "footnote_status"
PERMIT_ENV = "footnote_permits"
VOLUME_ENV = "footnote_volume"
CITE_COUNT_ENV = "footnote_cite_counts"
FIRST_REF_ENV = "footnote_first_refs"

# Resolution statuses recorded for every original footnote citation.
STATUS_LOCAL = "local"
STATUS_BORROWED = "borrowed"
STATUS_UNAPPROVED = "unapproved"
STATUS_UNDEFINED = "undefined"


def begin_volume(state: BlockState, volume_id: str) -> None:
    """Open a volume scope. Footnote definitions parsed afterwards belong to
    this volume until :func:`end_volume` closes it.

    Definitions from different volumes keep separate namespaces, so same-named
    local notes never collide when volumes are merged into one document.
    """
    scopes = state.env.setdefault(SCOPE_ENV, {})
    scopes.setdefault(volume_id, {})
    stack = state.env.setdefault(VOLUME_ENV, [])
    if volume_id not in stack:
        stack.append(volume_id)


def end_volume(state: BlockState, volume_id: str) -> None:
    """Close the volume scope opened by :func:`begin_volume`."""
    stack = state.env.get(VOLUME_ENV)
    if stack:
        try:
            stack.remove(volume_id)
        except ValueError:
            pass


def permit_footnote_borrow(
    state: BlockState, volume_id: str, key: str, borrowers: Union[str, List[str]]
) -> None:
    """Record that volume ``volume_id`` allows the named borrower volumes to
    cite its footnote ``key``. Only citations covered by a permit may resolve
    to a definition owned by another volume.
    """
    if isinstance(borrowers, str):
        borrowers = [borrowers]
    permits = state.env.setdefault(PERMIT_ENV, {})
    volume_permits = permits.setdefault(volume_id, {})
    allowed = volume_permits.setdefault(unikey(key), set())
    allowed.update(borrowers)


def _current_volume(state: BlockState) -> Union[str, None]:
    stack = state.env.get(VOLUME_ENV)
    if stack:
        return stack[-1]
    return None


def footnote_statuses(state: BlockState) -> List[Dict[str, Any]]:
    """Return the resolution status recorded for every original citation.

    Each record exposes the footnote ``key``, the citing ``volume`` and one of
    the ``STATUS_*`` values: ``local`` (resolved inside the citing volume),
    ``borrowed`` (resolved in another volume under a valid permit),
    ``unapproved`` (a same-named foreign note exists without a permit), or
    ``undefined`` (no visible definition).
    """
    return [dict(record) for record in state.env.get(STATUS_ENV, [])]


def footnote_definition(
    state: BlockState, volume_id: str, key: str
) -> Union[Dict[str, Any], None]:
    """Look up a footnote definition in one volume's namespace.

    Same-named notes in different volumes are queried independently, and the
    returned ``anchor`` matches the anchor emitted in the merged page.
    """
    scopes = state.env.get(SCOPE_ENV, {})
    scope = scopes.get(volume_id)
    normalized = unikey(key)
    if not scope or normalized not in scope:
        return None
    return {
        "volume": volume_id,
        "key": normalized,
        "text": scope[normalized],
        "anchor": footnote_anchor(volume_id, normalized),
    }


def merge_volumes(
    md: "Markdown",
    volumes: Iterable[Tuple[str, str]],
    permits: Union[Mapping[str, Mapping[str, Union[str, Iterable[str]]]], None] = None,
) -> Tuple[Union[str, List[Dict[str, Any]]], BlockState]:
    """Parse several Markdown volumes into one merged document.

    Each volume keeps its own footnote namespace, so same-named notes never
    capture each other's citations. ``volumes`` is an iterable of
    ``(volume_id, source)`` pairs. ``permits`` optionally maps an owning volume
    to footnote keys and the borrower volumes allowed to cite them.

    The merged output is rendered once with stable, volume-qualified footnote
    anchors; the shared :class:`~mistune.core.BlockState` is returned so the
    resolution statuses stay queryable.
    """
    root = BlockState()
    if permits:
        for owner_id, rules in permits.items():
            for key, borrowers in rules.items():
                permit_footnote_borrow(
                    root, owner_id, key, list(borrowers) if not isinstance(borrowers, str) else borrowers
                )

    # Inline footnote citations are resolved while rendering, so each volume
    # must be rendered while its scope is still active on the stack. Block
    # parsing happens for every volume first, so cross-volume citations can
    # see definitions owned by a volume that appears later in the merge.
    root.env["footnote_merge_mode"] = True
    try:
        parsed: List[Tuple[str, BlockState]] = []
        for volume_id, source in volumes:
            normalized = source.replace("\r\n", "\n").replace("\r", "\n")
            if not normalized.endswith("\n"):
                normalized += "\n"
            begin_volume(root, volume_id)
            child = root.child_state(normalized)
            try:
                md.block.parse(child)
            finally:
                end_volume(root, volume_id)
            parsed.append((volume_id, child))

        rendered: List[Any] = []
        for volume_id, child in parsed:
            begin_volume(root, volume_id)
            try:
                for hook in md.before_render_hooks:
                    hook(md, child)
                rendered.append(md.render_state(child))
            finally:
                end_volume(root, volume_id)

        output = _build_footnotes(md, root)
        if md.renderer is None:
            tokens: List[Dict[str, Any]] = []
            for part in rendered:
                tokens.extend(part)  # type: ignore[arg-type]
            if output is not None:
                tokens.extend(output)  # type: ignore[arg-type]
            result: Union[str, List[Dict[str, Any]]] = tokens
        else:
            result = "".join(rendered)
            if output is not None:
                result += output  # type: ignore[operator]
    finally:
        root.env["footnote_merge_mode"] = False
    return result, root


def _scopes(state: BlockState) -> Dict[str, Dict[str, str]]:
    scopes = state.env.get(SCOPE_ENV)
    if not scopes:
        scopes = {}
        state.env[SCOPE_ENV] = scopes
    return scopes


def _store_definition(state: BlockState, key: str, text: str, volume_id: Union[str, None]) -> None:
    if volume_id is None:
        # Documents without explicit volumes keep the flat, legacy namespace.
        ref = state.env.get(REF_ENV)
        if not ref:
            ref = {}
            state.env[REF_ENV] = ref
        if key not in ref:
            ref[key] = text
        return

    scopes = _scopes(state)
    scope = scopes.setdefault(volume_id, {})
    if key not in scope:
        scope[key] = text


def _resolve(state: BlockState, key: str, volume_id: Union[str, None]) -> Dict[str, Any]:
    """Locate the definition of ``key`` visible from ``volume_id`` and report
    the resolution status. Local definitions win; foreign definitions are only
    reachable through an explicit borrow permit.
    """
    if volume_id is None:
        ref = state.env.get(REF_ENV)
        if ref and key in ref:
            return {"volume": None, "status": STATUS_LOCAL, "permitted": True}
        return {"volume": None, "status": STATUS_UNDEFINED, "permitted": False}

    scopes = _scopes(state)
    local = scopes.get(volume_id)
    if local and key in local:
        return {"volume": volume_id, "status": STATUS_LOCAL, "permitted": True}

    permits = state.env.get(PERMIT_ENV) or {}
    for owner_id, scope in scopes.items():
        if owner_id == volume_id or key not in scope:
            continue
        allowed = permits.get(owner_id, {}).get(key)
        if allowed and volume_id in allowed:
            return {"volume": owner_id, "status": STATUS_BORROWED, "permitted": True}

    # A same-named note exists in another volume, but no permit covers this
    # citation, so it must not silently jump to the other volume.
    foreign = any(key in scope for owner_id, scope in scopes.items() if owner_id != volume_id)
    if foreign:
        return {"volume": None, "status": STATUS_UNAPPROVED, "permitted": False}
    return {"volume": None, "status": STATUS_UNDEFINED, "permitted": False}


def _record_status(state: BlockState, key: str, volume_id: Union[str, None], status: str) -> None:
    records = state.env.setdefault(STATUS_ENV, [])
    records.append({"key": key, "volume": volume_id, "status": status})


def _definition_text(state: BlockState, key: str, volume_id: Union[str, None]) -> str:
    if volume_id is None:
        return state.env[REF_ENV][key]
    return _scopes(state)[volume_id][key]


def parse_inline_footnote(inline: "InlineParser", m: Match[str], state: "InlineState") -> int:
    key = unikey(m.group("footnote_key"))
    volume_id = _current_volume(state)
    resolution = _resolve(state, key, volume_id)
    status = resolution["status"]
    _record_status(state, key, volume_id, status)

    if not resolution["permitted"]:
        state.append_token({"type": "text", "raw": m.group(0)})
        return m.end()

    owner_id = resolution["volume"]
    # Legacy documents keep plain string keys; scoped volumes identify a note
    # by its owning volume plus the label, so same-named notes stay distinct.
    identity = key if owner_id is None else (owner_id, key)
    notes = state.env.get(ORDER_ENV)
    if not notes:
        notes = []
    indexes = state.env.get(INDEX_ENV)
    if not indexes:
        indexes = {note_key: index for index, note_key in enumerate(notes)}
        state.env[INDEX_ENV] = indexes

    if identity not in indexes:
        notes.append(identity)
        indexes[identity] = len(notes) - 1
        state.env[ORDER_ENV] = notes
    index = indexes[identity] + 1
    token: Dict[str, Any] = {"type": "footnote_ref", "raw": key, "attrs": {"index": index}}
    if owner_id is not None:
        # Every citation gets its own in-volume return anchor; the footnote
        # definition links back to the first one, i.e. its real first position.
        # Occurrences are counted per citing volume because the anchor carries
        # the citing volume's name.
        counts = state.env.setdefault(CITE_COUNT_ENV, {})
        count_key = (volume_id, identity)
        occurrence = counts.get(count_key, 0) + 1
        counts[count_key] = occurrence
        ref_anchor = cite_ref_anchor(volume_id, key, occurrence)
        # Remember each citing volume's first citation so the footnote item
        # can offer a back-link to every volume that references it.
        first_refs = state.env.setdefault(FIRST_REF_ENV, {})
        volume_refs = first_refs.setdefault(identity, {})
        volume_refs.setdefault(volume_id, ref_anchor)
        # Scoped citations carry their resolution scope alongside the index so
        # the renderer can emit stable, volume-qualified anchors.
        token["attrs"] = {
            "index": index,
            "key": key,
            "volume": owner_id,
            "status": status,
            "ref_anchor": ref_anchor,
        }
    state.append_token(token)
    return m.end()


def parse_ref_footnote(block: "BlockParser", m: Match[str], state: BlockState) -> int:
    key = unikey(m.group("footnote_key"))
    volume_id = _current_volume(state)
    _store_definition(state, key, m.group("footnote_text"), volume_id)
    return m.end()


def parse_footnote_item(
    block: "BlockParser", identity: Any, index: int, state: BlockState
) -> Dict[str, Any]:
    if isinstance(identity, tuple):
        volume_id, key = identity
    else:
        volume_id, key = None, identity
    text = _definition_text(state, key, volume_id)

    lines = text.splitlines()
    second_line = None
    for second_line in lines[1:]:
        if second_line:
            break

    if second_line:
        spaces = len(second_line) - len(second_line.lstrip())
        pattern = re.compile(r"^ {" + str(spaces) + r",}", flags=re.M)
        text = pattern.sub("", text).strip()

        footer_state = state.child_state(text + "\n")
        block.parse(footer_state)
        children = footer_state.tokens
    else:
        text = text.strip()
        children = [{"type": "paragraph", "text": text}]
    attrs: Dict[str, Any] = {"key": key, "index": index}
    if volume_id is not None:
        attrs["volume"] = volume_id
        first_refs = state.env.get(FIRST_REF_ENV) or {}
        attrs["ref_anchors"] = dict(first_refs.get(identity, {}))
    return {"type": "footnote_item", "children": children, "attrs": attrs}


def _slug(value: str, fallback: str) -> str:
    slug = re.sub(r"[^A-Za-z0-9]+", "-", value).strip("-").lower()
    return slug or fallback


def footnote_anchor(volume_id: Union[str, None], key: str) -> str:
    """Build the stable anchor of a footnote definition.

    The anchor is derived from the owning volume and the original label, so it
    keeps pointing at the same definition across releases even when another
    volume reorders its notes or a borrow permit is withdrawn.
    """
    slug = _slug(key, "note")
    if volume_id is None:
        return "fn-" + slug
    return "fn-" + _slug(volume_id, "vol") + "-" + slug


def cite_ref_anchor(volume_id: str, key: str, occurrence: int) -> str:
    """Build the stable anchor of one in-text citation inside a volume.

    Including the occurrence keeps every citation's return link open even when
    the same note is cited more than once.
    """
    return "fnref-" + _slug(volume_id, "vol") + "-" + _slug(key, "note") + "-" + str(occurrence)


def footnote_ref_anchor(volume_id: Union[str, None], key: str) -> str:
    """Build the stable anchor of the first in-text citation that returns to
    the footnote's real in-volume position."""
    if volume_id is None:
        return "fnref-" + _slug(key, "note")
    return cite_ref_anchor(volume_id, key, 1)


def _build_footnotes(md: "Markdown", state: BlockState) -> Union[str, List[Dict[str, Any]], None]:
    notes = state.env.get(ORDER_ENV)
    if not notes:
        return None

    children = [
        parse_footnote_item(md.block, identity, i + 1, state)
        for i, identity in enumerate(notes)
    ]
    section_state = BlockState(parent=state)
    section_state.tokens = [{"type": "footnotes", "children": children}]
    return md.render_state(section_state)


def md_footnotes_hook(
    md: "Markdown", result: Union[str, List[Dict[str, Any]]], state: BlockState
) -> Union[str, List[Dict[str, Any]]]:
    # In merge mode each volume is rendered on its own; the shared footnotes
    # section is appended once by merge_volumes after every volume is parsed.
    if state.env.get("footnote_merge_mode"):
        return result
    output = _build_footnotes(md, state)
    if output is None:
        return result
    return result + output  # type: ignore[operator]


def render_footnote_ref(renderer: "BaseRenderer", raw_key: str, index: int, **attrs: Any) -> str:
    volume_id = attrs.get("volume")
    key = attrs.get("key", raw_key)
    if volume_id is None:
        i = str(index)
        html = '<sup class="footnote-ref" id="fnref-' + i + '">'
        return html + '<a href="#fn-' + i + '">' + i + "</a></sup>"

    target = footnote_anchor(volume_id, key)
    back_target = attrs["ref_anchor"]
    html = (
        '<sup class="footnote-ref" id="'
        + back_target
        + '" data-footnote-status="'
        + attrs.get("status", STATUS_LOCAL)
        + '">'
    )
    return html + '<a href="#' + target + '">' + str(index) + "</a></sup>"


def render_footnotes(renderer: "BaseRenderer", text: str) -> str:
    return '<section class="footnotes">\n<ol>\n' + text + "</ol>\n</section>\n"


def render_footnote_item(renderer: "BaseRenderer", text: str, key: str, index: int, **attrs: Any) -> str:
    volume_id = attrs.get("volume")
    if volume_id is None:
        i = str(index)
        target = "fn-" + i
        back_targets = ["fnref-" + i]
    else:
        target = footnote_anchor(volume_id, key)
        ref_anchors = attrs.get("ref_anchors")
        if ref_anchors:
            back_targets = list(ref_anchors.values())
        else:
            back_targets = [footnote_ref_anchor(volume_id, key)]
    backs = "".join(
        '<a href="#' + back_target + '" class="footnote">&#8617;</a>' for back_target in back_targets
    )
    text = text.rstrip()
    if text.endswith("</p>"):
        text = text[:-4] + backs + "</p>"
    else:
        text = text + "\n" + backs
    return '<li id="' + target + '">' + text + "</li>\n"


def footnotes(md: "Markdown") -> None:
    """A mistune plugin to support footnotes, spec defined at
    https://michelf.ca/projects/php-markdown/extra/#footnotes

    Here is an example:

    .. code-block:: text

        That's some text with a footnote.[^1]

        [^1]: And that's the footnote.

    It will be converted into HTML:

    .. code-block:: html

        <p>That's some text with a footnote.<sup class="footnote-ref" id="fnref-1"><a href="#fn-1">1</a></sup></p>
        <section class="footnotes">
        <ol>
        <li id="fn-1"><p>And that's the footnote.<a href="#fnref-1" class="footnote">&#8617;</a></p></li>
        </ol>
        </section>

    Multiple volumes can be merged with :func:`begin_volume` and
    :func:`end_volume`. Same-named notes stay local to their volume; a
    citation may borrow another volume's note only when
    :func:`permit_footnote_borrow` grants access.

    :param md: Markdown instance
    """
    md.inline.register(
        "footnote",
        INLINE_FOOTNOTE,
        parse_inline_footnote,
        before="link",
    )
    md.block.register(
        "ref_footnote",
        REF_FOOTNOTE,
        parse_ref_footnote,
        before="ref_link",
    )
    md.after_render_hooks.append(md_footnotes_hook)

    if md.renderer and md.renderer.NAME == "html":
        md.renderer.register("footnote_ref", render_footnote_ref)
        md.renderer.register("footnote_item", render_footnote_item)
        md.renderer.register("footnotes", render_footnotes)
