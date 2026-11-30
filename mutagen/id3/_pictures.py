# Copyright (C) 2026
#
# This program is free software; you can redistribute it and/or modify
# it under the terms of the GNU General Public License as published by
# the Free Software Foundation; either version 2 of the License, or
# (at your option) any later version.

"""Picture occurrence manifests and selective picture edits.

APIC frames are ordered, but the order is the only thing which distinguishes
two frames with the same description.  The same image data can also be used
for more than one purpose (for example a poster and an entrance image).  A
content digest or a filename is therefore useful for finding an image, but it
cannot tell which occurrence of that image should be changed.

This module keeps a manifest of APIC occurrences.  Every occurrence has an
index and a frame key, and can optionally be given a purpose (``usage``) by
the caller.  Edits are expressed as :class:`PictureCorrection` objects which
record which occurrence was selected as well as the image which was actually
there.  A correction only applies to the tag it was created from.  Moving it
to another file requires an explicit rebase, and ambiguous candidates are
reported instead of being guessed at.
"""

import base64
import hashlib
import os
import uuid
from collections.abc import Sequence
from dataclasses import dataclass, field
from typing import Optional

from ._frames import APIC
from ._util import error


def _normalise_source(source):
    if source is None:
        return None
    try:
        return os.fsdecode(os.fspath(source))
    except TypeError:
        return str(source)


def _same_source(left, right):
    left = _normalise_source(left)
    right = _normalise_source(right)
    if left is None or right is None:
        return left is right
    return os.path.abspath(left) == os.path.abspath(right)


def _digest(data):
    return hashlib.sha256(data).hexdigest()


def _frame_digest(frame):
    return _digest(frame.data)


def _frame_type(frame):
    return int(frame.type)


def _frame_fingerprint(frames):
    """A digest of all APIC frames in order, including their identity.

    The frame keys include the APIC salt, so two identical descriptions in a
    row get different keys.  Data is length prefixed to make the encoding
    unambiguous.
    """

    digest = hashlib.sha256()
    for index, frame in enumerate(frames):
        data = frame.data
        digest.update(b"APIC\0")
        digest.update(str(index).encode("ascii") + b"\0")
        digest.update(frame.HashKey.encode("utf-8") + b"\0")
        digest.update(frame.mime.encode("latin1", "replace") + b"\0")
        digest.update(str(_frame_type(frame)).encode("ascii") + b"\0")
        digest.update(frame.desc.encode("utf-8", "replace") + b"\0")
        digest.update(str(len(data)).encode("ascii") + b"\0")
        digest.update(data)
    return digest.hexdigest()


def _copy_frame(frame):
    return APIC(
        encoding=frame.encoding, mime=frame.mime, type=frame.type,
        desc=frame.desc, data=frame.data)


def _uri_image_name(frame):
    if frame.mime != "-->":
        return None
    try:
        uri = frame.data.decode("utf-8")
    except UnicodeDecodeError:
        try:
            uri = frame.data.decode("latin1")
        except UnicodeDecodeError:
            return None
    if not uri:
        return None
    return uri.rstrip("/").rsplit("/", 1)[-1] or None


class PictureError(error):
    """Base class for picture manifest and correction errors."""


class PictureSelectionError(PictureError, ValueError):
    """A picture selector did not identify exactly one occurrence.

    ``candidates`` contains the :class:`PictureOccurrence` objects which
    matched.  It is never a good idea to guess between candidates: they can
    contain identical image data used for different purposes.
    """

    def __init__(self, message, candidates=(), selector=None):
        super().__init__(message)
        self.candidates = tuple(candidates)
        self.selector = selector


class PictureCorrectionError(PictureError, ValueError):
    """A correction cannot be applied to the given tag."""

    def __init__(self, message, correction=None, candidates=()):
        super().__init__(message)
        self.correction = correction
        self.candidates = tuple(candidates)


class PictureCorrectionMismatch(PictureCorrectionError):
    """The selected picture is not present, or not at the expected position."""


class PictureCorrectionSourceMismatch(PictureCorrectionMismatch):
    """A correction belongs to a different file than the target."""


class PictureCorrectionAmbiguous(PictureSelectionError):
    """More than one picture is a valid target for a correction."""


