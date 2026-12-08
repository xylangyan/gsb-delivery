"""
Regression tests for structured image-preview extraction.

The scenarios below encode the two historical failures the structured product
is built to prevent:

* after an image section is switched off, a width tag still positioned inside
  that section must never be reassigned to the preceding image
* two images that happen to share both URL and dimensions still keep their own
  origins; the dimension's real source section cannot be confused

Selection rules, provenance, URL reconstruction and the on-disk product
registry are all covered here without any network access.
"""

# stdlib
import json
from pathlib import Path

# pypi
from bs4 import BeautifulSoup
import pytest

# local
import metadata_parser
from metadata_parser import ImageApproval
from metadata_parser import ImagePreviewSetBuilder
from metadata_parser import ImageProductConflict
from metadata_parser import ImageProductRegistry
from metadata_parser import MetadataParser
from metadata_parser import TagOrigin
from metadata_parser.images import IMAGE_FIELDS


REQUESTED_URL = "http://example.com/start"
RESPONSE_URL = "https://example.com/articles/page.html"


def parse(head, **kwargs):
    html = "<html><head>%s</head><body>body</body></html>" % head
    kwargs.setdefault("url", RESPONSE_URL)
    return MetadataParser(html=html, **kwargs)


def image_tags(spec):
    """Build ordered og:image tags from a compact (property, value) spec."""
    return "".join(
        '<meta property="%s" content="%s">' % (field, value)
        for field, value in spec
    )


# ------------------------------------------------------------------------------
# Parsing structure and provenance
# ------------------------------------------------------------------------------


def test_sources_follow_html_order_and_keep_first_dimensions_per_source():
    page = parse(
        image_tags(
            [
                ("og:image", "https://example.com/a.jpg"),
                ("og:image:width", "600"),
                ("og:image:width", "999"),
                ("og:image:height", "400"),
                ("og:image:type", "image/jpeg"),
                ("og:image", "https://example.com/b.jpg"),
                ("og:image:width", "300"),
                ("og:image:height", "250"),
                ("og:image:alt", "second"),
            ]
        )
    )
    preview_set = page.get_image_preview_set()
    assert [source.url for source in preview_set.sources] == [
        "https://example.com/a.jpg",
        "https://example.com/b.jpg",
    ]
    assert preview_set.first_url() == "https://example.com/a.jpg"
    assert preview_set.first_origin().position == 0
    first, second = preview_set.sources
    assert (first.width, first.height) == (600, 400)
    assert first.attributes["image:type"][0] == "image/jpeg"
    assert (second.width, second.height) == (300, 250)
    assert second.attributes["image:alt"][0] == "second"
    # each dimension remembers the exact tag it was read from
    assert first.dimension_origin("image:width").position == 1
    assert first.dimension_origin("image:height").position == 3
    assert second.dimension_origin("image:width").position == 6
    assert second.origin.position == 5
    # the later duplicate width never overwrites the first occurrence
    assert [d.value for d in first.dimensions if d.field == "image:width"] == [
        600,
        999,
    ]


def test_non_numeric_and_negative_dimensions_are_ignored():
    page = parse(
        image_tags(
            [
                ("og:image", "https://example.com/a.jpg"),
                ("og:image:width", "wide"),
                ("og:image:width", "-5"),
                ("og:image:height", "400"),
            ]
        )
    )
    source = page.get_image_preview_set().sources[0]
    assert source.width is None
    assert source.height == 400


def test_origin_records_tag_line_when_parser_exposes_it():
    # lxml does not populate source positions; the stdlib html.parser does,
    # and parse() accepts a prebuilt BeautifulSoup document.
    pytest.importorskip("bs4")
    html = (
        "<html><head>\n"
        '<meta property="og:image" content="https://example.com/a.jpg">\n'
        '<meta property="og:image:width" content="600">\n'
        "</head></html>"
    )
    page = MetadataParser()
    page.parse(BeautifulSoup(html, "html.parser"))
    origin = page.get_image_preview_set().sources[0].origin
    assert isinstance(origin, TagOrigin)
    assert origin.tag == "meta"
    assert origin.attribute == "property"
    assert origin.field == "og:image"
    assert origin.value_attribute == "content"
    assert origin.line == 2


