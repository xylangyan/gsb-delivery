import asyncio
import collections.abc
import io
import os
from abc import ABC, abstractmethod
from pathlib import Path
from types import MappingProxyType
from typing import (
    Any, Generator, Generic, Optional, Tuple, TypeVar, Union, cast,
)

from .aio import AIOFile, FileIOType


ENCODING_MAP = MappingProxyType({
    "utf-8": 4,
    "utf-16": 8,
    "UTF-8": 4,
    "UTF-16": 8,
})

_UTF16_ENCODINGS = frozenset({
    "utf-16", "utf16", "utf-16-be", "utf16-be",
    "utf-16-le", "utf16-le", "unicode",
})
_UTF16_BE_BOM = b"\xfe\xff"
_UTF16_LE_BOM = b"\xff\xfe"
_INCOMPLETE = object()
_EOF = object()


def _normalize_encoding(encoding: str) -> str:
    return encoding.lower().replace("_", "-")


def _is_utf16_encoding(encoding: str) -> bool:
    return _normalize_encoding(encoding) in _UTF16_ENCODINGS


def _detect_utf16(
    data: bytes, encoding: str,
) -> Tuple[str, Optional[bytes]]:
    normalized = _normalize_encoding(encoding)

    if normalized.endswith("-le"):
        return "utf-16-le", None

    if normalized.endswith("-be"):
        return "utf-16-be", None

    if data[:2] == _UTF16_BE_BOM:
        return "utf-16-be", _UTF16_BE_BOM

    if data[:2] == _UTF16_LE_BOM:
        return "utf-16-le", _UTF16_LE_BOM

    # A BOM-less UTF-16 stream is treated as big-endian, and this choice is
    # kept for the whole file even when later chunks contain no BOM.
    return "utf-16-be", None


def _decode_error(
    byteorder: Optional[str], start: int, end: int, reason: str,
) -> UnicodeDecodeError:
    start = max(0, start)
    end = max(start + 1, end)
    return UnicodeDecodeError(
        byteorder or "utf-16", b"", start, end, reason,
    )


class _UTF16Cursor:
    """Incremental UTF-16 reader that tracks exact file byte positions.

    Every operation owns its cursor, so a decoder that is waiting for a low
    surrogate never leaks its pending state into another concurrent read.
    """

    def __init__(
        self, read_bytes: Any, offset: int, encoding: str,
        byteorder: str, bom: Optional[bytes],
    ):
        self._read_bytes = read_bytes
        self._encoding = encoding
        self.byteorder = byteorder
        self.bom = bom
        self._start_offset = offset
        self._fetch_offset = offset
        self._buffer = b""
        self._bom_pending = bool(offset == 0 and bom)
        self.logical_offset = offset
        self.incomplete_start = offset
        self.incomplete_end = offset
        self.incomplete_reason = "truncated data"

    @property
    def _position(self) -> int:
        return self._fetch_offset - len(self._buffer)

    async def _fill(self, size: int) -> bool:
        while len(self._buffer) < size:
            data = await self._read_bytes(
                size - len(self._buffer), self._fetch_offset,
            )
            if not data:
                return False

            self._buffer += data
            self._fetch_offset += len(data)

        return True

    def _take(self, size: int) -> bytes:
        data = self._buffer[:size]
        self._buffer = self._buffer[size:]
        return data

    def _incomplete(self, start: int, end: int, reason: str) -> object:
        self.incomplete_start = start
        self.incomplete_end = end
        self.incomplete_reason = reason
        return _INCOMPLETE

    def error(self) -> UnicodeDecodeError:
        return _decode_error(
            self.byteorder, self.incomplete_start, self.incomplete_end,
            self.incomplete_reason,
        )

    async def next_char(self) -> Union[str, object]:
        if self._start_offset % 2:
            raise _decode_error(
                self.byteorder, self._start_offset, self._start_offset + 1,
                "truncated data",
            )

        if self._bom_pending and self.bom is not None:
            if not await self._fill(2):
                if self._buffer:
                    return self._incomplete(
                        self._position, self._fetch_offset,
                        "truncated data",
                    )
                return _EOF

            if self._buffer[:2] == self.bom:
                self._take(2)
                self.logical_offset = self._position

            self._bom_pending = False

        if not await self._fill(2):
            if self._buffer:
                return self._incomplete(
                    self._position, self._fetch_offset, "truncated data",
                )
            return _EOF

        unit_start = self._position
        raw = self._take(2)
        unit = int.from_bytes(
            raw, "big" if self.byteorder == "utf-16-be" else "little",
        )

        if 0xDC00 <= unit <= 0xDFFF:
            raise _decode_error(
                self.byteorder, unit_start, unit_start + 2,
                "illegal encoding",
            )

        if 0xD800 <= unit <= 0xDBFF:
            if not await self._fill(2):
                return self._incomplete(
                    unit_start, self._fetch_offset, "unexpected end of data",
                )

            low_raw = self._take(2)
            low = int.from_bytes(
                low_raw,
                "big" if self.byteorder == "utf-16-be" else "little",
            )

            if not 0xDC00 <= low <= 0xDFFF:
                raise _decode_error(
                    self.byteorder, unit_start, unit_start + 4,
                    "illegal UTF-16 surrogate",
                )

            char = chr(
                0x10000 + ((unit - 0xD800) << 10) + (low - 0xDC00)
            )
        else:
            char = chr(unit)

        self.logical_offset = self._position
        return char


