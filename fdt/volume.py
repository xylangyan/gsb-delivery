"""
Concatenated DTB volume support.

A volume is one physical blob holding several ordinary, self-contained DTB
packages back to back. A directory records the reliable start offset and
length of every package. Each read is bounded to its own package, so the
header, structure, strings and memory reserve map of one result can never
borrow state produced for another package.
"""

from . import FDT, Node, PropWords, parse_dtb
from .header import Header
from .misc import BoundedReader


class PackageManifest:
    """ Directory entry: where one package lives inside the volume. """

    def __init__(self, index: int, offset: int, length: int):
        self.index = index
        self.offset = offset
        self.length = length

    def as_evidence(self) -> dict:
        return {
            'index': self.index,
            'offset': self.offset,
            'length': self.length,
        }


class QueryResult:
    """
    Result of querying one signed package.

    Carries the package index, the absolute property path that was resolved,
    the package's own memory reserve entries and a fresh FDT object built only
    from that package's bytes.
    """

    def __init__(self, fdt_obj, package_index: int, property_path: str,
                 property_obj, reserve_entries: list):
        self.fdt = fdt_obj
        self.package_index = package_index
        self.property_path = property_path
        self.property = property_obj
        self.reserve_entries = [dict(entry) for entry in reserve_entries]

    @property
    def reserve_map(self):
        return [dict(entry) for entry in self.reserve_entries]


class CorrectionReceipt:
    """
    Reversible correction record for one signed package.

    The original volume stays read-only; the receipt keeps both the original
    and the corrected standalone DTB plus the directory positions before and
    after, so the exact correction can be applied or undone.
    """

    def __init__(self, package_index: int, node_path: str, old_name: str,
                 new_name: str, old_blob: bytes, new_blob: bytes,
                 old_position: dict, new_position: dict,
                 strings_before: tuple, strings_after: tuple):
        self.package_index = package_index
        self.node_path = node_path
        self.old_name = old_name
        self.new_name = new_name
        self.old_blob = bytes(old_blob)
        self.new_blob = bytes(new_blob)
        self.old_position = dict(old_position)
        self.new_position = dict(new_position)
        self.strings_before = tuple(strings_before)
        self.strings_after = tuple(strings_after)


def build_package(prop_name: str, prop_value: int, reserve_addr: int,
                  reserve_size: int = 256, node_name: str = 'box',
                  version: int = Header.MAX_VERSION) -> bytes:
    """
    Build a small standalone version-17 DTB with one /<node_name> node.
    """
    fdt_obj = FDT()
    fdt_obj.entries = [{'address': reserve_addr, 'size': reserve_size}]
    node = Node(node_name)
    node.append(PropWords(prop_name, prop_value))
    fdt_obj.root.append(node)
    return fdt_obj.to_dtb(version=version)


def _strings_evidence(blob: bytes) -> tuple:
    header = Header.parse(blob)
    region = blob[header.off_dt_strings:header.off_dt_strings + header.size_dt_strings]
    return tuple(name.decode('ascii') for name in region.split(b'\0') if name)


class DTBVolume:
    """ Read-only concatenated volume described by a package directory. """

    def __init__(self, data: bytes, entries):
        self._data = bytes(data)
        self._entries = []
        for index, (offset, length) in enumerate(entries):
            if offset < 0 or length <= 0 or offset + length > len(self._data):
                raise ValueError("Package {} is outside of the volume".format(index))
            self._entries.append(PackageManifest(index, offset, length))
        for earlier, later in zip(self._entries, self._entries[1:]):
            if earlier.offset + earlier.length > later.offset:
                raise ValueError("Package directory entries overlap")

    @classmethod
    def from_packages(cls, blobs) -> 'DTBVolume':
        """ Concatenate standalone DTB blobs and derive a directory. """
        data = bytes()
        entries = []
        for blob in blobs:
            entries.append((len(data), len(blob)))
            data += bytes(blob)
        return cls(data, entries)

    @property
    def data(self) -> bytes:
        return self._data

    @property
    def directory(self) -> list:
        return [entry.as_evidence() for entry in self._entries]

    def __len__(self):
        return len(self._entries)

    def manifest(self, index: int) -> PackageManifest:
        return self._entries[index]

    def package_view(self, index: int) -> BoundedReader:
        """ Bounded reader covering exactly this package's signed bytes. """
        entry = self._entries[index]
        return BoundedReader(self._data, entry.offset, entry.length)

    def package_bytes(self, index: int) -> bytes:
        entry = self._entries[index]
        return bytes(self._data[entry.offset:entry.offset + entry.length])

    def open_package(self, index: int) -> FDT:
        """ Parse one package through the original parse_dtb, fully bounded. """
        entry = self._entries[index]
        fdt_obj = parse_dtb(self._data, entry.offset, entry.length)
        fdt_obj.source_package = index
        return fdt_obj

    def query(self, index: int, node_path: str, prop_name: str) -> QueryResult:
        fdt_obj = self.open_package(index)
        prop = fdt_obj.get_node(node_path).get_property(prop_name)
        if prop is None:
            raise ValueError("Property {!r} not found at {!r} in package {}".format(
                prop_name, node_path, index))
        property_path = node_path.rstrip('/') + '/' + prop_name
        if not property_path.startswith('/'):
            property_path = '/' + property_path
        return QueryResult(fdt_obj, index, property_path, prop, fdt_obj.entries)


