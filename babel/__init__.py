"""
babel
~~~~~

Integrated collection of utilities that assist in internationalizing and
localizing applications.

This package is basically composed of two major parts:

 * tools to build and work with ``gettext`` message catalogs
 * a Python interface to the CLDR (Common Locale Data Repository), providing
   access to various locale display names, localized number and date
   formatting, etc.

:copyright: (c) 2013-2026 by the Babel Team.
:license: BSD, see LICENSE for more details.
"""

from babel.core import (
    Locale,
    UnknownLocaleError,
    default_locale,
    get_locale_identifier,
    negotiate_locale,
    parse_locale,
)

__version__ = '2.18.0'

__all__ = [
    'EndpointRef',
    'Handover',
    'Locale',
    'PublishedBoard',
    'Reconciliation',
    'ShiftBoard',
    'ShiftRow',
    'UnknownLocaleError',
    'VerificationReport',
    '__version__',
    'default_locale',
    'format_shift_board',
    'get_locale_identifier',
    'negotiate_locale',
    'parse_locale',
    'publish_shift_board',
    'reconcile_shift_board',
    'verify_board_text',
    'verify_shift_board',
]

_SHIFT_BOARD_EXPORTS = frozenset({
    'EndpointRef',
    'Handover',
    'PublishedBoard',
    'Reconciliation',
    'ShiftBoard',
    'ShiftRow',
    'VerificationReport',
    'format_shift_board',
    'publish_shift_board',
    'reconcile_shift_board',
    'verify_board_text',
    'verify_shift_board',
})


def __getattr__(name: str):
    if name in _SHIFT_BOARD_EXPORTS:
        from babel import shiftboard

        return getattr(shiftboard, name)
    raise AttributeError(f"module {__name__!r} has no attribute {name!r}")
