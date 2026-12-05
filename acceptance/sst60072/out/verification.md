# 共享字符串槽验收核验（Roo 原入口）

## Roo 双入口实测读法

| 单元格 | 原件默认 | 原件纯文本 | 副本默认 | 副本纯文本 |
|---|---|---|---|---|
| 表一!A1 | <html><b>QA</b></html> | QA | <html><i>QA</i></html> | QA |
| 表二!B1 | <html><b>QA</b></html> | QA | <html><b>QA</b></html> | QA |
| 表三!C1 | QA | QA | <html><i>QA</i></html> | QA |

## 本地签单核验

- R1-B1-bold-default [表二!B1, default_roo]: 通过；默认读法=<html><b>QA</b></html>，纯文本=QA
- R2-C1-plain [表三!C1, plaintext]: 通过；默认读法=<html><i>QA</i></html>，纯文本=QA
- R3-C1-plain-only [表三!C1, plaintext_only]: 冲突；默认读法=<html><i>QA</i></html>，纯文本=QA

## 改动单核验

- CO-1 [表一!A1]: 通过；目标默认=<html><i>QA</i></html>，实际=<html><i>QA</i></html>

## 结构不变量

- 槽位数：原件 3，副本 3（未新增、未重排）
- 槽 2（QB）片段：<si><t>QB</t></si>
- B1/C1 指针：{"xl/worksheets/sheet1.xml:A1" => 1, "xl/worksheets/sheet2.xml:B1" => 0, "xl/worksheets/sheet3.xml:C1" => 1}

## 改动条目（CRC 比对）

- [Content_Types].xml: 字节不变
- _rels/.rels: 字节不变
- xl/workbook.xml: 字节不变
- xl/_rels/workbook.xml.rels: 字节不变
- xl/styles.xml: 字节不变
- xl/sharedStrings.xml: 已改
- xl/worksheets/sheet1.xml: 已改
- xl/worksheets/sheet2.xml: 字节不变
- xl/worksheets/sheet3.xml: 字节不变

## 冲突结论

- 枚举候选 6 个，全可行方案：无
- 冲突格：表三!C1；挡单：R3-C1-plain-only
- 该格实际共享项（槽 1）：F_ITALIC_QA，默认 Roo 读法=<html><i>QA</i></html>，旧回条只接受不带标记的 QA