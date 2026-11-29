import io
import json

import pytest

from csv_diff import (
    MISSING,
    QuoteDiffError,
    compare_quotes,
    load_confirmations,
    load_quote_file,
    quote_file_digest,
)

KEYS = ("product", "region")


def load(text, **kwargs):
    options = dict(key_fields=KEYS, price_field="price")
    options.update(kwargs)
    return load_quote_file(io.StringIO(text), **options)


def pairs(result):
    return {
        (entry["previous"]["position"], entry["current"]["position"])
        for entry in result["matched"]
    }


def test_text_product_codes_are_distinct():
    # 001 与 1 按文本各算各的，互不匹配
    old = load("product,region,price\n1,EAST,1\n")
    new = load("product,region,price\n001,EAST,2\n")
    result = compare_quotes(old, new)
    assert [row["row"]["product"] for row in result["removed"]] == ["1"]
    assert [row["row"]["product"] for row in result["added"]] == ["001"]
    assert result["changed"] == []
    assert result["matched"] == []


def test_explicit_empty_string_is_reported_value():
    old = load("product,region,price\n001,,10\n")
    new = load("product,region,price\n001,,10\n")
    result = compare_quotes(old, new)
    assert old.signature_of(1) == ("001", "")
    assert pairs(result) == {(1, 1)}
    assert result["changed"] == []
    assert result["pending"] == {"previous": [], "current": []}


def test_empty_string_conflicts_with_reported_value():
    # 双方都已报（空串也是已报）且值不同 => 不兼容
    old = load("product,region,price\n001,,10\n")
    new = load("product,region,price\n001,EAST,10\n")
    result = compare_quotes(old, new)
    assert result["removed"][0]["row"]["region"] == ""
    assert result["added"][0]["row"]["region"] == "EAST"


def test_unreported_code_and_missing_column_are_missing():
    old = load("product,region,price\n001,EAST,10\n")
    new = load(
        "product,zone,price\n001,NA,10\n",
        aliases={"region": "zone"},
        unreported="NA",
    )
    assert new.signature_of(1) == ("001", MISSING)
    result = compare_quotes(old, new)
    # 新件区域未报，不与旧件的 EAST 构成矛盾，可以对应
    assert pairs(result) == {(1, 1)}

    # 整列缺席同样算未报
    new_no_column = load_quote_file(
        io.StringIO("product,price\n001,10\n"),
        key_fields=KEYS,
        price_field="price",
    )
    assert new_no_column.signature_of(1) == ("001", MISSING)
    result2 = compare_quotes(old, new_no_column)
    assert pairs(result2) == {(1, 1)}


def test_unreported_code_cannot_be_empty_string():
    with pytest.raises(QuoteDiffError):
        load("product,region,price\n", unreported="")


def test_reported_key_values_must_match_when_both_reported():
    old = load("product,region,price\n001,EAST,10\n001,WEST,10\n")
    new = load("product,region,price\n001,WEST,10\n001,EAST,10\n")
    result = compare_quotes(old, new)
    # 行序对调不影响：EAST 对 EAST、WEST 对 WEST 都确定
    assert pairs(result) == {(1, 2), (2, 1)}
    assert result["changed"] == []


def test_price_clear_vs_keep():
    # 新件单价列存在且该格为空 => 清空
    old = load("product,region,price\n001,EAST,30\n")
    clear = load("product,region,Price\n001,EAST,\n",
                 aliases={"price": "Price"})
    result = compare_quotes(old, clear)
    assert result["changed"][0]["changes"]["price"] == ["30", ""]

    # 该格是未报码 => 不动原价，只确定对应、不出改价
    old2 = load("product,region,price\n001,EAST,30\n")
    skipped = load("product,region,Price\n001,EAST,99\n",
                   aliases={"price": "Price"}, unreported="NA")
    # 把区域改成未报码，验证未报格不产生改价且仍能对应
    skipped_missing = load("product,region,Price\n001,NA,NA\n",
                           aliases={"price": "Price"}, unreported="NA")
    result2 = compare_quotes(old2, skipped_missing)
    assert result2["changed"] == []
    assert pairs(result2) == {(1, 1)}
    # 正常报价的改价仍然出
    result_price = compare_quotes(old2, skipped)
    assert result_price["changed"][0]["changes"]["price"] == ["30", "99"]

    # 整列缺席 => 原价照用，不出改价
    old3 = load("product,region,price\n001,EAST,30\n")
    no_price = load_quote_file(
        io.StringIO("product,region\n001,EAST\n"),
        key_fields=KEYS,
        price_field="price",
    )
    result3 = compare_quotes(old3, no_price)
    assert result3["changed"] == []
    assert pairs(result3) == {(1, 1)}
    assert result3["documents"]["current"]["price_present"] is False