async def _utf16_chunk_reader(
    afp: AIOFile, chunk_size: int, offset: int, encoding: str,
) -> Tuple[int, str]:
    if offset % 2:
        byteorder, _ = _detect_utf16(b"", encoding)
        raise _decode_error(byteorder, offset, offset + 1, "truncated data")

    head = b""
    if not _normalize_encoding(encoding).endswith(("-le", "-be")):
        head = await afp.read_bytes(2, 0)

    byteorder, bom = _detect_utf16(head, encoding)
    cursor = _UTF16Cursor(afp.read_bytes, offset, encoding, byteorder, bom)

    # A BOM is metadata only at the very beginning of the file.  Later
    # occurrences of the same code point are normal text.
    if offset != 0:
        cursor._bom_pending = False

    chunk = ""
    while chunk_size < 0 or len(chunk) < chunk_size:
        char = await cursor.next_char()

        if char is _EOF:
            break

        if char is _INCOMPLETE:
            if not chunk:
                raise cursor.error()
            break

        chunk += cast(str, char)

    consumed = cursor.logical_offset - offset
    return consumed, chunk


async def unicode_reader(
    afp: AIOFile, chunk_size: int, offset: int, encoding: str = "utf-8",
) -> Tuple[int, str]:

    if _is_utf16_encoding(encoding):
        return await _utf16_chunk_reader(afp, chunk_size, offset, encoding)

    if chunk_size < 0:
        chunk_bytes = await afp.read_bytes(-1, offset)
        return len(chunk_bytes), chunk_bytes.decode(encoding=encoding)

    last_error = None
    for retry in range(ENCODING_MAP.get(encoding, 4)):
        chunk_bytes = await afp.read_bytes(chunk_size + retry, offset)
        try:
            chunk = chunk_bytes.decode(encoding=encoding)
            break
        except UnicodeDecodeError as e:
            last_error = e
    else:
        raise last_error    # type: ignore

    chunk_size = len(chunk_bytes)

    return chunk_size, chunk


class Reader(collections.abc.AsyncIterable):
    __slots__ = "_chunk_size", "__offset", "file", "__lock", "encoding"

    CHUNK_SIZE = 32 * 1024

    def __init__(
        self, aio_file: AIOFile, offset: int = 0,
        chunk_size: int = CHUNK_SIZE,
    ):

        self.__lock = asyncio.Lock()
        self.__offset = int(offset)

        self._chunk_size = int(chunk_size)
        self.file = aio_file
        self.encoding = self.file.encoding

    async def read_chunk(self) -> Union[str, bytes]:
        async with self.__lock:
            if self.file.mode.binary:
                chunk = await self.file.read_bytes(
                    self._chunk_size, self.__offset,
                )   # type: Union[str, bytes]
                chunk_size = len(chunk)
            else:
                chunk_size, chunk = await unicode_reader(
                    self.file, self._chunk_size, self.__offset,
                    encoding=self.encoding,
                )
        self.__offset += chunk_size
        return chunk

    async def __anext__(self) -> Union[str, bytes]:
        chunk = await self.read_chunk()

        if not chunk:
            raise StopAsyncIteration(chunk)

        return chunk

    def __aiter__(self) -> "Reader":
        return self


