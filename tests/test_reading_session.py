"""Shared on-demand reading: several work orders claiming one EPUB."""

import io
import threading
import zipfile

import pytest

from ebooklib import epub
from ebooklib import session as shared

CONTAINER = (
    '<?xml version="1.0"?><container xmlns="urn:oasis:names:tc:opendocument:xmlns:container" version="1.0">'
    '<rootfiles><rootfile media-type="application/oebps-package+xml" full-path="EPUB/content.opf"/>'
    "</rootfiles></container>"
)

OPF = """<?xml version="1.0" encoding="utf-8"?>
<package xmlns="http://www.idpf.org/2007/opf" unique-identifier="bookid" version="3.0">
  <metadata xmlns:dc="http://purl.org/dc/elements/1.1/">
    <dc:identifier id="bookid">urn:test:shared-read</dc:identifier>
    <dc:title>Shared read</dc:title>
    <dc:language>en</dc:language>
  </metadata>
  <manifest>
    <item id="nav" href="nav.xhtml" media-type="application/xhtml+xml" properties="nav"/>
    <item id="A" href="a.xhtml" media-type="application/xhtml+xml"/>
    <item id="A2" href="a.xhtml" media-type="application/xhtml+xml"/>
    <item id="B" href="b.xhtml" media-type="application/xhtml+xml"/>
    <item id="css" href="main.css" media-type="text/css"/>
    <item id="font" href="font.woff" media-type="font/woff"/>
    <item id="pic" href="pic.png" media-type="image/png"/>
  </manifest>
  <spine toc="nav">
    <itemref idref="A"/>
    <itemref idref="B"/>
  </spine>
</package>
"""

NAV = """<html xmlns="http://www.w3.org/1999/xhtml" xmlns:epub="http://www.idpf.org/2007/ops">
<body><nav epub:type="toc"><ol>
<li><a href="a.xhtml">A</a></li><li><a href="b.xhtml">B</a></li>
</ol></nav></body></html>"""

CHAPTER_A = """<html xmlns="http://www.w3.org/1999/xhtml"><head>
<link rel="stylesheet" type="text/css" href="main.css"/></head>
<body><h1>A</h1><p>Chapter A.</p></body></html>"""

CHAPTER_B = """<html xmlns="http://www.w3.org/1999/xhtml"><body><h1>B</h1></body></html>"""

CSS = """@font-face { font-family: Book; src: url('font.woff') format('woff'); }
body { font-family: Book; }"""


def make_book() -> io.BytesIO:
    archive = io.BytesIO()
    with zipfile.ZipFile(archive, "w") as zf:
        zf.writestr("mimetype", "application/epub+zip")
        zf.writestr("META-INF/container.xml", CONTAINER)
        zf.writestr("EPUB/content.opf", OPF)
        zf.writestr("EPUB/nav.xhtml", NAV)
        zf.writestr("EPUB/a.xhtml", CHAPTER_A)
        zf.writestr("EPUB/b.xhtml", CHAPTER_B)
        zf.writestr("EPUB/main.css", CSS)
        zf.writestr("EPUB/font.woff", b"FONTDATA")
        zf.writestr("EPUB/pic.png", b"\x89PNG\r\n\x1a\n")
    archive.seek(0)
    return archive


class GatedSource:
    """A real ZIP source that records reads and can hold or fail the next read of a member."""

    def __init__(self, archive: io.BytesIO) -> None:
        self.zf = zipfile.ZipFile(archive)
        self.reads: list[str] = []
        self.errors: dict[str, BaseException] = {}
        self._gates: dict[str, threading.Event] = {}
        self._lock = threading.Lock()

    def read(self, name: str) -> bytes:
        gate = self._gates.get(name)
        if gate is not None:
            assert gate.wait(5), f"read of {name!r} was never released"
        error = self.errors.pop(name, None)
        if error is not None:
            raise error
        with self._lock:
            self.reads.append(name)
        return self.zf.read(name)

    def close(self) -> None:
        self.zf.close()

    def hold(self, name: str) -> threading.Event:
        gate = threading.Event()
        self._gates[name] = gate
        return gate

    def fail_next(self, name: str, error: BaseException) -> None:
        self.errors[name] = error

    def count(self, name: str) -> int:
        return self.reads.count(name)


@pytest.fixture
def book():
    source = GatedSource(make_book())
    session = epub.open_epub(epub.EpubReader(source))
    try:
        yield session, source
    finally:
        session.close()


@pytest.fixture
def orders(book):
    session, _source = book
    jia = session.order("jia")
    yi = session.order("yi")
    bing = session.order("bing")
    jia.approve(["A", "css", "font"])
    yi.approve(["A2", "css", "font"])
    bing.approve(["A"])
    return session, jia, yi, bing