def test_secure_url_root_opens_its_own_source():
    page = parse(
        image_tags(
            [
                ("og:image:secure_url", "https://example.com/secure.jpg"),
                ("og:image:width", "500"),
                ("og:image:height", "500"),
            ]
        )
    )
    source = page.get_image_preview_set().sources[0]
    assert source.root_field == "image:secure_url"
    assert (source.width, source.height) == (500, 500)


# ------------------------------------------------------------------------------
# Historical regression: closed section keeps its width tag in place
# ------------------------------------------------------------------------------


def test_closed_root_section_keeps_dimensions_on_its_own_source():
    page = parse(
        image_tags(
            [
                ("og:image", "https://example.com/a.jpg"),
                ("og:image:width", "600"),
                ("og:image:height", "400"),
                ("og:image:url", "https://example.com/closed.jpg"),
                ("og:image:width", "900"),
                ("og:image:height", "700"),
            ]
        ),
        image_fields=("image", "image:width", "image:height"),
    )
    preview_set = page.get_image_preview_set()
    # the full product retains both sources and their real origins
    closed = preview_set.sources[1]
    assert closed.url == "https://example.com/closed.jpg"
    assert (closed.width, closed.height) == (900, 700)
    # selection filters the closed root; the 900 width never leaks onto a.jpg
    selected = page.get_preview_image()
    assert selected.url == "https://example.com/a.jpg"
    assert selected.width == 600
    assert selected.dimension_origin("image:width").position == 1


def test_builder_with_disabled_root_locks_later_tags_as_orphans():
    builder = ImagePreviewSetBuilder(
        enabled_fields=("image", "image:width", "image:height")
    )
    events = [
        ("image", "https://example.com/a.jpg"),
        ("image:width", "600"),
        ("image:height", "400"),
        ("image:url", "https://example.com/closed.jpg"),
        ("image:width", "900"),
    ]
    for position, (field, value) in enumerate(events):
        builder.add(
            field,
            value,
            TagOrigin("meta", "property", "og:" + field, "content", position),
        )
    preview_set = builder.build()
    assert [source.url for source in preview_set.sources] == [
        "https://example.com/a.jpg"
    ]
    assert preview_set.sources[0].width == 600
    orphan = preview_set.orphan_dimensions
    assert len(orphan) == 1
    assert orphan[0].field == "image:width"
    assert orphan[0].value == 900
    assert orphan[0].origin.position == 4


def test_dimension_before_any_root_is_orphaned_not_attached_later():
    builder = ImagePreviewSetBuilder()
    builder.add(
        "image:width",
        "600",
        TagOrigin("meta", "property", "og:image:width", "content", 0),
    )
    builder.add(
        "image",
        "https://example.com/a.jpg",
        TagOrigin("meta", "property", "og:image", "content", 1),
    )
    preview_set = builder.build()
    assert preview_set.sources[0].dimensions == []
    assert preview_set.orphan_dimensions[0].value == 600


# ------------------------------------------------------------------------------
# Historical regression: identical url + dimensions keep distinct origins
# ------------------------------------------------------------------------------


def test_identical_url_and_dimensions_keep_distinct_origins():
    page = parse(
        image_tags(
            [
                ("og:image", "https://example.com/x.jpg"),
                ("og:image:width", "300"),
                ("og:image:height", "300"),
                ("og:image", "https://example.com/x.jpg"),
                ("og:image:width", "300"),
                ("og:image:height", "300"),
            ]
        )
    )
    preview_set = page.get_image_preview_set()
    assert len(preview_set.sources) == 2
    first, second = preview_set.sources
    assert first.url == second.url
    assert (first.width, first.height) == (second.width, second.height) == (300, 300)
    assert first.origin.position != second.origin.position
    assert first.dimension_origin("image:width").position == 1
    assert second.dimension_origin("image:width").position == 4
    # selection still resolves to the first source in HTML order
    assert page.get_preview_image() is first