class Writer:
    __slots__ = "__chunk_size", "__offset", "__aio_file", "__lock"

    def __init__(self, aio_file: AIOFile, offset: int = 0):
        self.__offset = int(offset)
        self.__aio_file = aio_file
        self.__lock = asyncio.Lock()

    async def __call__(self, data: Union[str, bytes]) -> None:
        async with self.__lock:
            if isinstance(data, str):
                data = self.__aio_file.encode_bytes(data)

            await self.__aio_file.write_bytes(data, self.__offset)
            self.__offset += len(data)


class LineReader(collections.abc.AsyncIterable):
    CHUNK_SIZE = 4192

    def __init__(
        self, aio_file: AIOFile, offset: int = 0,
        chunk_size: int = CHUNK_SIZE, line_sep: str = "\n",
    ):
        self.__reader = Reader(aio_file, chunk_size=chunk_size, offset=offset)

        self._buffer: Any = (
            io.BytesIO() if aio_file.mode.binary else io.StringIO()
        )

        self.linesep: Any = (
            aio_file.encode_bytes(line_sep)
            if aio_file.mode.binary
            else line_sep
        )

    async def readline(self) -> Union[str, bytes]:
        while True:
            line = self._buffer.readline()
            if line and line.endswith(self.linesep):
                return line

            buffer_remainder = line + self._buffer.read()
            self._buffer.truncate(0)
            self._buffer.seek(0)

            # No line in buffer, read more data
            chunk = await self.__reader.read_chunk()
            if not chunk:
                # No more data, return any remaining content in the buffer
                return buffer_remainder
            # Write remaining + new data back to buffer for next iteration
            self._buffer.write(buffer_remainder)
            self._buffer.write(chunk)
            self._buffer.seek(0)

    async def __anext__(self) -> Union[bytes, str]:
        line = await self.readline()

        if not line:
            # We are finished, close the buffer and raise StopAsyncIteration
            self._buffer.close()
            raise StopAsyncIteration(line)

        return line

    def __aiter__(self) -> "LineReader":
        return self


class FileIOWrapperBase(ABC):
    _READLINE_CHUNK_SIZE = 4192

    def __init__(self, afp: AIOFile, *, offset: int = 0):
        self._offset = offset
        self._lock = asyncio.Lock()
        self._generation = 0
        self.file = afp

        if self.file.mode.appending:
            try:
                self._offset = os.stat(afp.name).st_size
            except FileNotFoundError:
                self._offset = 0

    @abstractmethod
    async def read(self, length: int = -1) -> Any:
        raise NotImplementedError

    @abstractmethod
    async def write(self, data: Any) -> int:
        raise NotImplementedError

    @abstractmethod
    async def readline(
        self, size: int = -1, newline: Any = ...,
    ) -> Union[str, bytes]:
        raise NotImplementedError

    def _start_read(self) -> Tuple[int, int]:
        return self._offset, self._generation

    def _advance(self, start_offset: int, generation: int, offset: int) -> None:
        """Publish a completed read position only if the cursor it belongs to
        is still the one the wrapper is logically pointing at.

        A read that was issued before an explicit ``seek`` must still return
        the bytes it actually read to its own caller, but it must not move the
        visible position past whatever the ``seek`` selected.  A cancelled
        read never reaches this point, so its unreturned characters are not
        counted as consumed.
        """
        if generation != self._generation:
            return

        if self._offset != start_offset:
            return

        self._offset = offset
        self._generation += 1

    def seek(self, offset: int) -> None:
        self._offset = offset
        self._generation += 1

    def tell(self) -> int:
        return self._offset

    @property
    def closed(self) -> bool:
        return self.file.closed

    async def flush(self, sync_metadata: bool = False) -> None:
        if sync_metadata:
            await self.file.fsync()
        else:
            await self.file.fdsync()

    async def close(self) -> None:
        await self.file.close()

    def __await__(self) -> Generator[None, None, "FileIOWrapperBase"]:
        yield from self.file.__await__()
        return self

    async def __aenter__(self) -> "FileIOWrapperBase":
        await self.file.open()
        return self

    async def __aexit__(self, *_: Any) -> None:
        await self.close()

    def __aiter__(self) -> LineReader:
        return LineReader(self.file)

    def iter_chunked(self, chunk_size: int = Reader.CHUNK_SIZE) -> Reader:
        return Reader(self.file, chunk_size=chunk_size, offset=self._offset)


