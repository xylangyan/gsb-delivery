from __future__ import annotations

from struct import Struct
from typing import Any, AsyncGenerator, AsyncIterable, Container, Generator, Iterable, NewType, Optional, Tuple
import asyncio
import contextvars
import bz2
import zlib

from Crypto.Cipher import AES
from Crypto.Hash import HMAC, SHA1
from Crypto.Util import Counter
from Crypto.Protocol.KDF import PBKDF2

from stream_inflate import stream_inflate64

from ._zipcrypto import zipcrypto_decryptor


# Type is private to prevent users from inventing new values
_Encryption = NewType('_Encryption', object)

NO_ENCRYPTION: _Encryption = _Encryption(object())
ZIP_CRYPTO: _Encryption = _Encryption(object())
AE_1: _Encryption = _Encryption(object())
AE_2: _Encryption = _Encryption(object())
AES_128: _Encryption = _Encryption(object())
AES_192: _Encryption = _Encryption(object())
AES_256: _Encryption = _Encryption(object())

_ALL_ENCRYPTIONS = (NO_ENCRYPTION, ZIP_CRYPTO, AE_1, AE_2, AES_128, AES_192, AES_256)
_DEFAULT_CHUNK_SIZE = 65536

DIRECTORY_RECEIPT_PENDING = 'pending'
DIRECTORY_RECEIPT_COMPLETE = 'complete'
DIRECTORY_RECEIPT_MISMATCH = 'mismatch'
DIRECTORY_RECEIPT_TAIL_TRUNCATED = 'tail_truncated'


class DirectoryEntryReceipt:
    # The record of one physical local file header actually received while streaming.
    # It intentionally holds only metadata (name, offsets, CRC and sizes), never body bytes.

    def __init__(
        self,
        index: int,
        name: bytes,
        local_header_offset: int,
        expected_crc32: Optional[int],
        expected_compressed_size: Optional[int],
        expected_uncompressed_size: Optional[int],
    ) -> None:
        self.index = index
        self.name = name
        self.local_header_offset = local_header_offset
        self.expected_crc32 = expected_crc32
        self.expected_compressed_size = expected_compressed_size
        self.expected_uncompressed_size = expected_uncompressed_size
        self.crc32: Optional[int] = None
        self.compressed_size: Optional[int] = None
        self.uncompressed_size: Optional[int] = None
        self.verified = False
        self.error: Optional[BaseException] = None

    @property
    def offset(self) -> int:
        return self.local_header_offset

    @property
    def header_offset(self) -> int:
        return self.local_header_offset

    @property
    def crc(self) -> Optional[int]:
        return self.crc32 if self.crc32 is not None else self.expected_crc32

    @property
    def size(self) -> Optional[int]:
        return self.uncompressed_size if self.uncompressed_size is not None else self.expected_uncompressed_size

    @property
    def ok(self) -> bool:
        return self.verified

    @property
    def is_verified(self) -> bool:
        return self.verified

    @property
    def status(self) -> str:
        if self.verified:
            return 'verified'
        return 'failed' if self.error is not None else 'unverified'

    def __repr__(self) -> str:
        return (
            'DirectoryEntryReceipt(index=%r, name=%r, local_header_offset=%r, verified=%r)'
            % (self.index, self.name, self.local_header_offset, self.verified)
        )


class DirectoryCatalogEntry:
    # One entry parsed from the central directory tail.

    def __init__(
        self,
        index: int,
        name: bytes,
        local_header_offset: int,
        crc32: int,
        compressed_size: int,
        uncompressed_size: int,
        offset: Optional[int] = None,
    ) -> None:
        self.index = index
        self.name = name
        self.local_header_offset = local_header_offset
        self.crc32 = crc32
        self.compressed_size = compressed_size
        self.uncompressed_size = uncompressed_size
        self.offset = offset

    @property
    def header_offset(self) -> int:
        return self.local_header_offset

    @property
    def crc(self) -> int:
        return self.crc32

    @property
    def size(self) -> int:
        return self.uncompressed_size

    def __repr__(self) -> str:
        return (
            'DirectoryCatalogEntry(index=%r, name=%r, local_header_offset=%r, crc32=%08x)'
            % (self.index, self.name, self.local_header_offset, self.crc32)
        )


class DirectoryReceipt:
    # The receipt (回条) reconciling the central directory of one volume with the
    # physical local headers that were actually received and verified.

    def __init__(self) -> None:
        self.physical_entries: list[DirectoryEntryReceipt] = []
        self.catalog_entries: list[DirectoryCatalogEntry] = []
        self.bindings: list[dict] = []
        self.mismatches: list[str] = []
        self.status: str = DIRECTORY_RECEIPT_PENDING
        self.reconciled = False
        self.tail_complete = False
        self.eocd_found = False
        self.truncated = False
        self.central_directory_offset: Optional[int] = None
        self.central_directory_end_offset: Optional[int] = None
        self.eocd_offset: Optional[int] = None
        self.eocd_entry_count: Optional[int] = None
        self.eocd_central_directory_size: Optional[int] = None
        self.eocd_central_directory_offset: Optional[int] = None

    @property
    def entries(self) -> list[DirectoryEntryReceipt]:
        return self.physical_entries

    @property
    def files(self) -> list[DirectoryEntryReceipt]:
        return self.physical_entries

    @property
    def items(self) -> list[DirectoryEntryReceipt]:
        return self.physical_entries

    @property
    def directory_entries(self) -> list[DirectoryCatalogEntry]:
        return self.catalog_entries

    @property
    def catalog(self) -> list[DirectoryCatalogEntry]:
        return self.catalog_entries

    @property
    def cd_entries(self) -> list[DirectoryCatalogEntry]:
        return self.catalog_entries

    @property
    def errors(self) -> list[str]:
        return self.mismatches

    @property
    def reasons(self) -> list[str]:
        return self.mismatches

    @property
    def all_items_verified(self) -> bool:
        return bool(self.physical_entries) and all(entry.verified for entry in self.physical_entries)

    @property
    def complete(self) -> bool:
        return self.status == DIRECTORY_RECEIPT_COMPLETE

    @property
    def passed(self) -> bool:
        return self.complete

    @property
    def ok(self) -> bool:
        return self.complete

    @property
    def valid(self) -> bool:
        return self.complete

    @property
    def verified(self) -> bool:
        return self.complete

    @property
    def is_complete(self) -> bool:
        return self.complete

    @property
    def is_passed(self) -> bool:
        return self.complete

    @property
    def tail_truncated(self) -> bool:
        return self.truncated

    @property
    def is_truncated(self) -> bool:
        return self.truncated

    def entry_by_name(self, name: bytes) -> Optional[DirectoryEntryReceipt]:
        if isinstance(name, str):
            name = name.encode('utf-8')
        for entry in self.physical_entries:
            if entry.name == name:
                return entry
        return None

    def entry_at_offset(self, local_header_offset: int) -> Optional[DirectoryEntryReceipt]:
        for entry in self.physical_entries:
            if entry.local_header_offset == local_header_offset:
                return entry
        return None

    def raise_if_invalid(self) -> None:
        if self.complete:
            return
        if self.truncated:
            raise DirectoryTailTruncatedError(self)
        raise DirectoryMismatchError(self)

    def verify(self) -> bool:
        return self.complete

    def __repr__(self) -> str:
        return (
            'DirectoryReceipt(status=%r, physical_entries=%d, catalog_entries=%d, mismatches=%d)'
            % (self.status, len(self.physical_entries), len(self.catalog_entries), len(self.mismatches))
        )


