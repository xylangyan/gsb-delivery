import json

from csv_diff.rehearsal import rehearse, parse_order


def _row(row_id, **values):
    return {"id": row_id, "values": values}


def _same(previous, current=None, allowed=None):
    cert = {"kind": "same", "previous": previous}
    if current is not None:
        cert["current"] = current
    if allowed is not None:
        cert["allowed"] = allowed
    return cert


def _volume(name, previous, current, certificates):
    return {
        "name": name,
        "previous": {"rows": previous},
        "current": {"rows": current},
        "certificates": certificates,
    }


def test_jia_and_yi_need_different_columns():
    order = {
        "columns": ["dock", "mark"],
        "volumes": [
            _volume(
                "jia",
                [_row("N1", dock="N", mark="旧")],
                [_row("N2", dock="N", mark="旧"), _row("S1", dock="S", mark="旧")],
                [{"kind": "added", "current": "S1"}],
            ),
            _volume(
                "yi",
                [_row("N3", dock="N", mark="新")],
                [_row("S2", dock="S", mark="新")],
                [_same("N3", "S2")],
            ),
        ],
    }
    result = rehearse(order)
    assert result["ok"] is False
    assert result["columns"] is None


def test_tag_is_the_shared_column():
    order = {
        "columns": ["dock", "mark", "tag"],
        "volumes": [
            _volume(
                "jia",
                [_row("N1", dock="N", mark="旧", tag="1")],
                [
                    _row("N2", dock="N", mark="旧", tag="1"),
                    _row("S1", dock="S", mark="旧", tag="2"),
                ],
                [{"kind": "added", "current": "S1"}],
            ),
            _volume(
                "yi",
                [_row("N3", dock="N", mark="新", tag="7")],
                [_row("S2", dock="S", mark="新", tag="7")],
                [_same("N3", "S2")],
            ),
        ],
    }
    result = rehearse(order)
    assert result["ok"] is True
    assert result["columns"] == ["tag"]
    jia = result["volumes"][0]
    assert {"age": ["旧", "旧"]} not in jia["diff"]["changed"]
    assert jia["diff"]["added"] == [{"tag": "2"}]
    assert jia["diff"]["removed"] == []
    yi = result["volumes"][1]
    assert yi["diff"]["added"] == []
    assert yi["diff"]["removed"] == []
    assert yi["diff"]["changed"] == []


def _uv_order(precedence, costs=None):
    order = {
        "columns": ["dock", "seal"],
        "volumes": [
            _volume(
                "uv",
                [_row("O", dock="N", seal="r")],
                [
                    {"id": "U", "values": {"dock": "N", "seal": "r"}},
                    {"id": "V", "values": {"dock": "N", "seal": "b"}},
                ],
                [_same("O", allowed=["U"])],
            )
        ],
    }
    if costs:
        order["costs"] = costs
    order["volumes"][0]["current"]["precedence"] = precedence
    return order


def test_uv_order_is_fixed_v_before_u():
    order = _uv_order([["V", "U"]], costs={"dock": 1, "seal": 2})
    result = rehearse(order)
    assert result["ok"] is True
    assert result["columns"] == ["dock"]
    assert result["volumes"][0]["diff"]["added"] == []


def test_uv_order_u_before_v_needs_seal():
    order = _uv_order([["U", "V"]], costs={"dock": 1, "seal": 2})
    result = rehearse(order)
    assert result["ok"] is True
    assert result["columns"] == ["seal"]
    assert result["cost"] == 2


def test_uv_order_is_free_needs_seal():
    result = rehearse(_uv_order([], costs={"dock": 1, "seal": 2}))
    assert result["ok"] is True
    assert result["columns"] == ["seal"]
    assert result["cost"] == 2
    assert result["volumes"][0]["diff"]["added"] == [{"seal": "b"}]