class BinaryFileWrapper(FileIOWrapperBase):
    def __init__(self, afp: AIOFile):
        if not afp.mode.binary:
            raise ValueError("Expected file in binary mode")
        super().__init__(afp)

    async def __read(self, length: int) -> bytes:
        data = await self.file.read_bytes(length, self._offset)
        self._offset += len(data)
        return data

    async def read(self, length: int = -1) -> bytes:
        async with self._lock:
            return await self.__read(length)

    async def write(self, data: bytes) -> int:
        async with self._lock:
            operation = self.file.write_bytes(data, self._offset)
            self._offset += len(data)
        await operation
        return len(data)

    async def readline(self, size: int = -1, newline: bytes = b"\n") -> bytes:
        async with self._lock:
            offset = self._offset
            with io.BytesIO() as fp:
                while True:
                    chunk = await self.__read(self._READLINE_CHUNK_SIZE)

                    if chunk:
                        if newline not in chunk:
                            fp.write(chunk)
                            continue

                        fp.write(chunk)

                    if 0 < size <= fp.tell():
                        fp.seek(size)
                        fp.truncate(size)
                        return fp.getvalue()

                    fp.seek(0)
                    line = fp.readline()
                    self._offset = offset + fp.tell()
                    return line


class TextFileWrapper(FileIOWrapperBase):
    def __init__(self, afp: AIOFile):
        if afp.mode.binary:
            raise ValueError("Expected file in text mode")
        super().__init__(afp)
        self.encoding = self.file.encoding
        self._utf16_byteorder: Optional[str] = None
        self._utf16_bom: Optional[bytes] = None

    def _ensure_utf16_byteorder(self, head: bytes) -> None:
        if self._utf16_byteorder is None:
            self._utf16_byteorder, self._utf16_bom = _detect_utf16(
                head, self.encoding,
            )

    async def _utf16_cursor(self, offset: int) -> _UTF16Cursor:
        head = b""
        if self._utf16_byteorder is None:
            if not _normalize_encoding(self.encoding).endswith(("-le", "-be")):
                head = await self.file.read_bytes(2, 0)

        self._ensure_utf16_byteorder(head)
        return _UTF16Cursor(
            self.file.read_bytes, offset, self.encoding,
            cast(str, self._utf16_byteorder), self._utf16_bom,
        )

    async def __read_utf16(
        self, length: int, start_offset: int,
    ) -> Tuple[str, int]:
        cursor = await self._utf16_cursor(start_offset)
        chunk = ""

        while length < 0 or len(chunk) < length:
            char = await cursor.next_char()

            if char is _EOF:
                break

            if char is _INCOMPLETE:
                if not chunk:
                    raise cursor.error()
                # The trailing partial character is left unconsumed; report
                # the prefix and keep the read position on its boundary.
                break

            chunk += cast(str, char)

            if 0 < length <= len(chunk):
                break

        return chunk, cursor.logical_offset

    async def __read_text(self, length: int, offset: int) -> Tuple[str, int]:
        chunk = ""
        while length < 0 or length > len(chunk):
            part_offset, part = await unicode_reader(
                self.file, length, offset, self.encoding,
            )

            if not part:
                break

            chunk += part
            offset += part_offset

        if 0 < length < len(chunk):
            extra = chunk[length:]
            chunk = chunk[:length]
            offset -= len(extra.encode(self.encoding))

        return chunk, offset

    async def __read(self, length: int) -> str:
        start_offset, generation = self._start_read()

        if not _is_utf16_encoding(self.encoding):
            chunk, offset = await self.__read_text(length, start_offset)
        else:
            chunk, offset = await self.__read_utf16(length, start_offset)

        self._advance(start_offset, generation, offset)
        return chunk

    async def read(self, length: int = -1) -> str:
        return await self.__read(length)

    async def write(self, data: str) -> int:
        async with self._lock:
            data_bytes = data.encode(self.encoding)
            operation = self.file.write_bytes(data_bytes, self._offset)
            self._offset += len(data_bytes)
            self._generation += 1

        await operation
        return len(data_bytes)

    async def readline(self, size: int = -1, newline: str = "\n") -> str:
        if not _is_utf16_encoding(self.encoding):
            return await self.__readline_text(size, newline)

        start_offset, generation = self._start_read()
        cursor = await self._utf16_cursor(start_offset)

        result = ""
        while True:
            char = await cursor.next_char()

            if char is _EOF:
                break

            if char is _INCOMPLETE:
                if not result:
                    raise cursor.error()
                break

            result += cast(str, char)

            if 0 < size <= len(result):
                break

            if char == newline:
                break

        self._advance(start_offset, generation, cursor.logical_offset)
        return result

    async def __readline_text(self, size: int, newline: str) -> str:
        start_offset = self._offset
        generation = self._generation
        offset = start_offset

        with io.StringIO() as fp:
            while True:
                chunk, offset = await self.__read_text(
                    self._READLINE_CHUNK_SIZE, offset,
                )

                if chunk:
                    if newline not in chunk:
                        fp.write(chunk)
                        continue

                    fp.write(chunk)

                if 0 < size <= fp.tell():
                    fp.seek(size)
                    fp.truncate(size)
                    self._advance(
                        start_offset, generation,
                        start_offset + len(
                            fp.getvalue().encode(encoding=self.encoding),
                        ),
                    )
                    return fp.getvalue()

                fp.seek(0)
                line = fp.readline()
                self._advance(
                    start_offset, generation,
                    start_offset + len(
                        line.encode(encoding=self.encoding),
                    ),
                )
                return line


