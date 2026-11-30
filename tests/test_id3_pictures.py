import os

from mutagen.id3 import ID3, APIC, PictureCorrection, \
    PictureCorrectionAmbiguous, PictureCorrectionSourceMismatch, \
    PictureSelectionError, TIT2
from tests import TestCase, get_temp_copy, get_temp_empty

SHARED = b"\x89PNG\r\n\x1a\nsame-poster-and-entrance"
THIRD = b"\x89PNG\r\n\x1a\nillustration"


class TPictureManifest(TestCase):

    def setUp(self):
        self.filename = get_temp_empty(".mp3")
        with open(self.filename, "wb") as h:
            h.write(b"\xff\xfb\x90\x00" + b"\x00" * 100)

        tag = ID3()
        tag.add(TIT2(encoding=3, text=["Lecture"]))
        tag.add_picture(APIC(encoding=0, mime="image/png", type=3,
                             desc="cover", data=SHARED))
        tag.add_picture(APIC(encoding=0, mime="image/png", type=3,
                             desc="cover", data=SHARED))
        tag.add_picture(APIC(encoding=0, mime="image/png", type=3,
                             desc="cover", data=THIRD))
        tag.save(self.filename)

        self.corrections = None

    def tearDown(self):
        os.unlink(self.filename)

    def load(self, register=True):
        tag = ID3(self.filename)
        manifest = tag.picture_manifest
        if self.corrections is None:
            self.corrections = [entry.remove() for entry in manifest]
        if register:
            for index, usage in enumerate(["poster", "entrance", "handout"]):
                if index < len(manifest):
                    manifest.register(index, usage)
        return tag

    def test_manifest_has_three_occurrences(self):
        tag = self.load()
        manifest = tag.picture_manifest
        assert len(manifest) == 3
        assert tag.getall("APIC")
        assert len(tag.getall("APIC")) == 3
        assert manifest[0].digest == manifest[1].digest
        assert manifest[0].digest != manifest[2].digest
        assert manifest[0].index == 0
        assert manifest[1].index == 1
        assert manifest[0].usage == "poster"
        assert manifest[1].usage == "entrance"

    def test_remove_only_one_occurrence(self):
        tag = self.load()
        result = tag.remove_picture("poster")
        assert result.changed
        assert result.reason == result.APPLIED
        assert len(tag.getall("APIC")) == 2
        remaining = tag.getall("APIC")
        # The entrance picture uses exactly the same bytes as the poster.
        assert remaining[0].data == SHARED
        assert remaining[1].data == THIRD

        tag.save(self.filename)
        reopened = self.load(register=False)
        assert len(reopened.getall("APIC")) == 2
        assert reopened.getall("APIC")[0].data == SHARED
        assert reopened.getall("APIC")[1].data == THIRD

    def test_correction_records_original_occurrence(self):
        tag = self.load()
        manifest = tag.picture_manifest
        correction = manifest[0].remove()
        assert correction.index == 0
        assert correction.frame_key == "APIC:cover"
        assert correction.digest == manifest[0].digest

        result = tag.apply_picture_correction(correction)
        assert result.changed
        assert result.original_selection["index"] == 0
        assert result.original_selection["digest"] == correction.digest

    def test_reopened_file_can_apply_own_correction(self):
        tag = self.load()
        correction = tag.picture_manifest[0].remove()
        tag.apply_picture_correction(correction)
        tag.save(self.filename)

        reopened = self.load(register=False)
        assert len(reopened.getall("APIC")) == 2

    def test_correction_cannot_be_copied_to_new_image_at_same_slot(self):
        source = self.load()
        correction = source.picture_manifest[0].remove()

        other = get_temp_copy(self.filename)
        try:
            other_tag = ID3(other)
            other_tag.setall("APIC", [APIC(
                encoding=0, mime="image/png", type=3, desc="cover",
                data=b"\x89PNG\r\n\x1a\nnew-version")])
            other_tag.save(other)

            target = ID3(other)
            result = target.apply_picture_correction(correction)
            assert not result.changed
            assert result.reason == result.DIFFERENT_SOURCE
            assert result.original_selection["digest"] == correction.digest
            assert result.original_selection["index"] == 0
            assert len(target.getall("APIC")) == 1

            with self.assertRaises(PictureCorrectionSourceMismatch):
                target.apply_picture_correction(correction, strict=True)
        finally:
            os.unlink(other)

    def test_ambiguous_rebind_keeps_everything(self):
        source = self.load()
        correction = source.picture_manifest[0].remove()

        other = get_temp_copy(self.filename)
        try:
            other_tag = ID3(other)
            other_tag.clear()
            other_tag.add(TIT2(encoding=3, text=["Lecture"]))
            other_tag.add_picture(APIC(
                encoding=0, mime="image/png", type=3, desc="cover",
                data=SHARED))
            other_tag.add_picture(APIC(
                encoding=0, mime="image/png", type=3, desc="cover",
                data=SHARED))
            other_tag.save(other)

            target = ID3(other)
            result = target.apply_picture_correction(
                correction, allow_rebind=True)
            assert not result.changed
            assert result.reason == result.AMBIGUOUS
            assert [c.index for c in result.candidates] == [0, 1]
            assert len(target.getall("APIC")) == 2

            with self.assertRaises(PictureCorrectionAmbiguous):
                target.apply_picture_correction(
                    correction, allow_rebind=True, strict=True)
        finally:
            os.unlink(other)

    def test_unique_rebind_at_same_index(self):
        source = self.load()
        correction = source.picture_manifest[0].remove()

        other = get_temp_copy(self.filename)
        try:
            other_tag = ID3(other)
            other_tag.clear()
            other_tag.add(TIT2(encoding=3, text=["Lecture"]))
            other_tag.add_picture(APIC(
                encoding=0, mime="image/png", type=3, desc="cover",
                data=SHARED))
            other_tag.add_picture(APIC(
                encoding=0, mime="image/png", type=3, desc="other",
                data=THIRD))
            other_tag.save(other)

            target = ID3(other)
            result = target.apply_picture_correction(
                correction, allow_rebind=True)
            assert result.changed
            assert result.reason == result.REBINDED
            # The matching occurrence is removed; the other picture stays.
            assert len(target.getall("APIC")) == 1
            assert target.getall("APIC")[0].data == THIRD
        finally:
            os.unlink(other)

    def test_digest_and_filename_do_not_replace_occurrence_identity(self):
        tag = self.load()
        manifest = tag.picture_manifest
        candidates = manifest.find(digest=manifest[0].digest)
        assert [c.index for c in candidates] == [0, 1]

        with self.assertRaises(PictureSelectionError) as cm:
            manifest.select(digest=manifest[0].digest)
        assert [c.index for c in cm.exception.candidates] == [0, 1]
        assert len(tag.getall("APIC")) == 3

    def test_plain_getall_still_works(self):
        tag = self.load()
        pictures = tag.getall("APIC")
        assert len(pictures) == 3
        assert [p.desc for p in pictures] == ["cover", "cover", "cover"]

    def test_correction_dict_roundtrip(self):
        tag = self.load()
        correction = tag.picture_manifest[1].remove()
        restored = PictureCorrection.from_dict(correction.to_dict())
        assert restored.describe_original() == correction.describe_original()
        assert restored.original_data == SHARED

        result = tag.apply_picture_correction(restored)
        assert result.changed
        assert len(tag.getall("APIC")) == 2

    def test_batch_corrections_use_one_snapshot(self):
        tag = self.load()
        manifest = tag.picture_manifest
        corrections = [manifest[0].remove(), manifest[2].remove()]
        results = tag.apply_picture_corrections(corrections)
        assert [result.changed for result in results] == [True, True]
        assert len(tag.getall("APIC")) == 1
        assert tag.getall("APIC")[0].data == SHARED

    def test_batch_with_ambiguous_correction_changes_nothing(self):
        tag = self.load()
        manifest = tag.picture_manifest
        ambiguous = PictureCorrection(
            index=5, frame_key="", digest=manifest[1].digest,
            mime=manifest[1].mime,
            desc=manifest[1].desc,
            picture_type=manifest[1].picture_type,
            size=manifest[1].size, source=manifest.source,
            original_data=manifest[1].data)
        corrections = [manifest[0].remove(), ambiguous]
        results = tag.apply_picture_corrections(corrections)
        assert [result.changed for result in results] == [False]
        assert results[0].reason == results[0].AMBIGUOUS
        assert len(tag.getall("APIC")) == 3


class TPictureReplacement(TestCase):

    def test_replace_keeps_other_shared_occurrence(self):
        filename = get_temp_empty(".mp3")
        try:
            with open(filename, "wb") as h:
                h.write(b"\xff\xfb\x90\x00" + b"\x00" * 100)
            tag = ID3()
            tag.add_picture(APIC(mime="image/png", desc="cover",
                                 data=SHARED), "poster")
            tag.add_picture(APIC(mime="image/png", desc="cover",
                                 data=SHARED), "entrance")
            replacement = APIC(mime="image/png", desc="cover",
                               data=b"replacement")
            result = tag.replace_picture("poster", replacement)
            assert result.changed
            pictures = tag.getall("APIC")
            assert len(pictures) == 2
            assert pictures[0].data == b"replacement"
            assert pictures[1].data == SHARED
        finally:
            os.unlink(filename)


if __name__ == "__main__":
    import unittest
    unittest.main()