def test_ambiguous_rows_stay_pending_without_confirmation():
    old = load(
        "product,region,price\n"
        "001,EAST,10\n"
        "001,NORTH,30\n"
        "002,EAST,40\n"
    )
    new = load(
        "product,region,Price\n"
        "001,NA,15\n"
        "001,NA,\n"
        "003,WEST,50\n",
        aliases={"price": "Price"},
        unreported="NA",
    )
    result = compare_quotes(old, new)
    assert result["changed"] == []
    assert result["matched"] == []
    # 北区对 U、V 都说得通，001 原行全部待核
    pending_prev = {row["position"] for row in result["pending"]["previous"]}
    assert pending_prev == {1, 2}
    assert {row["position"] for row in result["pending"]["current"]} == {1, 2}
    # 002 始终删除、003 始终新增
    assert [row["row"]["product"] for row in result["removed"]] == ["002"]
    assert [row["row"]["product"] for row in result["added"]] == ["003"]


def test_confirmation_forces_certain_pair_and_price_clear():
    old = load(
        "product,region,price\n"
        "001,EAST,10\n"
        "001,NORTH,30\n"
    )
    new = load(
        "product,region,Price\n"
        "001,NA,15\n"
        "001,NA,\n",
        aliases={"price": "Price"},
        unreported="NA",
    )
    confirmation = [
        {
            "previous_digest": old.digest,
            "previous_position": 1,
            "current_digest": new.digest,
            "current_position": 1,
        }
    ]
    result = compare_quotes(old, new, confirmations=confirmation)
    assert pairs(result) == {(1, 1), (2, 2)}
    changes = {
        entry["previous"]["position"]: entry["changes"]["price"]
        for entry in result["changed"]
    }
    assert changes[1] == ["10", "15"]
    assert changes[2] == ["30", ""]  # 北区确定对应 V，30 清空

    # 撤回确认后重新比对：北区回到待核，清空消失
    withdrawn = compare_quotes(old, new, confirmations=[])
    assert withdrawn["changed"] == []
    assert withdrawn["matched"] == []
    assert {row["position"] for row in withdrawn["pending"]["previous"]} == {1, 2}


def test_missing_price_column_with_confirmation_has_no_change():
    old = load(
        "product,region,price\n"
        "001,EAST,10\n"
        "001,NORTH,30\n"
    )
    new = load_quote_file(
        io.StringIO("product,region\n001,NA\n001,NA\n"),
        key_fields=KEYS,
        price_field="price",
        unreported="NA",
    )
    result = compare_quotes(
        old,
        new,
        confirmations=[
            {
                "previous_digest": old.digest,
                "previous_position": 1,
                "current_digest": new.digest,
                "current_position": 1,
            }
        ],
    )
    assert pairs(result) == {(1, 1), (2, 2)}
    assert result["changed"] == []  # 无单价列：原价照用


def test_duplicate_full_keys_remain_separate_rows():
    old = load(
        "product,region,price\n"
        "001,EAST,10\n"
        "001,EAST,10\n"
    )
    new = load(
        "product,region,Price\n"
        "001,NA,11\n"
        "001,NA,12\n",
        aliases={"price": "Price"},
        unreported="NA",
    )
    result = compare_quotes(old, new)
    # 两侧都是多原行类，没有任何行对在所有最大情形里一致
    assert result["matched"] == []
    assert result["changed"] == []
    assert len(result["pending"]["previous"]) == 2
    assert len(result["pending"]["current"]) == 2

    # 锁定其中一条后，另一条与新件剩余的单条形成唯一最大情形，
    # 因而也被确定对应（确定性来自最大情形规则，而非同号压缩）
    confirmed = compare_quotes(
        old,
        new,
        confirmations=[
            {
                "previous_digest": old.digest,
                "previous_position": 1,
                "current_digest": new.digest,
                "current_position": 1,
            }
        ],
    )
    assert pairs(confirmed) == {(1, 1), (2, 2)}
    assert confirmed["pending"] == {"previous": [], "current": []}


