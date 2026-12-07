Mapping-merge example
=====================

The input ``legacy.ttl`` already contains ``A skos:broadMatch B`` and the
corresponding ``skos:broader`` edge.  Three groups are supplied:

* ``registered-A-B`` -- already registered and retained;
* ``supplement-C-B`` -- states ``C skos:narrowMatch B``, which under the
  original inference would add ``B`` as a parent of ``C``;
* ``permit-B-C`` -- adds ``B skos:related C`` and must not create hierarchy.

``merge-spec.json`` selects all three groups and requires the legacy entry
point ``A`` to reach ``B`` but not ``C``.  Because the supplement would make
``A -> B -> C`` traversable, its ``skos:broader`` edge is withheld while its
mapping statements remain visible to the new browser::

    skosify legacy.ttl -o merged-blocked.ttl \
        --mapping-merge merge-spec.json \
        --mapping-merge-report report-blocked.json

``merge-spec-approved.json`` adds a signed approval for the concrete edge
``B -> C``.  The group is then accepted on both layers and the new browser
shows the real reverse mapping ``B skos:broadMatch C``::

    skosify legacy.ttl -o merged-approved.ttl \
        --mapping-merge merge-spec-approved.json \
        --mapping-merge-report report-approved.json

The same blocked run with ``--no-narrower`` drops ``skos:narrower`` and
``skos:narrowMatch`` statements; group selection and the legacy ``broader``
graph are unchanged::

    skosify legacy.ttl -o merged-blocked-no-narrower.ttl --no-narrower \
        --mapping-merge merge-spec.json \
        --mapping-merge-report report-blocked-no-narrower.json
