import hashlib
import os
import tempfile
import unittest

import ebookmeta

from catalogplan.cache import MetadataCache
from catalogplan.tracker import ReadTracker
from tests.helpers import make_epub, make_fb2

TEMPLATES = [
    ('#Author. #Title', '#l{ #fi.}'),
    ('#Author/{#Series/}{#Padnumber. }#Title', '#l{ #fi.}'),
    ('#TITLE {#NUMBER}', '#L'),
    ('{#Abbrseries/}#Authors - #Title', '#l #f'),
    ('#Bookid/#Md5-#Title', '#l'),
]


class NameEvaluationTest(unittest.TestCase):
    """The planner's cached evaluation must reproduce ebookmeta's real
    template output exactly, for both fb2 and epub."""

    def _check_file(self, path):
        real = ebookmeta.get_metadata(path)
        with open(path, 'rb') as handle:
            data = handle.read()
        digest = hashlib.md5(data).hexdigest()

        tracker = ReadTracker()
        cache = MetadataCache()
        vol = cache.get(path, tracker)
        self.assertEqual(tracker.reads, 1)          # single body read
        self.assertEqual(vol.md5, digest)

        for filename_pattern, author_pattern in TEMPLATES:
            expected = real.get_filename_by_pattern(filename_pattern,
                                                    author_pattern)
            actual = vol.meta.get_filename_by_pattern(
                filename_pattern, author_pattern, md5=vol.md5)
            self.assertEqual(expected, actual,
                             'template {!r} mismatch'.format(filename_pattern))
        # cached evaluation caused no further reads
        self.assertEqual(tracker.reads, 1)

    def test_fb2_names_match_real_engine(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = make_fb2(os.path.join(tmp, 'f1.fb2'), 'Foundation',
                            series='Foundation', number=1)
            self._check_file(path)

    def test_fb2_without_series_names_match(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = make_fb2(os.path.join(tmp, 'f2.fb2'), 'I, Robot')
            self._check_file(path)

    def test_epub_names_match_real_engine(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = make_epub(os.path.join(tmp, 'e1.epub'), 'Foundation',
                             series='Foundation', index='1')
            self._check_file(path)

    def test_non_md5_template_does_not_read_file(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = make_fb2(os.path.join(tmp, 'f3.fb2'), 'Foundation',
                            series='Foundation', number=1)
            meta = ebookmeta.get_metadata(path)
            meta.file = os.path.join(tmp, 'does-not-exist.fb2')
            name = meta.get_filename_by_pattern('#Author. #Title', '#l{ #fi.}')
            self.assertEqual(name, 'Asimov I. Foundation.fb2')
            with self.assertRaises(OSError):
                meta.get_filename_by_pattern('#Md5 #Title', '#l')

    def test_precomputed_md5_matches_real(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = make_fb2(os.path.join(tmp, 'f4.fb2'), 'Foundation')
            meta = ebookmeta.get_metadata(path)
            with open(path, 'rb') as handle:
                digest = hashlib.md5(handle.read()).hexdigest()
            real = meta.get_filename_by_pattern('#Md5', '#l')
            cached = meta.get_filename_by_pattern('#Md5', '#l', md5=digest)
            self.assertEqual(real, cached)


if __name__ == '__main__':
    unittest.main()