@dataclass
class PictureOccurrence:
    """One APIC frame in an ordered picture manifest.

    The occurrence is the identity which should be used for edits.  ``digest``
    identifies the image bytes, but several occurrences can share it.
    """

    index: int
    frame_key: str
    mime: str
    desc: str
    picture_type: int
    size: int
    digest: str
    frame: APIC = field(repr=False, compare=False)
    source: Optional[str] = None
    usage: Optional[str] = None
    title: Optional[str] = None
    manifest_fingerprint: Optional[str] = None
    manifest_id: Optional[str] = None
    tag_id: Optional[int] = None
    data_digest: str = ""
    sha1: str = ""
    md5: str = ""

    def __post_init__(self):
        if not self.data_digest:
            self.data_digest = self.digest
        if not self.sha1:
            self.sha1 = hashlib.sha1(self.frame.data).hexdigest()
        if not self.md5:
            self.md5 = hashlib.md5(self.frame.data).hexdigest()

    @property
    def data(self):
        return self.frame.data

    @property
    def picture(self):
        return self.frame

    @property
    def key(self):
        return self.frame_key

    @property
    def hash_key(self):
        return self.frame_key

    @property
    def frame_hash(self):
        return self.frame_key

    @property
    def occurrence(self):
        return self.index

    @property
    def position(self):
        return self.index

    @property
    def slot(self):
        return self.index

    @property
    def type(self):
        return self.picture_type

    @property
    def role(self):
        return self.usage

    @property
    def purpose(self):
        return self.usage

    @property
    def filename(self):
        return self.source

    @property
    def path(self):
        return self.source

    @property
    def image_filename(self):
        return _uri_image_name(self.frame)

    @property
    def image_name(self):
        return self.image_filename

    @property
    def sha256(self):
        return self.digest

    @property
    def content_hash(self):
        return self.digest

    @property
    def occurrence_id(self):
        index = "*" if self.index is None else str(self.index)
        return "%s:%s:%s" % (index, self.frame_key, self.digest)

    @property
    def id(self):
        return self.occurrence_id

    @property
    def uid(self):
        return self.occurrence_id

    @property
    def version(self):
        return self.digest

    @property
    def frame_type(self):
        return self.picture_type

    @property
    def hash(self):
        return self.digest

    def __bytes__(self):
        return self.data

    def describe(self):
        """Return a serialisable description, without the image bytes."""

        return {
            "index": self.index,
            "position": self.index,
            "key": self.frame_key,
            "frame_key": self.frame_key,
            "desc": self.desc,
            "mime": self.mime,
            "type": int(self.picture_type),
            "size": self.size,
            "digest": self.digest,
            "sha256": self.sha256,
            "sha1": self.sha1,
            "md5": self.md5,
            "source": self.source,
            "filename": self.source,
            "usage": self.usage,
            "role": self.usage,
            "image_filename": self.image_filename,
            "occurrence_id": self.occurrence_id,
        }

    def correction(self, action="remove", replacement=None):
        return PictureCorrection.from_occurrence(
            self, action=action, replacement=replacement,
            manifest_fingerprint=self.manifest_fingerprint)

    def remove(self):
        return self.correction("remove")

    def replace(self, replacement):
        return self.correction("replace", replacement)

    def select(self):
        return self


