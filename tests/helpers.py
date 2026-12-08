"""Fixture builders for catalogplan tests."""

import os
import zipfile

FB2_TEMPLATE = '''<?xml version="1.0" encoding="utf-8"?>
<FictionBook xmlns="http://www.gribuser.ru/xml/fictionbook/2.0" xmlns:l="http://www.w3.org/1999/xlink">
<description>
<title-info>
<genre>sf</genre>
<author><first-name>{first}</first-name><last-name>{last}</last-name></author>
<book-title>{title}</book-title>
{sequence}
<lang>{lang}</lang>
</title-info>
<document-info><id>{bookid}</id></document-info>
</description>
<body><section><p>{body}</p></section></body>
</FictionBook>
'''

EPUB_OPF = '''<?xml version="1.0" encoding="utf-8"?>
<package xmlns="http://www.idpf.org/2007/opf" version="2.0" unique-identifier="bookid">
<metadata xmlns:dc="http://purl.org/dc/elements/1.1/" xmlns:opf="http://www.idpf.org/2007/opf">
<dc:title>{title}</dc:title>
<dc:creator>{creator}</dc:creator>
<dc:language>en</dc:language>
<dc:identifier id="bookid">{bookid}</dc:identifier>
{series_meta}
</metadata>
<manifest><item id="c1" href="c1.xhtml" media-type="application/xhtml+xml"/></manifest>
<spine><itemref idref="c1"/></spine>
</package>
'''

CONTAINER = '''<?xml version="1.0"?>
<container version="1.0" xmlns="urn:oasis:names:tc:opendocument:xmlns:container">
<rootfiles><rootfile full-path="OEBPS/content.opf" media-type="application/oebps-package+xml"/></rootfiles>
</container>
'''


def make_fb2(path, title, author=('Isaac', 'Asimov'), series=None, number=None,
             bookid=None, lang='en', body='body text'):
    sequence = ''
    if series is not None:
        sequence = '<sequence name="{}" number="{}"/>'.format(
            series, '' if number is None else number)
    content = FB2_TEMPLATE.format(
        first=author[0], last=author[1], title=title, sequence=sequence,
        lang=lang, bookid=bookid or 'id-{}'.format(title), body=body)
    os.makedirs(os.path.dirname(path) or '.', exist_ok=True)
    with open(path, 'w', encoding='utf-8') as handle:
        handle.write(content)
    return path


def make_epub(path, title, creator='Isaac Asimov', series=None, index=None,
              bookid='bookid-1'):
    series_meta = ''
    if series is not None:
        series_meta = ('<meta name="calibre:series" content="{}"/>\n'
                       '<meta name="calibre:series_index" content="{}"/>').format(
                           series, index if index is not None else '')
    opf = EPUB_OPF.format(title=title, creator=creator, bookid=bookid,
                          series_meta=series_meta)
    os.makedirs(os.path.dirname(path) or '.', exist_ok=True)
    with zipfile.ZipFile(path, 'w') as archive:
        archive.writestr('mimetype', 'application/epub+zip',
                         compress_type=zipfile.ZIP_STORED)
        archive.writestr('META-INF/container.xml', CONTAINER)
        archive.writestr('OEBPS/content.opf', opf)
        archive.writestr('OEBPS/c1.xhtml',
                         '<html xmlns="http://www.w3.org/1999/xhtml"><body/></html>')
    return path


def write_manifest(path, doc):
    import json
    os.makedirs(os.path.dirname(path) or '.', exist_ok=True)
    with open(path, 'w', encoding='utf-8') as handle:
        json.dump(doc, handle, ensure_ascii=False, indent=1)
    return path
