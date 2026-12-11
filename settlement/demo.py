"""End-to-end demonstration of the settlement migration.

Run with::

    python -m settlement.demo
"""

from __future__ import annotations

from decimal import Decimal
import json

from .batch import Authorization, Batch
from .store import SettlementStore
from .flow import Publisher


LINES = [
    ("甲", Decimal("0.005")),
    ("乙", Decimal("0.005")),
    ("丙", Decimal("0.020")),
    ("丁", Decimal("-0.010")),
]


def canonical_batch(groups=()):
    return Batch.from_values(
        "B-20261212",
        LINES,
        official_total=Decimal("0.020"),
        authorized_groups=tuple(groups),
    )


def main() -> int:
    base = canonical_batch()
    group = Authorization.for_group("G-甲乙", [base.line("甲"), base.line("乙")], 1)

    report = {}
    report["legacy_without_authorization"] = base.legacy_view().to_dict()
    with_group = canonical_batch((group,))
    report["legacy_with_group"] = with_group.legacy_view().to_dict()
    report["new_interface"] = with_group.new_view()

    with SettlementStore() as store:
        publisher = Publisher(store, with_group, credential_id="HIST-20261212")
        publisher.publish()

        # Simulate a crash after the first old-interface page and the new
        # header arrived.
        first_page = store.page("HIST-20261212", 1, page_size=2)
        report["first_page"] = first_page.to_dict()

        # Another batch may be published while the first download is resumed.
        other = Batch.from_values(
            "B-OTHER",
            [("戊", Decimal("1.000"))],
            official_total=Decimal("1.000"),
        )
        store.publish(other)

        resumed = publisher.recover()
        report["resumed_credential"] = resumed.to_dict()
        report["pages"] = [
            page.to_dict() for page in store.iter_pages("HIST-20261212", page_size=2)
        ]
        report["audit"] = store.audit(with_group.batch_id).to_dict()

    print(json.dumps(report, ensure_ascii=False, indent=2))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