def test_duplicate_class_rows_remain_pending_when_ambiguous():
    # 两侧各两条同签名原行：行对在不同最大情形间可互换，全部留待核
    old = load(
        "product,region,price\n"
        "001,EAST,10\n"
        "001,EAST,10\n"
    )
    new = load(
        "product,region,Price\n"
        "001,EAST,11\n"
        "001,EAST,12\n",
        aliases={"price": "Price"},
    )
    result = compare_quotes(old, new)
    assert result["matched"] == []
    assert result["changed"] == []
    assert len(result["pending"]["previous"]) == 2
    assert len(result["pending"]["current"]) == 2


def test_certainty_without_confirmation_in_forced_chain():
    # L1(EAST) 只能配 N1；最大情形唯一，两个行对都被强制确定
    old = load(
        "product,region,price\n"
        "001,EAST,10\n"
        "001,NA,20\n",
        unreported="NA",
    )
    new = load(
        "product,region,Price\n"
        "001,NA,21\n"
        "001,WEST,30\n",
        aliases={"price": "Price"},
        unreported="NA",
    )
    result = compare_quotes(old, new)
    assert pairs(result) == {(1, 1), (2, 2)}


def test_blocked_but_compatible_rows_stay_pending_not_removed():
    old = load(
        "product,region,price\n"
        "001,EAST,10\n"
        "001,EAST,10\n"
    )
    new = load("product,region,price\n001,EAST,10\n")
    result = compare_quotes(old, new)
    # 旧件多出的一条有兼容边，只是流量不够，仍属待核而非删除
    assert result["removed"] == []
    assert result["added"] == []
    assert result["matched"] == []
    assert len(result["pending"]["previous"]) == 2
    assert len(result["pending"]["current"]) == 1


def test_confirmation_validation_failures_report_rows():
    old = load(
        "product,region,price\n"
        "001,EAST,10\n"
        "001,WEST,20\n"
    )
    new = load(
        "product,region,price\n"
        "001,EAST,10\n"
        "001,WEST,20\n"
    )
    base = {
        "previous_digest": old.digest,
        "current_digest": new.digest,
    }

    # 摘要不符
    with pytest.raises(QuoteDiffError) as exc:
        compare_quotes(
            old,
            new,
            confirmations=[
                {**base, "previous_digest": "x" * 64,
                 "previous_position": 1, "current_position": 1}
            ],
        )
    assert exc.value.problems[0]["type"] == "digest_mismatch"

    # 位置越界
    with pytest.raises(QuoteDiffError) as exc:
        compare_quotes(
            old,
            new,
            confirmations=[
                {**base, "previous_position": 99, "current_position": 1}
            ],
        )
    assert exc.value.problems[0]["type"] == "position_out_of_range"

    # 已报字段矛盾
    with pytest.raises(QuoteDiffError) as exc:
        compare_quotes(
            old,
            new,
            confirmations=[
                {**base, "previous_position": 1, "current_position": 2}
            ],
        )
    problem = exc.value.problems[0]
    assert problem["type"] == "reported_fields_conflict"
    assert {row["side"] for row in problem["rows"]} == {"previous", "current"}

    # 同一原行被认领两次，指出涉及的原行。新件区域均未报，
    # 因而两条确认字段都兼容，只剩重复认领这一冲突。
    old_missing = load(
        "product,region,price\n001,EAST,10\n001,WEST,20\n"
    )
    new_missing = load(
        "product,region,price\n001,NA,10\n001,NA,20\n",
        unreported="NA",
    )
    base_missing = {
        "previous_digest": old_missing.digest,
        "current_digest": new_missing.digest,
    }
    with pytest.raises(QuoteDiffError) as exc:
        compare_quotes(
            old_missing,
            new_missing,
            confirmations=[
                {**base_missing, "previous_position": 1,
                 "current_position": 1},
                {**base_missing, "previous_position": 2,
                 "current_position": 1},
            ],
        )
    problem = exc.value.problems[0]
    assert problem["type"] == "row_claimed_twice"
    sides = {(row["side"], row["position"]) for row in problem["rows"]}
    assert sides == {("previous", 1), ("current", 1), ("previous", 2)}


def test_load_confirmations_formats():
    payload = [
        {
            "previous_digest": "a",
            "previous_position": 1,
            "current_digest": "b",
            "current_position": 2,
        }
    ]
    assert load_confirmations(json.dumps(payload)) == payload
    assert load_confirmations(
        json.dumps({"confirmations": payload})
    ) == payload
    with pytest.raises(QuoteDiffError):
        load_confirmations(json.dumps([{"previous_position": 1}]))