def reconcile_directory_receipt(receipt: DirectoryReceipt) -> DirectoryReceipt:
    # Bind every parsed directory entry to the one physical local header actually
    # received at the offset the directory declares, and require a one-to-one
    # correspondence between the directory and the streamed local items.

    mismatches = list(receipt.mismatches)
    entries_by_offset: dict[int, list[DirectoryEntryReceipt]] = {}
    for physical_entry in receipt.physical_entries:
        entries_by_offset.setdefault(physical_entry.local_header_offset, []).append(physical_entry)

    bindings: list[dict] = []
    referenced_offsets: list[int] = []

    for catalog_entry in receipt.catalog_entries:
        reasons: list[str] = []
        binding: dict = {
            'catalog_index': catalog_entry.index,
            'name': catalog_entry.name,
            'declared_local_header_offset': catalog_entry.local_header_offset,
            'matched_physical_index': None,
            'actual_local_header_offset': None,
            'matched': False,
            'reasons': reasons,
        }

        candidates = entries_by_offset.get(catalog_entry.local_header_offset)
        if not candidates:
            reasons.append(
                'directory entry %d named %r references local header offset %d, but no local '
                'file header was received at that offset'
                % (catalog_entry.index, catalog_entry.name, catalog_entry.local_header_offset)
            )
        else:
            physical_entry = candidates[0]
            binding['matched_physical_index'] = physical_entry.index
            binding['actual_local_header_offset'] = physical_entry.local_header_offset

            if catalog_entry.name != physical_entry.name:
                reasons.append(
                    'directory name %r does not match local header name %r at offset %d'
                    % (catalog_entry.name, physical_entry.name, physical_entry.local_header_offset)
                )

            actual_crc32 = (
                physical_entry.crc32
                if physical_entry.crc32 is not None
                else physical_entry.expected_crc32
            )
            if actual_crc32 is not None and catalog_entry.crc32 != actual_crc32:
                reasons.append(
                    'directory CRC32 0x%08x for %r does not match the verified content CRC32 '
                    '0x%08x of the local header at offset %d'
                    % (catalog_entry.crc32, catalog_entry.name, actual_crc32,
                       physical_entry.local_header_offset)
                )

            actual_uncompressed_size = (
                physical_entry.uncompressed_size
                if physical_entry.uncompressed_size is not None
                else physical_entry.expected_uncompressed_size
            )
            if (
                actual_uncompressed_size is not None
                and catalog_entry.uncompressed_size != actual_uncompressed_size
            ):
                reasons.append(
                    'directory uncompressed size %d does not match verified size %d of the '
                    'local header at offset %d'
                    % (catalog_entry.uncompressed_size, actual_uncompressed_size,
                       physical_entry.local_header_offset)
                )

            actual_compressed_size = (
                physical_entry.compressed_size
                if physical_entry.compressed_size is not None
                else physical_entry.expected_compressed_size
            )
            if (
                actual_compressed_size is not None
                and catalog_entry.compressed_size != actual_compressed_size
            ):
                reasons.append(
                    'directory compressed size %d does not match the received compressed size %d '
                    'at offset %d'
                    % (catalog_entry.compressed_size, actual_compressed_size,
                       physical_entry.local_header_offset)
                )

            if not physical_entry.verified:
                reasons.append(
                    'local item %d at offset %d has not been individually verified'
                    % (physical_entry.index, physical_entry.local_header_offset)
                )

            if not reasons:
                binding['matched'] = True

        referenced_offsets.append(catalog_entry.local_header_offset)
        bindings.append(binding)

    reference_counts: dict[int, int] = {}
    for offset in referenced_offsets:
        reference_counts[offset] = reference_counts.get(offset, 0) + 1
    for offset, count in reference_counts.items():
        if count > 1:
            mismatches.append(
                'local header offset %d is referenced by %d directory entries; each physical '
                'item must be bound to exactly one directory entry'
                % (offset, count)
            )

    referenced_offset_set = set(referenced_offsets)
    for physical_entry in receipt.physical_entries:
        if physical_entry.local_header_offset not in referenced_offset_set:
            mismatches.append(
                'received local item %d named %r at offset %d has no directory entry pointing '
                'to its local header'
                % (physical_entry.index, physical_entry.name, physical_entry.local_header_offset)
            )

    if len(receipt.catalog_entries) != len(receipt.physical_entries):
        mismatches.append(
            'central directory lists %d entries but %d local items were received'
            % (len(receipt.catalog_entries), len(receipt.physical_entries))
        )

    receipt.bindings = bindings
    receipt.mismatches = mismatches
    receipt.reconciled = True

    if receipt.truncated or not receipt.tail_complete:
        receipt.status = DIRECTORY_RECEIPT_TAIL_TRUNCATED
    elif mismatches:
        receipt.status = DIRECTORY_RECEIPT_MISMATCH
    else:
        receipt.status = DIRECTORY_RECEIPT_COMPLETE

    return receipt


