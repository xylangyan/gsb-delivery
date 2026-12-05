For basic usage, check the `simple.py` script.

For the GSB1109 common code-table reconciliation (pending original codes mapped
to two candidate categories, signed-zone count constraints, min/max extremes
with globally legal witness tables, and center vs `all_touched` caliber
verification), run:

```
.venv/bin/python examples/reconcile_common_codetable.py
```

It builds a small raster with three overlapping zones, re-reads the counts with
rasterstats under both calibers, walks through the 甲/乙/丙 signing stages, and
writes JSON receipts plus the resolved common code table (JSON/CSV) into
`gsb1109_codetable_work/`.

For other examples of `rasterstats` usage in the wild, see:

* [Integrating with GeoPandas and Numpy](http://nbviewer.ipython.org/github/perrygeo/python-raster-stats/blob/master/docs/notebooks/Integrating%20with%20GeoPandas%20and%20Numpy.ipynb)
* [Bioclimatic Envelope Modeling](http://nbviewer.ipython.org/github/Ecotrust/growth-yield-batch/blob/master/scripts/blm/Bioclimatic%20Envelope%20Modeling%20with%20False%20Negative%20Masking.ipynb)
* [Agricultural zone climate summary](http://nbviewer.ipython.org/github/Ecotrust/aez-viewer/blob/master/docs/climate_summary/Ag%20Zone%20Climate%20Summary.ipynb)
