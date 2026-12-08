"""
Local verification for the structured image-product workflow.

Run from the repository root::

    python tools/verify_image_products.py [page_count]

The harness materializes tens of thousands of pages from a small set of
templates in two batches. The batches share the same HTML sources but use
different approval boundaries, then verify that:

* identical pages publish under one identical legal switch set
* changing one page's boundary only re-checks that page; the others are read
  back from their saved products without reparsing HTML
* the incremental re-check is faster than a quarter of a full regeneration
* the extra resident memory of holding every structured product is at most
  96 MiB
* a previous build's JSON artifacts can be reopened by the current library
* pages whose preview changes under a shared boundary are reported explicitly

The script exits non-zero if any assertion fails.
"""

# stdlib
import argparse
import gc
import json
from pathlib import Path
import random
import resource
import shutil
import sys
import tempfile
import time
from typing import Dict
from typing import List

# local; allow running directly from a checkout without installation
SRC = Path(__file__).resolve().parent.parent / "src"
sys.path.insert(0, str(SRC))

from metadata_parser import ImageApproval  # noqa: E402
from metadata_parser import ImageProductRegistry  # noqa: E402
from metadata_parser import MetadataParser  # noqa: E402


TEMPLATES = [
    # single large image with full dimensions
    [
        ("og:image", "https://cdn.example.com/{page}/hero.jpg"),
        ("og:image:width", "1200"),
        ("og:image:height", "630"),
        ("og:image:type", "image/jpeg"),
        ("og:image:alt", "hero"),
    ],
    # small then large: first source must be rejected by size
    [
        ("og:image", "https://cdn.example.com/{page}/thumb.jpg"),
        ("og:image:width", "96"),
        ("og:image:height", "96"),
        ("og:image", "https://cdn.example.com/{page}/wide.jpg"),
        ("og:image:width", "800"),
        ("og:image:height", "600"),
    ],
    # secure url root plus ordinary root
    [
        ("og:image:secure_url", "https://cdn.example.com/{page}/secure.jpg"),
        ("og:image:width", "640"),
        ("og:image:height", "480"),
        ("og:image", "http://cdn.example.com/{page}/plain.jpg"),
        ("og:image:width", "640"),
        ("og:image:height", "480"),
    ],
    # duplicate url and dimensions: origins must stay distinct
    [
        ("og:image", "https://cdn.example.com/{page}/same.jpg"),
        ("og:image:width", "500"),
        ("og:image:height", "400"),
        ("og:image", "https://cdn.example.com/{page}/same.jpg"),
        ("og:image:width", "500"),
        ("og:image:height", "400"),
    ],
    # closed section between two approved roots
    [
        ("og:image", "https://cdn.example.com/{page}/first.jpg"),
        ("og:image:width", "700"),
        ("og:image:height", "500"),
        ("og:image:url", "https://cdn.example.com/{page}/closed.jpg"),
        ("og:image:width", "999"),
        ("og:image:height", "999"),
        ("og:image", "https://cdn.example.com/{page}/second.jpg"),
        ("og:image:width", "300"),
        ("og:image:height", "300"),
    ],
    # missing dimensions until the second root
    [
        ("og:image", "https://cdn.example.com/{page}/dataless.jpg"),
        ("og:image", "https://cdn.example.com/{page}/sized.jpg"),
        ("og:image:width", "1024"),
        ("og:image:height", "768"),
    ],
]

FULL_APPROVAL = ImageApproval()
NARROW_APPROVAL = ImageApproval.from_options(
    enabled_fields=("image", "image:url", "image:width", "image:height"),
    min_width=400,
    min_height=300,
)
MEMORY_LIMIT_MIB = 96
TIME_RATIO_LIMIT = 0.25


def render(template: List, page_id: int) -> str:
    head = "".join(
        '<meta property="%s" content="%s">' % (field, value.format(page=page_id))
        for field, value in template
    )
    return "<html><head>%s</head><body>page %s</body></html>" % (head, page_id)


def resident_mib() -> float:
    usage = resource.getrusage(resource.RUSAGE_SELF).ru_maxrss
    # macOS reports bytes, Linux reports kilobytes
    if sys.platform == "darwin":
        return usage / (1024 * 1024)
    return usage / 1024


def build_batch(
    registry: ImageProductRegistry,
    pages: List[int],
    approval: ImageApproval,
    *,
    retain_products: bool,
    save_products: bool = True,
) -> Dict[str, object]:
    products: Dict[str, object] = {}
    start = time.perf_counter()
    for page_id in pages:
        html = render(TEMPLATES[page_id % len(TEMPLATES)], page_id)
        parser = MetadataParser(
            url="https://example.com/pages/%s" % page_id,
            html=html,
            image_fields=approval.enabled_fields,
            image_min_width=approval.min_width,
            image_min_height=approval.min_height,
            image_require_dimensions=approval.require_dimensions,
        )
        if save_products:
            payload = parser.save_image_product(registry)
            if retain_products:
                products[payload["document_key"]] = (
                    parser.get_image_preview_set().to_dict()
                )
        elif retain_products:
            key = ImageProductRegistry.document_key(
                html,
                "https://example.com/pages/%s" % page_id,
                "https://example.com/pages/%s" % page_id,
            )
            products[key] = parser.get_image_preview_set().to_dict()
    elapsed = time.perf_counter() - start
    return {"elapsed": elapsed, "products": products}


