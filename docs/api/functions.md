---
layout: sub-navigation
sectionKey: API reference
eleventyNavigation:
    parent: API reference
order: 1
caption: API reference
title: Functions
---


## stream_unzip.stream_unzip

### Signature

```python
def stream_unzip(
    zipfile_chunks: Iterable[bytes],
    password: Optional[bytes]=None,
    chunk_size: int=65536,
    allow_zip64: bool=True,
    allowed_encryption_mechanisms: Container=(
        stream_unzip.NO_ENCRYPTION,
        stream_unzip.ZIP_CRYPTO,
        stream_unzip.AE_1,
        stream_unzip.AE_2,
        stream_unzip.AES_128,
        stream_unzip.AES_192,
        stream_unzip.AES_256,
    ),
) -> Generator[Tuple[bytes, int, Generator[bytes, Any, None]], Any, None]:
```

<hr class="govuk-section-break govuk-section-break--l">

### Parameters

| Name                                    | Type            | Description
| --------------------------------------- | --------------- | -------------------------------------
| zipfile_chunks                          | Iterable[bytes] | The raw bytes of the ZIP
| password                                | Optional[bytes] | The password for all member files of the ZIP
| chunk_size                              | int             | How many bytes to fetch from `zipfile_chunks` before attempting to process them
| allow_zip64                             | bool            | Whether to allow ZIP64 member files.
| allowed_<wbr>encryption_<wbr>mechanisms | Container       | The allowed encryption mechanisms of the ZIP. If a member file with an encryption type is encountered an exception is thrown. See [Encryption types](/api/encryption-types/) for more details.


### Returns

#### Type

Generator[Tuple[bytes, int, Generator[bytes, Any, None]], Any, None]

#### Type

Each item yielded by the generator is a member file, which is a tuple of file name, size in bytes of the member file, and a generator of the bytes of the member file.

<hr class="govuk-section-break govuk-section-break--l govuk-section-break--visible">

### Raises

See [Exception hierarchy](/api/exception-hierarchy/) for the possible exceptions that can be raised. Exceptions raised from iterating the `zipfile_chunks` iterable are passed through to client code unchanged.

<hr class="govuk-section-break govuk-section-break--l">

## stream_unzip.async_stream_unzip

### Signature

```python
async def async_stream_unzip(
    chunks: AsyncIterable[bytes],
    password: Optional[bytes]=None,
    chunk_size: int=65536,
    allow_zip64: bool=True,
    allowed_encryption_mechanisms: Container=(
        stream_unzip.NO_ENCRYPTION,
        stream_unzip.ZIP_CRYPTO,
        stream_unzip.AE_1,
        stream_unzip.AE_2,
        stream_unzip.AES_128,
        stream_unzip.AES_192,
        stream_unzip.AES_256,
    ),
) -> AsyncGenerator[Tuple[bytes, int, AsyncGenerator[bytes, None]], None]:
```

<hr class="govuk-section-break govuk-section-break--l">

### Parameters

| Name                                    | Type                 | Description
| --------------------------------------- | -------------------- | -------------------------------------
| chunks                                  | AsyncIterable[bytes] | The raw bytes of the ZIP
| password                                | Optional[bytes]      | The password for all member files of the ZIP
| chunk_size                              | int                  | How many bytes to fetch from `zipfile_chunks` before attempting to process them
| allow_zip64                             | bool                 | Whether to allow ZIP64 member files.
| allowed_<wbr>encryption_<wbr>mechanisms | Container            | The allowed encryption mechanisms of the ZIP. If a member file with an encryption type is encountered an exception is thrown. See [Encryption types](/api/encryption-types/) for more details.


### Returns

#### Type

AsyncGenerator[Tuple[bytes, int, AsyncGenerator[bytes, None]], None]

#### Description

Each item yielded by the async generator is a member file, which is a tuple of file name, size in bytes of the member file, and a async generator of the bytes of the member file.

<hr class="govuk-section-break govuk-section-break--l govuk-section-break--visible">

### Raises

See [Exception hierarchy](/api/exception-hierarchy/) for the possible exceptions that can be raised. Exceptions raised from iterating the `zipfile_chunks` iterable are passed through to client code unchanged.

<hr class="govuk-section-break govuk-section-break--l govuk-section-break--visible">

## stream_unzip.stream_unzip_with_directory_check

### Signature

```python
def stream_unzip_with_directory_check(
    zipfile_chunks: Iterable[bytes],
    password: Optional[bytes]=None,
    chunk_size: int=65536,
    allow_zip64: bool=True,
    allowed_encryption_mechanisms: Container=(
        stream_unzip.NO_ENCRYPTION,
        stream_unzip.ZIP_CRYPTO,
        stream_unzip.AE_1,
        stream_unzip.AE_2,
        stream_unzip.AES_128,
        stream_unzip.AES_192,
        stream_unzip.AES_256,
    ),
    receipt: Optional[stream_unzip.DirectoryReceipt]=None,
) -> stream_unzip.DirectoryCheckedStream:
```

This is an explicitly opt-in directory reconciliation usage alongside `stream_unzip`. It yields the same `(file_name, file_size, chunks)` triples as `stream_unzip`, so body bytes are still delivered and CRC/size-checked while streaming. After every member body has been consumed, the central directory at the tail is parsed and each directory entry is bound to the local file header position that was actually received.

The returned `DirectoryCheckedStream` is iterable exactly like the generator returned by `stream_unzip`; its `.receipt` attribute is a `DirectoryReceipt` that is filled in as the stream is consumed. A caller-supplied `receipt` is used instead of creating one. The receipt records only metadata (names, offsets, CRC-32 and sizes) and never retains delivered body bytes. The same reconciliation is available directly on `stream_unzip` via the `directory_receipt` (or `receipt`) keyword argument, and `verify_directory(zipfile_chunks)` drains a stream and returns its receipt.

A volume passes the whole-directory check only when the central directory and end of central directory record were fully read, every directory entry binds to a distinct received and individually-verified local header at the offset it declares, and every received local item is referenced exactly once. If the central directory tail is truncated, already-read items keep `verified=True` while `receipt.status` is `'tail_truncated'` and `receipt.passed` is false. A binding mismatch (for example two directory entries pointing at the same local header) gives `receipt.status == 'mismatch'`. `receipt.raise_if_invalid()` raises `DirectoryTailTruncatedError` or `DirectoryMismatchError`; without it, reconciliation outcomes are reported on the receipt rather than raised.

```python
receipt = stream_unzip.DirectoryReceipt()
for name, size, chunks in stream_unzip.stream_unzip(chunks, directory_receipt=receipt):
    with open(f'/tmp/{name.decode()}', 'wb') as out:
        for chunk in chunks:
            out.write(chunk)
print(receipt.status, receipt.passed, receipt.mismatches)
```

When the directory check is not enabled (the default), `stream_unzip` returns exactly the same names, sizes and chunk iterators as before and the central directory tail is skipped as previously.
