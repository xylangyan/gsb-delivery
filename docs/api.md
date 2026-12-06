---
layout: sub-navigation
sectionKey: API reference
order: 2
title: API reference
---


## Modules

stream-unzip exposes the `stream_unzip` module and the optional `stream_unzip.resume` helper module.


## Functions

The `stream_unzip` module exposes two functions:

- [`stream_unzip.stream_unzip`](/api/functions/#stream-unzip-stream-unzip)
- [`stream_unzip.async_stream_unzip`](/api/functions/#stream-unzip-async-stream-unzip)


## Resumability

The `stream_unzip.resume` module exposes read-only planning and verification helpers for reopening an interrupted transfer of an unencrypted Deflate or stored ZIP:

- `stream_unzip.resume.index_zip`
- `stream_unzip.resume.make_resume_plan`
- `stream_unzip.resume.verify_resume_plan`

Visit [Resumability](/api/resumability/) for the checkpoint, retention, evidence and verification contract.


## Encryption types

The `stream_unzip.stream_unzip` and `stream_unzip.async_stream_unzip` functions take an `allowed_encryption_mechanisms` argument, which is a container of zero or more of the following constants:

- [`stream_unzip.NO_ENCRYPTION`](/api/encryption-types/#stream-unzip-no-encryption)
- [`stream_unzip.ZIP_CRYPTO`](/api/encryption-types/#stream-unzip-zip-crypto)
- [`stream_unzip.AE_1`](/api/encryption-types/#stream-unzip-ae-1)
- [`stream_unzip.AE_2`](/api/encryption-types/#stream-unzip-ae-2)
- [`stream_unzip.AES_128`](/api/encryption-types/#stream-unzip-aes-128)
- [`stream_unzip.AES_192`](/api/encryption-types/#stream-unzip-aes-192)
- [`stream_unzip.AES_256`](/api/encryption-types/#stream-unzip-aes-256)


## Exceptions

Exceptions raised by the source iterable are passed through the `stream_unzip.stream_unzip` and `stream_unzip.async_stream_unzip` functions unchanged. All explicitly-thrown exceptions derive from `stream_unzip.UnzipError`.

Visit the [Exception hierarchy](/api/exception-hierarchy/) for details on all the exception types and how they relate to each other.
