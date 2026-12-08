import pytest

from marko import Markdown


class TestFootnote:
    def setup_method(self):
        self.markdown = Markdown()
        self.markdown.use("footnote")

    def test_footnote(self):
        result = self.markdown("this is a footnote[^1].\n\n[^1]: foo\n")
        assert '<sup class="footnote-ref"' in result
        assert 'foo<a href="#fnref-1" class="footnote">&#8617;</a>' in result

    @pytest.mark.parametrize("body", ["Detail.", "- Detail."])
    @pytest.mark.parametrize(
        "label, escaped",
        [
            ("chapter one", "chapter%20one"),
            (r"section\g", "section%5Cg"),
            ('double"quote', "double%22quote"),
        ],
    )
    def test_footnote_backlink_escapes_label(self, body, label, escaped):
        result = self.markdown(f"Example[^{label}]\n\n[^{label}]: {body}\n")
        assert f'id="fnref-{escaped}"' in result
        assert f'<a href="#fnref-{escaped}" class="footnote">' in result

    def test_non_footnote(self):
        result = self.markdown("foo[^1]")
        assert result.rstrip() == "<p>foo[^1]</p>"

    def _assert_round_trip(self, text):
        from marko.md_renderer import MarkdownRenderer

        md_renderer = Markdown(renderer=MarkdownRenderer, extensions=["footnote"])
        rerendered = md_renderer(text)
        # The same content and structure reads back through the same extension.
        assert self.markdown(rerendered) == self.markdown(text)
        # A second pass is byte-for-byte stable.
        assert md_renderer(rerendered) == rerendered
        return rerendered

    def test_footnote_multiple_paragraphs_round_trip(self):
        # The second paragraph must stay inside the footnote definition.
        text = (
            "Main[^a].\n\n"
            "[^a]: First paragraph,\n"
            "    soft-wrapped onto a line.\n\n"
            "    Second paragraph of the note.\n"
        )
        rerendered = self._assert_round_trip(text)
        # The continuation lines stay indented inside the definition.
        assert "    Second paragraph of the note." in rerendered
        parsed = self.markdown.parse(rerendered)
        definition = parsed.footnotes["a"]
        assert [child.get_type() for child in definition.children] == [
            "Paragraph",
            "BlankLine",
            "Paragraph",
        ]

    def test_footnote_nested_list_and_ref_round_trip(self):
        text = (
            "Main[^a].\n\n"
            "[^a]: intro\n\n"
            "    - outer item\n"
            "      - nested item\n\n"
            "    See also [^b].\n\n"
            "[^b]: inner note\n"
        )
        from marko import block

        rerendered = self._assert_round_trip(text)
        definition = self.markdown.parse(rerendered).footnotes["a"]
        list_item = definition.children[2].children[0]
        # The trailing paragraph stays a sibling of the nested list, inside the
        # outer item, instead of being absorbed by the nested item.
        nested_types = [child.get_type() for child in list_item.children]
        assert nested_types == ["Paragraph", "List", "BlankLine", "Paragraph"]
        assert all(
            isinstance(child, block.BlockElement) for child in definition.children
        )

    def test_literal_brackets_in_indented_code_stay_literal(self):
        text = (
            "Main[^a].\n\n"
            "[^a]: note text.\n\n"
            "        call([^b]) returns\n\n"
            "[^b]: real note\n"
        )
        rerendered = self._assert_round_trip(text)
        # The indented code is emitted as a fenced block, which keeps the
        # literal brackets and never turns them into a real footnote reference.
        assert "call([^b]) returns" in rerendered
        code_html = self.markdown(rerendered).split("<pre><code>")[1].split(
            "</code></pre>"
        )[0]
        assert "<sup" not in code_html
        assert "call([^b]) returns" in code_html

    def test_footnote_definition_in_quote_round_trip(self):
        # A same-named definition inside a block quote survives blank-line and
        # prefix changes without being replaced by the outer definition.
        text = (
            "Top-level [^dup].\n\n"
            "> Quoted manual with [^dup].\n"
            ">\n"
            "> [^dup]: quoted definition\n"
            "> second line of the quoted note\n\n"
            "[^dup]: top-level definition\n"
        )
        rerendered = self._assert_round_trip(text)
        assert "> [^dup]: quoted definition" in rerendered
        assert "[^dup]: top-level definition" in rerendered

    @pytest.mark.parametrize(
        "text",
        [
            "First line\nsecond line [^a].\n\n[^a]: one\ntwo\n",
            "Hard\\\nbreak [^a].\n\n[^a]: a\\\nb\n",
            "> > > deep [^a]\n> > >\n> > > [^a]: deep note\n",
            "R[^a].\n\n[^a]: see [^b] now\n\n[^b]: inner\n",
            "[^a] once and [^a] twice.\n\n[^a]: shared\n",
            "R[^a].\n\n[^a]: before\n\n    * * *\n\n    after\n",
        ],
    )
    def test_footnote_round_trip_variants(self, text):
        self._assert_round_trip(text)

    def test_renderer_state_isolated_between_documents(self):
        # Reusing one renderer instance across documents must not leak the
        # per-document footnote label list into the next document.
        first = self.markdown("Alpha[^a].\n\n[^a]: A\n")
        assert 'id="fnref-a"' in first and ">1</a>" in first
        plain = self.markdown("A document without any markers.\n")
        assert 'class="footnote' not in plain
        second = self.markdown("Beta[^b].\n\n[^b]: B\n")
        # Numbering restarts at one for the new document.
        assert 'id="fnref-b"' in second and ">1</a>" in second

    def test_renderer_clears_state_after_exception(self):
        from marko.ext.footnote import (
            Document,
            FootnoteDef,
            FootnoteRef,
            FootnoteRendererMixin,
        )
        from marko.helpers import MarkoExtension

        class FailingRenderer(FootnoteRendererMixin):
            def render_heading(self, element):
                raise RuntimeError("boom")

        markdown = Markdown(
            extensions=[
                MarkoExtension(
                    elements=[Document, FootnoteDef, FootnoteRef],
                    renderer_mixins=[FailingRenderer],
                )
            ]
        )
        with pytest.raises(RuntimeError):
            markdown("# Boom [^a]\n\n[^a]: x\n")
        assert markdown.renderer.footnotes == []
        # The same instance still renders the next document correctly.
        result = markdown("Recovered [^q].\n\n[^q]: fine\n")
        assert 'id="fnref-q"' in result and markdown.renderer.footnotes == []

    def test_mixed_manuals_stay_stable_over_two_round_trips(self):
        # A scaled-down proxy for the large mixed manual: every entry combines
        # soft wraps, blank lines, nested quotes, indented code, nested lists,
        # nested footnote references and repeated structural patterns.
        from marko.md_renderer import MarkdownRenderer

        def entry(i):
            return (
                f"Entry {i} text[^n{i}].\n\n"
                f"> Quoted manual {i} with [^n{i}].\n>\n> Second quote line.\n\n"
                f"[^n{i}]: First paragraph of note {i},\n"
                f"    soft-wrapped with [^m{i}].\n\n"
                f"    Second paragraph of note {i}.\n\n"
                f"        code_{i}([^n{i}]) literal\n\n"
                f"    - outer {i}\n      - inner {i}\n\n    Tail {i}.\n\n"
                f"[^m{i}]: Inner note {i}.\n\n"
            )

        text = "".join(entry(i) for i in range(1000))
        md_renderer = Markdown(renderer=MarkdownRenderer, extensions=["footnote"])
        first = md_renderer(text)
        second = md_renderer(first)
        third = md_renderer(second)
        # Two full round trips converge to the same document.
        assert first == second == third
        # The rendered structure still matches the original HTML semantics.
        assert self.markdown(first) == self.markdown(text)
        # Literal brackets inside code never became real references.
        assert "code_0([^n0]) literal" in first


