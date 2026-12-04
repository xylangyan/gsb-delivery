# Advanced Usage

## Architecture
A Pypeln pipeline has the following structure:

![diagram](https://github.com/cgarciae/pypeln/blob/master/docs/images/diagram.png?raw=true)

* Its composed of several concurrent **stages**
* At each stage it contains one or more **worker** entities that perform a task.
* Related stages are connected by a **queue**, workers from one stage *put* items into it, and workers from the other stage *get* items from it.
* Source stages consume iterables.
* Sink stages can be converted into iterables which 
consume them.

### Stage Types

Pypeln has 3 types of stages, each stage has an associated worker and queue types: 

| Stage Type         | Worker                    | Queue                   |
| ------------------ | ------------------------- | ----------------------- |
| `pl.process.Stage` | `multiprocessing.Process` | `multiprocessing.Queue` |
| `pl.thread.Stage`  | `threading.Thread`        | `queue.Queue`           |
| `pl.task.Stage`    | `asyncio.Task`            | `asyncio.Queue`         |

Depending on the type of stage you use the following characteristics will vary: memory management, concurrency, parallelism, inter-stage communication overhead, worker initialization overhead:

****
| Stage Type | Memory      | Concurrency  | Parallelism  | Communication Overhead | Initialization Overhead |
| ---------- | ----------- | ------------ | ------------ | ---------------------- | ----------------------- |
| `process`  | independent | cpu + IO     | cpu + IO     | high                   | high                    |
| `thread`   | shared      | only for IO  | only for IO  | none                   | mid                     |
| `task`     | shared      | optimized IO | optimized IO | none                   | low                     |

## Stages
Stages are lazy [iterable](https://docs.python.org/3/glossary.html#term-iterable) objects that only contain meta information about the computation, to actually execute a pipeline you can iterate over it using a for loop, calling `list`, `pl.<module>.run`, etc. For example:

```python
import pypeln as pl
import time
from random import random

def slow_add1(x):
    time.sleep(random()) # <= some slow computation
    return x + 1

data = range(10) # [0, 1, 2, ..., 9]
stage = pl.process.map(slow_add1, data, workers=3, maxsize=4)

for x in stage:
    print(x) # e.g. 2, 1, 5, 6, 3, 4, 7, 8, 9, 10
```
This example uses `pl.process` but it works the same for all the other modules. Since `pypeln` implements the `Iterable` interface it becomes very intuitive to use and compatible with most other python code. 

## Workers

Each Stage defines a number of workers which can usually be controlled by the `workers` parameter on `pypeln`'s various functions. In general try not to create more workers than the number of cores you have on your machine or else they will end up fighting for resources, but this varies with the type of worker. The following table shows the relative cost in memory + cpu usage of creating each worker:

| Worker    | Memory + CPU Cost |
| --------- | ----------------- |
| `Process` | high              |
| `Thread`  | mid               |
| `Task`    | low               |

General guidelines:

* Only use `processes` when you need to perform heavy CPU operations in pararallel such as image processing, data transformations, etc. When forking a `Process` all the memory is copied to the new process, intialization is slow, communications between processes is costly since python objects have to be serialized, but you effectly escape the GIL so you gain true parallelism.
* `Threads` are very good for doing syncronous IO tasks such as interacting with the OS and libraries that yet don't expose a `async` API.
* `Tasks` are highly optimized for asynchronous IO operations, they are super cheap to create since they are just regular python objects, and you can generally create them in higher quantities since the event loop manages them efficiently for you. 

## Queues

Worker communicate between each other through `Queues`. The maximum number of elements each `Queue` can hold is controlled by the `maxsize` parameter in `pypeln`'s various functions. By default this number is `0` which means there is no limit to the number of elements, however when `maxsize` is set it serves as a [backpressure](https://www.quora.com/What-is-backpressure-in-the-context-of-data-streaming) mechanism that prevents previous stages from pushing new elements to a Queue when it becomes full (reaches its `maxsize`), these stages will stop their computation until space becomes available thus potentially preveting `OutOfMemeory` errors on the slower stages.

The following table shows the relative communication cost between workers given the nature of their queues:

| Worker    | Communication Cost |
| --------- | ------------------ |
| `Process` | high               |
| `Thread`  | none               |
| `Task`    | none               |

General guidelines:

* Communication between `processes` is costly since python objects have to be serialized, which has a considerable overhead when passing large objects such as `numpy` arrays, binary objects, etc. To avoid this overhead try only passing metadata information such as filepaths between processes.
* There is no overhead in communication between `threads` or `tasks`, since everything happens in-memory there is no serialization overhead.

## Resource Management

There are many occasions where you need to create some resource objects (e.g. http or database sessions) that (for efficiency) are expected to last the whole span of each worker's life. To support and effectily manage the lifecycle of such objects most of `pypeln`s functions accept the `on_start` and `on_done` callbacks.

When a worker is created its `on_start` function get called. This function can return a dictionary containing these resource objects which can be consumed as arguments (by name) on the `f` and `on_end` functions. For exmaple:

```python
import pypeln as pl

def on_start():
    return dict(
        http_session = get_http_session(), 
        db_session = get_db_session(),
    )

def f(x, http_session, db_session):
    # some logic
    return y

def on_end(http_session, db_session):
    http_session.close()
    db_session.close()


stage = pl.process.map(f, stage, workers=3, on_start=on_start, on_end=on_end)
```

### Dependency Injection

**Special Arguments**

* `worker_info`: `f`, `on_start` and `on_done` can define a `worker_info` argument; an object with information about the worker will be passed.
* `stage_status`: `on_end` can define a `stage_status` argument; an object with information about the stage will be passed.
* `element_index`: `f` can define a `element_index` argument; a tuple representing the index of the element will be passed, this index represents the order of creation of the element on the original/source iterable and is the underlying mechanism by which the `ordered` operation is implemented. Usually it will be a tuple of a single element, but operations like `flat_map` add an additional index dimension in order to properly keep track of the order. 

**User Defined**

Any element in the dictionary returned by `on_start` can be consumed as an argument by `f` and `on_done`.

## Station Closure Receipts (thread only)

The `thread` module adds an optional **station closure receipt** for Python worker stations that own local resources such as a private temporary intake directory and a run-unique credential. The usual `on_done` hook runs only when a worker finishes its processing loop normally, so it does not run when processing raises or when a consumer stops reading early. The new `on_close` hook is instead guaranteed to run **exactly once** for every worker whose `on_start` actually returned a resource, on all three termination paths: normal completion, a processing error and consumer early close (e.g. `break` or closing the iterator).

Pass a `pl.thread.ClosureTracker` (or a plain `list`, `queue.Queue` or callable as `close_receipts`) together with `on_close`. A `CloseReceipt` is published **only after `on_close` has returned**, i.e. after the resource has genuinely been returned, and contains the real station (`station_index` / `worker_info` and any derived `station_name`), the registered `credential`, the closure `reason` (`completed`, `consumer_closed`, `processing_error`, `stopped`, `startup_failed`, ...) and the original error when one occurred.

```python
import shutil
import tempfile
import uuid
import pypeln as pl

tracker = pl.thread.ClosureTracker()

def on_start(worker_info):
    name = "A" if worker_info.index == 0 else "B"
    directory = tempfile.mkdtemp(prefix=f"intake-{name}-")
    credential = f"{name}-{uuid.uuid4().hex}"  # this run's unique credential
    return dict(credential=credential, directory=directory, station_name=name)

def clean(item, credential, directory):
    # reuse the station's credential / intake directory while processing
    ...
    return item

def on_close(credential, directory, worker_info, close_reason):
    # return the resource exactly once (e.g. remove the temp directory)
    shutil.rmtree(directory, ignore_errors=True)

stage = pl.thread.map(
    clean, incoming, workers=2,
    on_start=on_start,
    on_close=on_close,
    close_receipts=tracker,   # also accepts a list / queue.Queue / callable
)

for record in stage:          # a shift worker may stop after a few records
    handle(record)

for receipt in tracker.receipts:
    print(receipt.station_name, receipt.credential, receipt.reason)
# tracker.wait_receipt(station_name="B", timeout=...) supports deterministic
# orchestration; tracker.startup_failures lists credential-less starts.
```

Semantics guaranteed by the implementation:

- Each registered resource is returned once per worker run; the receipt is emitted after the return action completes, never inferred from worker counters or a stop request.
- A bad station's original error is still propagated to the consumer through pypeln's normal error channel; the other registered stations still close and receipt.
- If `on_start` raises or returns no valid credential, the station is recorded separately as a `startup_failed` (`pl.thread.StationStartupError` is raised for the credential-less case) and only that station gets the startup error; already registered resources of other stations are still returned.
- The feature is opt-in: without `on_close` / `close_receipts`, `on_done` and plain iteration behave exactly as before. It only supports cooperative Python stations and local resources that can stop inside a short segment; uninterruptible external calls blocked inside a worker thread are out of scope.

## Pipe Operator

Most functions can return a `Partial` instead of a `Stage` if the `stage` argument is not given. These `Partial`s are callables that accept the missing `stage` parameter and call the computation. The following expressions are equivalent:

    pl.process.map(f, stage, **kwargs) <=> pl.process.map(f, **kwargs)(stage)

`Partial` implements the pipe `|` operator as

    x | partial <=> partial(x)

This allows `pypeln` to enable you to define your pipelines more fluently:

```python
from pypeln import process as pr

data = (
    range(10)
    | pl.process.map(slow_add1, workers=3, maxsize=4)
    | pl.process.filter(slow_gt3, workers=2)
    | list
)
```
