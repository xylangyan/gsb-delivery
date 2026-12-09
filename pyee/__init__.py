"""
pyee supplies a `EventEmitter` class that is similar to the
`EventEmitter` class from Node.js. In addition, it supplies the subclasses
`AsyncIOEventEmitter`, `TwistedEventEmitter` and `ExecutorEventEmitter`
for supporting async and threaded execution with asyncio, twisted, and
concurrent.futures Executors respectively, as supported by the environment.

# Example

```text
In [1]: from pyee.base import EventEmitter

In [2]: ee = EventEmitter()

In [3]: @ee.on('event')
   ...: def event_handler():
   ...:     print('BANG BANG')
   ...:

In [4]: ee.emit('event')
BANG BANG

In [5]:
```

"""

from pyee.base import EventEmitter, PyeeError, PyeeException
from pyee.event_bridge import (
    AckRecord,
    BatchReport,
    Bridge,
    BridgePermissionDenied,
    Cabinet,
    Collector,
    CompletionReceipt,
    DeliveryResult,
    DispatchGate,
    Event,
    EventAccount,
    EventBridge,
    EventBridgeError,
    EventKind,
    EventLedger,
    Receipt,
    ReceivePermission,
    RegistrationPolicy,
    RegistrationRegistry,
    StagingArea,
    coerce_event,
)

__all__ = [
    "AckRecord",
    "BatchReport",
    "Bridge",
    "BridgePermissionDenied",
    "Cabinet",
    "Collector",
    "CompletionReceipt",
    "DeliveryResult",
    "DispatchGate",
    "Event",
    "EventAccount",
    "EventEmitter",
    "EventBridge",
    "EventBridgeError",
    "EventKind",
    "EventLedger",
    "PyeeError",
    "PyeeException",
    "Receipt",
    "ReceivePermission",
    "RegistrationPolicy",
    "RegistrationRegistry",
    "StagingArea",
    "coerce_event",
]
