# 软件清单归档台（archive_desk）

把两份（或多份）已核验的 SPDX 2.3 清单关系合并进同一份登记，分别产出 JSON 与 RDF/XML 两种成品。
外部清单条目只用**本机封存件号 + 已验 checksum（算法和值）**区分，不访问任何文档在线地址，也不替输入猜测
未给出的校验值或出处。

## 入口

```bash
.venv/bin/python -m archive_desk.cli examples/archive_desk/work_order_uv.json -o examples/archive_desk/output
```

每个阶段在输出目录下生成 `register.spdx.json` 与 `register.spdx.rdf.xml`，外加一份
`reconciliation-report.json`。两种成品来自**同一个 `Document` 模型**。

## 工单里要给什么

- `originals`：每个版本（U/V/P/Q…）的本机封存件号、文档 namespace、文档尾号、已验 checksum、原
  DocumentRef 别名、被引用元素号、来源格式（json/rdf）与备注。
- `relationships`：纸单上的关系，写明从哪个本机元素指向哪个版本的哪个外部元素。
- `candidates`：工单批准的候选 URI。每条都必须带与某原件**同字节**的 checksum、所属封存件号、登记费和
  生效阶段；checksum 或件号对不上的候选会被直接拒绝。
- `stages`：许可撤回（`withdraw`）与显式跨版本借用授权（`reassign`）。规划器不会自己推断借用。
- `physical_identities`：只有工单**明确确认同一物理件且 checksum 相同**时，多个版本才共用一个外件登记；
  两条关系仍各自保留来源。

## 关键规则与 RDF 限制

- 最小登记费：在不发生 RDF 同节点碰撞的候选里取费用最低者。
- RDF 的外部目标节点由 `ExternalDocumentRef.document_uri + "#" + 元素号` 拼成
  （见 `spdx_tools/spdx/writer/rdf/writer_utils.py:add_namespace_to_spdx_id`）。因此两个版本共用一个 URI 时，
  即便给不同的 DocumentRef 名，两条关系仍落在**同一个节点**；重读时该节点只能归一到一个 DocumentRef 前缀，
  换名救不回第二条。报告会把这种坍缩逐条点名（`document_ref_prefix_collapsed`、`read_failures`）。
- 与成品 namespace 相同的候选 URI 会被 RDF 读成本地元素而非外件；规划器探测后（`namespace_shadow_probes`）
  绝不选用。
- 许可全部撤回、只剩无本机同字节证据的在线地址时，不再伪造 ExternalDocumentRef（那等于猜 checksum/出处），
  对应关系不写入成品，而在 `unredeemable_claims` 与 `node_collisions` 里点名关系和它本会撞上的具体节点。

## 读写后端与离线回退

- JSON 始终走原生 `spdx_tools` 读写器。
- RDF 优先走原生 `spdx_tools` RDF 后端（依赖 `rdflib`）。本机离线且未安装 `rdflib` 时，自动改用
  `archive_desk/rdf_fallback.py`：仅用标准库 `xml.etree` 产出与原生图逐项同构的 RDF/XML，并按同样的
  URI 拼接规则回读外部目标。报告里的 `native_rdf_backend_available` 与 `rdf_verification_note` 会如实说明
  当前是原生核验还是回退核验；装上 `rdflib` 后无需改代码即可获得原生 RDF 核验。

## 对账

`reconciliation-report.json` 把每种成品**实际重读**出的目标，对回纸单关系和原件：原件封存件号、
checksum 算法与值、文档尾号、原 DocumentRef 别名、预期/实际目标 SPDX id、实际 RDF 节点、是否被成品
namespace 遮蔽、是否兑现。无法用原生（或回退）重读兑现的关系会带具体目标进入 `read_failures`，不会被静默丢弃。