class TestToc:
    def setup_method(self):
        self.markdown = Markdown()
        self.markdown.use("toc")

    def test_render_toc(self):
        content = "# Foo\n## Foobar\n## Foofooz\n# Bar\n"
        result = self.markdown(content)
        assert '<h1 id="foo">Foo</h1>' in result
        toc = self.markdown.renderer.render_toc()
        assert '<ul>\n<li><a href="#foo">Foo</a></li>' in toc
        assert '<ul>\n<li><a href="#foobar">Foobar</a></li>' in toc

    def test_render_toc_exceeding_maxdepth(self):
        content = "#### Foobar\n"
        self.markdown(content)
        toc = self.markdown.renderer.render_toc()
        assert '<li><a href="#foobar">Foobar</a></li>' in toc
        content = "# Foo\n#### Foobar\n"
        self.markdown(content)
        toc = self.markdown.renderer.render_toc()
        assert '<li><a href="#foo">Foo</a></li>' in toc
        assert '<li><a href="#foobar">Foobar</a></li>' not in toc

    def test_render_toc_replace_tags(self):
        from marko.ext.toc import make_extension as Toc

        markdown = Markdown(extensions=[Toc("<div>", "</div>")])
        content = "#### Foobar\n"
        markdown(content)
        toc = markdown.renderer.render_toc()
        assert "<div>\n" in toc
        assert "</div>\n" in toc


class TestPangu:
    def setup_method(self):
        self.markdown = Markdown()
        self.markdown.use("pangu")

    def test_render_pangu(self):
        content = "中国2018年"
        result = self.markdown(content)
        assert (
            result
            == '<p>中国<span class="pangu"></span>2018<span class="pangu"></span>年</p>\n'
        )

    def test_chinese_punctuations(self):
        content = "你好：中国。"
        result = self.markdown(content)
        assert result == "<p>你好：中国。</p>\n"