def stream_unzip(
    zipfile_chunks: Iterable[bytes],
    password: Optional[bytes]=None,
    chunk_size: int=_DEFAULT_CHUNK_SIZE,
    allow_zip64: bool=True,
    allowed_encryption_mechanisms: Container[_Encryption]=_ALL_ENCRYPTIONS,
    directory_receipt: Optional[DirectoryReceipt]=None,
    receipt: Optional[DirectoryReceipt]=None,
) -> Generator[Tuple[bytes, int, Generator[bytes, Any, None]], Any, None]:
    if directory_receipt is None:
        directory_receipt = receipt

    local_file_header_signature = b'PK\x03\x04'
    local_file_header_struct = Struct('<H2sHHHIIIHH')
    zip64_compressed_size = 0xFFFFFFFF
    zip64_size_signature = b'\x01\x00'
    aes_extra_signature = b'\x01\x99'
    central_directory_signature = b'PK\x01\x02'
    end_of_central_directory_signature = b'PK\x05\x06'
    zip64_end_of_central_directory_signature = b'PK\x06\x06'
    zip64_end_of_central_directory_locator_signature = b'PK\x06\x07'
    central_directory_header_body_struct = Struct('<HHHHHHIIIHHHHHII')
    end_of_central_directory_body_struct = Struct('<HHHHIIH')
    zip64_eocd_record_size_struct = Struct('<Q')
    unsigned_short = Struct('<H')
    unsigned_long_long = Struct('<Q')

    dd_optional_signature = b'PK\x07\x08'
    dd_struct_32 = Struct('<0sIII4s')
    dd_struct_32_with_sig = Struct('<4sIII4s')
    dd_struct_64 = Struct('<0sIQQ4s')
    dd_struct_64_with_sig = Struct('<4sIQQ4s')

    def next_or_truncated_error(it):
        try:
            return next(it)
        except StopIteration:
            raise TruncatedDataError from None

    def get_byte_readers(iterable):
        # Return functions to return/"replace" bytes from/to the iterable
        # - _yield_all: yields chunks as they come up (often for a "body")
        # - _get_num: returns a single `bytes` of a given length
        # - _return_num_unused: puts a number of "unused" bytes "back", to be retrieved by a yield/get call
        # - _return_bytes_unused: return a bytes instance "back" into the stream, to be retrieved later
        # - _get_offset_from_start: get the zero-indexed offset from the start of the stream

        chunk = b''
        offset = 0
        offset_from_start = 0
        queue = list()  # Will typically have at most 1 element, so a list is fine
        it = iter(iterable)

        def _next():
            try:
                return queue.pop(0)
            except IndexError:
                return (next_or_truncated_error(it), 0)

        def _yield_num(num):
            nonlocal chunk, offset, offset_from_start

            while num:
                if offset == len(chunk):
                    chunk, offset = _next()
                to_yield = min(num, len(chunk) - offset, chunk_size)
                offset = offset + to_yield
                num -= to_yield
                offset_from_start += to_yield
                yield chunk[offset - to_yield:offset]

        def _yield_all():
            try:
                yield from _yield_num(float('inf'))
            except TruncatedDataError:
                pass

        def _get_num(num):
            return b''.join(_yield_num(num))

        def _return_num_unused(num_unused):
            nonlocal offset, offset_from_start
            offset -= num_unused
            offset_from_start -= num_unused

        def _return_bytes_unused(bytes_unused):
            nonlocal chunk, offset, offset_from_start
            queue.insert(0, (chunk, offset))
            chunk = bytes_unused
            offset = 0
            offset_from_start -= len(bytes_unused)

        def _get_offset_from_start():
            return offset_from_start

        return _yield_all, _get_num, _return_num_unused, _return_bytes_unused, _get_offset_from_start

    def get_decompressor_none(num_bytes):
        num_decompressed = 0
        num_unused = 0

        def _decompress(compressed_chunk):
            nonlocal num_decompressed, num_unused
            to_yield = min(len(compressed_chunk), num_bytes - num_decompressed)
            num_decompressed += to_yield
            num_unused = len(compressed_chunk) - to_yield
            yield compressed_chunk[:to_yield]

        def _is_done():
            return num_decompressed == num_bytes

        def _num_unused():
            return num_unused

        return _decompress, _is_done, _num_unused

    def get_decompressor_deflate():
        dobj = zlib.decompressobj(wbits=-zlib.MAX_WBITS)

        def _decompress_single(compressed_chunk):
            try:
                return dobj.decompress(compressed_chunk, chunk_size)
            except zlib.error as e:
                raise DeflateError() from e

        def _decompress(compressed_chunk):
            uncompressed_chunk = _decompress_single(compressed_chunk)
            if uncompressed_chunk:
                yield uncompressed_chunk

            while dobj.unconsumed_tail and not dobj.eof:
                uncompressed_chunk = _decompress_single(dobj.unconsumed_tail)
                if uncompressed_chunk:
                    yield uncompressed_chunk

        def _is_done():
            return dobj.eof

        def _num_unused():
            return len(dobj.unused_data)

        return _decompress, _is_done, _num_unused

    def get_decompressor_deflate64():
        uncompressed_chunks, is_done, num_bytes_unconsumed = stream_inflate64()

        def _decompress(compressed_chunk):
            yield from uncompressed_chunks((compressed_chunk,))

        return _decompress, is_done, num_bytes_unconsumed

    def get_decompressor_bz2():
        dobj = bz2.BZ2Decompressor()

        def _decompress_single(compressed_chunk):
            try:
                return dobj.decompress(compressed_chunk, chunk_size)
            except OSError as e:
                raise BZ2Error() from e

        def _decompress(compressed_chunk):
            uncompressed_chunk = _decompress_single(compressed_chunk)
            if uncompressed_chunk:
                yield uncompressed_chunk

            while not dobj.eof:
                uncompressed_chunk = _decompress_single(b'')
                if not uncompressed_chunk:
                    break
                yield uncompressed_chunk

        def _is_done():
            return dobj.eof

        def _num_unused():
            return len(dobj.unused_data)

        return _decompress, _is_done, _num_unused

    def yield_file(yield_all, get_num, return_num_unused, return_bytes_unused, get_offset_from_start, local_header_offset=None, directory_receipt=None):

        def get_flag_bits(flags):
            for b in flags:
                for i in range(8):
                    yield (b >> i) & 1

        def parse_extra(extra):
            extra_offset = 0
            while extra_offset <= len(extra) - 4:
                extra_signature = extra[extra_offset:extra_offset+2]
                extra_offset += 2
                extra_data_size, = unsigned_short.unpack(extra[extra_offset:extra_offset+2])
                extra_offset += 2
                extra_data = extra[extra_offset:extra_offset+extra_data_size]
                extra_offset += extra_data_size
                yield (extra_signature, extra_data)

        def get_extra_value(extra, if_true, signature, exception_if_missing, min_length, exception_if_too_short):
            value = None

            if if_true:
                try:
                    value = extra[signature]
                except KeyError:
                    if exception_if_missing:
                        raise exception_if_missing()
                else:
                    if len(value) < min_length:
                        raise exception_if_too_short()

            return value

        def decrypt_weak_decompress(chunks, decompress, is_done, num_unused):
            decrypt = zipcrypto_decryptor(password)

            encryption_header = decrypt(get_num(12))
            check_password_byte = \
                (mod_time >> 8) if has_data_descriptor else \
                (crc_32_expected >> 24)

            if encryption_header[11] != check_password_byte:
                raise IncorrectZipCryptoPasswordError()

            while not is_done():
                yield from decompress(decrypt(next_or_truncated_error(chunks)))

            return_num_unused(num_unused())

        def decrypt_aes_decompress(chunks, decompress, is_done, num_unused, key_length, salt_length):
            salt = get_num(salt_length)
            password_verification_length = 2

            keys = PBKDF2(password, salt, 2 * key_length + password_verification_length, 1000)
            if keys[-password_verification_length:] != get_num(password_verification_length):
                raise IncorrectAESPasswordError()

            decrypter = AES.new(
                keys[:key_length], AES.MODE_CTR,
                counter=Counter.new(nbits=128, little_endian=True)
            )
            hmac = HMAC.new(keys[key_length:key_length*2], digestmod=SHA1)

            while not is_done():
                chunk = next_or_truncated_error(chunks)
                yield from decompress(decrypter.decrypt(chunk))
                hmac.update(chunk[:len(chunk) - num_unused()])

            return_num_unused(num_unused())

            if get_num(10) != hmac.digest()[:10]:
                raise HMACIntegrityError()

        def decrypt_none_decompress(chunks, decompress, is_done, num_unused):
            while not is_done():
                yield from decompress(next_or_truncated_error(chunks))

            return_num_unused(num_unused())

        def read_data_and_count_and_crc32(chunks):
            offset_1 = None
            offset_2 = None
            crc_32_actual = zlib.crc32(b'')
            l = 0

            def _iter():
                nonlocal offset_1, offset_2, crc_32_actual, l

                offset_1 = get_offset_from_start()
                for chunk in chunks:
                    crc_32_actual = zlib.crc32(chunk, crc_32_actual)
                    l += len(chunk)
                    yield chunk
                offset_2 = get_offset_from_start()

            return _iter(), lambda: offset_2 - offset_1, lambda: crc_32_actual, lambda: l

        def checked_from_local_header(chunks, is_aes_2_encrypted, get_crc_32, get_compressed_size, get_uncompressed_size):
            yield from chunks

            crc_32_data = get_crc_32()
            compressed_size_data = get_compressed_size()
            uncompressed_size_data = get_uncompressed_size()

            if not is_aes_2_encrypted and crc_32_expected != crc_32_data:
                raise CRC32IntegrityError()

            if compressed_size_data != compressed_size:
                raise CompressedSizeIntegrityError()

            if uncompressed_size_data != uncompressed_size:
                raise UncompressedSizeIntegrityError()

        def checked_from_data_descriptor(chunks, is_sure_zip64, is_aes_2_encrypted, get_crc_32, get_compressed_size, get_uncompressed_size):
            # The format of the data descriptor is unfortunately not known with absolute certainty in all cases
            # so we we use a heuristic to detect it - using the known crc32 value, compressed size, uncompressed
            # size of the data, and possible signature of the next section in the stream. There are 4 possible
            # formats, and we choose the longest one that matches
            #
            # Strongly inspired by Mark Adler's unzip - see his reasoning for this at
            # https://github.com/madler/unzip/commit/af0d07f95809653b669d88aa0f424c6d5aa48ba0

            yield from chunks

            crc_32_data = get_crc_32()
            compressed_size_data = get_compressed_size()
            uncompressed_size_data = get_uncompressed_size()
            best_matches = (False, False, False, False, False)
            must_treat_as_zip64 = is_sure_zip64 or compressed_size_data > 0xFFFFFFFF or uncompressed_size_data > 0xFFFFFFFF

            checks = ((
                (dd_struct_64_with_sig, dd_optional_signature),
                (dd_struct_64, b''),
            ) if allow_zip64 else ()) + ((
                (dd_struct_32_with_sig, dd_optional_signature),
                (dd_struct_32, b''),
            ) if not must_treat_as_zip64 else ())

            dd = get_num(checks[0][0].size)

            for dd_struct, expected_signature in checks:
                signature_dd, crc_32_dd, compressed_size_dd, uncompressed_size_dd, next_signature = dd_struct.unpack(dd[:dd_struct.size])
                matches = (
                    signature_dd == expected_signature,
                    is_aes_2_encrypted or crc_32_dd == crc_32_data,
                    compressed_size_dd == compressed_size_data,
                    uncompressed_size_dd == uncompressed_size_data,
                    next_signature in (local_file_header_signature, central_directory_signature),
                )
                best_matches = max(best_matches, matches, key=lambda t: t.count(True))

                if best_matches == (True, True, True, True, True):
                    break

            if not best_matches[0]:
                raise UnexpectedSignatureError()

            if not best_matches[1]:
                raise CRC32IntegrityError()

            if not best_matches[2]:
                raise CompressedSizeIntegrityError()

            if not best_matches[3]:
                raise UncompressedSizeIntegrityError()

            if not best_matches[4]:
                raise UnexpectedSignatureError(next_signature)

            return_bytes_unused(dd[dd_struct.size - 4:])  # 4 is the length of next signature we have already taken

        version, flags, compression_raw, mod_time, mod_date, crc_32_expected, compressed_size_raw, uncompressed_size_raw, file_name_len, extra_field_len = \
            local_file_header_struct.unpack(get_num(local_file_header_struct.size))

        flag_bits = tuple(get_flag_bits(flags))
        if (
            flag_bits[4]      # Enhanced deflating
            or flag_bits[5]   # Compressed patched
            or flag_bits[6]   # Strong encrypted
            or flag_bits[13]  # Masked header values
        ):
            raise UnsupportedFlagsError(flag_bits)

        file_name = get_num(file_name_len)
        extra = dict(parse_extra(get_num(extra_field_len)))

        is_weak_encrypted = flag_bits[0] and compression_raw != 99
        is_aes_encrypted = flag_bits[0] and compression_raw == 99
        aes_extra = get_extra_value(extra, is_aes_encrypted, aes_extra_signature, MissingAESExtraError, 7, TruncatedAESExtraError)
        is_aes_2_encrypted = is_aes_encrypted and aes_extra[0:2] == b'\x02\x00'

        if is_weak_encrypted and password is None:
            raise MissingZipCryptoPasswordError()

        if is_aes_encrypted and password is None:
            raise MissingAESPasswordError()

        if not is_weak_encrypted and not is_aes_encrypted and password is not None and NO_ENCRYPTION not in allowed_encryption_mechanisms:
            raise FileIsNotEncrypted()

        if is_weak_encrypted and ZIP_CRYPTO not in allowed_encryption_mechanisms:
            raise ZipCryptoNotAllowed()

        if is_aes_encrypted and not is_aes_2_encrypted and AE_1 not in allowed_encryption_mechanisms:
            raise AE1NotAllowed()

        if is_aes_encrypted and is_aes_2_encrypted and AE_2 not in allowed_encryption_mechanisms:
            raise AE2NotAllowed()

        if is_aes_encrypted:
            aes_key_length_raw = aes_extra[4]
            try:
                aes_key_length, aes_salt_length, aes_mechanism, aes_mechanism_not_allowed_exception = {
                    1: (16, 8, AES_128, AES128NotAllowed),
                    2: (24, 12, AES_192, AES192NotAllowed),
                    3: (32, 16, AES_256, AES256NotAllowed),
                }[aes_key_length_raw]
            except KeyError:
                raise InvalidAESKeyLengthError(aes_key_length_raw)

            if aes_mechanism not in allowed_encryption_mechanisms:
                raise aes_mechanism_not_allowed_exception()

        compression = \
            unsigned_short.unpack(aes_extra[5:7])[0] if is_aes_encrypted else \
            compression_raw

        if compression not in (0, 8, 9, 12):
            raise UnsupportedCompressionTypeError(compression)

        has_data_descriptor = flag_bits[3]
        might_be_zip64 = compressed_size_raw == zip64_compressed_size and uncompressed_size_raw == zip64_compressed_size 
        zip64_extra = get_extra_value(extra, might_be_zip64, zip64_size_signature, False, 16, TruncatedZip64ExtraError)
        is_sure_zip64 = bool(zip64_extra)

        if not allow_zip64 and is_sure_zip64:
            raise UnsupportedZip64Error()

        compressed_size = \
            None if has_data_descriptor and compression in (8, 9, 12) else \
            unsigned_long_long.unpack(zip64_extra[8:16])[0] if is_sure_zip64 else \
            compressed_size_raw

        uncompressed_size = \
            None if has_data_descriptor and compression in (8, 9, 12) else \
            unsigned_long_long.unpack(zip64_extra[:8])[0] if is_sure_zip64 else \
            uncompressed_size_raw

        # We can't stream-unzip non-compressed member files unless we know their size in the local
        # header, which isn't usually the case if we have a data descriptor. However, some ZIP
        # archivers write the size in the local header even if a data descriptor is used, so if we
        # have a non-zero value, we _should_ be able to use it, and so only need to fail if we have
        # a zero size.
        if has_data_descriptor and compression == 0 and compressed_size == 0:
            raise NotStreamUnzippable(file_name)

        decompressor = \
            get_decompressor_none(uncompressed_size) if compression == 0 else \
            get_decompressor_deflate() if compression == 8 else \
            get_decompressor_deflate64() if compression == 9 else \
            get_decompressor_bz2()

        decompressed_bytes = \
            decrypt_weak_decompress(yield_all(), *decompressor) if is_weak_encrypted else \
            decrypt_aes_decompress(yield_all(), *decompressor, aes_key_length, aes_salt_length) if is_aes_encrypted else \
            decrypt_none_decompress(yield_all(), *decompressor)

        counted_decompressed_bytes, get_compressed_size, get_crc_32_actual, get_uncompressed_size = read_data_and_count_and_crc32(decompressed_bytes)

        checked_bytes = \
            checked_from_data_descriptor(counted_decompressed_bytes, is_sure_zip64, is_aes_2_encrypted, get_crc_32_actual, get_compressed_size, get_uncompressed_size) if has_data_descriptor else \
            checked_from_local_header(counted_decompressed_bytes, is_aes_2_encrypted, get_crc_32_actual, get_compressed_size, get_uncompressed_size)

        if directory_receipt is not None:
            entry_receipt = DirectoryEntryReceipt(
                index=len(directory_receipt.physical_entries),
                name=file_name,
                local_header_offset=local_header_offset if local_header_offset is not None else get_offset_from_start(),
                expected_crc32=crc_32_expected,
                expected_compressed_size=compressed_size,
                expected_uncompressed_size=uncompressed_size,
            )
            directory_receipt.physical_entries.append(entry_receipt)

            def track_receipt_entry(chunks, receipt_entry):
                try:
                    yield from chunks
                except Exception as exc:
                    receipt_entry.verified = False
                    receipt_entry.error = exc
                    raise
                else:
                    receipt_entry.crc32 = get_crc_32_actual()
                    receipt_entry.compressed_size = get_compressed_size()
                    receipt_entry.uncompressed_size = get_uncompressed_size()
                    receipt_entry.verified = True

            checked_bytes = track_receipt_entry(checked_bytes, entry_receipt)

        return file_name, uncompressed_size, checked_bytes

    def read_directory_tail(get_num, get_offset_from_start, receipt, first_signature):
        # Parse the central directory (and end of central directory) at the tail of the
        # stream, recording each directory entry and reconciling it with the local headers
        # already received. A truncated tail is recorded on the receipt instead of being
        # silently drained, so already-verified items keep their per-item status.

        def parse_zip64_extra(extra, compressed_size_cd, uncompressed_size_cd, local_header_offset_cd, disk_number_start):
            extra_offset = 0
            while extra_offset + 4 <= len(extra):
                extra_signature, = unsigned_short.unpack(extra[extra_offset:extra_offset + 2])
                extra_offset += 2
                extra_data_size, = unsigned_short.unpack(extra[extra_offset:extra_offset + 2])
                extra_offset += 2
                extra_data = extra[extra_offset:extra_offset + extra_data_size]
                extra_offset += extra_data_size

                if extra_signature != 1:
                    continue

                data_offset = 0
                if uncompressed_size_cd == zip64_compressed_size:
                    uncompressed_size_cd, = unsigned_long_long.unpack(extra_data[data_offset:data_offset + 8])
                    data_offset += 8
                if compressed_size_cd == zip64_compressed_size:
                    compressed_size_cd, = unsigned_long_long.unpack(extra_data[data_offset:data_offset + 8])
                    data_offset += 8
                if local_header_offset_cd == zip64_compressed_size:
                    local_header_offset_cd, = unsigned_long_long.unpack(extra_data[data_offset:data_offset + 8])
                    data_offset += 8
                if disk_number_start == 0xFFFF:
                    disk_number_start, = unsigned_short.unpack(extra_data[data_offset:data_offset + 2])
                    data_offset += 2

            return compressed_size_cd, uncompressed_size_cd, local_header_offset_cd, disk_number_start

        def read_eocd():
            eocd_offset = get_offset_from_start() - 4
            eocd_body = get_num(end_of_central_directory_body_struct.size)
            (
                disk_number,
                central_directory_disk,
                entries_on_this_disk,
                total_entries,
                central_directory_size,
                central_directory_offset,
                comment_length,
            ) = end_of_central_directory_body_struct.unpack(eocd_body)
            get_num(comment_length)

            receipt.eocd_found = True
            receipt.tail_complete = True
            receipt.eocd_offset = eocd_offset
            receipt.eocd_entry_count = total_entries
            receipt.eocd_central_directory_size = central_directory_size
            receipt.eocd_central_directory_offset = central_directory_offset

            if (
                receipt.central_directory_offset is not None
                and central_directory_offset != zip64_compressed_size
                and central_directory_offset != receipt.central_directory_offset
            ):
                receipt.mismatches.append(
                    'end of central directory reports central directory offset %d but the '
                    'central directory starts at %d'
                    % (central_directory_offset, receipt.central_directory_offset)
                )
            if total_entries != zip64_compressed_size and total_entries != len(receipt.catalog_entries):
                receipt.mismatches.append(
                    'end of central directory reports %d entries but %d central directory '
                    'records were parsed' % (total_entries, len(receipt.catalog_entries))
                )
            if (
                receipt.central_directory_offset is not None
                and central_directory_size != zip64_compressed_size
            ):
                directory_end_offset = (
                    receipt.central_directory_end_offset
                    if receipt.central_directory_end_offset is not None
                    else receipt.eocd_offset
                )
                if directory_end_offset is not None:
                    parsed_directory_size = directory_end_offset - receipt.central_directory_offset
                    if central_directory_size != parsed_directory_size:
                        receipt.mismatches.append(
                            'end of central directory reports central directory size %d but %d bytes '
                            'were parsed before the central directory tail'
                            % (central_directory_size, parsed_directory_size)
                        )

        def skip_zip64_eocd_tail():
            # The ZIP64 end of central directory record and its locator sit between
            # the central directory and the classic end of central directory record.
            # The PK\x06\x06 signature has already been consumed when this is called.
            record_size, = zip64_eocd_record_size_struct.unpack(get_num(8))
            get_num(record_size)
            locator_signature = get_num(len(zip64_end_of_central_directory_locator_signature))
            if locator_signature != zip64_end_of_central_directory_locator_signature:
                raise UnexpectedSignatureError(locator_signature)
            get_num(16)
            return get_num(len(end_of_central_directory_signature))

        if first_signature == end_of_central_directory_signature:
            try:
                read_eocd()
            except TruncatedDataError:
                receipt.truncated = True
                receipt.mismatches.append('end of central directory record is truncated')
            reconcile_directory_receipt(receipt)
            return

        receipt.central_directory_offset = get_offset_from_start() - 4
        next_signature = first_signature

        while next_signature == central_directory_signature:
            catalog_record_offset = get_offset_from_start() - len(central_directory_signature)
            try:
                header_body = get_num(central_directory_header_body_struct.size)
                (
                    version_made_by,
                    version_needed,
                    flags,
                    compression,
                    mod_time,
                    mod_date,
                    crc_32_cd,
                    compressed_size_cd,
                    uncompressed_size_cd,
                    file_name_length,
                    extra_field_length,
                    file_comment_length,
                    disk_number_start,
                    internal_file_attributes,
                    external_file_attributes,
                    local_header_offset_cd,
                ) = central_directory_header_body_struct.unpack(header_body)

                file_name = get_num(file_name_length)
                extra_field = get_num(extra_field_length)
                get_num(file_comment_length)

                (
                    compressed_size_cd,
                    uncompressed_size_cd,
                    local_header_offset_cd,
                    disk_number_start,
                ) = parse_zip64_extra(
                    extra_field,
                    compressed_size_cd,
                    uncompressed_size_cd,
                    local_header_offset_cd,
                    disk_number_start,
                )
            except TruncatedDataError:
                receipt.truncated = True
                receipt.mismatches.append(
                    'central directory is truncated while reading directory entry %d'
                    % len(receipt.catalog_entries)
                )
                break

            receipt.catalog_entries.append(DirectoryCatalogEntry(
                index=len(receipt.catalog_entries),
                name=file_name,
                local_header_offset=local_header_offset_cd,
                crc32=crc_32_cd,
                compressed_size=compressed_size_cd,
                uncompressed_size=uncompressed_size_cd,
                offset=catalog_record_offset,
            ))

            try:
                next_signature = get_num(len(central_directory_signature))
            except TruncatedDataError:
                receipt.truncated = True
                receipt.mismatches.append(
                    'central directory is truncated before the end of central directory record'
                )
                break

            receipt.central_directory_end_offset = (
                get_offset_from_start() - len(central_directory_signature)
            )

            if next_signature == end_of_central_directory_signature:
                try:
                    read_eocd()
                except TruncatedDataError:
                    receipt.truncated = True
                    receipt.mismatches.append('end of central directory record is truncated')
                break
            if next_signature == zip64_end_of_central_directory_signature:
                try:
                    next_signature = skip_zip64_eocd_tail()
                except TruncatedDataError:
                    receipt.truncated = True
                    receipt.mismatches.append('zip64 end of central directory tail is truncated')
                    break
                if next_signature == end_of_central_directory_signature:
                    try:
                        read_eocd()
                    except TruncatedDataError:
                        receipt.truncated = True
                        receipt.mismatches.append('end of central directory record is truncated')
                    break
                raise UnexpectedSignatureError(next_signature)
            if next_signature != central_directory_signature:
                raise UnexpectedSignatureError(next_signature)

        reconcile_directory_receipt(receipt)

    def all():
        yield_all, get_num, return_num_unused, return_bytes_unused, get_offset_from_start = get_byte_readers(zipfile_chunks)

        while True:
            try:
                signature = get_num(len(local_file_header_signature))
            except TruncatedDataError:
                if directory_receipt is None:
                    raise
                directory_receipt.truncated = True
                directory_receipt.mismatches.append(
                    'stream ended before the next local file, central directory or end of '
                    'central directory signature'
                )
                reconcile_directory_receipt(directory_receipt)
                break
            if signature == local_file_header_signature:
                local_header_offset = get_offset_from_start() - len(local_file_header_signature)
                yield yield_file(
                    yield_all,
                    get_num,
                    return_num_unused,
                    return_bytes_unused,
                    get_offset_from_start,
                    local_header_offset=local_header_offset,
                    directory_receipt=directory_receipt,
                )
            elif signature in (central_directory_signature, end_of_central_directory_signature):
                if directory_receipt is None:
                    for _ in yield_all():
                        pass
                else:
                    read_directory_tail(get_num, get_offset_from_start, directory_receipt, signature)
                break
            else:
                raise UnexpectedSignatureError(signature)

    for file_name, file_size, unzipped_chunks in all():
        yield file_name, file_size, unzipped_chunks
        for _ in unzipped_chunks:
            raise UnfinishedIterationError()


