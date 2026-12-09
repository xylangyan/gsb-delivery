Dependency Groups
=================

.. currentmodule:: packaging.dependency_groups

Package data as defined in ``pyproject.toml`` may include lists of dependencies
in named groups. This is described by the
:ref:`dependency groups specification <pypug:dependency-groups>`, which defines
the ``[dependency-groups]`` table.

This module provides tools for resolving group names to lists of requirements,
most notably expanding ``include-group`` directives.

.. versionadded:: 26.1

Usage
-----

Two primary interfaces are offered. An object-based one which caches results and
provides ``Requirements`` as its results:

.. doctest::

    >>> from packaging.dependency_groups import DependencyGroupResolver
    >>> coverage = ["coverage"]
    >>> test = ["pytest", {"include-group": "coverage"}]
    >>> # A resolver is defined on a mapping of group names to group data, as
    >>> # you might get by loading the [dependency-groups] TOML table.
    >>> resolver = DependencyGroupResolver({"test": test, "coverage": coverage})
    >>> # resolvers support expanding group names to Requirements
    >>> resolver.resolve("coverage")
    (<Requirement('coverage')>,)
    >>> resolver.resolve("test")
    (<Requirement('pytest')>, <Requirement('coverage')>)
    >>> # resolvers can also be used to lookup the dependency groups without
    >>> # expanding includes
    >>> resolver.lookup("test")
    (<Requirement('pytest')>, DependencyGroupInclude('coverage'))

And a simpler functional interface which responds with strings:

.. doctest::

    >>> from packaging.dependency_groups import resolve_dependency_groups
    >>> coverage = ["coverage"]
    >>> test = ["pytest", {"include-group": "coverage"}]
    >>> groups = {"test": test, "coverage": coverage}
    >>> resolve_dependency_groups(groups, "test")
    ('pytest', 'coverage')

Approval Sheets
---------------

When a service opens many review windows over one large group table -- for
example an approval workflow where each reviewer trial-edits individual
dependencies -- :class:`DependencyGroupCatalog` loads the case once and shares
its parsed graph and ordered expansion plan across windows. Each call to
:meth:`DependencyGroupCatalog.open_sheet` returns an independent
:class:`ReviewSheet`, and every dependency that actually occurs in the ordered
expansion is a distinct :class:`DependencyOccurrence` with its own trial value.
Trial edits never touch the shared case or another sheet.

Each occurrence also carries a :class:`DependencyReference` pointing at the
original reference location: the raw requirement site in its declaring group
and every ``include-group`` edge traversed to reach it, including the original
spellings and list indices. Names are normalized for resolution, so two
includes written with different case or from different scopes that reach the
same group keep separate provenance chains and separate occurrences.

.. doctest::

    >>> from packaging.dependency_groups import DependencyGroupCatalog
    >>> groups = {
    ...     "root": ["click", {"include-group": "Runtime"}],
    ...     "Runtime": ["click", {"include-group": "common"}],
    ...     "common": ["shared==1.0"],
    ... }
    >>> catalog = DependencyGroupCatalog(groups)
    >>> sheet = catalog.open_sheet("root", name="review-window-1")
    >>> sheet.values()
    ('click', 'click', 'shared==1.0')
    >>> sheet.set_trial_value(1, "click[security]")
    DependencyOccurrence(id='1', value='click[security]', trial='click[security]', reference="root[1] include 'Runtime' -> Runtime[0] 'click'")
    >>> sheet.preview()
    ('click', 'click[security]', 'shared==1.0')
    >>> sheet.occurrences[1].reference.location
    "root[1] include 'Runtime' -> Runtime[0] 'click'"
    >>> # A second window over the same catalog is fully isolated.
    >>> other_window = catalog.open_sheet("root")
    >>> other_window.preview()
    ('click', 'click', 'shared==1.0')

Published releases of a case can be kept side by side with
:class:`DependencyGroupVersions`; versions share a content-addressed parse
pool so a release changing only one branch reuses the parsed graph of every
unchanged group and the old version remains queryable.

Reference
---------

Functional Interface
''''''''''''''''''''

.. autofunction:: resolve_dependency_groups

.. autofunction:: open_review_sheet


Object Model Interface
''''''''''''''''''''''

.. autoclass:: DependencyGroupInclude
    :members:

.. autoclass:: DependencyGroupResolver
    :members:

Approval Workflow Interface
'''''''''''''''''''''''''''

.. autoclass:: DependencyGroupCatalog
    :members:

.. autoclass:: DependencyGroupVersions
    :members:

.. autoclass:: ReviewSheet
    :members:

.. autoclass:: ReviewSnapshot
    :members:

.. autoclass:: DependencyOccurrence
    :members:

.. autoclass:: ExpansionPlan
    :members:

.. autoclass:: DependencyReference
    :members:

.. autoclass:: DependencyReferenceHop
    :members:

Exceptions
''''''''''

.. autoclass:: DuplicateGroupNames
    :members:

.. autoclass:: CyclicDependencyGroup
    :members:

.. autoclass:: InvalidDependencyGroupObject
    :members:
