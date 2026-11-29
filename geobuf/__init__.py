from .encode import Encoder, ExactCoordinateError
from .decode import Decoder

__version__ = '2.0.1'


def encode(*args, **kwargs):
    return Encoder().encode(*args, **kwargs)


def decode(*args, **kwargs):
    return Decoder().decode(*args, **kwargs)