class DirectoryCheckedStream:
    # Iterable returned by the explicit directory-check usage. It yields the same
    # (name, size, chunks) triples as stream_unzip while the .receipt attribute is
    # filled in as each body is delivered and the directory tail is reconciled.

    def __init__(
        self,
        iterator: Generator[Tuple[bytes, int, Generator[bytes, Any, None]], Any, None],
        receipt: DirectoryReceipt,
    ) -> None:
        self._iterator = iterator
        self.receipt = receipt

    def __iter__(self) -> 'DirectoryCheckedStream':
        return self

    def __next__(self) -> Tuple[bytes, int, Generator[bytes, Any, None]]:
        return next(self._iterator)

    def close(self) -> None:
        self._iterator.close()

    def throw(self, *args: Any, **kwargs: Any) -> Any:
        return self._iterator.throw(*args, **kwargs)


def stream_unzip_with_directory_check(
    zipfile_chunks: Iterable[bytes],
    password: Optional[bytes]=None,
    chunk_size: int=_DEFAULT_CHUNK_SIZE,
    allow_zip64: bool=True,
    allowed_encryption_mechanisms: Container[_Encryption]=_ALL_ENCRYPTIONS,
    receipt: Optional[DirectoryReceipt]=None,
) -> DirectoryCheckedStream:
    # Explicit opt-in directory reconciliation alongside stream_unzip.
    #
    # Iterate the returned object exactly like stream_unzip to keep delivering body
    # chunks as they are verified. After the member bodies have been consumed,
    # checked_stream.receipt (or the receipt passed in) holds the per-item status and
    # the whole-volume directory-to-local-header reconciliation result. The receipt
    # stores metadata only and never retains delivered body bytes.

    directory_receipt = receipt if receipt is not None else DirectoryReceipt()
    iterator = stream_unzip(
        zipfile_chunks,
        password=password,
        chunk_size=chunk_size,
        allow_zip64=allow_zip64,
        allowed_encryption_mechanisms=allowed_encryption_mechanisms,
        directory_receipt=directory_receipt,
    )
    return DirectoryCheckedStream(iterator, directory_receipt)


