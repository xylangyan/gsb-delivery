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

### Dual-reader packaging

Two acceptance readers may disagree about EDI 835 separators.  The original
`split_segment` helper guesses `*` or `|` for every segment, and the SVC
composite helper guesses `^`, `:`, `>` or `<`.  A value that legitimately
contains one of those characters can therefore be split into the wrong field
on one reader even though the bytes are correct for the other.

`edi_835_parser.packaging` reconciles both readers without changing the
legacy one:

- `read_volume` reads an interchange by the separators declared in its ISA
  header (element at byte 3, component at byte 104, terminator at byte 105).
- `plan_packages` chooses the smallest number of packages (one ISA each)
  such that every package reopens identically under the source contract and
  under the untouched legacy guess.  Ties prefer fewer surplus empty
  components, then fewer empty fields.
- `emit_packages` refuses to write any package that does not pass both
  readers and that does not keep every claim's parent service, amounts,
  modifiers and references (`verify_dual`, `verify_claims`).
- A repeated ICN across volumes must match the previously signed bytes; a
  conflicting occurrence is reported as a blocker instead of being emitted.
- `SignatureLedger` is append-only.  `revise` re-audits signed bytes against a
  revised per-segment allowance and reports exactly which signatures stay
  valid and which are invalidated.

```python
from edi_835_parser import packaging

volumes = [packaging.read_volume('one.835'), packaging.read_volume('two.835')]
plan = packaging.plan_packages(volumes)
packaging.emit_packages(plan, 'out')
```

A per-segment allowance can be supplied when a payer licenses an extra empty
component only on a specific segment:

```python
allowance = {'REF': packaging.Allowance(empty_fields=1),
             'SVC': packaging.Allowance(empty_components=1)}
plan = packaging.plan_packages(volumes, allowance=allowance)
```

The command line exposes the same operations:

```
python -m edi_835_parser.cli plan one.835 two.835 --out out
python -m edi_835_parser.cli verify out/package-0001.835
python -m edi_835_parser.cli audit --volume two --allowance '{"SVC":[0,0]}' signed.835
```

`parse_strict(path)` parses with the source contract while `parse(path)` keeps
the historical behaviour unchanged.