class PictureManifest(Sequence):
    """An ordered manifest of the APIC occurrences in a tag.

    ``PictureManifest`` behaves like a read-only sequence of
    :class:`PictureOccurrence` objects.  It can also be called, so
    ``tag.picture_manifest`` and ``tag.picture_manifest()`` are equivalent.

    The manifest is a snapshot.  Create a new one after changing the tag, or
    call :meth:`refresh`.
    """

    def __init__(self, pictures=(), *, tag=None, source=None, title=None,
                 labels=None):
        self.tag = tag
        self._entries = []
        frames = list(pictures)
        fingerprint = _frame_fingerprint(frames)
        if source is None and tag is not None:
            source = getattr(tag, "filename", None)
        if title is None and tag is not None:
            try:
                title = str(tag["TIT2"])
            except (KeyError, AttributeError):
                title = None
        self.source = _normalise_source(source)
        self.title = title
        self.fingerprint = fingerprint
        self.manifest_id = uuid.uuid4().hex
        self.tag_id = (getattr(tag, "_picture_tag_token", None)
                       if tag is not None else None)

        for index, frame in enumerate(frames):
            entry = PictureOccurrence(
                index=index, frame_key=frame.HashKey, mime=frame.mime,
                desc=frame.desc, picture_type=_frame_type(frame),
                size=len(frame.data), digest=_frame_digest(frame),
                source=self.source, usage=None, title=title,
                manifest_fingerprint=fingerprint, frame=frame)
            self._entries.append(entry)

        if labels is None and tag is not None:
            labels = getattr(tag, "_picture_labels", None)
        labels = labels or {}
        for entry in self._entries:
            entry.manifest_id = self.manifest_id
            entry.tag_id = self.tag_id
        position = 0
        by_id = {entry.occurrence_id: entry for entry in self._entries}
        for usage, value in labels.items():
            entry = by_id.get(value)
            if entry is None:
                if isinstance(value, int):
                    if 0 <= value < len(self._entries):
                        entry = self._entries[value]
                elif isinstance(value, str) and value.startswith("APIC:"):
                    if position < len(self._entries):
                        entry = self._entries[position]
                        position += 1
            if entry is not None:
                entry.usage = usage

    def __call__(self):
        return self

    @classmethod
    def from_tag(cls, tag):
        return cls(tag.getall("APIC"), tag=tag,
                   labels=getattr(tag, "_picture_labels", None))

    @classmethod
    def from_frames(cls, frames, **kwargs):
        return cls(frames, **kwargs)

    def refresh(self):
        return type(self).from_tag(self.tag) if self.tag is not None else self

    @property
    def entries(self):
        return list(self._entries)

    @property
    def occurrences(self):
        return list(self._entries)

    @property
    def pictures(self):
        return [entry.frame for entry in self._entries]

    @property
    def frames(self):
        return self.pictures

    @property
    def images(self):
        return self.pictures

    @property
    def labels(self):
        return {entry.usage: entry.index for entry in self._entries
                if entry.usage is not None}

    @property
    def ids(self):
        return [entry.occurrence_id for entry in self._entries]

    @property
    def length(self):
        return len(self._entries)

    def __len__(self):
        return len(self._entries)

    def __iter__(self):
        return iter(self._entries)

    def __getitem__(self, item):
        if isinstance(item, slice):
            return self._entries[item]
        if isinstance(item, int):
            return self._entries[item]
        return self.select(item)

    def __eq__(self, other):
        if isinstance(other, PictureManifest):
            return ([(entry.index, entry.frame_key, entry.mime, entry.desc,
                      entry.picture_type, entry.digest, entry.usage)
                     for entry in self._entries] ==
                    [(entry.index, entry.frame_key, entry.mime, entry.desc,
                      entry.picture_type, entry.digest, entry.usage)
                     for entry in other._entries])
        if isinstance(other, (list, tuple)):
            return [entry.frame for entry in self._entries] == list(other)
        return NotImplemented

    __hash__ = None

    def __repr__(self):
        return "<PictureManifest length=%d fingerprint=%s>" % (
            len(self._entries), self.fingerprint[:12])

    def apply_corrections(self, corrections, *, strict=False):
        """Apply several corrections which share this manifest snapshot.

        A filter-based edit (for example removing every occurrence with a
        particular purpose) is naturally expressed as a list.  Each
        correction is checked against this manifest before anything changes,
        so an ambiguous or missing occurrence aborts the whole batch and
        leaves the pictures untouched.
        """

        corrections = list(corrections)
        for correction in corrections:
            result = apply_picture_correction(
                self, correction, strict=False, _batch=True, _check_only=True)
            if not result.would_apply:
                if strict:
                    raise_picture_correction_error(result)
                return [result]
        return [apply_picture_correction(self, correction, strict=strict,
                                         _batch=True)
                for correction in corrections]

    def items(self):
        result = []
        for entry in self._entries:
            key = entry.usage if entry.usage is not None else entry.frame_key
            result.append((key, entry))
        return result

    def keys(self):
        return [key for key, entry in self.items()]

    def values(self):
        return list(self._entries)

    def register(self, selector, usage, *, source=None, replace=False):
        """Give an occurrence a purpose, such as ``"poster"``.

        This is deliberately kept separate from the image data and digest:
        the same image can occur for several purposes.  Registering the same
        purpose twice raises unless ``replace=True``.

        Usage labels live in memory on the manifest/tag.  They describe an
        occurrence's role for this session; they are not an image name and
        are not written into the APIC frame.
        """

        existing = [entry for entry in self._entries if entry.usage == usage]
        if existing and not replace:
            raise PictureSelectionError(
                "Usage %r is already registered" % (usage,),
                candidates=existing)
        entry = self.select(selector)
        if existing and existing[0] is not entry:
            existing[0].usage = None
        entry.usage = usage
        if source is not None:
            entry.source = _normalise_source(source)
        if self.tag is not None:
            labels = getattr(self.tag, "_picture_labels", None)
            if labels is not None:
                labels[usage] = entry.index
        return entry

    def find(self, selector=None, *, index=None, key=None, frame_key=None,
             hash_key=None, usage=None, role=None, purpose=None, desc=None,
             mime=None, picture_type=None, type=None, digest=None,
             sha256=None, sha1=None, md5=None, source=None, data=None,
             predicate=None):
        """Return all occurrences matching the given evidence.

        Passing a digest or filename returns *all* occurrences which share
        it.  They are search aids, not occurrence identities; use the
        returned indexes to select one occurrence for editing.
        """

        if role is not None:
            usage = role
        if purpose is not None:
            usage = purpose
        if frame_key is not None:
            key = frame_key
        if hash_key is not None:
            key = hash_key
        if type is not None and picture_type is None:
            picture_type = type
        if sha256 is not None:
            digest = sha256
        if data is not None:
            digest = _digest(data)

        selector_entries = None
        if selector is not None:
            selector_entries = self._find_selector(selector)
            if selector_entries is not None:
                candidates = selector_entries
            else:
                candidates = list(self._entries)
        else:
            candidates = list(self._entries)

        def matches(entry):
            if index is not None and entry.index != index:
                return False
            if key is not None and entry.frame_key != key:
                return False
            if usage is not None and entry.usage != usage:
                return False
            if desc is not None and entry.desc != desc:
                return False
            if mime is not None and entry.mime != mime:
                return False
            if (picture_type is not None and
                    int(entry.picture_type) != int(picture_type)):
                return False
            if digest is not None and entry.digest != digest:
                return False
            if sha1 is not None and entry.sha1 != sha1:
                return False
            if md5 is not None and entry.md5 != md5:
                return False
            if (source is not None and
                    not _same_source(source, entry.source)):
                return False
            if predicate is not None and not predicate(entry):
                return False
            return True

        return [entry for entry in candidates if matches(entry)]

    def _find_selector(self, selector):
        if isinstance(selector, PictureOccurrence):
            return [entry for entry in self._entries if entry is selector]
        if isinstance(selector, int):
            return [entry for entry in self._entries
                    if entry.index == selector]
        if not isinstance(selector, str):
            return None

        # Frame keys include the APIC salt and are the most exact choice.
        exact = [entry for entry in self._entries
                 if entry.frame_key == selector]
        if exact:
            return exact

        exact = [entry for entry in self._entries if entry.usage == selector]
        if exact:
            return exact

        exact = [entry for entry in self._entries
                 if entry.digest == selector or entry.sha1 == selector or
                 entry.md5 == selector]
        if exact:
            return exact

        exact = [entry for entry in self._entries
                 if entry.occurrence_id == selector or
                 str(entry.index) == selector or
                 ("APIC:%d" % entry.index) == selector]
        if exact:
            return exact

        # File names and descriptions are investigation aids.  They are
        # deliberately only used when they match something; callers still
        # have to deal with the resulting ambiguity.
        basename = os.path.basename(selector)
        exact = [entry for entry in self._entries
                 if entry.desc == selector or entry.source == selector or
                 (entry.source is not None and
                  os.path.basename(entry.source) == basename) or
                 entry.image_filename == selector]
        if exact:
            return exact

        return None

    def select(self, selector=None, **kwargs):
        """Return exactly one occurrence or raise
        :class:`PictureSelectionError` with all candidates.
        """

        candidates = self.find(selector, **kwargs)
        if len(candidates) == 1:
            return candidates[0]
        if not candidates:
            raise PictureSelectionError(
                "No picture occurrence matched %r" % (selector,),
                candidates=(), selector=selector)
        raise PictureSelectionError(
            "Picture selection is ambiguous; candidates: %s" %
            ", ".join(entry.occurrence_id for entry in candidates),
            candidates=candidates, selector=selector)

    get = select

    def select_picture(self, selector=None, **kwargs):
        return self.select(selector, **kwargs)

    def remove(self, selector=None, **kwargs):
        """Create a correction which removes one occurrence."""

        entry = self.select(selector, **kwargs)
        return entry.remove()

    def replace(self, selector, replacement, **kwargs):
        """Create a correction which replaces one occurrence."""

        entry = self.select(selector, **kwargs)
        return entry.replace(_coerce_replacement(replacement, entry))

    correct = remove
    remove_occurrence = remove
    replace_occurrence = replace
    select_image = select
    get_image = select
    find_image = find
    remove_image = remove
    replace_image = replace

    @property
    def manifest(self):
        return self

    def find_matching(self, correction):
        """Find occurrences which could be the original selected image.

        The image digest is the strongest evidence, but it is deliberately
        not treated as the occurrence identity: identical image data can be
        used for several purposes.  Description, MIME type and picture type
        are only used to narrow a digest group when they leave exactly one
        candidate.  Otherwise all digest matches are reported.
        """

        candidates = [entry for entry in self._entries
                      if entry.digest == correction.digest]
        if len(candidates) <= 1:
            return candidates

        narrowed = [entry for entry in candidates
                    if self._matches_details(entry, correction)]
        if len(narrowed) == 1:
            return narrowed
        return candidates

    @staticmethod
    def _matches_details(entry, correction):
        if correction.desc and entry.desc != correction.desc:
            return False
        if correction.mime and entry.mime != correction.mime:
            return False
        if (correction.picture_type is not None and
                int(entry.picture_type) != int(correction.picture_type)):
            return False
        if correction.size is not None and entry.size != correction.size:
            return False
        return True

    def describe(self):
        return {
            "source": self.source,
            "filename": self.source,
            "title": self.title,
            "fingerprint": self.fingerprint,
            "pictures": [entry.describe() for entry in self._entries],
            "occurrences": [entry.describe() for entry in self._entries],
        }

    def to_dict(self):
        return self.describe()

    def pprint(self):
        lines = []
        for entry in self._entries:
            usage = " usage=%s" % entry.usage if entry.usage else ""
            lines.append("%d: %s%s (%s, %d bytes, %s)" % (
                entry.index, entry.frame_key, usage, entry.mime,
                entry.size, entry.digest[:12]))
        return "\n".join(lines)