stream_unzip_with_directory_receipt = stream_unzip_with_directory_check
stream_unzip_with_directory_verification = stream_unzip_with_directory_check
stream_unzip_directory_check = stream_unzip_with_directory_check
stream_unzip_directory_receipt = stream_unzip_with_directory_check
stream_unzip_with_receipt = stream_unzip_with_directory_check


def verify_stream_unzip_directory(
    zipfile_chunks: Iterable[bytes],
    password: Optional[bytes]=None,
    chunk_size: int=_DEFAULT_CHUNK_SIZE,
    allow_zip64: bool=True,
    allowed_encryption_mechanisms: Container[_Encryption]=_ALL_ENCRYPTIONS,
    receipt: Optional[DirectoryReceipt]=None,
) -> DirectoryReceipt:
    # Drain the stream (delivering and CRC-checking every body) and return the receipt.
    # Bodies are discarded; only the reconciliation metadata is kept.

    directory_receipt = receipt if receipt is not None else DirectoryReceipt()
    for _file_name, _file_size, unzipped_chunks in stream_unzip(
        zipfile_chunks,
        password=password,
        chunk_size=chunk_size,
        allow_zip64=allow_zip64,
        allowed_encryption_mechanisms=allowed_encryption_mechanisms,
        directory_receipt=directory_receipt,
    ):
        for _chunk in unzipped_chunks:
            pass
    return directory_receipt


