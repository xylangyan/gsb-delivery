import warnings

# Immutable types that are always safe to share by reference between the
# caller and the executor: they cannot be mutated in place after the
# executor has been created.
_ATOMIC_TYPES = (type(None), bool, int, float, complex, str, bytes)


def freeze_plain_data(obj):
    """Return a detached copy of the plain-data containers in ``obj``.

    ``list``, ``tuple`` and ``dict`` instances (those exact types) are
    recursively copied so that in-place mutations performed by the caller
    after the executor was created do not leak into worker processes that
    are spawned later on (e.g. to resize the pool or to replace a worker
    that exited). Sharing (aliasing) between containers is preserved, so
    the frozen graph has the same identity structure as the original one.
    Any object that is not a plain-data container is returned as is.
    """
    memo = {}
    building = set()

    def _freeze(obj):
        obj_type = type(obj)
        if obj_type in _ATOMIC_TYPES:
            return obj
        if obj_type is list:
            obj_id = id(obj)
            if obj_id in memo:
                return memo[obj_id]
            if obj_id in building:
                # Cyclic reference through a mutated container: keep the
                # original object to break the cycle.
                return obj
            building.add(obj_id)
            new_obj = []
            memo[obj_id] = new_obj
            new_obj.extend(
                item if type(item) in _ATOMIC_TYPES else _freeze(item)
                for item in obj
            )
            building.discard(obj_id)
            return new_obj
        if obj_type is tuple:
            obj_id = id(obj)
            if obj_id in memo:
                return memo[obj_id]
            if obj_id in building:
                return obj
            building.add(obj_id)
            new_obj = tuple(
                item if type(item) in _ATOMIC_TYPES else _freeze(item)
                for item in obj
            )
            memo[obj_id] = new_obj
            building.discard(obj_id)
            return new_obj
        if obj_type is dict:
            obj_id = id(obj)
            if obj_id in memo:
                return memo[obj_id]
            if obj_id in building:
                return obj
            building.add(obj_id)
            new_obj = {
                (key if type(key) in _ATOMIC_TYPES else _freeze(key)): (
                    value if type(value) in _ATOMIC_TYPES else _freeze(value)
                )
                for key, value in obj.items()
            }
            memo[obj_id] = new_obj
            building.discard(obj_id)
            return new_obj
        return obj

    return _freeze(obj)


def _viztracer_init(init_kwargs):
    """Initialize viztracer's profiler in worker processes"""
    from viztracer import VizTracer

    tracer = VizTracer(**init_kwargs)
    tracer.register_exit()
    tracer.start()


def _make_viztracer_initializer_and_initargs():
    try:
        import viztracer

        tracer = viztracer.get_tracer()
        if tracer is not None and getattr(tracer, "enable", False):
            # Profiler is active: introspect its configuration to
            # initialize the workers with the same configuration.
            return _viztracer_init, (tracer.init_kwargs,)
    except ImportError:
        # viztracer is not installed: nothing to do
        pass
    except Exception as e:
        # In case viztracer's API evolve, we do not want to crash loky but
        # we want to know about it to be able to update loky.
        warnings.warn(f"Unable to introspect viztracer state: {e}")
    return None, ()


class _ChainedInitializer:
    """Compound worker initializer

    This is meant to be used in conjunction with _chain_initializers to
    produce  the necessary chained_args list to be passed to __call__.
    """

    def __init__(self, initializers):
        self._initializers = initializers

    def __call__(self, *chained_args):
        for initializer, args in zip(self._initializers, chained_args):
            initializer(*args)


def _chain_initializers(initializer_and_args):
    """Convenience helper to combine a sequence of initializers.

    If some initializers are None, they are filtered out.
    """
    filtered_initializers = []
    filtered_initargs = []
    for initializer, initargs in initializer_and_args:
        if initializer is not None:
            filtered_initializers.append(initializer)
            filtered_initargs.append(initargs)

    if not filtered_initializers:
        return None, ()
    elif len(filtered_initializers) == 1:
        return filtered_initializers[0], filtered_initargs[0]
    else:
        return _ChainedInitializer(filtered_initializers), filtered_initargs


def _prepare_initializer(initializer, initargs):
    if initializer is not None and not callable(initializer):
        raise TypeError(
            f"initializer must be a callable, got: {initializer!r}"
        )

    # Introspect runtime to determine if we need to propagate the viztracer
    # profiler information to the workers:
    return _chain_initializers(
        [
            (initializer, initargs),
            _make_viztracer_initializer_and_initargs(),
        ]
    )
