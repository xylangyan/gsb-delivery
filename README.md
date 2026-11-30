# EDI 835 Parser

[![Python - 3.9.0+](https://img.shields.io/badge/Python-3.9.0%2B-orange)](https://www.python.org/downloads/release/python-390/)
[![Maintenance](https://img.shields.io/badge/Maintained%3F-yes-green.svg)](https://github.com/keironstoddart/edi-835-parser)
[![GitHub license](https://img.shields.io/github/license/Naereen/StrapDown.js.svg)](https://github.com/keironstoddart/edi-835-parser)
[![Downloads](https://static.pepy.tech/badge/edi-835-parser)](https://pepy.tech/project/edi-835-parser)

### edi-835-parser: a lightweight EDI 835 file parser

This package provides a simple-to-use Python interface to EDI 835 Health Care Claim Payment and Remittance Advice files.

*This package is made publicly available by [Senscio Systems](https://www.sensciosystems.com/), the company behind the [Ibis Program](https://www.ibisprogram.com/), an industry leading healthcare initiative that helps people take control of their chronic condition management.*

**Please consider taking two minutes to [give feedback](https://og5vg099r1x.typeform.com/to/k49iVBI2).**

### Installation
Binary installers for the latest released version are at the Python Package Index. Please note that you need to run Python 3.9 or higher to install the edi-835-parser.
```
pip install edi-835-parser
```

### Usage
To parse an EDI 835 file simply execute the `parse` function.
```python
from edi_835_parser import parse

path = '~/Desktop/my_edi_file.txt'
transaction_set = parse(path)
```
The `parse` function also works on a directory path.
```python
from edi_835_parser import parse

path = '~/Desktop/my_directory_of_edi_files'
transaction_sets = parse(path)
```
In both cases, `parse` returns an instance of the `TransactionSets` class. 
This is the class you manipulate depending on your needs. 
For example, say you want to work with the transaction sets data as a `pd.DataFrame`.
```python
from edi_835_parser import parse

path = '~/Desktop/my_directory_of_edi_files'
transaction_sets = parse(path)

data = transaction_sets.to_dataframe()
```
And then save that `pd.DataFrame` as a `.csv` file.
```python
data.to_csv('~/Desktop/my_edi_file.csv')
```
The complete set of `TransactionSets` functionality can be found by inspecting the `TransactionSets` 
class found at `edi_parser/transaction_set/transaction_sets.py`


### Reconciling two readings of one archive

If two receiving gateways kept copies of the same 835 and disagree on a few
byte spans, pass those spans to `reconcile`. The ordinary
`parse(path).to_dataframe()` path is unchanged.

```python
from edi_835_parser import reconcile

result = reconcile(
    path,
    disputes=[
        # start, end, reading_from_gateway_a, reading_from_gateway_b
        (1024, 1160, bytes_a, bytes_b),
    ],
)

for receipt in result.receipts:
    print(receipt.st_control, receipt.bpr02, receipt.clp01s)

for pending in result.pending:
    print(pending.st_start, pending.disputed_spans, pending.outcomes)
```

Ranges are zero-based and half-open: `[start, end)`. Both readings must be
exactly `end - start` bytes. Spans may be listed in any order, may cut
inside a segment, and must not overlap; every byte outside them is taken as
verified.

A functional group is accepted only when its GS-to-GE segment stream can be
read with matching ST/SE control numbers, correct SE segment counts, and a
transaction count equal to GE01. Each accepted transaction posts a
`Receipt` carrying its ST start byte, its original ST-through-SE range, the
payer name, BPR02, every CLP01/CLP04 pair, and the original segment text and
ranges for the ST, BPR, N1, CLP, and SE segments.

A transaction posts only when every legal group spelling gives it the same
range, content, and original-segment evidence. Otherwise it appears in
`result.pending` with the original ST start, the differing disputed spans,
and the outcomes that each spelling would produce (posted amount, absence,
or a different return). Groups with too many disputes for exhaustive
enumeration are solved from compact per-zone states, so consistent
receipts still post without inspecting every full-group spelling.

An archivist confirmation can pin part of a disputed span and be re-run
against the original archive:

```python
confirmed = result.confirm([(1024, 1160, confirmed_bytes)])
```

If a verified transaction has a bad SE control number or segment count, it
is reported separately in `group.bad_terminators` with its original
ST-to-next-ST (or group-end) range, the bad SE location and value, and no
amount; the following transaction is still parsed from its own ST. A group
whose constraints cannot all hold at once is reported in
`group.constraints`.

### Tests
Example EDI 835 files can be found in `tests/test_edi_835/files`. To run the tests use `pytest`.
```
python -m pytest
```

### Contributing to edi-835-parser
All contributions, bug reports, bug fixes, documentation improvements, enhancements, and ideas are welcome.

Not all EDI 835 elements and segments are currently parsable and not all EDI codes are mapped. If you are interested in
contributing to edi-835-parser, please feel free to fork the project and/or reach out by emailing edi835parser@gmail.com.

### Acknowledgements
A special thank you to Github user `gizquier2` for his interest in this project and continued feedback.