verify_directory = verify_stream_unzip_directory
check_directory = verify_stream_unzip_directory
stream_unzip_verify_directory = verify_stream_unzip_directory
reconcile_stream_unzip_directory = verify_stream_unzip_directory


async def async_stream_unzip(
    chunks: AsyncIterable[bytes],
    password: Optional[bytes]=None,
    chunk_size: int=_DEFAULT_CHUNK_SIZE,
    allow_zip64: bool=True,
    allowed_encryption_mechanisms: Container[_Encryption]=_ALL_ENCRYPTIONS,
    directory_receipt: Optional[DirectoryReceipt]=None,
    receipt: Optional[DirectoryReceipt]=None,
) -> AsyncGenerator[Tuple[bytes, int, AsyncGenerator[bytes, None]], None]:
    async def to_async_iterable(sync_iterable):
        # asyncio.to_thread is not available until Python 3.9, and StopIteration doesn't get
        # propagated by run_in_executor, so we use a sentinel to detect the end of the iterable
        done = object()
        it = iter(sync_iterable)
        get_args = lambda: (contextvars.copy_context().run, next, it, done)

        while True:
            if trio is not None:
                value = await trio.to_thread.run_sync(*get_args())
            else:
                value = await loop.run_in_executor(None, *get_args())
            if value is done:
                break
            yield value

    def to_sync_iterable(async_iterable):
        # The built-in aiter and anext functions are not available until Python 3.10
        async_it = async_iterable.__aiter__()
        while True:
            try:
                if trio is not None:
                    value = trio.from_thread.run(async_it.__anext__)
                else:
                    value = asyncio.run_coroutine_threadsafe(async_it.__anext__(), loop).result()
            except StopAsyncIteration:
                break
            yield value

    # A slightly complex dance to both find the asyncio event loop and to work out if we're not in
    # asyncio event loop and instead in trio
    trio = None
    loop = None
    try:
        loop = asyncio.get_running_loop()
    except RuntimeError:
        loop = None

    if loop is None:
        import trio  # type: ignore [no-redef, assignment]

    active_directory_receipt = directory_receipt if directory_receipt is not None else receipt

    unzipped_chunks = stream_unzip(
        zipfile_chunks=to_sync_iterable(chunks),
        password=password,
        chunk_size=chunk_size,
        allow_zip64=allow_zip64,
        allowed_encryption_mechanisms=allowed_encryption_mechanisms,
        directory_receipt=active_directory_receipt,
    )

    async for name, size, chunks in to_async_iterable(unzipped_chunks):
        yield name, size, to_async_iterable(chunks)


