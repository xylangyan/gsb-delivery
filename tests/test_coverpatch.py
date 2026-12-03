import os
import shutil
import tempfile
import unittest
import urllib.parse

from lxml import etree

import ebookmeta
from ebookmeta import CoverTicket
from ebookmeta.coverpatch import (
    native_member_for,
    reviewer_member_for,
    patch_epub_covers,
    read_manifest_ports,
    first_opf_member,
    verify_native_cover,
)
from ebookmeta.exceptions import NoCoverPlanError, TicketValidationError
from ebookmeta.myzipfile import ZipFile, ZIP_STORED, ZIP_DEFLATED

OPF_NS = 'http://www.idpf.org/2007/opf'
NS = {'opf': OPF_NS, 'n': 'urn:oasis:names:tc:opendocument:xmlns:container'}

OLD_LITERAL = b'OLD-LITERAL-IMAGE'
OLD_DECODED = b'OLD-DECODED-LEGACY-IMAGE'
NEW_IMAGE_Q = b'NEW-IMAGE-Q'
NEW_IMAGE_P = b'NEW-IMAGE-P'
OTHER_IMAGE = b'OTHER-DISTRIBUTION-IMAGE'
THUMB_IMAGE = b'THUMB-IMAGE'


def _epub3_opf(cover_href, cover_id='cover'):
    return '''<?xml version="1.0" encoding="utf-8"?>
<package xmlns="http://www.idpf.org/2007/opf" version="3.0" unique-identifier="id">
  <metadata xmlns:dc="http://purl.org/dc/elements/1.1/">
    <dc:identifier id="id">urn:uuid:test</dc:identifier>
    <dc:title>Main book</dc:title>
    <dc:language>en</dc:language>
  </metadata>
  <manifest>
    <item id="{cid}" href="{href}" media-type="image/jpeg" properties="cover-image"/>
    <item id="intro" href="intro%20pic.jpg" media-type="image/jpeg"/>
    <item id="thumb" href="Thumb.JPG" media-type="image/jpeg"/>
    <item id="double" href="img%2520a.jpg" media-type="image/jpeg"/>
  </manifest>
  <spine/>
</package>
'''.format(cid=cover_id, href=cover_href).encode('utf-8')


def _epub2_opf(cover_href):
    return '''<?xml version="1.0" encoding="utf-8"?>
<package xmlns="http://www.idpf.org/2007/opf" version="2.0" unique-identifier="id">
  <metadata xmlns:dc="http://purl.org/dc/elements/1.1/">
    <dc:identifier id="id">urn:uuid:legacy</dc:identifier>
    <dc:title>Legacy book</dc:title>
    <dc:language>en</dc:language>
    <meta name="cover" content="legacy-cover"/>
  </metadata>
  <manifest>
    <item id="legacy-cover" href="{href}" media-type="image/jpeg"/>
  </manifest>
  <spine/>
</package>
'''.format(href=cover_href).encode('utf-8')


CONTAINER = '''<?xml version="1.0" encoding="UTF-8"?>
<container version="1.0" xmlns="urn:oasis:names:tc:opendocument:xmlns:container">
  <rootfiles>
    <rootfile full-path="OPS/main.opf" media-type="application/oebps-package+xml"/>
    <rootfile full-path="OPS/other.opf" media-type="application/oebps-package+xml"/>
    <rootfile full-path="OPS/legacy.opf" media-type="application/oebps-package+xml"/>
  </rootfiles>
</container>
'''.encode('utf-8')


def build_volume(path):
    members = [
        ('mimetype', b'application/epub+zip', ZIP_STORED),
        ('META-INF/container.xml', CONTAINER, ZIP_DEFLATED),
        ('OPS/main.opf', _epub3_opf('img%20a.jpg'), ZIP_DEFLATED),
        ('OPS/other.opf', _epub3_opf('img%20a.jpg'), ZIP_DEFLATED),
        ('OPS/legacy.opf', _epub2_opf('img a.jpg'), ZIP_DEFLATED),
        ('OPS/img%20a.jpg', OLD_LITERAL, ZIP_DEFLATED),
        ('OPS/img a.jpg', OLD_DECODED, ZIP_DEFLATED),
        ('OPS/intro%20pic.jpg', OTHER_IMAGE, ZIP_DEFLATED),
        ('OPS/Thumb.JPG', THUMB_IMAGE, ZIP_DEFLATED),
    ]
    with ZipFile(path, mode='w') as zf:
        for name, data, compression in members:
            zf.writestr(name, data, compression)
    return members


