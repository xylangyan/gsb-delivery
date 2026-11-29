"""Verify the candidate semantics on a small, hand-checkable sample.

Run with::

    python -m usaddress._candidate_example
"""

from usaddress import candidates


def main() -> None:
    report = candidates(
        tokens=["1", "A", "St"],
        sequences=[
            ["AddressNumber", "StreetName", "StreetNamePostType"],
            ["AddressNumber", "StreetName", "StreetName"],
            ["StreetName", "AddressNumber", "StreetNamePostType"],
            ["AddressNumber", "StreetName", "NotAddress"],
        ],
        probabilities=[0.26, 0.26, 0.38, 0.10],
        tag_mapping={
            "AddressNumber": "house_number",
            "StreetName": "street",
            "StreetNamePostType": "street",
            "NotAddress": "junk",
        },
        storage_rules={
            "allowed_fields": {"house_number", "street"},
            "required_fields": {"house_number", "street"},
            "allowed_roles": {
                "house_number": {"AddressNumber"},
                "street": {"StreetName", "StreetNamePostType"},
            },
        },
        total_probability=1.0,
        top_k=3,
    )

    for index, candidate in enumerate(report, start=1):
        print(
            "%d. p=%.2f type=%s fields=%s positions=%s"
            % (
                index,
                candidate.probability,
                candidate.address_type,
                candidate.fields,
                candidate.positions,
            )
        )
    print("accepted=%.2f rejected=%.2f" % (
        report.accepted_probability,
        report.rejected_probability,
    ))
    print("top-k remaining bound=%.2f" % report.remaining_probability_bound)


if __name__ == "__main__":
    main()