class UnzipError(Exception):
    pass

class InvalidOperationError(UnzipError):
    pass

class UnfinishedIterationError(InvalidOperationError):
    pass

class UnzipValueError(UnzipError, ValueError):
    pass

class DataError(UnzipValueError):
    pass

class UncompressError(UnzipValueError):
    pass

class DeflateError(UncompressError):
    pass

class BZ2Error(UncompressError):
    pass

class UnsupportedFeatureError(DataError):
    pass

class UnsupportedFlagsError(UnsupportedFeatureError):
    pass

class UnsupportedCompressionTypeError(UnsupportedFeatureError):
    pass

class UnsupportedZip64Error(UnsupportedFeatureError):
    pass

class NotStreamUnzippable(UnsupportedFeatureError):
    pass

class TruncatedDataError(DataError):
    pass

class UnexpectedSignatureError(DataError):
    pass

class MissingExtraError(DataError):
    pass

class MissingAESExtraError(MissingExtraError):
    pass

class TruncatedExtraError(DataError):
    pass

class TruncatedZip64ExtraError(TruncatedExtraError):
    pass

class TruncatedAESExtraError(TruncatedExtraError):
    pass

class InvalidExtraError(TruncatedExtraError):
    pass

class InvalidAESKeyLengthError(TruncatedExtraError):
    pass

