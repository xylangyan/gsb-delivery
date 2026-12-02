# 可续传三件 ZIP 导出样例（GSB1109-PERSONAL-43925）

这个目录演示：合作方的三份原件如何用 ZipKit 边读边追加到同一个归档对象，
导出作业退出后，新作业如何在**不重写、不截短前缀**的前提下接着封包。

## 运行

任务自带的 bundle（含 `minitest` 与 `rubyzip`）：

```sh
BUNDLE_GEMFILE=.gsb/Gemfile bundle exec ruby examples/resumable_zip_export/run_sample.rb
```

脚本退出码为 0 表示全部检查通过；过程中每个 `[PASS]` 都是一条可核对的不变量。
产物写入 `tmp/resumable_sample/`（该目录被 `.gitignore` 忽略）：

- `source_manifest.json` —— 来源单：每件的对象版本 `version` 与整件 `sha256` 摘要；
- `memory/job-ledger.json` —— 作业账，记录三次 run 的追加请求、尝试、孤儿区间、目录状态与迟到回调；
- `memory/partner-bundle.zip` / `GSB1109-PERSONAL-43925-partners.zip` —— 常规偏移三件归档；
- `offset/offset-partner-bundle.zip` —— 偏移替身复跑产物（稀疏文件，表观 4 GiB，实际约 28 KiB 块）；
- `direct-streamer.zip` —— 原有 `ZipKit::Streamer.open { ... }` 直接写完关闭的兼容性产物。

## 场景编排（三件）

| 件 | 旧作业（run-0001） | 新作业（run-0002/0003） |
| --- | --- | --- |
| `alpha` | 本地头 + 正文 + 数据描述符完整，已记账 | 直接跳过，不重写 |
| `beta` | 第一次抓取只写出本地头和 1 个载荷块，来源中断；半写字节留在对象中 | 证据判定不完整 → 登记孤儿区间 → 用原归档路径重新抓取并在末尾重写；中央目录只收重取成功的那份 |
| `gamma` | 正文与数据描述符全部落地，但描述符追加的成功回执在记账前丢失 | 凭所持追加请求查询落地位置，读回范围核对请求哈希、ZIP 结构、CRC32 与来源单整件 SHA-256；通过则沿用原字节（不双写、不重新下载） |

随后中央目录（CD 头 + ZIP64/EOCD 作为**一次**条件追加）的成功回执也被注入丢失；
第三次重开通过请求 id 调和：归档大小与目录字节不变，不产生第二次追加。
旧作业迟到的同路径失败回调携带旧 run id，被纪元栅栏记为 `stale_callback` 并忽略。

## 存储与恢复协议

库代码在 `lib/zip_kit/resumable/`：

- `storage.rb` —— `MemoryObjectStorage`：连续对象替身。`append(request_id:, expected_end:, bytes:)`
  做“在指定末尾条件追加”（末尾不符抛 `StorageConflict`），请求 id 幂等；
  `query_request(id)` 返回 `landed/failed/...` 与实际 `offset/end_offset`；
  支持注入“落地后丢回执”。
- `sparse_object_storage.rb` —— `SparseOffsetStorage`：可模拟真实偏移空间的稀疏替身，
  偏移策略可把某个条目的本地头放到 `0x1_0000_0000 + …`（越过 32 位），
  可 `materialize_to(path)` 成稀疏文件供标准 ZIP 读取器验证。
- `ledger.rb` —— `JobLedger`：原子落盘的作业账；追加意图**先记账再追加**（WAL），
  重开时按请求 id 与存储对账；`run_id`/`epoch` 用于回调栅栏。
- `entry_evidence.rb` —— `EntryProbe` + `EvidenceGate`：只认完整证据链。
  长度恰好相等但缺少数据描述符、CRC/摘要不符或请求未落地时，返回
  `missing_evidence` 清单，绝不收件。
- `inspector.rb` —— `ArchiveInspector`：直接从存储读 EOCD/ZIP64/中央目录，
  报告每个有效条目的实际本地头偏移。
- `exporter.rb` —— `ResumableExporter`：`run!`/`resume!` 统一驱动恢复、补写、
  目录收尾与发布；`deliver_callback!` 做路径/run  fencing；`recipient.rb`
  的 `DeliveryGate` 在完成前只暴露 `preparing`，下载抛 `NotReady`。

## 验收测试

`test/zip_kit/resumable_acceptance_test.rb` 把上述全部不变量写成 minitest，
并额外覆盖长度巧合伪候选、导出器级拒绝重写、存储 CAS/幂等、以及原有 Streamer 直写路径：

```sh
BUNDLE_GEMFILE=.gsb/Gemfile bundle exec ruby test/zip_kit/resumable_acceptance_test.rb
```

测试用 rubyzip（另一个 ZIP 实现）按中央目录读取产物，并用系统 `unzip -t` 可独立复核。
偏移复跑中 gamma 本地头位于 `0x100002000`，中央目录与 EOCD 自动切换 ZIP64，
rubyzip 读出的 64 位偏移与账本、检查器三方一致。
