# Authorization-aware HDF5 → Kerchunk issuance

This example turns an HDF5 site archive into Kerchunk reference catalogs under
an approval sheet (审签单). Catalogs are readable through the ordinary
Kerchunk/FSSpec and Zarr entry points, contain only authorized path names, and
keep remote block references instead of copying confirmed physical content.

## Rules encoded

* Only names on the round's approval sheet can appear in a delivered catalog;
  unapproved names never enter keys, attributes or block references.
* A hard-link name is judged on the name alone. One approved hard-link name is
  enough to locate this revision's real object.
* A soft link is resolved along the links actually stored in this revision.
  Every hop of that chain (the link name and each path it traverses) must be
  authorized for the current round. It is never re-pointed at another name just
  because that name names the same object or holds identical values.
* Object identity is the HDF5 `(fileno, object address)` token. Equal-valued
  but distinct objects (A vs B) are never substituted for one another.
* Broken chains (dangling links, cycles, external links, group targets) block
  only the outputs that truly depend on them; unrelated hard-link names still
  issue.
* Aliases of one object reuse the identical `[uri, offset, size]` block
  references, so a physical block is referenced once and never re-copied.
* External (out-of-file) links are explicitly out of scope and refused.

## The scenario

Two content-immutable, independently readable volumes are built with real
HDF5 objects (`scenario.py`).

Volume 1 (`volume_v1.h5`):

* `/raw/t` and `/audit/a` are hard links to one object **A**.
* `/meter/current` is a soft link to `/raw/t`, so it reaches **A**.
* `/meter/broken` is a dangling soft link and `/meter/loop` is a self-loop.
* `/secret/hidden` is an unauthorized dataset.

Volume 2 (`volume_v2.h5`):

* `/raw/t` is deleted and the name reused for a new object **B** with the same
  values as A.
* `/audit/a` is still a hard link to **A**.
* `/meter/current` now traverses to **B**.

Four issuance rounds exercise the rules:

| Round | Volume | Approval | Result |
| --- | --- | --- | --- |
| `round1_v1_full_approval` | v1 | all three product names | `/raw/t`, `/audit/a`, `/meter/current` all serve A |
| `round2_v2_b_path_withheld` | v2 | B's path withheld | only `/audit/a` (A); the soft link is blocked at the unauthorized `/raw/t` hop |
| `round3_v2_path_cleared` | v2 | `/raw/t` approved | same soft-link path now issues against B; A stays under `/audit/a` |
| `round4_v1_raw_path_withdrawn` | v1 | `/raw/t` withdrawn | only `/audit/a`; the soft link through `/raw/t` is blocked even though A remains reachable under `/audit/a` |

Rounds 2 and 3 are the "break, then reconnect the same path" history: each
audit JSON records why the path was or was not issued in that round, while the
catalog delivered to the receiver never contains an unauthorized path.

## Layout

* `policy.py` — approval sheet, hop-by-hop soft-chain resolution, object
  identity, and per-name decisions with an auditable reason.
* `issuer.py` — translates a volume once with
  `SingleHdf5ToZarr(..., inline_threshold=0).translate(preserve_linked_dsets=True)`,
  then remaps each issued name onto its real object's metadata and block
  references; asserts no unauthorized path leaks into the serialized catalog.
* `scenario.py` — builds the two volumes and defines the four rounds.
* `verify.py` — opens every catalog through fsspec's `reference` filesystem and
  `zarr.open_group`, then checks values/attributes against the real HDF5
  objects, block sharing, A/B separation, and leak/denial behavior.
* `run_demo.py` — command-line driver that writes volumes, catalogs and audits
  and runs the checks.
* `test_authorized_issuance.py` — pytest suite.

## Run

From the repository root:

```bash
python -m examples.authorized_hdf_kerchunk.run_demo ./_demo_output
pytest examples/authorized_hdf_kerchunk/test_authorized_issuance.py
```

Each catalog is a standard Kerchunk reference document, e.g.:

```python
import json
import fsspec
import zarr

refs = json.load(open("_demo_output/catalogs/round1_v1_full_approval.json"))
fs = fsspec.filesystem(
    "reference", fo=refs, fs=fsspec.filesystem("file"), asynchronous=False
)
root = zarr.open_group(fs.get_mapper(), mode="r", zarr_format=2)
root["meter/current"][:]  # reads A through the authorized soft-link name
```

Generated `volumes/` and `catalogs/` are local build artifacts; see
`.gitignore` in this directory.