class IntegrityError(DataError):
    pass

class HMACIntegrityError(IntegrityError):
    pass

class CRC32IntegrityError(IntegrityError):
    pass

class SizeIntegrityError(IntegrityError):
    pass

class UncompressedSizeIntegrityError(SizeIntegrityError):
    pass

class CompressedSizeIntegrityError(SizeIntegrityError):
    pass

class PasswordError(UnzipValueError):
    pass

class MissingPasswordError(UnzipValueError):
    pass

class MissingZipCryptoPasswordError(MissingPasswordError):
    pass

class MissingAESPasswordError(MissingPasswordError):
    pass

class IncorrectPasswordError(PasswordError):
    pass

class IncorrectZipCryptoPasswordError(IncorrectPasswordError):
    pass

class IncorrectAESPasswordError(IncorrectPasswordError):
    pass

class EncryptionMechanismNotAllowed(PasswordError):
    pass

class FileIsNotEncrypted(EncryptionMechanismNotAllowed):
    pass

class ZipCryptoNotAllowed(EncryptionMechanismNotAllowed):
    pass

class AESNotAllowed(EncryptionMechanismNotAllowed):
    pass

class AE1NotAllowed(AESNotAllowed):
    pass

class AE2NotAllowed(AESNotAllowed):
    pass

class AES128NotAllowed(AESNotAllowed):
    pass

class AES192NotAllowed(AESNotAllowed):
    pass

class AES256NotAllowed(AESNotAllowed):
    pass


class DirectoryVerificationError(UnzipError):
    def __init__(self, receipt: Optional[DirectoryReceipt]=None) -> None:
        self.receipt = receipt
        message = 'central directory does not reconcile with the received local file headers'
        if receipt is not None and receipt.mismatches:
            message = message + ': ' + '; '.join(receipt.mismatches)
        super().__init__(message)


class DirectoryMismatchError(DirectoryVerificationError):
    pass


class DirectoryTailTruncatedError(DirectoryVerificationError):
    def __init__(self, receipt: Optional[DirectoryReceipt]=None) -> None:
        self.receipt = receipt
        message = 'central directory tail is truncated; already-read items are individually verified'
        if receipt is not None and receipt.mismatches:
            message = message + ': ' + '; '.join(receipt.mismatches)
        UnzipError.__init__(self, message)


DirectoryCheckReceipt = DirectoryReceipt
DirectoryVerificationReceipt = DirectoryReceipt
DirectoryCheckResult = DirectoryReceipt
DirectoryVerificationResult = DirectoryReceipt
DirectoryReconciliationReceipt = DirectoryReceipt
DirectoryReceiptResult = DirectoryReceipt
Receipt = DirectoryReceipt
DirectoryCheckEntry = DirectoryEntryReceipt
DirectoryCatalogRecord = DirectoryCatalogEntry
