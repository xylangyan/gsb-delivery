#!/usr/bin/env python3
"""End-to-end driver and independent acceptance recheck for GSB1109-PERSONAL-62521.

Runs every job manifest through the qnamerepair engine, then re-reads the
produced XML files from disk with lxml and checks the facts demanded by the
task statement:

* exact minimum change counts (3 / 4 / 6 / 7) and expected statuses,
* every QName code and locked label expands to the required name in every
  reading port (the merged volume and each CC shell),
* the shared C/card bytes are byte-identical across all outputs of an order,
* locked remarks / published fields / host root bindings keep their meaning,
* the two earlier standalone source books remain readable,
* restricted orders are reported unpublishable / partial with concrete
  distortion rows and never masquerade as complete products.

Writes ``out/VERIFICATION_REPORT.md`` and ``out/verification_summary.json``.
"""

from __future__ import annotations

import json
import sys
from pathlib import Path

from lxml import etree

WORKSPACE = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(WORKSPACE))

from qnamerepair import xmlsource as xs  # noqa: E402
from qnamerepair.engine import run_job_file  # noqa: E402

TASK_DIR = Path(__file__).resolve().parent
JOBS_DIR = TASK_DIR / "jobs"
OUT_DIR = TASK_DIR / "out"

checks: list[dict] = []


def check(check_id: str, description: str, ok: bool, detail: str = "") -> None:
    checks.append({"id": check_id, "description": description, "ok": bool(ok), "detail": detail})
    status = "PASS" if ok else "FAIL"
    print(f"[{status}] {check_id}: {description}" + (f" — {detail}" if detail and not ok else ""))


def load_receipts() -> dict[str, dict]:
    receipts: dict[str, dict] = {}
    for job_file in sorted(JOBS_DIR.glob("*.json")):
        for receipt in run_job_file(job_file, OUT_DIR):
            receipts[receipt["order_id"]] = receipt
    return receipts


def order_dir(order_id: str) -> Path:
    return OUT_DIR / order_id


def output_text(receipt: dict, key: str) -> str:
    rel = receipt["outputs"][key]
    return (order_dir(receipt["order_id"]) / rel).read_text(encoding="utf-8")


def resolve(text: str, doc_id: str, targets: list[dict]) -> dict[str, xs.Resolution]:
    rows, _ = xs.resolve_document_slots(text, doc_id, targets, [])
    return {row.target_id: row for row in rows}


def lxml_root(text: str) -> etree._Element:
    return etree.fromstring(text.encode("utf-8"))


def ns_of(root: etree._Element) -> dict:
    return dict(root.nsmap)


