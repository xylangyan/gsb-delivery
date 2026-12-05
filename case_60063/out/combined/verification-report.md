# 核对报告 · GSB1109-PERSONAL-60063-short · `combined`

- 全部通过：**True**

- [x] 新卷与原生 pack 结果逐字节一致：15 字节，sha256 98a447d5ce0c9ae9…
- [x] 新卷原生 unpack 与计划值树一致：unpack 顶层 4 个元素
- [x] 分段计划链可重建同一新卷：链重建 15 字节 / 计划 15 字节
- [x] 新索引每项实位与原生 unpack_from 核对：IDX-G1-N1 n@1=b'ab'；IDX-G1-N2 n@4=b'b'；IDX-G1-TAG B@9=0xa5 end=10；IDX-TAIL-N n@10=b'z'；IDX-TAIL-TAG B@14=0x5a end=15
- [x] 更正前签单索引查询仍返回旧实际偏移：IDX-G1-N1 旧查询→1；IDX-G1-N2 旧查询→3；IDX-G1-TAG 旧查询→5；IDX-TAIL-N 旧查询→6；IDX-TAIL-TAG 旧查询→10
- [x] 原卷已核字段/真实长度复核：全部与已核资料一致
