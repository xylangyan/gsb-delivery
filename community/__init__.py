#!/usr/bin/python
# -*- coding: utf-8 -*-
"""
This package implements community detection.

Package name is community but refer to python-louvain on pypi
"""

from .community_louvain import (
    partition_at_level,
    modularity,
    best_partition,
    generate_dendrogram,
    induced_graph,
    load_binary,
)
from .branch_publish import (
    Archive,
    OriginalEdge,
    ItemRef,
    ResolvedItem,
    BranchView,
    BranchPublication,
    BranchPublishError,
    UnknownItemError,
    SelectionConflict,
    IncompleteSelection,
    parse_item_spec,
    spec_label,
    build_view,
    crosscheck_level,
    write_release,
    load_release_provenance,
)

__version__ = "0.16"
__author__ = """Thomas Aynaud (thomas.aynaud@lip6.fr)"""
#    Copyright (C) 2009 by
#    Thomas Aynaud <thomas.aynaud@lip6.fr>
#    All rights reserved.
#    BSD license.