@dataclass
class PictureCorrection:
    """A request to remove or replace one picture occurrence.

    The correction records the index, the frame key and the digest of the
    image that was selected.  ``source_fingerprint`` and ``source`` bind it
    to the manifest it came from.  It is intentionally not a bare digest:
    two occurrences may share both a description and the exact same bytes.
    """

    index: Optional[int] = None
    frame_key: str = ""
    digest: str = ""
    action: str = "remove"
    mime: str = ""
    desc: str = ""
    picture_type: Optional[int] = None
    size: Optional[int] = None
    source: Optional[str] = None
    usage: Optional[str] = None
    title: Optional[str] = None
    source_fingerprint: Optional[str] = None
    source_manifest_id: Optional[str] = None
    source_tag_id: Optional[int] = None
    original_data: bytes = field(default=b"", repr=False)
    replacement: Optional[APIC] = field(default=None, repr=False)
    original_frame: Optional[APIC] = field(default=None, repr=False,
                                          compare=False)

    def __post_init__(self):
        if self.action not in ("remove", "replace"):
            raise ValueError("action must be 'remove' or 'replace'")
        if self.action == "replace" and self.replacement is None:
            raise ValueError("a replace correction needs a replacement")
        self.source = _normalise_source(self.source)
        if self.replacement is not None:
            self.replacement = _copy_frame(self.replacement)

    @classmethod
    def from_occurrence(cls, occurrence, action="remove", replacement=None,
                        manifest_fingerprint=None):
        return cls(
            index=occurrence.index, frame_key=occurrence.frame_key,
            digest=occurrence.digest, action=action, mime=occurrence.mime,
            desc=occurrence.desc, picture_type=occurrence.picture_type,
            size=occurrence.size, source=occurrence.source,
            usage=occurrence.usage, title=occurrence.title,
            source_fingerprint=(manifest_fingerprint if
                                manifest_fingerprint is not None else
                                occurrence.manifest_fingerprint),
            source_manifest_id=getattr(occurrence, "manifest_id", None),
            source_tag_id=getattr(occurrence, "tag_id", None),
            original_data=occurrence.data,
            replacement=replacement, original_frame=occurrence.frame)

    @property
    def original(self):
        frame = self.original_frame
        if frame is None:
            frame = APIC(encoding=0, mime=self.mime or "image/jpeg",
                         type=self.picture_type or 0, desc=self.desc or "",
                         data=self.original_data)
        return PictureOccurrence(
            index=self.index, frame_key=self.frame_key, mime=self.mime,
            desc=self.desc, picture_type=(self.picture_type or 0),
            size=(self.size if self.size is not None else
                  len(self.original_data)), digest=self.digest,
            source=self.source, usage=self.usage, title=self.title,
            manifest_fingerprint=self.source_fingerprint, frame=frame)

    @property
    def key(self):
        return self.frame_key

    @property
    def hash_key(self):
        return self.frame_key

    @property
    def type(self):
        return self.picture_type

    @property
    def role(self):
        return self.usage

    @property
    def purpose(self):
        return self.usage

    @property
    def filename(self):
        return self.source

    @property
    def sha1(self):
        return hashlib.sha1(self.original_data).hexdigest()

    @property
    def sha256(self):
        return self.digest

    @property
    def md5(self):
        return hashlib.md5(self.original_data).hexdigest()

    @property
    def occurrence_id(self):
        return "%d:%s:%s" % (self.index, self.frame_key, self.digest)

    @property
    def id(self):
        return self.occurrence_id

    def describe_original(self):
        """Explain which actual image version was originally selected."""

        return {
            "index": self.index,
            "position": self.index,
            "key": self.frame_key,
            "frame_key": self.frame_key,
            "desc": self.desc,
            "mime": self.mime,
            "type": self.picture_type,
            "size": (self.size if self.size is not None else
                     len(self.original_data)),
            "digest": self.digest,
            "sha256": self.sha256,
            "sha1": self.sha1,
            "md5": self.md5,
            "source": self.source,
            "filename": self.source,
            "usage": self.usage,
            "title": self.title,
            "occurrence_id": self.occurrence_id,
        }

    describe_original_image = describe_original

    def describe(self):
        result = self.describe_original()
        result["action"] = self.action
        result["source_fingerprint"] = self.source_fingerprint
        return result

    def to_dict(self):
        result = self.describe()
        result["original_data"] = base64.b64encode(
            self.original_data).decode("ascii")
        if self.replacement is not None:
            result["replacement"] = {
                "encoding": int(self.replacement.encoding),
                "mime": self.replacement.mime,
                "type": int(self.replacement.type),
                "desc": self.replacement.desc,
                "data": base64.b64encode(
                    self.replacement.data).decode("ascii"),
            }
        return result

    @classmethod
    def from_dict(cls, data):
        replacement = None
        replacement_data = data.get("replacement")
        if replacement_data:
            replacement = APIC(
                encoding=replacement_data.get("encoding", 0),
                mime=replacement_data.get("mime", ""),
                type=replacement_data.get("type", 0),
                desc=replacement_data.get("desc", ""),
                data=base64.b64decode(replacement_data.get("data", "")))
        original_data = data.get("original_data", "")
        if original_data:
            original_data = base64.b64decode(original_data)
        return cls(
            index=data.get("index"),
            frame_key=data.get("frame_key", data.get("key", "")),
            digest=data.get("digest", ""), action=data.get("action", "remove"),
            mime=data.get("mime", ""), desc=data.get("desc", ""),
            picture_type=data.get("type", data.get("picture_type")),
            size=data.get("size"), source=data.get("source"),
            usage=data.get("usage", data.get("role")),
            title=data.get("title"),
            source_fingerprint=data.get("source_fingerprint"),
            original_data=original_data, replacement=replacement)

    def check(self, target, *, allow_rebind=False):
        """Return what applying this correction to ``target`` would do."""

        return apply_picture_correction(
            target, self, allow_rebind=allow_rebind, strict=False,
            _check_only=True)

    explain = check
    inspect = check

    def apply(self, target, *, allow_rebind=False, strict=False):
        return apply_picture_correction(
            target, self, allow_rebind=allow_rebind, strict=strict)

    apply_to = apply

    def can_apply(self, target):
        """Whether this correction can be applied without rebinding."""

        manifest = _as_manifest(target)
        if not _same_document(self, manifest):
            return False
        return len(manifest.find(
            index=self.index, key=self.frame_key, digest=self.digest)) == 1

    def resolve(self, target):
        """Return the candidate occurrence(s) in another document."""

        manifest = _as_manifest(target)
        return manifest.find_matching(self)

    def rebind(self, target):
        """Return a correction for an equivalent occurrence in another tag.

        The original image version must still be identifiable.  If two
        candidates remain, a :class:`PictureCorrectionAmbiguous` error lists
        them and no picture is changed.
        """

        manifest = _as_manifest(target)
        local = self._new_for(manifest)
        candidates = manifest.find_matching(self)
        return _rebind_from_candidates(local, manifest, candidates)

    def _new_for(self, manifest):
        return PictureCorrection(
            index=self.index, frame_key=self.frame_key, digest=self.digest,
            action=self.action, mime=self.mime, desc=self.desc,
            picture_type=self.picture_type, size=self.size,
            source=manifest.source, usage=self.usage, title=manifest.title,
            source_fingerprint=manifest.fingerprint,
            source_manifest_id=manifest.manifest_id,
            source_tag_id=manifest.tag_id,
            original_data=self.original_data,
            replacement=(_copy_frame(self.replacement)
                         if self.replacement is not None else None),
            original_frame=self.original_frame)

    def __str__(self):
        index = "*" if self.index is None else str(self.index)
        return ("%s picture occurrence %s (%s, %s, %d bytes, %s)" % (
            self.action, index, self.frame_key, self.mime,
            len(self.original_data), self.digest[:12]))


