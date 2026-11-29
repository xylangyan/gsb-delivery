# arxiv.py
[![PyPI](https://img.shields.io/pypi/v/arxiv)](https://pypi.org/project/arxiv/) ![PyPI - Python Version](https://img.shields.io/pypi/pyversions/arxiv) [![GitHub Workflow Status (branch)](https://img.shields.io/github/actions/workflow/status/lukasschwab/arxiv.py/python-test.yml?branch=master)](https://github.com/lukasschwab/arxiv.py/actions?query=branch%3Amaster) [![Full package documentation](https://img.shields.io/badge/docs-hosted-brightgreen)](https://lukasschwab.me/arxiv.py/index.html)

Python wrapper for [the arXiv API](https://arxiv.org/help/api/index).

[arXiv](https://arxiv.org/) is a project by the Cornell University Library that provides open access to 1,000,000+ articles in Physics, Mathematics, Computer Science, Quantitative Biology, Quantitative Finance, and Statistics.

## Usage

Install the package:

```bash
$ pip install arxiv   # Or `uv add arxiv` or similar.
```

In your Python code, include the line:

```python
import arxiv
```

### Examples

#### Fetching results

```python
import arxiv

# Construct the default API client.
client = arxiv.Client()

# Search for the 10 most recent articles matching the keyword "quantum."
search = arxiv.Search(
  query = "quantum",
  max_results = 10,
  sort_by = arxiv.SortCriterion.SubmittedDate
)

results = client.results(search)

# `results` is a generator; you can iterate over its elements one by one...
for r in client.results(search):
  print(r.title)
# ...or exhaust it into a list. Careful: this is slow for large results sets.
all_results = list(results)
print([r.title for r in all_results])

# For advanced query syntax documentation, see the arXiv API User Manual:
# https://arxiv.org/help/api/user-manual#query_details
search = arxiv.Search(query = "au:del_maestro AND ti:checkerboard")
first_result = next(client.results(search))
print(first_result)

# Search for the paper with ID "1605.08386v1"
search_by_id = arxiv.Search(id_list=["1605.08386v1"])
# Reuse client to fetch the paper, then print its title.
first_result = next(client.results(search_by_id))
print(first_result.title)
```

> [!TIP]
> [`arxivql`](https://pypi.org/project/arxivql/) may simplify constructing complex query strings.

#### Fetching results with a custom client

```python
import arxiv

big_slow_client = arxiv.Client(
  page_size = 1000,
  delay_seconds = 10.0,
  num_retries = 5
)

# Prints 1000 titles before needing to make another request.
for result in big_slow_client.results(arxiv.Search(query="quantum")):
  print(result.title)
```

#### Downloading a paper

```python
import arxiv
from urllib.request import urlretrieve

paper = next(arxiv.Client().results(arxiv.Search(id_list=["1605.08386v1"])))

# Download the PDF.
urlretrieve(paper.pdf_url, "paper.pdf")

# Download the source tarball.
urlretrieve(paper.source_url(), "paper.tar.gz")
```

#### Logging

To inspect this package's network behavior and API logic, configure a `DEBUG`-level logger.

```pycon
>>> import logging, arxiv
>>> logging.basicConfig(level=logging.DEBUG)
>>> client = arxiv.Client()
>>> paper = next(client.results(arxiv.Search(id_list=["1605.08386v1"])))
INFO:arxiv.arxiv:Requesting 100 results at offset 0
INFO:arxiv.arxiv:Requesting page (first: False, try: 0): https://export.arxiv.org/api/query?search_query=&id_list=1605.08386v1&sortBy=relevance&sortOrder=descending&start=0&max_results=100
DEBUG:urllib3.connectionpool:Starting new HTTPS connection (1): export.arxiv.org:443
DEBUG:urllib3.connectionpool:https://export.arxiv.org:443 "GET /api/query?search_query=&id_list=1605.08386v1&sortBy=relevance&sortOrder=descending&start=0&max_results=100&user-agent=arxiv.py%2F1.4.8 HTTP/1.1" 200 979
```

## Types 

### Client

A `Client` specifies a reusable strategy for fetching results from arXiv's API. For most use cases the default client should suffice.

Clients configurations specify pagination and retry logic. *Reusing* a client allows successive API calls to use the same connection pool and ensures they abide by the rate limit you set.

### Search

A `Search` specifies a search of arXiv's database. Use `Client.results` to get a generator yielding `Result`s.

### Result

The `Result` objects yielded by `Client.results` include metadata about each paper.

The meaning of the underlying raw data is documented in the [arXiv API User Manual: Details of Atom Results Returned](https://arxiv.org/help/api/user-manual#_details_of_atom_results_returned).

#### Offline authorship audit

`Result.audit(roster)` files a result in an offline `Roster` without changing
`Client.results()` or `Result.authors`:

```python
import arxiv

roster = arxiv.Roster()
for result in arxiv.Client().results(arxiv.Search(id_list=["1605.08386v1"])):
    result.audit(roster)  # same as roster.ingest(result)

# The librarian's numbered credentials; people are author numbers, not names.
roster.add_credential([("1605.08386v1", 0, (1, 2))])       # position 0 may be 1 or 2
roster.add_same_person([("1605.08386v1", 0), ("1605.08386v2", 1)])

audit = roster.audit(1)
print(audit.minimum, audit.maximum)          # attainable paper-count range
for witness in audit.endpoints:              # lower and upper endpoints
    print(witness.endpoint, witness.count)
    for claim in witness.claims:             # complete claim
        print(claim.version, claim.position, claim.author)
    for paper in witness.papers:             # papers actually counted
        print(paper.paper, paper.positions, paper.sources)
```

A position is a zero-based index in a version's original byline, addressed by
`Result.get_short_id()`. A credential's allow-lists constrain positions; separate
allow-list credentials on one position must both hold, so their author sets
intersect. Same-person credentials tie positions together. Within one version,
different positions must hold different people. Versions of one paper count
once, and one version arriving from two disciplines is audited once while keeping
both sources on its `PaperRef`/`Assignment`. Endpoints are computed exactly:
because one paper may trade off against another, `minimum` is not simply the
number of definite papers.

If credentials admit no consistent claim, `roster.audit` raises
`arxiv.CredentialConflict`, whose `core` is a smallest credential set that
proves the conflict (removing any one credential resolves it) and whose
`positions` are the byline positions involved. `roster.at(revision)` reopens an
earlier credential revision; `roster.withdraw(number)` retracts one credential.


## Development

This project uses [uv](https://astral.sh/uv) for development, while maintaining compatibility with traditional pip installation for end users.