class TestCodeHilite:
    def setup_method(self):
        self.markdown = Markdown(extensions=["codehilite"])

    def test_render_fenced_code(self):
        content = '```python\nprint("hello")\n```'
        assert '<div class="highlight">' in self.markdown(content)
        content = '```foobar\nprint("hello")\n```'
        # Fallback to normal output.
        assert '<div class="highlight">' in self.markdown(content)

    def test_render_code_block(self):
        content = '    print("hello")\n'
        assert '<div class="highlight">' in self.markdown(content)

    def test_codehilite_options(self):
        from marko.ext.codehilite import make_extension

        markdown = Markdown(extensions=[make_extension(linenos="table")])
        content = '```python\nprint("hello")\n```'
        assert '<table class="highlighttable">' in markdown(content)

    def test_render_code_block_with_extra(self):
        content = '```python filename="test.py"\nprint("hello")\n```'
        assert '<span class="filename">test.py</span>' in self.markdown(content)


class TestGFMAlert:
    def setup_method(self):
        from marko import Markdown
        from marko.ast_renderer import ASTRenderer
        from marko.ext.gfm import GFM

        self.md_ast = Markdown(renderer=ASTRenderer, extensions=[GFM])
        self.md_html = Markdown(extensions=[GFM])

    @pytest.mark.parametrize(
        "alert_type", ["WARNING", "CAUTION", "TIP", "warning", "Caution"]
    )
    def test_alert_ast(self, alert_type):
        text = f"> [!{alert_type}]\n> Foo bar\n> Bar\n"
        ast = self.md_ast(text)
        admon = ast["children"][0]
        assert admon["element"] == "alert"
        assert admon["alert_type"] == alert_type.upper()
        inner = admon["children"][0]["children"]
        assert inner[0]["children"] == "Foo bar"
        assert inner[1]["element"] == "line_break"
        assert inner[2]["children"] == "Bar"

    @pytest.mark.parametrize(
        "alert_type", ["WARNING", "CAUTION", "TIP", "warning", "Caution"]
    )
    def test_alert_html(self, alert_type):
        text = f"> [!{alert_type}]\n> Foo bar\n> Bar\n"
        html = self.md_html(text)
        assert f'<blockquote class="alert alert-{alert_type.lower()}">' in html
        assert f"<p>{alert_type.title()}</p>" in html
        assert "<p>Foo bar\nBar</p>" in html

    def test_alert_disallow_content_on_header_line(self):
        text = "> [!NOTE] This is not allowed.\n> Foo bar\n"
        html = self.md_html(text)
        # Should be treated as a normal blockquote.
        assert "<blockquote>\n<p>[!NOTE] This is not allowed." in html


class TestGFMTableLlistElement:
    def setup_method(self):
        from marko import Markdown
        from marko.ext.gfm import GFM
        from marko.md_renderer import MarkdownRenderer

        self.md_md = Markdown(renderer=MarkdownRenderer, extensions=[GFM])

    def test_render_table_in_list_indented(self):
        text = "- Item.\n\n  |foo|bar|\n  |---|---|\n  |foo|bar|"
        md = self.md_md(text)
        assert md == "- Item.\n\n  | foo | bar |\n  | --- | --- |\n  | foo | bar |\n"

    @pytest.mark.parametrize(
        "text, expected",
        [
            ("foo\n    # bar\n", "foo\n\\# bar\n"),
            ("> foo\n    - bar\n", "> foo\n\\- bar\n"),
            ("- [ ] foo\n      ***\n", "- [ ] foo\n\\***\n"),
        ],
    )
    def test_render_paragraph_continuation_block_start(self, text, expected):
        # The GFM paragraph escapes a block marker on a continuation line too.
        md = self.md_md(text)
        assert md == expected
        html = Markdown(extensions=["gfm"])
        assert html(md) == html(text)

    @pytest.mark.parametrize(
        "text",
        [
            "www.commonmark.org\n",
            "Visit www.commonmark.org/help for more information.\n",
            "Visit www.commonmark.org.\n",
            "www.google.com/search?q=Markup+(business)))\n",
            "(www.google.com/search?q=Markup+(business))\n",
            "www.google.com/search?q=commonmark&hl;\n",
            "www.commonmark.org/he<lp\n",
            "foo@bar.baz\n",
            "a.b-c_d@a.b\n\na.b-c_d@a.b.\n\na.b-c_d@a.b-\n\na.b-c_d@a.b_\n",
            "hello@mail+xyz.example isn't valid, but hello+xyz@mail.example is.\n",
            "http://commonmark.org\n",
            "**www.commonmark.org is great**\n",
        ],
    )
    def test_render_url_keeps_original_text(self, text):
        # A GFM bare autolink must re-render as the matched text, not as the
        # normalized destination, or the link text changes (and email
        # addresses get mangled) on the next parse. See #325.
        rerendered = self.md_md(text)
        assert rerendered == text
        html = Markdown(extensions=["gfm"])
        assert html(rerendered) == html(text)
        assert self.md_md(rerendered) == rerendered