def async_open(
    file_specifier: Union[str, Path, FileIOType],
    mode: str = "r", *args: Any, **kwargs: Any,
) -> Union[BinaryFileWrapper, TextFileWrapper]:
    if isinstance(file_specifier, (str, Path)):
        afp = AIOFile(str(file_specifier), mode, *args, **kwargs)
    else:
        if args:
            raise ValueError("Arguments denied when IO[Any] opening.")
        afp = AIOFile.from_fp(file_specifier, **kwargs)

    if not afp.mode.binary:
        return TextFileWrapper(afp)

    return BinaryFileWrapper(afp)


T = TypeVar("T", bound=FileIOWrapperBase)


class FileIOCloner(Generic[T]):
    def __init__(self, file: T):
        self.source_afp = file
        self.cloned_afp: Optional[T] = None
        self._lock = asyncio.Lock()

    async def __clone(self) -> T:
        async with self._lock:
            if self.cloned_afp is not None:
                return self.cloned_afp
            self.cloned_afp = self.source_afp.__class__(
                await self.source_afp.file.clone(),
            )
        return self.cloned_afp

    def __await__(self) -> Generator[Any, None, T]:
        return self.__clone().__await__()

    async def __aenter__(self) -> T:
        return await self.__clone()

    async def __aexit__(self, *_: Any) -> None:
        if self.cloned_afp is not None:
            await self.cloned_afp.close()


def clone(afp: FileIOWrapperBase) -> "FileIOCloner[FileIOWrapperBase]":
    return FileIOCloner(afp)


__all__ = (
    "BinaryFileWrapper",
    "FileIOCloner",
    "FileIOWrapperBase",
    "LineReader",
    "Reader",
    "TextFileWrapper",
    "Writer",
    "async_open",
    "clone",
    "unicode_reader",
)