@dataclass
class PictureCorrectionResult:
    """The outcome of applying a :class:`PictureCorrection`."""

    correction: PictureCorrection
    applied: bool
    reason: str
    candidates: tuple = ()
    removed: Optional[PictureOccurrence] = None
    added: Optional[APIC] = None
    target_fingerprint: Optional[str] = None
    target_source: Optional[str] = None
    message: str = ""
    dry_run: bool = False

    APPLIED = "applied"
    REBINDED = "rebinded"
    DRY_RUN = "dry-run"
    DIFFERENT_SOURCE = "different-source"
    DIFFERENT_VERSION = "different-version"
    ORIGINAL_MISSING = "original-missing"
    AMBIGUOUS = "ambiguous"

    @property
    def original(self):
        return self.correction.original

    @property
    def original_image(self):
        return self.correction.describe_original()

    @property
    def removed_image(self):
        return self.removed

    @property
    def original_selection(self):
        if self.correction is None:
            return {}
        return self.correction.describe_original()

    @property
    def changed(self):
        return self.applied and not self.dry_run

    @property
    def would_apply(self):
        return self.dry_run and self.reason in (
            self.APPLIED, self.REBINDED, self.DRY_RUN)

    @property
    def proposed(self):
        return self.would_apply

    @property
    def ok(self):
        return self.applied

    @property
    def kept(self):
        return self.candidates

    def __bool__(self):
        return self.applied

    def describe(self):
        return {
            "applied": self.applied,
            "changed": self.changed,
            "reason": self.reason,
            "message": self.message,
            "original": (self.correction.describe_original()
                         if self.correction is not None else {}),
            "original_selection": self.original_selection,
            "candidates": [entry.describe() for entry in self.candidates],
            "target_fingerprint": self.target_fingerprint,
            "target_source": self.target_source,
        }

    def pprint(self):
        return self.message

    report = describe
    as_dict = describe


