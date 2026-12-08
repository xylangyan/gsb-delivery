# mypy: disable-error-code="no-redef"
"""
Footnotes extension
~~~~~~~~~~~~~~~~~~~

Enable footnotes parsing and renderering in Marko.

Usage::

    from marko import Markdown

    text = 'Foo[^1]\\n\\n[^1]: This is a footnote.\\n'
    markdown = Markdown(extensions=['footnote'])
    print(markdown(text))

"""

from __future__ import annotations

import re

from marko import HTMLRenderer, block, helpers, inline
from marko.md_renderer import MarkdownRenderer


class Document(block.Document):
    def __init__(self):
        super().__init__()
        self.footnotes = {}


class FootnoteDef(block.BlockElement):
    pattern = re.compile(r" {,3}\[\^([^\]]+)\]:[^\n\S]*(?=\S| {4})")
    priority = 6

    def __init__(self, match):
        self.label = helpers.normalize_label(match.group(1))
        self._prefix = re.escape(match.group())
        self._second_prefix = r" {1,4}"

    @classmethod
    def match(cls, source):
        return source.expect_re(cls.pattern)

    @classmethod
    def parse(cls, source):
        state = cls(source.match)
        with source.under_state(state):
            state.children = source.parser.parse_source(source)
        source.root.footnotes[state.label] = state
        return state


class FootnoteRef(inline.InlineElement):
    pattern = re.compile(r"\[\^([^\]]+)\]")
    priority = 6

    def __init__(self, match):
        self.label = helpers.normalize_label(match.group(1))

    @classmethod
    def find(cls, text, *, source):
        for match in super().find(text, source=source):
            label = helpers.normalize_label(match.group(1))
            if label in source.root.footnotes:
                yield match


class FootnoteRendererMixin:
    def __init__(self):
        super().__init__()
        self.footnotes = []
        # How many footnote definitions are currently being rendered to
        # Markdown. While positive, soft wraps must keep the continuation
        # prefix or the definition ends on the next parse.
        self._footnote_depth = 0
        # The base continuation column of each active footnote definition.
        self._footnote_base_prefixes: list[str] = []

    @helpers.render_dispatch(HTMLRenderer)
    def render_footnote_ref(self, element):
        if element.label not in self.footnotes:
            self.footnotes.append(element.label)
        idx = self.footnotes.index(element.label) + 1
        return (
            f'<sup class="footnote-ref" id="fnref-{self.escape_url(element.label)}">'
            f'<a href="#fn-{self.escape_url(element.label)}">{idx}</a></sup>'
        )

    @render_footnote_ref.dispatch(MarkdownRenderer)
    def render_footnote_ref(self, element):
        return f"[^{element.label}]"

    @helpers.render_dispatch(HTMLRenderer)
    def render_footnote_def(self, element):
        return ""

    @render_footnote_def.dispatch(MarkdownRenderer)
    def render_footnote_def(self, element):
        marker = f"[^{element.label}]: "
        # Continuation lines carry four spaces, matching the parser's
        # ``FootnoteDef._second_prefix`` (1-4 spaces); any container prefixes
        # (block quotes, lists) are already present in the renderer prefix.
        self._footnote_depth += 1
        try:
            with self.container(marker, " " * 4):
                # The continuation column of this (possibly nested) definition.
                self._footnote_base_prefixes.append(self._second_prefix)
                try:
                    body = self._render_markdown_footnote_children(element)
                finally:
                    self._footnote_base_prefixes.pop()
        finally:
            self._footnote_depth -= 1
        self._prefix = self._second_prefix
        return body

    @helpers.render_dispatch(MarkdownRenderer)
    def render_line_break(self, element):
        if self._footnote_depth:
            # A line following a soft or hard break inside a footnote must keep
            # the continuation prefix or it leaves the definition.
            return ("\\\n" if not element.soft else "\n") + self._second_prefix
        return MarkdownRenderer.render_line_break(self, element)

    @helpers.render_dispatch(MarkdownRenderer)
    def render_list_item(self, element):
        # Tight items and empty items follow the default rendering. Inside a
        # footnote definition the continuation prefix (1-4 spaces) makes a list
        # item's content column coincide with a nested marker column. A loose
        # continuation paragraph would therefore be absorbed by the nested
        # item, so align such paragraphs to this item's marker column.
        if (
            not self._footnote_depth
            or element._tight
            or all(child.get_type() == "BlankLine" for child in element.children)
        ):
            return MarkdownRenderer.render_list_item(self, element)
        match = re.search(r"(?:[-+*]|\d+[.)]) $", self._prefix)
        marker_column = self._prefix[: match.start()] if match else self._prefix
        parts = []
        seen_block = False
        for child in element.children:
            if seen_block and isinstance(child, block.Paragraph):
                self._prefix = marker_column
            parts.append(self.render(child))
            if child.get_type() != "BlankLine":
                seen_block = True
        return "".join(parts)

    def _render_markdown_footnote_children(self, element):
        base = self._footnote_base_prefixes[-1]
        parts = []
        for index, child in enumerate(element.children):
            if index:
                # The first child carries the ``[^label]:`` marker in the
                # current prefix. For every later child, restore the footnote
                # continuation column first: containers such as lists leave a
                # deeper second prefix behind, which would over-indent the next
                # sibling and change the list nesting on reparse.
                self._prefix = base
                self._second_prefix = base
            child_type = child.get_type()
            if child_type == "BlankLine":
                # Keep the continuation indentation: a bare blank line would
                # fail the footnote prefix and end the definition.
                parts.append(base + "\n")
            elif child_type == "CodeBlock":
                # An indented code block relies on four leading spaces, which
                # are consumed by the definition prefix, so re-render it as a
                # fenced block. Reusing the standard renderer keeps the output
                # idempotent: the next parse yields a FencedCode that renders
                # back to the same text, and literal footnote-like brackets in
                # the code can never be reinterpreted as references.
                parts.append(MarkdownRenderer.render_fenced_code(self, child))
            else:
                parts.append(self.render(child))
        return "".join(parts)

    def _render_footnote_def(self, element):
        children = self.render_children(element).rstrip()
        back = f'<a href="#fnref-{self.escape_url(element.label)}" class="footnote">&#8617;</a>'
        if children.endswith("</p>"):
            children = re.sub(r"</p>$", f"{back}</p>", children)
        else:
            children = f"{children}<p>{back}</p>\n"
        return f'<li id="fn-{self.escape_url(element.label)}">\n{children}</li>\n'

    @helpers.render_dispatch((HTMLRenderer, MarkdownRenderer))
    def render_document(self, element):
        try:
            text = self.render_children(element)
            labels = list(self.footnotes)
            if not isinstance(self, HTMLRenderer) or not labels:
                return text
            # Keep ``self.footnotes`` while rendering the section so footnote
            # references nested inside definitions keep the number they got in
            # the body. Only the captured label order drives the section.
            items = [self.root_node.footnotes[label] for label in labels]
            children = "".join(self._render_footnote_def(item) for item in items)
            footnotes = f'<div class="footnotes">\n<ol>\n{children}</ol>\n</div>\n'
            return text + footnotes
        finally:
            # Always clear the per-document list, including references reached
            # while rendering the section, so the next document on this
            # renderer starts from an empty list even after an exception.
            self.footnotes = []


def make_extension():
    return helpers.MarkoExtension(
        elements=[Document, FootnoteDef, FootnoteRef],
        renderer_mixins=[FootnoteRendererMixin],
    )