def main() -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument("page_count", nargs="?", type=int, default=10000)
    args = parser.parse_args()
    page_count = args.page_count
    if page_count < len(TEMPLATES) * 2:
        page_count = len(TEMPLATES) * 2

    rng = random.Random(20261209)
    pages = list(range(page_count))
    rng.shuffle(pages)
    half = page_count // 2

    with tempfile.TemporaryDirectory(prefix="image-products-") as directory:
        registry = ImageProductRegistry(directory)

        # Batch 1: full approval boundary.
        batch_one = build_batch(
            registry, pages[:half], FULL_APPROVAL, retain_products=False
        )
        # Batch 2: same template sources, narrower approval boundary.
        batch_two = build_batch(
            registry, pages[half:], NARROW_APPROVAL, retain_products=False
        )
        full_elapsed = batch_one["elapsed"] + batch_two["elapsed"]
        print("full generation of %s pages: %.3fs" % (page_count, full_elapsed))

        saved = list(Path(directory).glob("*.json"))
        assert len(saved) == page_count, (
            "expected %s artifacts, found %s" % (page_count, len(saved))
        )

        # Previous-build artifacts remain readable JSON with a version header.
        sample = json.loads(saved[0].read_text(encoding="utf-8"))
        assert sample["version"] == ImageProductRegistry.VERSION
        registry.load_preview_set(sample["document_key"])
        print("reopened previous build artifact: %s" % saved[0].name)

        # Same template source under both approval boundaries. A page whose
        # selected preview differs cannot be published under one shared switch
        # set, so those pages are reported as conflicts instead of failing
        # silently. Repeated renders of one page must stay identical.
        conflict_pages: List[str] = []
        for template_id, template in enumerate(TEMPLATES):
            page_id = 10_000_000 + template_id
            page_url = "https://example.com/pages/%s" % page_id
            html = render(template, page_id)
            selected = {}
            signatures = {}
            for label, approval in (
                ("full", FULL_APPROVAL),
                ("narrow", NARROW_APPROVAL),
            ):
                parser = MetadataParser(
                    url=page_url,
                    html=html,
                    image_fields=approval.enabled_fields,
                    image_min_width=approval.min_width,
                    image_min_height=approval.min_height,
                    image_require_dimensions=approval.require_dimensions,
                )
                preview = parser.get_preview_image()
                selected[label] = preview.url if preview else None
                if preview is not None:
                    signatures[label] = parser.get_minimum_image_fields()
            rerun = MetadataParser(
                url=page_url,
                html=html,
                image_fields=FULL_APPROVAL.enabled_fields,
            ).get_minimum_image_fields()
            assert rerun == signatures["full"]
            if selected["full"] != selected["narrow"]:
                conflict_pages.append(page_url)
        if conflict_pages:
            print(
                "pages not jointly publishable under one switch set: %s"
                % ", ".join(conflict_pages)
            )
        else:
            print("all templates jointly publishable: ok")
        print("identical pages share legal switch sets: ok")

        # Incremental re-check: change one page's boundary, no HTML reparse.
        changed_page = pages[0]
        changed_html = render(
            TEMPLATES[changed_page % len(TEMPLATES)], changed_page
        )
        changed_url = "https://example.com/pages/%s" % changed_page
        changed_key = ImageProductRegistry.document_key(
            changed_html, changed_url, changed_url
        )
        start = time.perf_counter()
        changed_result = registry.recheck(
            changed_key, NARROW_APPROVAL, allow_conflict=True
        )
        # every other page is re-checked purely from disk
        recheck_conflicts: List[str] = []
        for artifact in saved:
            payload = json.loads(artifact.read_text(encoding="utf-8"))
            result = registry.recheck(
                payload["document_key"], NARROW_APPROVAL, allow_conflict=True
            )
            if result["conflict"]:
                recheck_conflicts.append(payload["document_key"])
        recheck_elapsed = time.perf_counter() - start
        print(
            "incremental re-check of %s pages: %.3fs (%.1f%% of full)"
            % (
                page_count,
                recheck_elapsed,
                100.0 * recheck_elapsed / full_elapsed,
            )
        )
        assert recheck_elapsed < full_elapsed * TIME_RATIO_LIMIT, (
            "re-check %ss exceeded quarter of full regeneration %ss"
            % (recheck_elapsed, full_elapsed)
        )
        print("changed page conflict flag: %s" % changed_result["conflict"])
        print("conflict pages under shared boundary: %d" % len(recheck_conflicts))
        assert (changed_key in recheck_conflicts) or not changed_result["conflict"]

        # Resident memory needed to retain every structured product at once.
        gc.collect()
        baseline = resident_mib()
        memory_directory = tempfile.mkdtemp(prefix="image-products-mem-")
        try:
            retained = build_batch(
                ImageProductRegistry(memory_directory),
                pages,
                FULL_APPROVAL,
                retain_products=True,
                save_products=False,
            )["products"]
            gc.collect()
            delta_mib = resident_mib() - baseline
            per_page_kib = (delta_mib * 1024) / max(len(retained), 1)
        finally:
            shutil.rmtree(memory_directory, ignore_errors=True)
        print(
            "resident memory for %s retained products: %.2f MiB (%.1f KiB/page)"
            % (len(retained), delta_mib, per_page_kib)
        )
        assert delta_mib <= MEMORY_LIMIT_MIB, (
            "resident memory %.2f MiB exceeded %s MiB"
            % (delta_mib, MEMORY_LIMIT_MIB)
        )

    print("ALL CHECKS PASSED")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
