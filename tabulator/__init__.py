# -*- coding: utf-8 -*-
from __future__ import absolute_import
from __future__ import division
from __future__ import print_function
from __future__ import unicode_literals
from . import config
__version__ = config.VERSION


# Module API

from .cli import cli
from .stream import Stream
from .forward import ForwardStream
from .checkpoint import Checkpoint
from .loader import Loader
from .parser import Parser
from .writer import Writer
from .validate import validate
from .exceptions import TabulatorException
from .exceptions import SourceError
from .exceptions import SchemeError
from .exceptions import FormatError
from .exceptions import EncodingError
from .exceptions import CompressionError
from .exceptions import DialectError
from .exceptions import AmbiguousDialectError

# Deprecated

from . import exceptions
from .exceptions import IOError
from .exceptions import LoadingError
from .exceptions import HTTPError
