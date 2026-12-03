# Inter process locks

Fasteners inter-process locks are cross-platform and are released automatically
if the process crashes. They are based on the platform specific locking
mechanisms:

* fcntl for posix (Linux and OSX)
* LockFileEx (via pywin32) and \_locking (via msvcrt) for Windows

## Difference from `multiprocessing.Lock`

Python standard library [multiprocessing.Lock] functions when the processes are
launched by a single main process, who is responsible for managing the 
synchronization. `fasteners` locks use the operating system mechanisms for 
synchronization management, and hence work between processes that were launched
independently.

## Timeouts

`fasteners` locks support timeouts, that can be used as follows:

```python
import fasteners

lock = fasteners.InterProcessLock('path/to/lock.file')

lock.acquire(timeout=10)
... # exclusive access
lock.release()
```

Equivalently for readers writer lock:


```python
import fasteners

lock = fasteners.InterProcessReaderWriterLock('path/to/lock.file')

lock.acquire_read_lock(timeout=10)
... # exclusive access
lock.release_read_lock()

lock.acquire_write_lock(timeout=10)
... # exclusive access
lock.release_write_lock()
```

## Decorators

For extra sugar, a function that always needs exclusive / read / write access
can be decorated using one of the provided decorators. Note that they do not 
expose the timeout parameter, and always block until the lock is acquired.

```python
import fasteners


@fasteners.interprocess_read_locked
def read_file():
  ...

@fasteners.interprocess_write_locked
def write_file():
  ...

@fasteners.interprocess_locked
def do_something_exclusive():
  ...
```

## In-process shared readers (POSIX opt-in)

On POSIX, a record lock belongs to the *process*, not to the open file
descriptor. Two `InterProcessReaderWriterLock` instances in the same process
that both take a read lock are therefore not independent: closing or
unlocking either one can drop the whole process's lock, and the process still
appears to hold only a single reader to an external writer.

When several in-process workers must each hold their own read hold on one
index while a single OS shared lock stays held until the *last* of them
leaves, use the opt-in credential API:

```python
import fasteners

lock = fasteners.InterProcessReaderWriterLock('path/to/index.lock')
cred_a = lock.acquire_shared_read(blocking=False)
cred_b = lock.acquire_shared_read(blocking=False)

assert cred_a and cred_b            # two independent credentials
assert cred_a.inode == cred_b.inode  # same real file (hard links included)

receipt_a = cred_a.release()
# receipt_a.last is False: the OS shared lock is still held for cred_b
receipt_a   # SharedReadReleaseReceipt(released=True, last=False, ...)

receipt_b = cred_b.release()
# receipt_b.last is True: this was the final hold; the OS lock is gone
```

Key points:

* Credentials are keyed by the real lock-file `(device, inode)` identity, so
  ordinary paths and hard links to the same file share one hold count.
* The OS shared lock is acquired once, kept for as long as any credential
  for that inode exists, and released exactly when the last credential leaves.
  Releasing or re-closing an already-released credential never affects the
  others.
* While any credential is held, a same-process non-blocking write attempt
  reports not acquired (`last_write_attempt.reason == 'shared-read-held'`)
  instead of silently replacing the process's shared lock. External writers
  in other processes continue to be excluded by the real POSIX lock until the
  final release.
* `SharedReadReleaseReceipt` reports `released`, `last` (exact final
  release), `remaining`, `status` (`reader-released`,
  `last-reader-released`, or `already-released`) and any `error`.
  `shared_read_state()` exposes the current in-process count for diagnostics;
  it is only a local view and is not proof that an external writer is
  excluded — use a real separate process to verify that.

Limitations (by design):

* POSIX only.
* Every in-process user of a given lock file must use this entry point; the
  single-holder `read_lock`/`write_lock` API remains for non-shared usage.
* The lock file must not be renamed or replaced (its inode must not change)
  while credentials are held.
* It is meant for small local trials; it does not coordinate threads that
  bypass fasteners or other lock libraries.

## (Lack of) Features

The intersection of fcntl and LockFileEx features is quite small, hence you
should always assume that:

* Locks are advisory. They do not prevent the modification of the locked file
  by other processes.

* Locks can be unintentionally released by simply opening and closing the file
  descriptor, so lock files must be accessed only using provided abstractions.

* Locks are not [reentrant]. An attempt to acquire a lock multiple times can
  result in a deadlock or a crash upon a release of the lock.

* Reader writer locks are not [upgradeable]. An attempt to get a reader's lock
  while holding a writer's lock (or vice versa) can result in a deadlock or a
  crash upon a release of the lock.

* There are no guarantees regarding usage by multiple threads in a
  single process. The locks work only between processes.

## Resources

To learn more about the complications of locking on different platforms we
recommend the following resources:

* [File locking in Linux (blog post)](https://gavv.github.io/articles/file-locks/)

* [On the Brokenness of File Locking (blog post)](http://0pointer.de/blog/projects/locking.html)

* [Everything you never wanted to know about file locking (blog post)](https://chris.improbable.org/2010/12/16/everything-you-never-wanted-to-know-about-file-locking/)

* [Record Locking (course notes)](http://poincare.matf.bg.ac.rs/~ivana/courses/ps/sistemi_knjige/pomocno/apue/APUE/0201433079/ch14lev1sec3.html)

* [Windows NT Files -- Locking (pywin32 docs)](http://timgolden.me.uk/pywin32-docs/Windows_NT_Files_.2d.2d_Locking.html)

* [_locking (Windows Dev Center)](https://docs.microsoft.com/en-us/cpp/c-runtime-library/reference/locking?view=vs-2019)

* [LockFileEx function (Windows Dev Center)](https://docs.microsoft.com/en-us/windows/win32/api/fileapi/nf-fileapi-lockfileex)

[upgradeable]: https://en.wikipedia.org/wiki/Readers%E2%80%93writer_lock#Upgradable_RW_lock>
[reentrant]: https://en.wikipedia.org/wiki/Reentrant_mutex
[multiprocessing.Lock]: https://docs.python.org/3/library/multiprocessing.html#multiprocessing.Lock