# ------------------------------------------------------------------------------
# Selection rules
# ------------------------------------------------------------------------------


def test_selection_picks_first_source_meeting_size_boundary():
    page = parse(
        image_tags(
            [
                ("og:image", "https://example.com/small.jpg"),
                ("og:image:width", "100"),
                ("og:image:height", "100"),
                ("og:image", "https://example.com/big.jpg"),
                ("og:image:width", "600"),
                ("og:image:height", "400"),
            ]
        )
    )
    selected = page.get_preview_image()
    assert selected.url == "https://example.com/big.jpg"


def test_missing_dimension_disqualifies_source_by_default():
    page = parse(
        image_tags(
            [
                ("og:image", "https://example.com/no-dims.jpg"),
                ("og:image", "https://example.com/ok.jpg"),
                ("og:image:width", "600"),
                ("og:image:height", "400"),
            ]
        )
    )
    assert page.get_preview_image().url == "https://example.com/ok.jpg"
    relaxed = page.reselect_preview(image_require_dimensions=False)
    assert relaxed.url == "https://example.com/no-dims.jpg"


def test_dimension_column_switch_off_makes_source_ineligible():
    page = parse(
        image_tags(
            [
                ("og:image", "https://example.com/a.jpg"),
                ("og:image:width", "600"),
                ("og:image:height", "400"),
            ]
        ),
        image_fields=("image", "image:height"),
    )
    assert page.get_preview_image() is None


def test_preview_without_eligible_source_returns_none():
    page = parse(
        image_tags(
            [
                ("og:image", "https://example.com/a.jpg"),
                ("og:image:width", "50"),
                ("og:image:height", "50"),
            ]
        )
    )
    assert page.get_preview_image() is None
    assert page.get_minimum_image_fields() == ()


def test_reselect_changes_boundary_without_reparsing():
    page = parse(
        image_tags(
            [
                ("og:image", "https://example.com/a.jpg"),
                ("og:image:width", "600"),
                ("og:image:height", "400"),
            ]
        )
    )
    preview_set = page.get_image_preview_set()
    assert page.reselect_preview(image_min_width=700) is None
    # same structured product, same soup; only the boundary changed
    assert page.get_image_preview_set() is preview_set
    # once the minimum relaxes below the declared size, the source returns
    assert page.reselect_preview(image_min_width=200).url == (
        "https://example.com/a.jpg"
    )


def test_minimum_approved_fields_has_minimum_cardinality():
    page = parse(
        image_tags(
            [
                ("og:image", "https://example.com/a.jpg"),
                ("og:image:width", "600"),
                ("og:image:height", "400"),
                ("og:image:type", "image/jpeg"),
                ("og:image:alt", "caption"),
                ("og:image", "https://example.com/b.jpg"),
                ("og:image:width", "300"),
                ("og:image:height", "300"),
            ]
        )
    )
    minimum = page.get_minimum_image_fields()
    assert minimum == ("image", "image:width", "image:height")
    # removing any one of them must change or lose the selection
    for removed in minimum:
        subset = tuple(name for name in minimum if name != removed)
        approval = ImageApproval(enabled_fields=subset)
        assert page.get_image_preview_set().select_preview(approval) is not (
            page.get_preview_image()
        )


def test_minimum_fields_shrinks_when_dimensions_not_required():
    page = parse(
        image_tags(
            [
                ("og:image", "https://example.com/a.jpg"),
                ("og:image:width", "600"),
                ("og:image:height", "400"),
            ]
        )
    )
    approval = ImageApproval(
        enabled_fields=IMAGE_FIELDS, require_dimensions=False
    )
    assert page.get_minimum_image_fields(approval) == ("image",)


# ------------------------------------------------------------------------------
# Legacy compatibility and link reconstruction
# ------------------------------------------------------------------------------


def test_legacy_first_og_image_matches_first_root_read():
    page = parse(
        image_tags(
            [
                ("og:image", "first.jpg"),
                ("og:image:width", "600"),
                ("og:image", "big.jpg"),
                ("og:image:width", "900"),
                ("og:image:height", "600"),
            ]
        )
    )
    assert page.get_legacy_first_og_image() == (
        "https://example.com/articles/first.jpg"
    )
    # the new preview may be a different image, but the legacy answer is frozen
    assert page.get_preview_image().url == "big.jpg"