def wait_until(predicate, timeout=3.0):
    deadline = threading.Event()
    for _ in range(int(timeout / 0.01)):
        if predicate():
            return True
        deadline.wait(0.01)
    return False


def test_opening_shows_toc_and_resources_without_member_bodies(book):
    session, source = book
    assert [entry.id for entry in session.manifest()] == ["nav", "A", "A2", "B", "css", "font", "pic"]
    assert session.manifest()[1].href == "a.xhtml"
    assert [link.href for link in session.toc()] == ["a.xhtml", "b.xhtml"]
    # Only the package structures are read; no chapter, style, font or image body.
    assert source.reads == ["META-INF/container.xml", "EPUB/content.opf", "EPUB/nav.xhtml"]


def test_shared_member_waits_cancel_failure_and_retry(book, orders):
    session, jia, yi, bing = orders
    _session, source = book

    gate = source.hold("EPUB/a.xhtml")
    first = jia.request("A")
    assert wait_until(lambda: source.reads.count("EPUB/a.xhtml") == 0)
    assert first.outcome == shared.READING
    assert first.attempt == 1

    second = yi.request("A2")
    assert second.outcome == shared.WAITING
    assert second.attempt == 1
    assert second.leader == "jia"

    denied = bing.request("A2")
    assert denied.outcome == shared.NOT_APPROVED

    jia.cancel("A")
    assert first.outcome == shared.CANCELLED

    source.fail_next("EPUB/a.xhtml", OSError("temporary I/O error"))
    gate.set()
    second.wait(3)
    assert second.outcome == shared.READ_FAILED
    assert isinstance(second.error, OSError)
    assert second.attempt == 1
    assert second.leader == "jia"
    assert first.outcome == shared.CANCELLED

    retry = yi.claim("A2", timeout=3)
    assert retry.outcome == shared.READ
    assert retry.attempt == 2
    assert retry.leader == "yi"
    assert retry.content_of("A2") == CHAPTER_A.encode()
    assert retry.content_of("css") == CSS.encode()
    assert retry.content_of("font") == b"FONTDATA"
    assert [(d.manifest_id, d.outcome) for d in retry.dependencies] == [
        ("css", shared.READ),
        ("font", shared.READ),
    ]

    assert bing.request("A2").outcome == shared.NOT_APPROVED

    third = bing.claim("A", timeout=3)
    assert third.outcome == shared.REUSED
    assert third.content_of("A") == CHAPTER_A.encode()
    assert [d.manifest_id for d in third.dependencies] == ["css"]
    assert third.dependencies[0].outcome == shared.NOT_APPROVED

    # The XHTML member shared by A and A2 was read exactly twice: a failed first read
    # started by jia and a successful second read started by yi.
    assert source.count("EPUB/a.xhtml") == 1
    assert source.count("EPUB/main.css") == 1
    assert source.count("EPUB/font.woff") == 1
    assert source.count("EPUB/b.xhtml") == 0
    assert source.count("EPUB/pic.png") == 0

    reads = session.reads("EPUB/a.xhtml")
    assert [(read.attempt, read.order_id, read.succeeded) for read in reads] == [
        (1, "jia", False),
        (2, "yi", True),
    ]
    css_reads = session.reads("EPUB/main.css")
    assert [(read.attempt, read.order_id) for read in css_reads] == [(1, "yi")]
    font_reads = session.reads("EPUB/font.woff")
    assert [(read.attempt, read.order_id) for read in font_reads] == [(1, "yi")]

    assert [(receipt.order_id, receipt.manifest_id) for receipt in session.denied_receipts("bing")] == [
        ("bing", "A2"),
        ("bing", "A2"),
        ("bing", "css"),
    ]


def test_read_epub_still_reads_everything_and_runs_plugins():
    seen = []

    class Plugin:
        def after_read(self, book):
            seen.append(("after", len(list(book.get_items()))))

        def html_after_read(self, book, item):
            seen.append(("html", item.get_id()))

    archive = make_book()
    loaded = epub.read_epub(archive, {"plugins": [Plugin()]})

    assert loaded.get_item_with_id("A").content == CHAPTER_A.encode()
    assert loaded.get_item_with_id("B").content == CHAPTER_B.encode()
    assert loaded.get_item_with_id("font").content == b"FONTDATA"
    assert [link.href for link in loaded.toc] == ["a.xhtml", "b.xhtml"]
    assert seen[0][0] == "after"
    assert ("html", "A") in seen