def raise_picture_correction_error(result):
    if result.reason == PictureCorrectionResult.AMBIGUOUS:
        raise PictureCorrectionAmbiguous(
            result.message, candidates=result.candidates,
            selector=result.correction.occurrence_id
            if result.correction is not None else None)
    raise PictureCorrectionMismatch(
        result.message, correction=result.correction,
        candidates=result.candidates)


def _as_manifest(target):
    if isinstance(target, PictureManifest):
        return target
    if hasattr(target, "getall"):
        return PictureManifest.from_tag(target)
    raise TypeError("expected an ID3 tag or PictureManifest")


def _candidate_message(correction, candidates):
    details = []
    for entry in candidates:
        usage = " usage=%s" % entry.usage if entry.usage else ""
        details.append("%d:%s%s (%s, %s)" % (
            entry.index, entry.frame_key, usage, entry.mime,
            entry.digest[:12]))
    return "candidates: %s" % ", ".join(details)


def _rebind_from_candidates(correction, manifest, candidates):
    if not candidates:
        raise PictureCorrectionMismatch(
            "The original picture selected by the correction is not present; "
            "original was %s at index %d (%s, %s)" % (
                correction.frame_key, correction.index, correction.mime,
                correction.digest),
            correction=correction)
    if len(candidates) > 1:
        raise PictureCorrectionAmbiguous(
            "More than one picture matches the original selection; keeping "
            "all pictures. " + _candidate_message(correction, candidates),
            candidates=candidates, selector=correction.occurrence_id)

    candidate = candidates[0]
    if (correction.usage is not None and candidate.usage is not None and
            candidate.usage != correction.usage):
        raise PictureCorrectionMismatch(
            "The only matching picture is registered for a different "
            "purpose (%r, originally %r); keeping all pictures. %s" % (
                candidate.usage, correction.usage,
                _candidate_message(correction, candidates)),
            correction=correction, candidates=candidates)
    if candidate.index != correction.index:
        raise PictureCorrectionMismatch(
            "The only matching picture is at a different position (%d, "
            "originally %d) and there is no usage evidence; keeping all "
            "pictures. %s" % (
                candidate.index, correction.index,
                _candidate_message(correction, candidates)),
            correction=correction, candidates=candidates)

    return candidate.correction(
        action=correction.action, replacement=correction.replacement)