def test_digest_helper_matches_document_digest():
    text = "product,region,price\n001,EAST,10\n"
    doc = load(text)
    assert quote_file_digest(io.StringIO(text)) == doc.digest


def test_quoted_newline_keeps_pairing_and_reports_physical_lines():
    old = load(
        "product,region,price\n"
        "001,EAST,10\n"
        "001,NORTH,30\n"
    )
    new = load(
        'product,region,Price\n'
        '001,NA,15,"line1\nline2"\n'
        '001,NA,\n',
        aliases={"price": "Price"},
        unreported="NA",
    )
    first = new.row_ref(1)
    # 引号内换行占物理行：第一条数据行跨第 2-3 行
    assert first == {"position": 1, "start_line": 2, "end_line": 3}
    second = new.row_ref(2)
    assert second == {"position": 2, "start_line": 4, "end_line": 4}

    result = compare_quotes(
        old,
        new,
        confirmations=[
            {
                "previous_digest": old.digest,
                "previous_position": 1,
                "current_digest": new.digest,
                "current_position": 1,
            }
        ],
    )
    assert pairs(result) == {(1, 1), (2, 2)}
    north = next(
        entry
        for entry in result["changed"]
        if entry["previous"]["position"] == 2
    )
    assert north["changes"]["price"] == ["30", ""]


def test_row_swap_repoint_keeps_same_conclusion():
    old = load(
        "product,region,price\n"
        "001,EAST,10\n"
        "001,NORTH,30\n"
    )
    new = load(
        "product,region,Price\n"
        "001,NA,\n"
        "001,NA,15\n",  # U、V 对调，U 现在在第 2 条
        aliases={"price": "Price"},
        unreported="NA",
    )
    u_position = [
        position
        for position in new.positions
        if new.price_of(position) == "15"
    ][0]
    assert u_position == 2
    result = compare_quotes(
        old,
        new,
        confirmations=[
            {
                "previous_digest": old.digest,
                "previous_position": 1,
                "current_digest": new.digest,
                "current_position": u_position,
            }
        ],
    )
    assert pairs(result) == {(1, 2), (2, 1)}
    north = next(
        entry
        for entry in result["changed"]
        if entry["previous"]["position"] == 2
    )
    assert north["current"]["position"] == 1
    assert north["changes"]["price"] == ["30", ""]


def test_confirmation_recompute_uses_current_set_only():
    old = load("product,region,price\n001,EAST,10\n001,NORTH,30\n")
    new = load(
        "product,region,Price\n001,NA,15\n001,NA,\n",
        aliases={"price": "Price"},
        unreported="NA",
    )
    confirmation = [
        {
            "previous_digest": old.digest,
            "previous_position": 1,
            "current_digest": new.digest,
            "current_position": 1,
        }
    ]
    first = compare_quotes(old, new, confirmations=confirmation)
    assert pairs(first) == {(1, 1), (2, 2)}
    # 同一批文件再次比对但不带确认，结果必须完全重算
    second = compare_quotes(old, new)
    assert second["matched"] == [] and second["changed"] == []


def test_key_fields_must_agree():
    old = load("product,region,price\n001,EAST,10\n")
    other = load_quote_file(
        io.StringIO("product,zone,price\n001,EAST,10\n"),
        key_fields=("product", "zone"),
        price_field="price",
    )
    with pytest.raises(QuoteDiffError):
        compare_quotes(old, other)


def test_pending_rows_are_labelled_with_first_declared_key():
    old = load_quote_file(
        io.StringIO(
            "region,product,price\n"
            "EAST,001,10\n"
            "EAST,001,11\n"
        ),
        key_fields=("region", "product"),
        price_field="price",
    )
    new = load_quote_file(
        io.StringIO(
            "region,product,price\n"
            "NA,001,10\n"
            "NA,001,11\n"
        ),
        key_fields=("region", "product"),
        price_field="price",
        unreported="NA",
    )
    result = compare_quotes(old, new)
    # 两侧均为多原行类，行对可互换，全部留待核；
    # 待核标签取第一个声明键 region，而不是写死的 product
    pending_old = result["pending"]["previous"][0]
    pending_new = result["pending"]["current"][0]
    assert pending_old["region"] == "EAST"
    assert pending_new["region"] is None
    assert "product" not in pending_old