class CoverPatchTest(unittest.TestCase):

    def setUp(self):
        self.tmp = tempfile.mkdtemp(prefix='emtest')
        self.source = os.path.join(self.tmp, 'volume.epub')
        self.members = build_volume(self.source)

    def tearDown(self):
        shutil.rmtree(self.tmp, ignore_errors=True)

    def test_resolution_rules(self):
        self.assertEqual(native_member_for('OPS/main.opf', 'img%20a.jpg'),
                         'OPS/img%20a.jpg')
        self.assertEqual(reviewer_member_for('OPS/main.opf', 'img%20a.jpg'),
                         'OPS/img a.jpg')
        self.assertEqual(reviewer_member_for('OPS/main.opf', 'img%2520a.jpg'),
                         'OPS/img%20a.jpg')
        self.assertEqual(native_member_for('OPS/main.opf', 'q.jpg'),
                         reviewer_member_for('OPS/main.opf', 'q.jpg'))

    def test_check_sheet_before_patch(self):
        reads = read_manifest_ports(self.source, 'OPS/main.opf', 'cover')
        self.assertEqual(len(reads), 1)
        read = reads[0]
        self.assertEqual(read.opf_version, '3.0')
        self.assertEqual(read.href, 'img%20a.jpg')
        self.assertEqual(read.native.member, 'OPS/img%20a.jpg')
        self.assertTrue(read.native.exists)
        self.assertEqual(read.reviewer.member, 'OPS/img a.jpg')
        self.assertTrue(read.reviewer.exists)
        self.assertNotEqual(read.native.member, read.reviewer.member)

        all_reads = read_manifest_ports(self.source, 'OPS/main.opf')
        by_id = {r.item_id: r for r in all_reads}
        double = by_id['double']
        self.assertEqual(double.reviewer.member, 'OPS/img%20a.jpg')
        self.assertTrue(double.reviewer.exists)
        self.assertEqual(double.native.member, 'OPS/img%2520a.jpg')
        self.assertFalse(double.native.exists)
        thumb = by_id['thumb']
        self.assertEqual(thumb.reviewer.member, 'OPS/Thumb.JPG')
        self.assertTrue(thumb.reviewer.exists)

        legacy = read_manifest_ports(
            self.source, 'OPS/legacy.opf', 'legacy-cover')[0]
        self.assertEqual(legacy.opf_version, '2.0')
        self.assertEqual(legacy.native.rule, 'percent-decoded')
        self.assertEqual(legacy.native.member, 'OPS/img a.jpg')
        self.assertEqual(legacy.reviewer.member, 'OPS/img a.jpg')

    def test_minimal_plan_shares_one_new_member(self):
        ticket_main = CoverTicket(
            opf='OPS/main.opf',
            manifest_item_id='cover',
            image_data=NEW_IMAGE_Q,
            allowed_hrefs=['p.jpg', 'q.jpg'],
            allowed_members=(),
            new_members=('OPS/p.jpg', 'OPS/q.jpg'),
        )
        ticket_other = CoverTicket(
            opf='OPS/other.opf',
            manifest_item_id='cover',
            image_data=NEW_IMAGE_Q,
            allowed_hrefs=['q.jpg'],
            allowed_members=(),
            new_members=('OPS/q.jpg',),
        )
        out = os.path.join(self.tmp, 'patched.epub')
        result = patch_epub_covers(self.source,
                                   [ticket_main, ticket_other], out)

        self.assertEqual(result.image_member_cost, 1)
        self.assertEqual(result.assignments['OPS/main.opf'],
                         ('q.jpg', 'OPS/q.jpg'))
        self.assertEqual(result.assignments['OPS/other.opf'],
                         ('q.jpg', 'OPS/q.jpg'))
        self.assertEqual(sorted(result.image_members), ['OPS/q.jpg'])

        with ZipFile(out) as zf:
            names = zf.namelist()
            self.assertEqual(len(names), len(set(names)))
            self.assertEqual(zf.read('OPS/q.jpg'), NEW_IMAGE_Q)
            self.assertEqual(zf.read('OPS/img a.jpg'), OLD_DECODED)
            self.assertEqual(zf.read('OPS/img%20a.jpg'), OLD_LITERAL)
            self.assertEqual(zf.read('OPS/intro%20pic.jpg'), OTHER_IMAGE)
            self.assertEqual(zf.read('OPS/Thumb.JPG'), THUMB_IMAGE)
            self.assertEqual(
                [i.filename for i in zf.infolist()][:-1],
                [name for name, _, _ in self.members])

        for group in result.after_reads:
            read = group[0]
            self.assertEqual(read.native.member, 'OPS/q.jpg')
            self.assertEqual(read.reviewer.member, 'OPS/q.jpg')
            self.assertTrue(read.native.exists)
            self.assertEqual(read.native.sha256,
                             read.reviewer.sha256)

        legacy = read_manifest_ports(
            out, 'OPS/legacy.opf', 'legacy-cover')[0]
        self.assertEqual(legacy.reviewer.member, 'OPS/img a.jpg')
        self.assertEqual(legacy.native.sha256, legacy.reviewer.sha256)
        with ZipFile(out) as zf:
            self.assertEqual(zf.read(legacy.reviewer.member), OLD_DECODED)

        self.assertEqual(first_opf_member(out), 'OPS/main.opf')
        native = verify_native_cover(out)
        self.assertEqual(native['opf'], 'OPS/main.opf')
        self.assertEqual(native['href'], 'q.jpg')
        self.assertEqual(native['sha256'],
                         __import__('hashlib').sha256(NEW_IMAGE_Q).hexdigest())

        native_other = verify_native_cover(out, 'OPS/other.opf')
        self.assertEqual(native_other['sha256'], native['sha256'])
        native_legacy = verify_native_cover(out, 'OPS/legacy.opf')
        self.assertEqual(native_legacy['sha256'],
                         __import__('hashlib').sha256(OLD_DECODED)
                         .hexdigest())
        self.assertEqual(first_opf_member(self.source), 'OPS/main.opf')

        meta = ebookmeta.get_metadata(out)
        self.assertEqual(meta.title, 'Main book')
        self.assertEqual(meta.cover_image_data, NEW_IMAGE_Q)

    def test_different_images_one_member_has_no_plan(self):
        ticket_main = CoverTicket(
            opf='OPS/main.opf',
            manifest_item_id='cover',
            image_data=NEW_IMAGE_Q,
            allowed_hrefs=['q.jpg'],
            allowed_members=(),
            new_members=('OPS/q.jpg',),
        )
        ticket_other = CoverTicket(
            opf='OPS/other.opf',
            manifest_item_id='cover',
            image_data=NEW_IMAGE_P,
            allowed_hrefs=['q.jpg'],
            allowed_members=(),
            new_members=('OPS/q.jpg',),
        )
        with self.assertRaises(NoCoverPlanError) as ctx:
            patch_epub_covers(
                self.source, [ticket_main, ticket_other],
                os.path.join(self.tmp, 'nope.epub'))
        conflict_opfs = {c['opf'] for c in ctx.exception.conflicts}
        self.assertEqual(
            conflict_opfs, {'OPS/main.opf', 'OPS/other.opf'})
        for conflict in ctx.exception.conflicts:
            self.assertIn('OPS/q.jpg', conflict['new_members'])
            self.assertEqual(conflict['manifest_item'], 'cover')
            self.assertIn('image_sha256', conflict)
        self.assertTrue(os.path.exists(self.source))

    def test_two_members_allow_different_images(self):
        ticket_main = CoverTicket(
            opf='OPS/main.opf',
            manifest_item_id='cover',
            image_data=NEW_IMAGE_Q,
            allowed_hrefs=['p.jpg', 'q.jpg'],
            allowed_members=(),
            new_members=('OPS/p.jpg', 'OPS/q.jpg'),
        )
        ticket_other = CoverTicket(
            opf='OPS/other.opf',
            manifest_item_id='cover',
            image_data=NEW_IMAGE_P,
            allowed_hrefs=['q.jpg'],
            allowed_members=(),
            new_members=('OPS/q.jpg',),
        )
        out = os.path.join(self.tmp, 'two.epub')
        result = patch_epub_covers(
            self.source, [ticket_main, ticket_other], out)
        self.assertEqual(result.image_member_cost, 2)
        self.assertEqual(result.assignments['OPS/other.opf'][1],
                         'OPS/q.jpg')
        self.assertEqual(result.assignments['OPS/main.opf'][1],
                         'OPS/p.jpg')
        with ZipFile(out) as zf:
            self.assertEqual(zf.read('OPS/q.jpg'), NEW_IMAGE_P)
            self.assertEqual(zf.read('OPS/p.jpg'), NEW_IMAGE_Q)

    def test_existing_member_rewrite_counts_content_change(self):
        ticket = CoverTicket(
            opf='OPS/main.opf',
            manifest_item_id='cover',
            image_data=NEW_IMAGE_Q,
            allowed_hrefs=['safe.jpg'],
            allowed_members=('OPS/safe.jpg',),
            new_members=(),
        )
        with ZipFile(self.source, mode='a') as zf:
            zf.writestr('OPS/safe.jpg', b'OLD-SAFE', ZIP_DEFLATED)
        out = os.path.join(self.tmp, 'rewrite.epub')
        result = patch_epub_covers(self.source, [ticket], out)
        self.assertEqual(result.image_member_cost, 1)
        with ZipFile(out) as zf:
            self.assertEqual(zf.read('OPS/safe.jpg'), NEW_IMAGE_Q)
            self.assertEqual(zf.read('OPS/img a.jpg'), OLD_DECODED)

        noop = CoverTicket(
            opf='OPS/main.opf',
            manifest_item_id='cover',
            image_data=NEW_IMAGE_Q,
            allowed_hrefs=['safe.jpg'],
            allowed_members=('OPS/safe.jpg',),
        )
        result_noop = patch_epub_covers(
            out, [noop], os.path.join(self.tmp, 'noop.epub'))
        self.assertEqual(result_noop.image_member_cost, 0)

    def test_unsigned_opf_and_members_stay_untouched(self):
        ticket = CoverTicket(
            opf='OPS/main.opf',
            manifest_item_id='cover',
            image_data=NEW_IMAGE_Q,
            allowed_hrefs=['q.jpg'],
            allowed_members=(),
            new_members=('OPS/q.jpg',),
        )
        out = os.path.join(self.tmp, 'one.epub')
        patch_epub_covers(self.source, [ticket], out)
        with ZipFile(self.source) as src, ZipFile(out) as dst:
            for name in ('OPS/other.opf', 'OPS/legacy.opf',
                         'OPS/img a.jpg', 'OPS/img%20a.jpg',
                         'OPS/intro%20pic.jpg', 'OPS/Thumb.JPG',
                         'mimetype', 'META-INF/container.xml'):
                self.assertEqual(src.read(name), dst.read(name), name)

    def test_percent_href_is_rejected(self):
        ticket = CoverTicket(
            opf='OPS/main.opf',
            manifest_item_id='cover',
            image_data=NEW_IMAGE_Q,
            allowed_hrefs=['img%20a.jpg'],
            allowed_members=('OPS/img a.jpg',),
        )
        with self.assertRaises(TicketValidationError):
            patch_epub_covers(
                self.source, [ticket],
                os.path.join(self.tmp, 'bad.epub'))

    def test_ticket_from_dict_and_bad_tickets(self):
        ticket = CoverTicket.from_dict({
            'opf': 'OPS/main.opf',
            'manifest_item': 'cover',
            'image_data': NEW_IMAGE_Q,
            'allowed_hrefs': ['q.jpg'],
            'allowed_members': [],
            'new_members': ['OPS/q.jpg'],
        })
        self.assertEqual(ticket.opf, 'OPS/main.opf')
        with self.assertRaises(TicketValidationError):
            CoverTicket.from_dict({'opf': 'OPS/main.opf'})

        with self.assertRaises(TicketValidationError):
            patch_epub_covers(
                self.source,
                [CoverTicket('OPS/missing.opf', 'cover', NEW_IMAGE_Q,
                             ['q.jpg'], (), ('OPS/q.jpg',))],
                os.path.join(self.tmp, 'x.epub'))
        with self.assertRaises(TicketValidationError):
            patch_epub_covers(
                self.source,
                [CoverTicket('OPS/main.opf', 'nope', NEW_IMAGE_Q,
                             ['q.jpg'], (), ('OPS/q.jpg',))],
                os.path.join(self.tmp, 'x.epub'))

    def test_output_cannot_overwrite_source(self):
        ticket = CoverTicket(
            opf='OPS/main.opf',
            manifest_item_id='cover',
            image_data=NEW_IMAGE_Q,
            allowed_hrefs=['q.jpg'],
            allowed_members=(),
            new_members=('OPS/q.jpg',),
        )
        with self.assertRaises(ebookmeta.CoverPatchError):
            patch_epub_covers(self.source, [ticket], self.source)

    def test_legacy_metadata_entry_keeps_behavior(self):
        simple = os.path.join(self.tmp, 'simple.epub')
        with ZipFile(simple, mode='w') as zf:
            zf.writestr('mimetype', b'application/epub+zip', ZIP_STORED)
            zf.writestr('META-INF/container.xml', '''<?xml version="1.0"?>
<container version="1.0" xmlns="urn:oasis:names:tc:opendocument:xmlns:container">
  <rootfiles>
    <rootfile full-path="OPS/book.opf" media-type="application/oebps-package+xml"/>
  </rootfiles>
</container>'''.encode(), ZIP_DEFLATED)
            zf.writestr('OPS/book.opf', _epub3_opf('cover.jpg'), ZIP_DEFLATED)
            zf.writestr('OPS/cover.jpg', OLD_LITERAL, ZIP_DEFLATED)
        meta = ebookmeta.get_metadata(simple)
        self.assertEqual(meta.cover_image_data, OLD_LITERAL)
        meta.title = 'Changed title'
        ebookmeta.set_metadata(simple, meta)
        meta2 = ebookmeta.get_metadata(simple)
        self.assertEqual(meta2.title, 'Changed title')
        self.assertEqual(meta2.cover_image_data, OLD_LITERAL)


if __name__ == '__main__':
    unittest.main()