def _remove_occurrence(manifest, entry):
    tag = manifest.tag
    if tag is None:
        raise TypeError("PictureManifest is not attached to an ID3 tag")
    del tag[entry.frame_key]
    labels = getattr(tag, "_picture_labels", None)
    if labels:
        for usage, value in list(labels.items()):
            if value == entry.frame_key:
                del labels[usage]


def _replace_occurrence(manifest, entry, replacement):
    tag = manifest.tag
    if tag is None:
        raise TypeError("PictureManifest is not attached to an ID3 tag")

    replacement = _copy_frame(replacement)
    replacement_salt = ""
    while True:
        replacement.salt = replacement_salt
        new_key = replacement.HashKey
        if new_key == entry.frame_key or new_key not in tag:
            break
        replacement_salt += " "

    items = list(tag.items())
    tag.clear()
    for key, frame in items:
        if key == entry.frame_key:
            tag[new_key] = replacement
        else:
            tag[key] = frame

    labels = getattr(tag, "_picture_labels", None)
    if labels:
        for usage, value in list(labels.items()):
            if value == entry.frame_key:
                labels[usage] = new_key
    return replacement


def _same_document(correction, manifest):
    """Whether the correction was made from this document, not just data.

    A reopened file is the same document when both the source and the
    manifest fingerprint match.  An in-memory tag has no source, so fall
    back to the manifest identity it was created from.
    """

    if correction.source is None and manifest.source is None:
        if (correction.source_tag_id is not None and
                correction.source_tag_id == manifest.tag_id):
            return True
        return (correction.source_manifest_id is not None and
                correction.source_manifest_id == manifest.manifest_id)
    return _same_source(correction.source, manifest.source)


def _coerce_replacement(replacement, entry):
    if isinstance(replacement, APIC):
        return replacement
    if isinstance(replacement, (bytes, bytearray)):
        return APIC(encoding=entry.frame.encoding, mime=entry.mime,
                    type=entry.picture_type, desc=entry.desc,
                    data=bytes(replacement))
    raise TypeError("replacement must be an APIC frame or bytes")


def apply_picture_correction(target, correction, *, allow_rebind=False,
                             strict=False, _batch=False, _check_only=False):
    """Apply a picture correction to a tag or manifest.

    By default a correction only applies to the exact manifest it was made
    from.  When it is moved to another file, the result is not applied and
    describes the original selected image version.  Pass ``allow_rebind=True``
    only when the caller has verified that a unique, position- or
    usage-supported occurrence is the right one.
    """

    manifest = _as_manifest(target)
    candidates = manifest.find_matching(correction)
    target_fingerprint = manifest.fingerprint
    same_source = _same_source(correction.source, manifest.source)

    if _same_document(correction, manifest):
        if (not _batch and correction.source_fingerprint is not None and
                correction.source_fingerprint != target_fingerprint):
            consumed = not candidates
            result = PictureCorrectionResult(
                correction=correction, applied=False,
                reason=(PictureCorrectionResult.ORIGINAL_MISSING
                        if consumed else
                        PictureCorrectionResult.DIFFERENT_VERSION),
                candidates=tuple(candidates),
                target_fingerprint=target_fingerprint,
                target_source=manifest.source,
                message=_not_applied_message(
                    correction, manifest, candidates,
                    PictureCorrectionResult.DIFFERENT_VERSION
                    if not consumed else
                    PictureCorrectionResult.ORIGINAL_MISSING))
            if strict:
                raise PictureCorrectionMismatch(
                    result.message, correction=correction,
                    candidates=candidates)
            return result
        exact = manifest.find(
            index=correction.index, key=correction.frame_key,
            digest=correction.digest)
        if len(exact) == 1:
            return _apply_exact(manifest, correction, exact[0],
                                PictureCorrectionResult.APPLIED, _check_only)
        if not exact:
            exact = manifest.find(key=correction.frame_key,
                                  digest=correction.digest)
        if len(exact) == 1:
            return _apply_exact(manifest, correction, exact[0],
                                PictureCorrectionResult.APPLIED, _check_only)

        reason = (PictureCorrectionResult.AMBIGUOUS if len(candidates) > 1
                  else PictureCorrectionResult.ORIGINAL_MISSING)
        result = PictureCorrectionResult(
            correction=correction, applied=False, reason=reason,
            candidates=tuple(candidates), target_fingerprint=target_fingerprint,
            target_source=manifest.source,
            message=_not_applied_message(correction, manifest, candidates,
                                         reason))
        if strict:
            if reason == PictureCorrectionResult.AMBIGUOUS:
                raise PictureCorrectionAmbiguous(
                    result.message, candidates=candidates,
                    selector=correction.occurrence_id)
            raise PictureCorrectionMismatch(
                result.message, correction=correction,
                candidates=candidates)
        return result

    if not allow_rebind:
        reason = (PictureCorrectionResult.DIFFERENT_SOURCE
                  if not same_source else
                  PictureCorrectionResult.ORIGINAL_MISSING)
        result = PictureCorrectionResult(
            correction=correction, applied=False, reason=reason,
            candidates=tuple(candidates), target_fingerprint=target_fingerprint,
            target_source=manifest.source,
            message=_not_applied_message(correction, manifest, candidates,
                                         reason))
        if strict:
            cls = (PictureCorrectionSourceMismatch
                   if reason == PictureCorrectionResult.DIFFERENT_SOURCE
                   else PictureCorrectionMismatch)
            raise cls(result.message, correction=correction,
                      candidates=candidates)
        return result

    try:
        rebased = _rebind_from_candidates(
            correction._new_for(manifest), manifest, candidates)
    except PictureSelectionError as exc:
        reason = (PictureCorrectionResult.AMBIGUOUS
                  if isinstance(exc, PictureCorrectionAmbiguous)
                  else PictureCorrectionResult.ORIGINAL_MISSING)
        result = PictureCorrectionResult(
            correction=correction, applied=False, reason=reason,
            candidates=tuple(exc.candidates), target_fingerprint=target_fingerprint,
            target_source=manifest.source,
            message=str(exc))
        if strict:
            raise
        return result
    except PictureCorrectionError as exc:
        result = PictureCorrectionResult(
            correction=correction, applied=False,
            reason=PictureCorrectionResult.ORIGINAL_MISSING,
            candidates=tuple(exc.candidates), target_fingerprint=target_fingerprint,
            target_source=manifest.source, message=str(exc))
        if strict:
            raise
        return result

    exact = manifest.find(
        index=rebased.index, key=rebased.frame_key, digest=rebased.digest)
    if len(exact) != 1:
        result = PictureCorrectionResult(
            correction=correction, applied=False,
            reason=PictureCorrectionResult.ORIGINAL_MISSING,
            candidates=tuple(exact), target_fingerprint=target_fingerprint,
            target_source=manifest.source,
            message=_not_applied_message(
                correction, manifest, exact,
                PictureCorrectionResult.ORIGINAL_MISSING))
        if strict:
            raise PictureCorrectionMismatch(
                result.message, correction=correction, candidates=exact)
        return result
    return _apply_exact(manifest, rebased, exact[0],
                        PictureCorrectionResult.REBINDED, _check_only)


