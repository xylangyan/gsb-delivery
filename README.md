# Leuven.MapMatching

[![PyPi Version](https://img.shields.io/pypi/v/leuvenmapmatching.svg)](https://pypi.org/project/leuvenmapmatching/)
[![Documentation Status](https://readthedocs.org/projects/leuvenmapmatching/badge/?version=latest)](https://leuvenmapmatching.readthedocs.io/en/latest/?badge=latest)


Align a trace of GPS measurements to a map or road segments.

The matching is based on a Hidden Markov Model (HMM) with non-emitting 
states. The model can deal with missing data and you can plug in custom
transition and emission probability distributions.

![example](http://people.cs.kuleuven.be/wannes.meert/leuvenmapmatching/example1.png?v=2)

Main reference:

> Meert Wannes, Mathias Verbeke, "HMM with Non-Emitting States for Map Matching",
> European Conference on Data Analysis (ECDA), Paderborn, Germany, 2018.

Other references:

> Devos Laurens, Vandebril Raf (supervisor), Meert Wannes (supervisor),
> "Trafﬁc patterns revealed through matrix functions and map matching",
> Master thesis, Faculty of Engineering Science, KU Leuven, 2018

## Installation and usage

    $ pip install leuvenmapmatching

More information and examples:

[leuvenmapmatching.readthedocs.io](https://leuvenmapmatching.readthedocs.io)

## Dependencies

Required:

- [numpy](http://www.numpy.org)
- [scipy](https://www.scipy.org)


Optional (only loaded when methods are called to rely on these packages):

- [matplotlib](http://matplotlib.org):
    For visualisation
- [smopy](https://github.com/rossant/smopy):
    For visualisation
- [nvector](https://github.com/pbrod/Nvector):
    For latitude-longitude computations
- [gpxpy](https://github.com/tkrajina/gpxpy):
    To import GPX files
- [pykalman](https://pykalman.github.io):
    So smooth paths using a Kalman filter
- [pyproj](https://jswhit.github.io/pyproj/):
    To project latitude-longitude coordinates to an XY-plane
- [rtree](http://toblerity.org/rtree/):
    To quickly search locations


## Contact

Wannes Meert, DTAI, KU Leuven  
wannes.meert@cs.kuleuven.be  
https://dtai.cs.kuleuven.be


## Inspection signature-chain matching (GSB1109-PERSONAL-62336)

The `leuvenmapmatching.inspection` subpackage adds constrained,
incrementally-correctable map matching for the inspection-vehicle scenario:
archived observations, gate receipts bound to original observations,
signing-order and whole-trip score-floor constraints, hash-chained durable
receipts, per-signature feasibility when no complete trip exists, and
round-over-round merge-source change tracking.  Calls without receipts keep
using the stock `DistanceMatcher` (native matching).

Run the deterministic 102,842-edge / 5,000-observation / 20-round
acceptance scenario (tail-sign merge-source change plus two gate signatures
competing for one observation, with timing and 128 MiB memory budgets) with:

```bash
.venv/bin/python verify_inspection.py
```

The machine-readable report and per-round evidence land in
`output/gsb_verify/`; all checks must pass and the command exits non-zero
otherwise.  Tests:

```bash
.venv/bin/python -m pytest tests/test_inspection_chain.py
.venv/bin/python -m pytest tests/test_inspection_chain.py -m slow
```

See `docs/usage/inspection_signatures.rst` and `AGENTS.md` for the API map
and verification details.

Mathias Verbeke, Sirris  
mathias.verbeke@sirris.be  
http://www.sirris.be/expertise/data-innovation

Developed with the support of [Elucidata.be](http://www.elucidata.be).


## License

Copyright 2015-2022, KU Leuven - DTAI Research Group, Sirris - Elucidata Group  
Apache License, Version 2.0.
