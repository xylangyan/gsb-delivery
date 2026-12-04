"""短卷甲/乙/丙回读场景的编排与中文回执。

一次 ``run()`` 产出：

1. 三卷按各自获准口径的正确回读结果；
2. 两个已签校勘组（G1：甲乙 é 组；G2：丙 ASCII 重复字段组）；
3. 两种“共用单一口径”交接声明的核对结论（含退证与仍可核 ASCII）；
4. 两个获准分卷方案按“先核最多签字段、后改最少归档卷”的比较与回执；
5. 空读、strict 报错读与显式 cp1251 读法的对照。
"""

from legacy_reread.builder import (
    build_supply_volumes,
    EXPLICIT_CP1251_RECORD,
)
from legacy_reread.collation import build_signed_groups
from legacy_reread.planning import compare_plans, evaluate_handoff
from legacy_reread.reread import APPROVED_POLICIES, index_results, reread


def _reread_approved(volumes):
    results = {}
    for volume_id, volume in volumes.items():
        policy = APPROVED_POLICIES[volume["approved_policy"]]
        results[volume_id] = reread(volume, policy)
    return results


def run():
    """执行完整场景，返回全部结构化产物。"""
    volumes = build_supply_volumes()

    approved_results = _reread_approved(volumes)
    field_index = index_results(approved_results)
    groups = build_signed_groups(field_index)

    # 两种把甲乙绑成单一口径的交接声明
    handoff_utf8_forced = {
        vid: reread(volumes[vid], APPROVED_POLICIES["utf8_forced"])
        for vid in ("JIA", "YI")
    }
    handoff_marc8 = {
        vid: reread(volumes[vid], APPROVED_POLICIES["marc8_leader"])
        for vid in ("JIA", "YI")
    }
    handoff_volumes = {vid: volumes[vid] for vid in ("JIA", "YI")}
    handoff_approved = {vid: approved_results[vid] for vid in ("JIA", "YI")}

    verdict_force_utf8 = evaluate_handoff(
        "H-FORCE-UTF8",
        "utf8_forced",
        handoff_volumes,
        handoff_utf8_forced,
        handoff_approved,
        groups,
    )
    verdict_force_marc8 = evaluate_handoff(
        "H-FORCE-MARC8",
        "marc8_leader",
        handoff_volumes,
        handoff_marc8,
        handoff_approved,
        groups,
    )

    ranked_plans = compare_plans(volumes, groups, field_index)

    # 空读 / 显式 cp1251 对照
    empty_result = reread(b"", APPROVED_POLICIES["marc8_leader"])
    cp1251_result = reread(
        EXPLICIT_CP1251_RECORD, APPROVED_POLICIES["explicit_cp1251"]
    )

    return {
        "volumes": volumes,
        "approved_results": approved_results,
        "field_index": field_index,
        "groups": groups,
        "handoffs": [verdict_force_utf8, verdict_force_marc8],
        "ranked_plans": ranked_plans,
        "empty_result": empty_result,
        "cp1251_result": cp1251_result,
    }


def _line(char="─", count=72):
    return char * count


def render_report(artifacts=None):
    """生成中文文字回执。"""
    artifacts = artifacts or run()
    out = []
    out.append(_line("═"))
    out.append("馆藏旧 MARC 回读回执")
    out.append(_line("═"))

    out.append("\n【一】字节来源与获准口径回读")
    for volume_id, result in artifacts["approved_results"].items():
        volume = artifacts["volumes"][volume_id]
        out.append(
            "· %s %s" % (volume_id, volume["title"])
        )
        out.append(
            "    口径=%s  leader[9]=%r  记录字节=%d  目录项=%d（%d 字节） 状态=%s"
            % (
                result.policy,
                result.coding_flag,
                result.source_byte_len,
                result.directory_entry_count,
                result.directory_byte_len,
                result.status,
            )
        )
        for identity, ref in result.field_refs.items():
            tag, occ, code = identity[1], identity[2], identity[3]
            out.append(
                "    - %s[%d]$%s 字形=%r 原字节=%s NFC改变=%s"
                % (
                    tag,
                    occ,
                    code,
                    ref.display,
                    ref.byte_hex,
                    ref.nfc_changed,
                )
            )

    out.append("\n【二】已签校勘组（原组合结果的已签顺序）")
    for group in artifacts["groups"].values():
        out.append("· %s %s" % (group.group_id, group.name))
        for item in group.signed_sequence():
            out.append(
                "    #%d %s 原组合=%r NFC组合=%r"
                % (
                    item["order"],
                    item["volume"],
                    item["raw_composite"],
                    item["nfc_composite"],
                )
            )
        collisions = group.display_collision_check()
        if collisions:
            for display, identities in collisions.items():
                out.append(
                    "    ！显示值 %r 命中多个原字段身份，禁止合并为同一次编目："
                    % display
                )
                for identity in identities:
                    out.append("        · %s" % (identity,))

    out.append("\n【三】共用单一口径交接声明核对")
    for verdict in artifacts["handoffs"]:
        out.append(
            "· 声明 %s（强制 %s）结论=%s"
            % (verdict.handoff_id, verdict.forced_policy, "通过" if verdict.ok else "退回")
        )
        for reason in verdict.reasons:
            out.append("    - " + reason)
        out.append("    退回的原证据（按校勘组整组退）：")
        for item in verdict.rejected_evidence:
            out.append(
                "        · 组%s %s 原因：%s"
                % (item["group"], item["identity"], item["reason"])
            )
        out.append("    仍可核的 ASCII 原字段：")
        for item in verdict.ascii_verifiable:
            out.append(
                "        · %s %r 字节=%s"
                % (item["identity"], item["display"], item["byte_hex"])
            )

    out.append("\n【四】两个获准分卷方案比较（先签字段数，后归档改动）")
    for item in artifacts["ranked_plans"]:
        out.append(
            "· 名次%d %s %s｜可追签字段=%d 归档改动卷=%d"
            % (
                item["rank"],
                item["plan_id"],
                item["title"],
                item["signed_field_total"],
                item["archived_volume_moves"],
            )
        )
        for receipt in item["receipts"]:
            out.append(
                "    回执 %s 分配卷=%s 可追原字段身份："
                % (receipt.receipt_id, receipt.volumes)
            )
            for ref in receipt.entries:
                out.append(
                    "        · %s %r（口径 %s，字节 %s）"
                    % (ref.identity, ref.display, ref.source_policy, ref.byte_hex)
                )

    out.append("\n【五】空读 / 错误读 / 显式已知编码对照")
    empty = artifacts["empty_result"]
    out.append(
        "· 空输入：状态=%s 字节=%d 目录项=%d（与错误读分开）"
        % (empty.status, empty.source_byte_len, empty.directory_entry_count)
    )
    cp = artifacts["cp1251_result"]
    out.append(
        "· 显式 cp1251：状态=%s 245$a=%r（普通已知编码读法照旧）"
        % (cp.status, cp.field_refs[("CP1251", "245", 0, "a")].display)
    )
    out.append(_line("═"))
    return "\n".join(out)


def main():
    """命令行入口：打印中文回读回执。"""
    print(render_report())


if __name__ == "__main__":
    main()