def main() -> int:
    receipts = load_receipts()

    # ---------------------------------------------------------------- book 1
    r = receipts["book1_publish"]
    check("b1-status", "首册工单状态为 published", r["status"] == "published", r["status"])
    check("b1-count", "首册最少改动 3 处", r["change_count"] == 3, str(r["change_count"]))
    vol = output_text(r, "doc:volume")
    res = resolve(
        vol,
        "volume",
        [
            {"id": "jia", "locator": "root/v:codes", "index": 0, "expected_uri": "urn:part", "local": "Oak"},
            {"id": "yi", "locator": "root/v:codes", "index": 1, "expected_uri": None, "local": "Oak"},
        ],
    )
    check("b1-jia", "首册甲词在日常读口展开为 {urn:part}Oak", res["jia"].ok and res["jia"].lexical == "p:Oak",
          f"{res['jia'].lexical} -> {res['jia'].uri}")
    check("b1-yi", "首册乙词保持裸 Oak 且无命名空间", res["yi"].ok and res["yi"].lexical == "Oak" and res["yi"].uri is None,
          f"{res['yi'].lexical} -> {res['yi'].uri}")
    root = lxml_root(vol)
    memo = root.find("{urn:part}memo")
    check("b1-memo-label", "无前缀 memo 标签属于 urn:part 且正文仍为 Oak",
          memo is not None and memo.text == "Oak",
          f"tag={memo.tag if memo is not None else None} text={memo.text if memo is not None else None!r}")
    nsmap = ns_of(root)
    check("b1-root-locked", "根默认 urn:part 与锁定 v=urn:deck 保持",
          nsmap.get(None) == "urn:part" and nsmap.get("v") == "urn:deck", str(nsmap))
    codes_element = root.find("{urn:deck}codes")
    check("b1-code-element-ns", "编码项元素 v:codes 自身仍属于 urn:deck（局部默认置空不影响 v 前缀）",
          codes_element is not None and codes_element.tag == "{urn:deck}codes",
          str(codes_element.tag if codes_element is not None else None))
    shared = output_text(r, "artifact:codes_item")
    fragment, _, _ = xs.extract_fragment(vol, "root/v:codes")
    check("b1-shared-bytes", "编码项成品与册内编码项字节一致", shared == fragment)
    check("b1-diff-ledger", "改动对照 diff 台账已生成", (order_dir(r["order_id"]) / "changes.diff").exists())

    rl = receipts["book1_locked_jia"]
    check("b1lock-status", "锁住甲词的工单报 unpublishable", rl["status"] == "unpublishable", rl["status"])
    check("b1lock-complete", "失败回执 complete=false", rl["complete"] is False)
    yi_rows = [d for d in rl["distortions"] if d["target_id"] == "yi" and d["document"] == "volume"]
    check("b1lock-diagnosis", "回执能查到乙代码失真为 {urn:part}Oak",
          bool(yi_rows) and yi_rows[0]["actual_expanded"] == "{urn:part}Oak",
          json.dumps(rl["distortions"], ensure_ascii=False))
    refs = {row["id"]: row for row in rl["reference_ports"]}
    check("b1lock-sources", "早先分开交付的甲本原册仍读到 {urn:part}Oak",
          refs["jia_standalone"]["ok"] and refs["jia_standalone"]["expanded_name"] == "{urn:part}Oak")
    check("b1lock-sources-yi", "早先分开交付的乙本原册仍读到无命名空间 Oak",
          refs["yi_standalone"]["ok"] and refs["yi_standalone"]["expanded_name"] == "Oak")
    check("b1lock-no-fake-product", "失败工单不在顶层冒充成品",
          not (order_dir(rl["order_id"]) / "volume.fixed.xml").exists()
          and (order_dir(rl["order_id"]) / "partial").is_dir())

    # ---------------------------------------------------------------- book 2
    r = receipts["book2_cc_full"]
    check("b2-status", "抄送完整工单 published", r["status"] == "published", r["status"])
    check("b2-count", "共用卡片方案恰好 4 处改动", r["change_count"] == 4, str(r["change_count"]))
    vol2 = output_text(r, "doc:volume")
    cc2 = output_text(r, "doc:cc")
    for doc_id, text, loc in [("volume", vol2, "cardbook/e:card/e:v"), ("cc", cc2, "ccshell/e:card/e:v")]:
        rows = resolve(
            text,
            doc_id,
            [
                {"id": "jia", "locator": loc, "index": 0, "expected_uri": "urn:part", "local": "Oak"},
                {"id": "yi", "locator": loc, "index": 1, "expected_uri": None, "local": "Oak"},
            ],
        )
        check(f"b2-{doc_id}-jia", f"第二册 {doc_id} 读口甲 -> {{urn:part}}Oak",
              rows["jia"].ok and rows["jia"].lexical == "g:Oak", f"{rows['jia'].lexical}->{rows['jia'].uri}")
        check(f"b2-{doc_id}-yi", f"第二册 {doc_id} 读口乙 -> 无命名空间 Oak",
              rows["yi"].ok and rows["yi"].uri is None, f"{rows['yi'].lexical}->{rows['yi'].uri}")
    check_rows = xs.resolve_document_slots(
        vol2, "volume", [],
        [{"id": "check", "locator": "cardbook/e:card/check", "expected_uri": "urn:part", "local": "check", "text": "Oak"}],
    )[1]
    check("b2-check-volume", "原册 check 标签属于 urn:part 且正文 Oak",
          check_rows[0]["ok"] and check_rows[0]["text_matches"], json.dumps(check_rows[0], ensure_ascii=False))
    check_rows_cc = xs.resolve_document_slots(
        cc2, "cc", [],
        [{"id": "check", "locator": "ccshell/e:card/check", "expected_uri": "urn:part", "local": "check", "text": "Oak"}],
    )[1]
    check("b2-check-cc", "抄送件 check 标签在外壳默认 urn:other 下仍属于 urn:part",
          check_rows_cc[0]["ok"] and check_rows_cc[0]["text_matches"], json.dumps(check_rows_cc[0], ensure_ascii=False))
    card_vol, _, _ = xs.extract_fragment(vol2, "cardbook/e:card")
    card_cc, _, _ = xs.extract_fragment(cc2, "ccshell/e:card")
    card_shared = output_text(r, "artifact:card")
    check("b2-card-identity", "两份出件共用一份字节相同的卡片（== card.shared.xml）",
          card_vol == card_cc == card_shared,
          f"vol={len(card_vol)} cc={len(card_cc)} shared={len(card_shared)}")
    artifact_changes = [c for c in r["changes"] if c["scope_type"] == "artifact"]
    check("b2-once", "卡内 4 处改动各计一次且同时影响两个读口",
          len(artifact_changes) == 4 and all(set(c["affects_documents"]) == {"volume", "cc"} for c in artifact_changes),
          f"{len(artifact_changes)} artifact changes")
    root_vol = ns_of(lxml_root(vol2))
    root_cc = ns_of(lxml_root(cc2))
    check("b2-root-locked", "原册根声明锁定（默认/g=urn:part, e=urn:sheet）",
          root_vol.get(None) == "urn:part" and root_vol.get("g") == "urn:part" and root_vol.get("e") == "urn:sheet",
          str(root_vol))
    check("b2-shell-locked", "抄送外壳声明锁定（默认/g=urn:other, e=urn:sheet）",
          root_cc.get(None) == "urn:other" and root_cc.get("g") == "urn:other" and root_cc.get("e") == "urn:sheet",
          str(root_cc))
    card_el_vol = lxml_root(vol2).find("{urn:sheet}card")
    card_el_cc = lxml_root(cc2).find("{urn:sheet}card")
    v_el_vol = card_el_vol.find("{urn:sheet}v") if card_el_vol is not None else None
    v_el_cc = card_el_cc.find("{urn:sheet}v") if card_el_cc is not None else None
    check("b2-card-v-element-ns", "两份成品的 e:card 与编码项 e:v 元素均仍属于 urn:sheet",
          card_el_vol is not None and card_el_cc is not None
          and v_el_vol is not None and v_el_cc is not None
          and v_el_vol.tag == "{urn:sheet}v" and v_el_cc.tag == "{urn:sheet}v",
          f"vol={v_el_vol.tag if v_el_vol is not None else None} cc={v_el_cc.tag if v_el_cc is not None else None}")

    rc = receipts["book2_card_only"]
    check("b2card-status", "仅卡级声明权限的工单不可发布", rc["status"] == "unpublishable", rc["status"])
    check("b2card-complete", "卡级权限回执 complete=false", rc["complete"] is False)
    dist_targets = {(d["target_id"], d["document"]) for d in rc["distortions"]}
    check("b2card-diagnosis", "回执可查乙代码在两个读口均失真",
          {("yi", "volume"), ("yi", "cc")} <= dist_targets, json.dumps(rc["distortions"], ensure_ascii=False))
    check("b2card-no-fake", "卡级工单不在顶层产出成品",
          not (order_dir(rc["order_id"]) / "volume.fixed.xml").exists()
          and not (order_dir(rc["order_id"]) / "cc.fixed.xml").exists())

    # ------------------------------------------------------------- book 3 q
    rq = receipts["book3_order_q"]
    check("b3q-status", "首单 published", rq["status"] == "published", rq["status"])
    check("b3q-count", "首单最少改 6 处", rq["change_count"] == 6, str(rq["change_count"]))
    sig_q = "|".join(rq["search"]["winning_signature"])
    check("b3q-assignment", "首单最优分配 A=q B=r C=q D=r",
          all(token in sig_q for token in ["A=q", "B=r", "C=q", "D=r"]), sig_q)
    vq = output_text(rq, "doc:volume")
    cq = output_text(rq, "doc:cc_q")
    targets_q = [
        {"id": "A", "locator": "book/card[@id='A']/code", "index": 0, "expected_uri": "urn:part", "local": "Oak"},
        {"id": "B", "locator": "book/card[@id='B']/code", "index": 0, "expected_uri": "urn:part", "local": "Oak"},
        {"id": "C", "locator": "book/card[@id='C']/code", "index": 0, "expected_uri": "urn:part", "local": "Oak"},
        {"id": "D", "locator": "book/card[@id='D']/code", "index": 0, "expected_uri": "urn:part", "local": "Oak"},
    ]
    rows_q = resolve(vq, "volume", targets_q)
    check("b3q-volume-expansions", "首单整册 A-D 四个代码读口均为 {urn:part}Oak",
          all(rows_q[c].ok for c in "ABCD"),
          json.dumps({c: [rows_q[c].lexical, rows_q[c].uri] for c in "ABCD"}, ensure_ascii=False))
    c_row_q = resolve(cq, "cc_q", [targets_q[2].copy() | {"locator": "shell/card[@id='C']/code"}])["C"]
    check("b3q-cc-expansion", "首单抄送读口 C=q:Oak -> {urn:part}Oak", c_row_q.ok and c_row_q.lexical == "q:Oak",
          f"{c_row_q.lexical}->{c_row_q.uri}")
    c_vol_frag, _, _ = xs.extract_fragment(vq, "book/card[@id='C']")
    c_cc_frag, _, _ = xs.extract_fragment(cq, "shell/card[@id='C']")
    c_shared = output_text(rq, "artifact:C")
    check("b3q-c-identity", "首单同一张 C 卡在整册与抄送中字节相同", c_vol_frag == c_cc_frag == c_shared)
    nsmap_q = ns_of(lxml_root(vq))
    check("b3q-root-decls", "首单册根只新增 q/r=urn:part，默认仍 urn:deck，k 保留",
          nsmap_q.get(None) == "urn:deck" and nsmap_q.get("q") == "urn:part"
          and nsmap_q.get("r") == "urn:part" and nsmap_q.get("k") == "urn:keep"
          and "p" not in nsmap_q and "s" not in nsmap_q, str(nsmap_q))
    shell_q_ns = ns_of(lxml_root(cq))
    check("b3q-shell-bindings", "首单外壳 q=urn:part 且 s 绑定不同空间",
          shell_q_ns.get("q") == "urn:part" and shell_q_ns.get("s") != "urn:part", str(shell_q_ns))
    _check_locked_fields(vq, "b3q")

    # ------------------------------------------------------------- book 3 s
    rs = receipts["book3_order_s"]
    check("b3s-status", "另一单 published", rs["status"] == "published", rs["status"])
    check("b3s-count", "另一单最少改 7 处", rs["change_count"] == 7, str(rs["change_count"]))
    sig_s = "|".join(rs["search"]["winning_signature"])
    check("b3s-assignment", "另一单最优分配 A=p B=p C=s D=r",
          all(token in sig_s for token in ["A=p", "B=p", "C=s", "D=r"]), sig_s)
    vs = output_text(rs, "doc:volume")
    cs = output_text(rs, "doc:cc_s")
    rows_s = resolve(vs, "volume", targets_q)
    check("b3s-volume-expansions", "另一单整册 A-D 均为 {urn:part}Oak",
          all(rows_s[c].ok for c in "ABCD"),
          json.dumps({c: [rows_s[c].lexical, rows_s[c].uri] for c in "ABCD"}, ensure_ascii=False))
    c_row_s = resolve(cs, "cc_s", [targets_q[2].copy() | {"locator": "shell/card[@id='C']/code"}])["C"]
    check("b3s-cc-expansion", "另一单抄送读口 C=s:Oak -> {urn:part}Oak", c_row_s.ok and c_row_s.lexical == "s:Oak",
          f"{c_row_s.lexical}->{c_row_s.uri}")
    c_vol_frag_s, _, _ = xs.extract_fragment(vs, "book/card[@id='C']")
    c_cc_frag_s, _, _ = xs.extract_fragment(cs, "shell/card[@id='C']")
    c_shared_s = output_text(rs, "artifact:C")
    check("b3s-c-identity", "另一单同一张 C 卡在整册与抄送中字节相同", c_vol_frag_s == c_cc_frag_s == c_shared_s)
    nsmap_s = ns_of(lxml_root(vs))
    check("b3s-root-decls", "另一单册根新增 p/r/s=urn:part，不声明 q",
          nsmap_s.get(None) == "urn:deck" and nsmap_s.get("p") == "urn:part"
          and nsmap_s.get("r") == "urn:part" and nsmap_s.get("s") == "urn:part"
          and "q" not in nsmap_s, str(nsmap_s))
    shell_s_ns = ns_of(lxml_root(cs))
    check("b3s-shell-bindings", "另一单外壳 s=urn:part 且 q 绑定不同空间",
          shell_s_ns.get("s") == "urn:part" and shell_s_ns.get("q") != "urn:part", str(shell_s_ns))
    _check_locked_fields(vs, "b3s")

    # ----------------------------------------------------- extra partial E
    rp = receipts["book3_extra_no_prefix"]
    check("b3p-status", "无合法前缀卡工单为 partial", rp["status"] == "partial", rp["status"])
    check("b3p-complete", "部分回执 complete=false，不冒充完整成品", rp["complete"] is False)
    check("b3p-count", "可修复的 A-D 仍按首单最优计 6 处", rp["change_count"] == 6, str(rp["change_count"]))
    unresolved = {card["card"] for card in rp["unresolved_cards"]}
    check("b3p-e-unresolved", "E 被列为无合法前缀卡", "E" in unresolved, json.dumps(rp["unresolved_cards"], ensure_ascii=False))
    pe_vol = output_text(rp, "doc:volume")
    e_row = resolve(
        pe_vol,
        "volume",
        [{"id": "E", "locator": "book/card[@id='E']/code", "index": 0, "expected_uri": "urn:part", "local": "Oak"}],
    )["E"]
    check("b3p-e-distortion", "部分产物中 E 保持裸 Oak 并被默认 urn:deck 失真解析",
          not e_row.ok and e_row.uri == "urn:deck" and e_row.lexical == "Oak",
          f"{e_row.lexical}->{e_row.uri}")
    partial_code_elements = lxml_root(pe_vol).findall(".//{urn:deck}code")
    check("b3p-five-code-elements", "五卡卷的五个编码项元素均仍属 urn:deck（E 未被改写标记）",
          len(partial_code_elements) == 5, f"{len(partial_code_elements)} code elements")
    a_rows = resolve(
        pe_vol,
        "volume",
        [targets_q[0], targets_q[1], targets_q[3]],
    )
    check("b3p-abd-fixed", "部分产物中 A/B/D 已正确修复", all(a_rows[c].ok for c in "ABD" if c in a_rows) and all(
        resolve(pe_vol, "volume", [targets_q[2]])["C"].ok for _ in [0]
    ))
    pdir = order_dir(rp["order_id"])
    check("b3p-layout", "部分产物只落在 partial/ 子目录，顶层无成品",
          (pdir / "partial").is_dir()
          and not (pdir / "volume.partial.xml").exists()
          and any((pdir / "partial").glob("best_effort.*")),
          str([p.name for p in pdir.iterdir()]))
    pc = output_text(rp, "artifact:C")
    pcc = output_text(rp, "doc:cc_q")
    pc_frag, _, _ = xs.extract_fragment(output_text(rp, "doc:volume"), "book/card[@id='C']")
    pcc_frag, _, _ = xs.extract_fragment(pcc, "shell/card[@id='C']")
    check("b3p-c-identity", "部分回执内 C 卡仍字节相同", pc_frag == pcc_frag == pc)

    # ------------------------------------------------------------- report
    passed = sum(1 for item in checks if item["ok"])
    failed = len(checks) - passed
    summary = {"total": len(checks), "passed": passed, "failed": failed, "checks": checks,
               "orders": {oid: {"status": r["status"], "change_count": r["change_count"]}
                          for oid, r in receipts.items()}}
    (OUT_DIR / "verification_summary.json").write_text(
        json.dumps(summary, ensure_ascii=False, indent=2), encoding="utf-8"
    )
    markdown = ["# GSB1109-PERSONAL-62521 端到端回查报告", "",
                f"检查项 {len(checks)}：通过 {passed}，失败 {failed}。", "",
                "| 检查 | 内容 | 结果 | 细节 |", "|---|---|---|---|"]
    for item in checks:
        markdown.append(
            f"| {item['id']} | {item['description']} | {'✅ PASS' if item['ok'] else '❌ FAIL'} | "
            f"{item['detail'].replace('|', '\\|')} |"
        )
    markdown += ["", "## 工单结论", ""]
    for oid, r in receipts.items():
        markdown.append(f"- `{oid}`：`{r['status']}`，改动 `{r['change_count']}` 处，回执 `{r['receipt_path']}`")
    (OUT_DIR / "VERIFICATION_REPORT.md").write_text("\n".join(markdown) + "\n", encoding="utf-8")

    print(f"\n{passed}/{len(checks)} checks passed; report -> {OUT_DIR/'VERIFICATION_REPORT.md'}")
    return 0 if failed == 0 else 1