def test_preview_link_reconstructs_against_actual_response_url():
    page = MetadataParser(
        url=REQUESTED_URL,
        url_actual=RESPONSE_URL,
        html="<html><head>%s</head></html>"
        % image_tags(
            [
                ("og:image", "/cdn/a.jpg"),
                ("og:image:width", "600"),
                ("og:image:height", "400"),
            ]
        ),
    )
    assert page.get_preview_link() == "https://example.com/cdn/a.jpg"


def test_schemeless_preview_link_uses_response_scheme():
    page = parse(
        image_tags(
            [
                ("og:image", "//example.com/a.jpg"),
                ("og:image:width", "600"),
                ("og:image:height", "400"),
            ]
        )
    )
    assert page.get_preview_link() == "https://example.com/a.jpg"


def test_data_uri_preview_link_respects_allow_flag():
    data_uri = "data:image/png;base64,AAAA"
    page = parse(
        image_tags(
            [
                ("og:image", data_uri),
                ("og:image:width", "600"),
                ("og:image:height", "400"),
            ]
        )
    )
    assert page.get_preview_link() is None
    assert page.get_preview_link(allow_encoded_uri=True) == data_uri


def test_no_image_tags_leaves_empty_product():
    page = MetadataParser(html="<html><head><title>x</title></head></html>")
    preview_set = page.get_image_preview_set()
    assert preview_set is not None
    assert preview_set.sources == []
    assert preview_set.first_url() is None
    assert preview_set.first_origin() is None
    assert page.get_preview_image() is None
    assert page.get_legacy_first_og_image() is None


def test_short_height_is_rejected_when_width_passes():
    page = parse(
        image_tags(
            [
                ("og:image", "https://example.com/wide-short.jpg"),
                ("og:image:width", "600"),
                ("og:image:height", "80"),
            ]
        )
    )
    assert page.get_preview_image() is None


def test_missing_dimension_origin_serializes_as_null():
    page = parse(
        image_tags(
            [
                ("og:image", "https://example.com/a.jpg"),
                ("og:image:width", "600"),
            ]
        )
    )
    source = page.get_image_preview_set().sources[0]
    assert source.dimension_origin("image:height") is None
    payload = source.to_dict()
    assert payload["width"] == 600
    assert payload["height"] is None
    assert payload["height_origin"] is None


def test_attribute_before_first_root_is_orphaned():
    builder = ImagePreviewSetBuilder()
    origin = TagOrigin("meta", "property", "og:image:alt", "content", 0)
    builder.add("image:alt", "early caption", origin)
    preview_set = builder.build()
    assert preview_set.sources == []
    assert preview_set.orphan_attributes["image:alt"] == ("early caption", origin)


def test_blank_dimension_value_is_ignored():
    assert metadata_parser.images._coerce_dimension("   ") is None


# ------------------------------------------------------------------------------
# Switch normalization
# ------------------------------------------------------------------------------


def test_normalize_image_fields_validates_and_dedupes():
    assert metadata_parser.normalize_image_fields(None) == IMAGE_FIELDS
    assert metadata_parser.normalize_image_fields("image") == ("image",)
    assert metadata_parser.normalize_image_fields(
        ["image", "IMAGE:WIDTH", "image"]
    ) == ("image", "image:width")
    with pytest.raises(ValueError, match="unknown image field"):
        metadata_parser.normalize_image_fields(["image", "bogus"])


def test_approval_round_trips_through_dict():
    approval = ImageApproval.from_options(
        enabled_fields=["image", "image:width"],
        min_width=321,
        min_height=123,
        require_dimensions=False,
    )
    restored = ImageApproval.from_dict(approval.to_dict())
    assert restored == approval


# ------------------------------------------------------------------------------
# Product registry: persistence, incremental re-check, conflicts
# ------------------------------------------------------------------------------