def _apply_exact(manifest, correction, entry, reason, check_only=False):
    if check_only:
        return PictureCorrectionResult(
            correction=correction, applied=False, reason=reason,
            candidates=(), target_fingerprint=manifest.fingerprint,
            target_source=manifest.source, dry_run=True,
            message="would %s picture occurrence %d (%s, %s)" % (
                correction.action, entry.index, entry.frame_key,
                entry.digest[:12]))
    if correction.action == "remove":
        _remove_occurrence(manifest, entry)
        removed = entry
        added = None
    else:
        added = _replace_occurrence(manifest, entry, correction.replacement)
        removed = entry

    return PictureCorrectionResult(
        correction=correction, applied=True, reason=reason,
        candidates=(), removed=removed, added=added,
        target_fingerprint=manifest.fingerprint,
        target_source=manifest.source,
        message="%s picture occurrence %d (%s, %s)" % (
            correction.action, entry.index, entry.frame_key,
            entry.digest[:12]))


def _not_applied_message(correction, manifest, candidates, reason):
    if reason == PictureCorrectionResult.AMBIGUOUS:
        lead = ("Correction is ambiguous; keeping all pictures. " +
                _candidate_message(correction, candidates))
    elif reason == PictureCorrectionResult.DIFFERENT_SOURCE:
        lead = ("Correction belongs to another source. Original selection: "
                "index %s, %s, %s, %s, %d bytes. " % (
                    "*" if correction.index is None else correction.index,
                    correction.frame_key, correction.mime, correction.digest,
                    len(correction.original_data)))
        if candidates:
            lead += _candidate_message(correction, candidates)
        else:
            lead += "No matching candidate in the target."
    elif reason == PictureCorrectionResult.DIFFERENT_VERSION:
        lead = ("The target is a different picture manifest; keeping all "
                "pictures. Original selection: index %s, %s, %s, %s, "
                "%d bytes. " % (
                    "*" if correction.index is None else correction.index,
                    correction.frame_key, correction.mime, correction.digest,
                    len(correction.original_data)))
        if candidates:
            lead += _candidate_message(correction, candidates)
        else:
            lead += "No matching candidate in the target."
    else:
        lead = ("The original picture was not found; keeping all pictures. "
                "Original selection: index %s, %s, %s, %s, %d bytes. " % (
                    "*" if correction.index is None else correction.index,
                    correction.frame_key, correction.mime, correction.digest,
                    len(correction.original_data)))
        if candidates:
            lead += _candidate_message(correction, candidates)
    return lead


ImageManifest = PictureManifest
ImageOccurrence = PictureOccurrence
ImageCorrection = PictureCorrection
ImageCorrectionResult = PictureCorrectionResult
APICManifest = PictureManifest
APICOccurrence = PictureOccurrence
APICCorrection = PictureCorrection


@dataclass
class PictureCorrectionSet(Sequence):
    """A collection of picture corrections from one manifest snapshot."""

    corrections: list = field(default_factory=list)

    def add(self, correction):
        if not isinstance(correction, PictureCorrection):
            raise TypeError("%r is not a PictureCorrection" % (correction,))
        self.corrections.append(correction)
        return correction

    def __iter__(self):
        return iter(self.corrections)

    def __len__(self):
        return len(self.corrections)

    def __getitem__(self, index):
        return self.corrections[index]

    def apply(self, target, *, strict=False):
        return _as_manifest(target).apply_corrections(
            self.corrections, strict=strict)

    def describe(self):
        return [correction.describe() for correction in self.corrections]