def _check_locked_fields(volume_text: str, prefix: str) -> None:
    root = lxml_root(volume_text)
    code_elements = root.findall(".//{urn:deck}code")
    check(f"{prefix}-code-element-ns", "四张卡编码项元素 <code> 自身仍属锁定默认空间 urn:deck",
          len(code_elements) == 4, f"{len(code_elements)} code elements")
    remarks = root.findall(".//{urn:deck}remark")
    expected_text = "普通备注 Oak（保持原义）"
    check(f"{prefix}-remarks-locked", "四张卡普通备注标签仍属 urn:deck 且正文不变",
          len(remarks) == 4 and all(node.text == expected_text for node in remarks),
          f"{len(remarks)} remarks")
    issued = root.find("{urn:keep}issued")
    check(f"{prefix}-issued-locked", "已发字段 k:issued 展开名与正文不变",
          issued is not None and issued.text == "已发字段（锁定，展开名不得变化）",
          issued.text if issued is not None else "missing")
    published = xs.resolve_document_slots(
        volume_text,
        "volume",
        [{"id": "locked_published", "locator": "book/k:published", "index": 0,
          "expected_uri": "urn:keep", "local": "Oak"}],
        [],
    )[0][0]
    check(f"{prefix}-published-qname-locked", "已发 QName 字段 k:Oak 仍展开为 {urn:keep}Oak",
          published.ok and published.uri == "urn:keep" and published.lexical == "k:Oak",
          f"{published.lexical}->{published.uri}")


if __name__ == "__main__":
    raise SystemExit(main())