@pytest.fixture
def registry(tmp_path):
    return ImageProductRegistry(str(tmp_path / "products"))


def _two_image_page():
    return parse(
        image_tags(
            [
                ("og:image", "https://example.com/a.jpg"),
                ("og:image:width", "600"),
                ("og:image:height", "400"),
                ("og:image", "https://example.com/b.jpg"),
                ("og:image:width", "300"),
                ("og:image:height", "300"),
            ]
        )
    )


def test_registry_save_and_reload_preserves_full_product(registry):
    page = _two_image_page()
    payload = page.save_image_product(registry)
    on_disk = json.loads(
        Path(registry._path(payload["document_key"])).read_text()
    )
    assert on_disk["version"] == ImageProductRegistry.VERSION
    assert on_disk["url_actual"] == RESPONSE_URL
    reloaded = registry.load_preview_set(payload["document_key"])
    assert [source.url for source in reloaded.sources] == [
        "https://example.com/a.jpg",
        "https://example.com/b.jpg",
    ]
    assert reloaded.sources[1].dimension_origin("image:height").position == 5


def test_document_key_includes_url_context(registry):
    html = "<html></html>"
    first = registry.document_key(html, REQUESTED_URL, RESPONSE_URL)
    assert first == registry.document_key(html, REQUESTED_URL, RESPONSE_URL)
    assert first != registry.document_key(html, REQUESTED_URL, "https://other/x")
    assert first != registry.document_key("<html>changed</html>", REQUESTED_URL, RESPONSE_URL)


def test_recheck_reruns_selection_without_html(registry):
    page = _two_image_page()
    payload = page.save_image_product(registry)
    key = payload["document_key"]
    result = registry.recheck(key, page.image_approval)
    assert result["conflict"] is False
    assert result["selected_url"] == "https://example.com/a.jpg"
    # a boundary above every declared size unpublishes the page, which
    # conflicts with the previously saved selection
    tighter = ImageApproval.from_options(min_width=700, min_height=350)
    conflict_result = registry.recheck(key, tighter, allow_conflict=True)
    assert conflict_result["conflict"] is True
    assert conflict_result["selected_url"] is None
    with pytest.raises(ImageProductConflict):
        registry.recheck(key, tighter)


def test_recheck_missing_product_raises_keyerror(registry):
    with pytest.raises(KeyError):
        registry.recheck("unknown", ImageApproval())
    assert registry.load("unknown") is None
    assert registry.load_preview_set("unknown") is None


def test_shared_approval_without_documents_returns_default_boundary(registry):
    approval, conflicts = registry.shared_approval({})
    assert approval == ImageApproval()
    assert conflicts == []


def test_shared_approval_reports_conflicting_pages(registry):
    pages = {}
    for name, width in (("one", 600), ("two", 900)):
        page = parse(
            image_tags(
                [
                    ("og:image", "https://example.com/%s.jpg" % name),
                    ("og:image:width", str(width)),
                    ("og:image:height", "400"),
                ]
            )
        )
        payload = page.save_image_product(registry)
        pages[payload["document_key"]] = page.image_approval
    # a second batch narrows one document's boundary
    narrowed = ImageApproval.from_options(
        enabled_fields=("image", "image:width", "image:height"),
        min_width=800,
        min_height=400,
    )
    first_key = next(iter(pages))
    pages[first_key] = narrowed
    shared, conflicts = registry.shared_approval(pages)
    assert set(shared.enabled_fields) == {
        "image",
        "image:width",
        "image:height",
    }
    assert conflicts == [first_key]


def test_registry_artifacts_are_plain_json_from_a_previous_build(registry, tmp_path):
    page = _two_image_page()
    payload = page.save_image_product(registry)
    # simulate reopening an older build artifact with the current library
    artifact_path = registry._path(payload["document_key"])
    raw = json.loads(Path(artifact_path).read_text(encoding="utf-8"))
    assert raw["selected"]["origin"]["position"] == 0
    reloaded = registry.load(payload["document_key"])
    assert reloaded["minimum_approved_fields"] == [
        "image",
        "image:width",
        "image:height",
    ]