def test_equal_projection_with_different_originals_does_not_pass():
    order = {
        "columns": ["dock", "seal"],
        "volumes": [
            _volume(
                "trap",
                [_row("O", dock="N", seal="r")],
                [
                    {"id": "U", "values": {"dock": "N", "seal": "r"}},
                    {"id": "W", "values": {"dock": "N", "seal": "r"}},
                    {"id": "V", "values": {"dock": "N", "seal": "b"}},
                ],
                [_same("O", allowed=["U"])],
            )
        ],
    }
    result = rehearse(order)
    assert result["ok"] is False
    failure = result["failures"][0]
    assert "V" in failure["originals"]


def test_csv_provenance_survives_projection():
    previous = "dock,mark,tag\nN,旧,1\n"
    current = "dock,mark,tag\nN,旧,1\nS,旧,2\n"
    order = {
        "columns": ["tag"],
        "volumes": [
            {
                "name": "jia",
                "previous": {
                    "text": previous,
                    "file": "morning.csv",
                    "id_column": "tag",
                },
                "current": {
                    "text": current,
                    "file": "evening.csv",
                    "id_column": "tag",
                },
                "certificates": [{"kind": "added", "current": "evening.csv:3-3"}],
            }
        ],
    }
    result = rehearse(order)
    assert result["ok"] is True
    volume = result["volumes"][0]
    assert volume["diff"]["added"] == [{"tag": "2"}]
    digest = __import__("csv_diff").digest_for({"tag": "2"}, ["tag"])
    summary = volume["current_summary"]["digests"][digest]
    assert summary["representative_provenance"] == {
        "id": "2",
        "file": "evening.csv",
        "start": 3,
        "end": 3,
    }


def test_explicit_original_lines_are_used_for_signing():
    order = {
        "columns": ["tag"],
        "volumes": [
            _volume(
                "vol",
                [{"id": "O", "values": {"tag": "1"}, "file": "m.csv", "start": 2, "end": 2}],
                [
                    {"id": "U", "values": {"tag": "1"}, "file": "e.csv", "start": 2, "end": 2},
                    {"id": "V", "values": {"tag": "9"}, "file": "e.csv", "start": 3, "end": 3},
                ],
                [_same("m.csv:2-2", allowed=["e.csv:2-2"])],
            )
        ],
    }
    result = rehearse(order)
    assert result["ok"] is True
    assert result["volumes"][0]["diff"]["added"] == [{"tag": "9"}]


def _two_reports(costs):
    previous = [_row("O", dock="N", seal="r")]
    current = [
        {"id": "U", "values": {"dock": "N", "seal": "r"}},
        {"id": "V", "values": {"dock": "N", "seal": "b"}},
    ]
    return {
        "columns": ["dock", "seal"],
        "costs": costs,
        "volumes": [
            {
                "name": "vol",
                "previous": {"rows": previous},
                "current": {"rows": current},
                "reports": [
                    {
                        "name": "first",
                        "previous": {"rows": [_row("O", dock="N", seal="r")]},
                        "received": ["U", "V"],
                        "certificates": [_same("O", allowed=["U"])],
                    },
                    {
                        "name": "second",
                        "previous": {"rows": [_row("T", dock="N", seal="b")]},
                        "received": ["U", "V"],
                        "certificates": [_same("T", allowed=["V"])],
                        "checkpoints": [{"through": "U"}],
                    },
                ],
            }
        ],
    }


def test_reports_must_share_one_transfer_order():
    result = rehearse(_two_reports({"dock": 1, "seal": 2}))
    assert result["ok"] is True
    assert result["columns"] == ["seal"]
    assert result["cost"] == 2
    assert result["volumes"][0]["order"] == ["U", "V"]
    for report in result["reports"]:
        assert report["ok"] is True


def test_checkpoint_does_not_receive_later_rows():
    order = _two_reports({"dock": 1, "seal": 2})
    result = rehearse(order)
    second = [report for report in result["reports"] if report["report"] == "second"][0]
    assert second["received"] == ["U"]
    assert second["diff"]["changed"] == []