class MutableDirectory:
    """
    Directory of package blobs that supports successive corrections.

    Only the corrected package is rebuilt; unchanged packages keep their blob
    and are not copied. Physical offsets are recomputed from the cumulative
    blob lengths, so a longer corrected name moves every following package.
    """

    def __init__(self, blobs):
        self._blobs = [bytes(blob) for blob in blobs]
        self._refresh()

    @classmethod
    def from_volume(cls, volume: 'DTBVolume') -> 'MutableDirectory':
        """ Derive a correction workspace without touching the signed volume. """
        return cls([volume.package_bytes(index) for index in range(len(volume))])

    def to_bytes(self) -> bytes:
        """ Concatenate the current blobs on demand; unchanged data is reused. """
        return b''.join(self._blobs)

    def _refresh(self):
        offset = 0
        self._entries = []
        for index, blob in enumerate(self._blobs):
            self._entries.append(PackageManifest(index, offset, len(blob)))
            offset += len(blob)

    @property
    def directory(self) -> list:
        return [entry.as_evidence() for entry in self._entries]

    @property
    def blobs(self) -> list:
        return [bytes(blob) for blob in self._blobs]

    def manifest(self, index: int) -> PackageManifest:
        return self._entries[index]

    def package_bytes(self, index: int) -> bytes:
        return bytes(self._blobs[index])

    def package_view(self, index: int) -> BoundedReader:
        entry = self._entries[index]
        return BoundedReader(self._blobs[index], 0, entry.length)

    def open_package(self, index: int) -> FDT:
        fdt_obj = parse_dtb(self._blobs[index], 0, len(self._blobs[index]))
        fdt_obj.source_package = index
        return fdt_obj

    def query(self, index: int, node_path: str, prop_name: str) -> QueryResult:
        fdt_obj = self.open_package(index)
        prop = fdt_obj.get_node(node_path).get_property(prop_name)
        if prop is None:
            raise ValueError("Property {!r} not found at {!r} in package {}".format(
                prop_name, node_path, index))
        property_path = node_path.rstrip('/') + '/' + prop_name
        if not property_path.startswith('/'):
            property_path = '/' + property_path
        return QueryResult(fdt_obj, index, property_path, prop, fdt_obj.entries)

    def correct(self, index: int, node_path: str, old_name: str,
                new_name: str, new_value=None) -> CorrectionReceipt:
        """
        Produce a standalone corrected DTB for one package and issue a receipt.

        The property name and its value length may both change. The strings
        table is rebuilt from the property objects, so a string offset shared
        with another property keeps that property's real name instead of being
        overwritten.
        """
        old_blob = bytes(self._blobs[index])
        old_position = self._entries[index].as_evidence()
        strings_before = _strings_evidence(old_blob)

        fdt_obj = parse_dtb(old_blob, 0, len(old_blob))
        node = fdt_obj.get_node(node_path)
        prop = node.get_property(old_name)
        if prop is None:
            raise ValueError("Property {!r} not found at {!r} in package {}".format(
                old_name, node_path, index))
        if node.get_property(new_name) is not None and new_name != old_name:
            raise ValueError("Property {!r} already exists at {!r}".format(
                new_name, node_path))

        prop.set_name(new_name)
        if new_value is not None:
            node.set_property(new_name, new_value)
        new_blob = fdt_obj.to_dtb()
        strings_after = _strings_evidence(new_blob)

        self._blobs[index] = bytes(new_blob)
        self._refresh()
        new_position = self._entries[index].as_evidence()

        return CorrectionReceipt(index, node_path, old_name, new_name,
                                 old_blob, new_blob, old_position, new_position,
                                 strings_before, strings_after)

    def _check_receipt_target(self, receipt: CorrectionReceipt, expected_name: str):
        index = receipt.package_index
        if not 0 <= index < len(self._blobs):
            raise ValueError("Receipt package {} is outside of the directory".format(index))
        current = parse_dtb(self._blobs[index], 0, len(self._blobs[index]))
        try:
            names = [prop.name for prop in current.get_node(receipt.node_path).props]
        except ValueError:
            raise ValueError(
                "Receipt node {!r} does not exist in package {}".format(
                    receipt.node_path, index))
        if expected_name not in names:
            raise ValueError(
                "Receipt expects property {!r} at {!r}, found {} in package {}".format(
                    expected_name, receipt.node_path, names, index))

    def apply_receipt(self, receipt: CorrectionReceipt):
        """ Re-apply a correction; valid only while the original name is present. """
        self._check_receipt_target(receipt, receipt.old_name)
        self._blobs[receipt.package_index] = bytes(receipt.new_blob)
        self._refresh()

    def rollback_receipt(self, receipt: CorrectionReceipt):
        """ Undo a correction; valid only while the corrected name is present. """
        self._check_receipt_target(receipt, receipt.new_name)
        self._blobs[receipt.package_index] = bytes(receipt.old_blob)
        self._refresh()
