# 采集卷签审写回（acquisition）

老仪表采集卷在 Kaitai 里同一字节有两种读法：表头视图按 `u1` 读整字节，
校准视图按两个大端 4 位字段读。本包把多张签审单（`Submission`）合并回同一份
原卷，只让**被批准的位**生效，重新产出可被提交版 Kaitai 运行时原读法解析的
完整卷。

## 边界（本期范围）

- 定长子流：子流长度在 `declare_substream()` 登记，交回字节数必须一致。
- 本机内存卷：原卷是 `bytes`，读写都在 `BytesIO` 支撑的 `KaitaiStream` 上。
- 签审单显式给出可写位（`Approval` 的位区间）与子流内位置。

## 关键规则

- 每张单交回**整个子流的完整字节**，写回走运行时既有的
  `KaitaiStream.WriteBackHandler` → 根流 `write_bytes()` 路径。
- payload 里未批准的位只是原档背景，`commit()` 只把批准位叠到不可变原卷上。
- 批准位即使与原卷同值，也是一条有效签审，照常入账。
- 入账键是“真实父卷字节 + 位区间”。同位置同值可同收，并保留每份来源。
- 同位置不同值产生两条互相冲突的原签审：原卷仍可按原值解析，整组必须
  `resolve_conflict()` 改票后才能提交。
- 越过声明子流边界的写回记录不会落盘，经
  `review_write_back_record()` 交出待核父卷位置、越界位置和预览状态。
- 嵌套子流通过 `SubIO` 视图链复做；写回时处理器定位到解析出的绝对父卷字节，
  因此冲突与预览都指向真实父卷位置。

## 模块

- `model.py`：`BitRange` / `Approval` / `Submission` / `WriteBackRecord` 与状态常量。
- `parsers.py`：按 ksc 生成代码风格手写的解析器（离线环境无 ksc）：
  `GaugeRoll`（表头视图）、`NibblePair`（校准视图）、`FixedSubstreamView`
  （`SubIO` 定长窗口，注册为子流）。
- `volume.py`：`AcquisitionVolume`，登记子流、接单、写回、入账、冲突改票、
  边界待核、提交与重开解析。
- `gauge_roll.ksy`：与手写解析器对应的 Kaitai 规格，供有 ksc 的环境编译核验。

## 核验

```sh
.venv/bin/python -m unittest discover -s tests -v
.venv/bin/python examples/walkthrough.py
```

成品字节用提交版 `kaitaistruct` 的原读法核验：`AcquisitionVolume.reparse()`
与 `open_substream_view()` 都基于仓库内 `kaitaistruct.py` 的
`KaitaiStream`/`SubIO` 重新解析，表头视图读 `u1`，校准视图读 `b4+b4`。

题面三字节场景（原卷 `AA CC F0`）在任意到达顺序下提交结果均为
`AA A5 F0`：第一子流签中间字节高四位为 `A`，第二子流签低四位为 `5`。
