import unittest

from catalogplan.normalize import is_unsafe_name, normalize_receiver_name


class NormalizeTest(unittest.TestCase):
    def test_case_folding(self):
        self.assertEqual(normalize_receiver_name('Asimov I/Foundation.fb2'),
                         normalize_receiver_name('ASIMOV I/FOUNDATION.FB2'))

    def test_unicode_composition_folds_together(self):
        nfc = 'Café Mémé.fb2'
        nfd = 'Café Mémé.fb2'
        self.assertEqual(normalize_receiver_name(nfc),
                         normalize_receiver_name(nfd))

    def test_trailing_dot_and_space_fold(self):
        self.assertEqual(normalize_receiver_name('Name./book.fb2'),
                         normalize_receiver_name('Name/book.fb2'))
        self.assertEqual(normalize_receiver_name('dir /book.fb2'),
                         normalize_receiver_name('dir/book.fb2'))

    def test_separators_and_dot_components_fold(self):
        self.assertEqual(normalize_receiver_name('a/./b/c.fb2'),
                         normalize_receiver_name('a\\b\\c.fb2'))
        self.assertEqual(normalize_receiver_name('a//b.fb2'),
                         normalize_receiver_name('a/b.fb2'))

    def test_distinct_names_stay_distinct(self):
        self.assertNotEqual(normalize_receiver_name('a/book1.fb2'),
                            normalize_receiver_name('a/book2.fb2'))

    def test_unsafe_names(self):
        self.assertTrue(is_unsafe_name('../escape.fb2'))
        self.assertTrue(is_unsafe_name('a/../../escape.fb2'))
        self.assertTrue(is_unsafe_name('/abs/path.fb2'))
        self.assertTrue(is_unsafe_name('C:/win/path.fb2'))
        self.assertFalse(is_unsafe_name('a/b.fb2'))
        self.assertFalse(is_unsafe_name('a..b/c.fb2'))


if __name__ == '__main__':
    unittest.main()