def test_pending_approved_continuation_is_not_checked_early():
    order = {
        "columns": ["dock", "seal"],
        "costs": {"dock": 1, "seal": 2},
        "volumes": [
            {
                "name": "pending",
                "previous": {"rows": [_row("O", dock="N", seal="r")]},
                "current": {
                    "rows": [
                        {"id": "U", "values": {"dock": "N", "seal": "r"}},
                        {"id": "V", "values": {"dock": "N", "seal": "b"}},
                    ]
                },
                "reports": [
                    {
                        "name": "early",
                        "previous": {"rows": [_row("O", dock="N", seal="r")]},
                        "received": ["U", "V"],
                        "checkpoints": [{"through": "U"}],
                        "certificates": [_same("O", allowed=["V"])],
                    }
                ],
            }
        ],
    }
    result = rehearse(order)
    assert result["ok"] is True
    assert result["reports"][0]["received"] == ["U"]
    assert result["reports"][0]["ok"] is True


def test_cheapest_set_is_global_not_by_size():
    order = {
        "columns": ["a", "b", "c"],
        "costs": {"a": 0, "b": 0, "c": 5},
        "volumes": [
            {
                "name": "cost",
                "previous": {"rows": [_row("O", a="x", b="y", c="z")]},
                "current": {
                    "rows": [
                        _row("U", a="x", b="y", c="z"),
                        _row("V", a="x", b="w", c="z"),
                    ]
                },
                "certificates": [_same("O", allowed=["U"])],
            }
        ],
    }
    result = rehearse(order)
    assert result["ok"] is True
    assert result["columns"] == ["a", "b"]
    assert result["cost"] == 0


def test_string_costs_are_rejected():
    import pytest

    from csv_diff.rehearsal import RehearsalError

    order = {
        "columns": ["tag"],
        "costs": {"tag": "many"},
        "volumes": [
            {
                "name": "bad",
                "previous": {"rows": [_row("P", tag="1")]},
                "current": {"rows": [_row("Q", tag="2")]},
            }
        ],
    }
    with pytest.raises(RehearsalError):
        rehearse(order)





def test_dock_alone_cannot_serve_both_reports():
    order = _two_reports({"dock": 1, "seal": 2})
    order["columns"] = ["dock"]
    result = rehearse(order)
    assert result["ok"] is False
    assert result["columns"] is None
    reasons = {failure["reason"] for failure in result["failures"]}
    assert (
        "the actual last arrived row of the report digest is not approved"
        in reasons
        or "reports cannot share one replayable transfer order" in reasons
    )
    failing_originals = set()
    for failure in result["failures"]:
        failing_originals.update(failure.get("originals", []))
    assert "V" in failing_originals


def test_representative_expo():
    """Last original for each digest is reported with its provenance."""
    order = {
        "columns": ["tag"],
        "volumes": [
            _volume(
                "rep",
                [_row("A", tag="1"), _row("B", tag="1")],
                [_row("C", tag="1"), _row("D", tag="9")],
                [],
            )
        ],
    }
    result = rehearse(order)
    assert result["ok"] is True
    volume = result["volumes"][0]
    reps = result["representatives"][0]
    digest_one = __import__("csv_diff").digest_for({"tag": "1"}, ["tag"])
    assert volume["previous_summary"]["digests"][digest_one]["representative"] == "B"
    assert volume["previous_summary"]["digests"][digest_one]["originals"] == ["A", "B"]
    assert reps["previous"][digest_one]["representative"] == "B"


def test_added_certificate_accepts_any_possible_last_in_free_order():
    for signed in ("A", "B"):
        order = {
            "columns": ["tag"],
            "volumes": [
                _volume(
                    "free",
                    [_row("P", tag="0")],
                    [_row("A", tag="1"), _row("B", tag="1")],
                    [{"kind": "added", "current": signed}],
                )
            ],
        }
        result = rehearse(order)
        assert result["ok"] is True, signed


def test_removed_certificate_uses_previous_table_order():
    order = {
        "columns": ["tag"],
        "volumes": [
            _volume(
                "prev",
                [_row("P", tag="0"), _row("A", tag="1"), _row("B", tag="1")],
                [_row("Q", tag="0")],
                [{"kind": "removed", "previous": "A"}],
            )
        ],
    }
    result = rehearse(order)
    assert result["ok"] is False




