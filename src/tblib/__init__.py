import re
import sys

__version__ = '3.2.2'
__all__ = (
    'Code',
    'Frame',
    'FrameSummary',
    'Inbox',
    'Ticket',
    'TicketError',
    'TicketReport',
    'Traceback',
    'TracebackCycleError',
    'TracebackParseError',
    'inspect_tickets',
    'open_inbox',
)

FRAME_RE = re.compile(r'^\s*File "(?P<co_filename>.+)", line (?P<tb_lineno>\d+)(, in (?P<co_name>.+))?$')


class _AttrDict(dict):
    __slots__ = ()

    def __getattr__(self, name):
        try:
            return self[name]
        except KeyError:
            raise AttributeError(name) from None


# noinspection PyPep8Naming
class __traceback_maker(Exception):
    pass


class TracebackParseError(Exception):
    pass


class TracebackCycleError(TracebackParseError):
    """
    Raised when a traceback dictionary chain contains a back-reference that forms a cycle.

    A cyclic chain cannot be traversed into a finite stack, so the affected ticket is reported
    as unreadable while the rest of a batch can still be processed.
    """


def _frame_from_dict(frame_dct):
    # Recreate exactly the frame-like object that the historical recursive ``from_dict``
    # handed to ``Frame``.  In particular ``f_locals`` goes through ``get_all_locals`` which
    # is a shallow copy: a missing ``f_locals`` becomes ``{}`` while an explicit ``None``
    # keeps raising ``TypeError`` (``dict(None)``), matching the pinned initial behaviour.
    code = _AttrDict(
        co_filename=frame_dct['f_code']['co_filename'],
        co_name=frame_dct['f_code']['co_name'],
    )
    frame = _AttrDict(
        f_globals=frame_dct['f_globals'],
        f_locals=frame_dct.get('f_locals', {}),
        f_code=code,
        f_lineno=frame_dct['f_lineno'],
    )
    return Frame(frame, get_locals=get_all_locals)


def _validate_dict_chain(dct):
    # Walk the raw dictionary chain once, iteratively and without building frame records.
    # This gives us cycle detection (a back-reference would otherwise loop forever in the
    # lazy traversals) and eagerly reproduces the historical ``f_locals: null`` failure.
    seen = set()
    node = dct
    depth = 0
    while node is not None:
        marker = id(node)
        if marker in seen:
            raise TracebackCycleError(f'Circular reference detected in tblib traceback dictionary at frame {depth}.')
        seen.add(marker)

        frame_dct = node['tb_frame']
        if 'f_locals' in frame_dct and frame_dct['f_locals'] is None:
            raise TypeError("'NoneType' object is not iterable")

        raw_next = node['tb_next']
        node = raw_next if raw_next else None
        depth += 1
    return depth


def _ordered_mapping(values, template):
    # Emit ``values`` using the key order of the source mapping (the archived field order),
    # falling back to the canonical order for any key absent from the template.
    ordered = {}
    for key in template:
        if key in values:
            ordered[key] = values[key]
    for key, value in values.items():
        if key not in ordered:
            ordered[key] = value
    return ordered


class Code:
    """
    Class that replicates just enough of the builtin Code object to enable serialization and traceback rendering.
    """

    co_code = None

    def __init__(self, code):
        self.co_filename = code.co_filename
        self.co_name = code.co_name
        self.co_argcount = 0
        self.co_kwonlyargcount = 0
        self.co_varnames = ()
        self.co_nlocals = 0
        self.co_stacksize = 0
        self.co_flags = 64
        self.co_firstlineno = 0


class Frame:
    """
    Class that replicates just enough of the builtin Frame object to enable serialization and traceback rendering.

    Args:

        get_locals (callable): A function that take a frame argument and returns a dict.

            See :class:`Traceback` class for example.
    """

    def __init__(self, frame, *, get_locals=None):
        self.f_locals = {} if get_locals is None else get_locals(frame)
        self.f_globals = {k: v for k, v in frame.f_globals.items() if k in ('__file__', '__name__')}
        self.f_code = Code(frame.f_code)
        self.f_lineno = frame.f_lineno

    def clear(self):
        """
        For compatibility with PyPy 3.5;
        clear() was added to frame in Python 3.4
        and is called by traceback.clear_frames(), which
        in turn is called by unittest.TestCase.assertRaises
        """


class Traceback:
    """
    Class that wraps builtin Traceback objects.

    Args:
        get_locals (callable): A function that take a frame argument and returns a dict.

            Ideally you will only return exactly what you need, and only with simple types that can be json serializable.

            Example:

            .. code:: python

                def get_locals(frame):
                    if frame.f_locals.get("__tracebackhide__"):
                        return {"__tracebackhide__": True}
                    else:
                        return {}
    """

    def __init__(self, tb, *, get_locals=None):
        self.tb_frame = Frame(tb.tb_frame, get_locals=get_locals)
        self.tb_lineno = int(tb.tb_lineno)

        # Build in place to avoid exceeding the recursion limit
        tb = tb.tb_next
        prev_traceback = self
        cls = type(self)
        while tb is not None:
            traceback = object.__new__(cls)
            traceback.tb_frame = Frame(tb.tb_frame, get_locals=get_locals)
            traceback.tb_lineno = int(tb.tb_lineno)
            prev_traceback.tb_next = traceback
            prev_traceback = traceback
            tb = tb.tb_next

    @property
    def tb_frame(self):
        # Materialized chains store the Frame under ``_tb_frame`` (via the setter used by
        # ``__init__`` and pickle support).  Dictionary-backed chains resolve their frame
        # lazily from the archived node so that opening a very long batch only pays for the
        # frames that are actually inspected or exported.
        state = self.__dict__
        frame = state.get('_tb_frame')
        if frame is not None:
            return frame
        source = state.get('_dict_source')
        if source is not None:
            frame = _frame_from_dict(source['tb_frame'])
            state['_tb_frame'] = frame
            return frame
        # Pickles produced by older tblib versions stored the attribute directly.
        return state.get('tb_frame')

    @tb_frame.setter
    def tb_frame(self, value):
        self.__dict__['_tb_frame'] = value

    @property
    def tb_next(self):
        # See ``tb_frame``: materialized links are stored under ``_tb_next`` while
        # dictionary-backed chains resolve the next archived node on demand and cache the
        # lightweight wrapper.
        state = self.__dict__
        if '_tb_next' in state:
            return state['_tb_next']
        if 'tb_next' in state:
            return state['tb_next']
        source = state.get('_dict_source')
        if source is None:
            return None
        raw_next = source['tb_next']
        if not raw_next:
            state['_tb_next'] = None
            return None
        next_traceback = self._lazy_node(raw_next)
        state['_tb_next'] = next_traceback
        return next_traceback

    @tb_next.setter
    def tb_next(self, value):
        self.__dict__['_tb_next'] = value

    @classmethod
    def _lazy_node(cls, node):
        traceback = cls.__new__(cls)
        traceback.__dict__['_dict_source'] = node
        traceback.tb_lineno = int(node['tb_lineno'])
        return traceback

    def as_traceback(self):
        """
        Convert to a builtin Traceback object that is usable for raising or rendering a stacktrace.
        """
        current = self
        top_tb = None
        tb = None
        stub = compile(
            'raise __traceback_maker',
            '<string>',
            'exec',
        )
        while current:
            f_code = current.tb_frame.f_code
            code = stub.replace(
                co_firstlineno=current.tb_lineno,
                co_argcount=0,
                co_filename=f_code.co_filename,
                co_name=f_code.co_name,
                co_freevars=(),
                co_cellvars=(),
            )

            # noinspection PyBroadException
            try:
                exec(code, dict(current.tb_frame.f_globals), dict(current.tb_frame.f_locals))  # noqa: S102
            except Exception:
                next_tb = sys.exc_info()[2].tb_next
                if top_tb is None:
                    top_tb = next_tb
                if tb is not None:
                    tb.tb_next = next_tb
                tb = next_tb
                del next_tb

            current = current.tb_next
        try:
            return top_tb
        finally:
            del top_tb
            del tb

    to_traceback = as_traceback

    def as_dict(self):
        """
        Converts to a dictionary representation. You can serialize the result to JSON as it only has
        builtin objects like dicts, lists, ints or strings.

        The traversal is iterative so chains longer than the interpreter recursion limit
        (for example 20,000 frames) are handled without raising that limit.  For chains
        created with :meth:`from_dict` the key order of the archived dictionaries is
        preserved.
        """
        nodes = []
        current = self
        seen = set()
        while current is not None:
            marker = id(current)
            if marker in seen:
                raise TracebackCycleError('Circular reference detected in tblib traceback chain.')
            seen.add(marker)

            frame = current.tb_frame
            code = frame.f_code
            code_values = {
                'co_filename': code.co_filename,
                'co_name': code.co_name,
            }
            frame_values = {
                'f_globals': frame.f_globals,
                'f_locals': frame.f_locals,
                'f_code': code_values,
                'f_lineno': frame.f_lineno,
            }
            node_values = {
                'tb_frame': frame_values,
                'tb_lineno': current.tb_lineno,
                'tb_next': None,
            }

            source = current.__dict__.get('_dict_source')
            if source is not None:
                # Rebuild each level in the archived key order, nesting the reordered
                # children so the emitted tree uses the source order throughout.
                code_dict = _ordered_mapping(code_values, source['tb_frame']['f_code'])
                frame_values['f_code'] = code_dict
                frame_dict = _ordered_mapping(frame_values, source['tb_frame'])
                node_values['tb_frame'] = frame_dict
                node_dict = _ordered_mapping(node_values, source)
            else:
                code_dict = code_values
                frame_dict = frame_values
                node_dict = node_values

            nodes.append(node_dict)
            current = current.tb_next

        # Link the freshly built dictionaries from the innermost node outwards.  Assigning
        # an existing key keeps the field order established above.
        for index in range(len(nodes) - 1, 0, -1):
            nodes[index - 1]['tb_next'] = nodes[index]
        return nodes[0]

    to_dict = as_dict

    @classmethod
    def from_dict(cls, dct):
        """
        Creates an instance from a dictionary with the same structure as ``.as_dict()`` returns.

        The dictionary chain is read iteratively and lazily: only the head frame is converted
        immediately, the remaining frames are resolved as the chain is traversed.  This allows
        archives with tens of thousands of frames (and many tickets sharing one long tail) to
        be opened without exceeding the interpreter recursion limit or materializing every
        frame up front.
        """
        _validate_dict_chain(dct)
        traceback = cls._lazy_node(dct)
        # Eagerly convert the head frame so historical edge behaviour (notably an explicit
        # null ``f_locals`` raising ``TypeError``) is triggered at ``from_dict`` time.
        traceback._tb_frame = _frame_from_dict(dct['tb_frame'])
        return traceback

    @classmethod
    def from_string(cls, string, strict=True):
        """
        Creates an instance by parsing a stacktrace. Strict means that parsing stops when lines are not indented by at least two spaces
        anymore.
        """
        frames = []
        header = strict

        for line in string.splitlines():
            line = line.rstrip()
            if header:
                if line == 'Traceback (most recent call last):':
                    header = False
                continue
            frame_match = FRAME_RE.match(line)
            if frame_match:
                frames.append(frame_match.groupdict())
            elif line.startswith('  '):
                pass
            elif strict:
                break  # traceback ended

        if frames:
            previous = None
            for frame in reversed(frames):
                previous = _AttrDict(
                    frame,
                    tb_frame=_AttrDict(
                        frame,
                        f_globals=_AttrDict(
                            __file__=frame['co_filename'],
                            __name__='?',
                        ),
                        f_locals={},
                        f_code=_AttrDict(frame),
                        f_lineno=int(frame['tb_lineno']),
                    ),
                    tb_next=previous,
                )
            return cls(previous)
        else:
            raise TracebackParseError(f'Could not find any frames in {string!r}.')

    # ------------------------------------------------------------------ pickle support
    def __getstate__(self):
        # Flat, depth-independent state: one record per frame in outer-to-inner order.
        # Pickling the nested ``tb_next`` object graph directly would recurse with the chain
        # depth and hit the interpreter recursion limit on long archives.
        records = []
        current = self
        seen = set()
        while current is not None:
            marker = id(current)
            if marker in seen:
                raise TracebackCycleError('Circular reference detected in tblib traceback chain.')
            seen.add(marker)
            frame = current.tb_frame
            code = frame.f_code
            records.append(
                (
                    current.tb_lineno,
                    frame.f_lineno,
                    code.co_filename,
                    code.co_name,
                    frame.f_globals,
                    frame.f_locals,
                )
            )
            current = current.tb_next
        return {'tblib_traceback_chain': records}

    def __setstate__(self, state):
        if isinstance(state, dict) and 'tblib_traceback_chain' in state:
            records = state['tblib_traceback_chain']
            if not records:
                return
            self._set_pickled_record(records[0])
            previous = self
            for record in records[1:]:
                node = type(self).__new__(type(self))
                node._set_pickled_record(record)
                previous.tb_next = node
                previous = node
            return

        # Backwards compatibility with pickles produced by older tblib versions, which stored
        # the instance ``__dict__`` (including the nested ``tb_next`` chain) directly.
        self.__dict__.update(state)

    def _set_pickled_record(self, record):
        tb_lineno, f_lineno, co_filename, co_name, f_globals, f_locals = record
        code = Code(_AttrDict(co_filename=co_filename, co_name=co_name))
        frame = Frame.__new__(Frame)
        frame.f_globals = f_globals
        frame.f_locals = f_locals
        frame.f_code = code
        frame.f_lineno = f_lineno
        self.__dict__['_tb_frame'] = frame
        self.tb_lineno = int(tb_lineno)


def get_all_locals(frame):
    return dict(frame.f_locals)


# Batch intake desk (128 tickets sharing one long tail, per-ticket error isolation).
# Imported after the core classes to avoid an import cycle.
from .inbox import FrameSummary  # noqa: E402
from .inbox import Inbox  # noqa: E402
from .inbox import Ticket  # noqa: E402
from .inbox import TicketError  # noqa: E402
from .inbox import TicketReport  # noqa: E402
from .inbox import inspect_tickets  # noqa: E402
from .inbox import open_inbox  # noqa: E402
