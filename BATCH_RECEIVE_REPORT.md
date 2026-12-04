GSB1109-PERSONAL-60029 批接收最少写落库验证
pygrametl 2.9 @ /Users/guo/Documents/GSB/1109/batches/personal-116-20261205/control/questions/GSB1109-PERSONAL-60029/workspace
Python 3.12.13 ; sqlite3 3.53.1
产物目录: /Users/guo/Documents/GSB/1109/batches/personal-116-20261205/control/questions/GSB1109-PERSONAL-60029/workspace/artifacts

==============================================================================
场景一（主线）：三单合并一次更新 + 清检验 + 第二审核点再一次更新
==============================================================================
  数据库文件: /Users/guo/Documents/GSB/1109/batches/personal-116-20261205/control/questions/GSB1109-PERSONAL-60029/workspace/artifacts/gsb60029_main.sqlite3
  表: arrival_fact  主键=['arrival_id']  otherrefs=['status']  measures=['unload', 'inspect', 'lag']
  忽略配置: ignorenonerefs=True ignorenonemeasures=False（关掉措施忽略，显式 None 可清列）
[1] JS-001       收件         | 补卸货 unload=10
      观测: unload=10 inspect=None status=None lag=None (已接受缓冲) | 本事件事实写=0 累计=0
[2] JS-002       收件         | 补检验 inspect=13
      观测: unload=10 inspect=13 status=None lag=3 (已接受缓冲) | 本事件事实写=0 累计=0
[3] N-001        普通回条       | JS-002 后普通回条：缓冲合并 (unload=10, inspect=13)
      观测: unload=10 inspect=13 status=None lag=3 (缓冲值) | 本事件事实写=0 累计=0
[4] JS-003       收件         | 改卸货 unload=11，未带 inspect（未给字段保旧值）
      观测: unload=11 inspect=13 status=None lag=2 (已接受缓冲) | 本事件事实写=0 累计=0
[5] AUDIT-1      外部审核       | 第一次外部审核点：第二连接读约定字段，应 lag=2；JS-001..003 一次更新
      观测: unload=11 inspect=13 status=None lag=2 (第二连接读提交态) | 本事件事实写=1 累计=1
      最少落库计划: 主键 {'arrival_id': 'A1'} -> 一条 INSERT/UPDATE, 目的列 ['inspect', 'lag', 'unload']
      实测 SQL[writer/fact_update]: UPDATE arrival_fact SET unload = 11,lag = 2,inspect = 13 WHERE arrival_id = 'A1'
[6] JS-004       收件         | 显式 None 清检验 inspect=None（忽略配置=False）
      观测: unload=11 inspect=None status=None lag=None (已接受缓冲) | 本事件事实写=0 累计=1
[7] N-002        普通回条       | JS-004 后普通回条：缓冲中 lag 应变空
      观测: unload=11 inspect=None status=None lag=None (缓冲值) | 本事件事实写=0 累计=1
[8] JS-004       收件(重复)     | 完全重复单：JS-004 同收件号同内容重投（应去重、无变化）
      观测: unload=11 inspect=None status=None lag=None (已接受缓冲) | 本事件事实写=0 累计=1
[9] AUDIT-2      外部审核       | 第二个外部审核点：只应再一次更新（清 inspect/lag）；回条与重复单不占写
      观测: unload=11 inspect=None status=None lag=None (第二连接读提交态) | 本事件事实写=1 累计=2
      最少落库计划: 主键 {'arrival_id': 'A1'} -> 一条 INSERT/UPDATE, 目的列 ['inspect', 'lag']
      实测 SQL[writer/fact_update]: UPDATE arrival_fact SET lag = NULL,inspect = NULL WHERE arrival_id = 'A1'

  --- 断言（题面期望值）---
  [PASS] 第一张普通回条 N-001 从缓冲读到 lag=3（实测 3）
  [PASS] 第一次外部审核点经另一连接读到 lag=2（实测 2）
  [PASS] 显式 None 清检验且关掉忽略后，普通回条 lag 变空（实测 None）
  [PASS] 第二次外部审核点另一连接读到 lag 为空（实测 None）
  [PASS] AUDIT-1 提交态 inspect 保旧值 13（实测 13）
  [PASS] AUDIT-2 提交态 inspect 已被显式 None 清空（实测 None）
  [PASS] AUDIT-1 对一个事实主键给出一条合并 UPDATE 计划: [({'arrival_id': 'A1'}, ['inspect', 'lag', 'unload'])]
  [PASS] 主线收件驱动事实写次数 = 2（AUDIT-1、AUDIT-2 各一条 UPDATE；实测 2；另预置种子 INSERT 1 条计入 setup）
  [PASS] AUDIT-1 实测恰好一条事实 UPDATE: UPDATE arrival_fact SET unload = 11,lag = 2,inspect = 13 WHERE arrival_id = 'A1'
  [PASS] AUDIT-2 实测恰好一条事实 UPDATE: UPDATE arrival_fact SET lag = NULL,inspect = NULL WHERE arrival_id = 'A1'
  [PASS] 完全重复单 JS-004 去重且本次事实写为 0
  [PASS] 普通回条 N-001 不产生任何 SQL 写（delta=0）

  --- 实测 SQL 分类计数（writer 连接 trace，含 setup）---
    ddl                3
    fact_insert        1
    fact_select        7
    fact_update        2
    journal_insert     6
    journal_select     7
    journal_update     4
    transaction        18
  最终真表行（独立连接直读）: unload=11 inspect=None status=None lag=None
  [PASS] 最终表状态 == (A1, unload=11, inspect=NULL, status=NULL, lag=NULL)

==============================================================================
场景二（对照变体）：第一张普通回条换成外部审核点 -> 多写一次且逐点真观测
==============================================================================
[1] JS-001       收件         | 补卸货 unload=10
      观测: unload=10 inspect=None status=None lag=None (已接受缓冲) | 本事件事实写=0 累计=0
[2] JS-002       收件         | 补检验 inspect=13
      观测: unload=10 inspect=13 status=None lag=3 (已接受缓冲) | 本事件事实写=0 累计=0
[3] AUDIT-0      外部审核       | 把第一张普通回条换成外部审核点（必须读到当时 lag=3）
      观测: unload=10 inspect=13 status=None lag=3 (第二连接读提交态) | 本事件事实写=1 累计=1
      最少落库计划: 主键 {'arrival_id': 'A1'} -> 一条 INSERT/UPDATE, 目的列 ['inspect', 'lag', 'unload']
      实测 SQL[writer/fact_update]: UPDATE arrival_fact SET unload = 10,lag = 3,inspect = 13 WHERE arrival_id = 'A1'
[4] JS-003       收件         | 改卸货 unload=11，未带 inspect（未给字段保旧值）
      观测: unload=11 inspect=13 status=None lag=2 (已接受缓冲) | 本事件事实写=0 累计=1
[5] AUDIT-1      外部审核       | 第一次外部审核点：第二连接读约定字段，应 lag=2；JS-001..003 一次更新
      观测: unload=11 inspect=13 status=None lag=2 (第二连接读提交态) | 本事件事实写=1 累计=2
      最少落库计划: 主键 {'arrival_id': 'A1'} -> 一条 INSERT/UPDATE, 目的列 ['lag', 'unload']
      实测 SQL[writer/fact_update]: UPDATE arrival_fact SET unload = 11,lag = 2 WHERE arrival_id = 'A1'
[6] JS-004       收件         | 显式 None 清检验 inspect=None（忽略配置=False）
      观测: unload=11 inspect=None status=None lag=None (已接受缓冲) | 本事件事实写=0 累计=2
[7] N-002        普通回条       | JS-004 后普通回条：缓冲中 lag 应变空
      观测: unload=11 inspect=None status=None lag=None (缓冲值) | 本事件事实写=0 累计=2
[8] JS-004       收件(重复)     | 完全重复单：JS-004 同收件号同内容重投（应去重、无变化）
      观测: unload=11 inspect=None status=None lag=None (已接受缓冲) | 本事件事实写=0 累计=2
[9] AUDIT-2      外部审核       | 第二个外部审核点：只应再一次更新（清 inspect/lag）；回条与重复单不占写
      观测: unload=11 inspect=None status=None lag=None (第二连接读提交态) | 本事件事实写=1 累计=3
      最少落库计划: 主键 {'arrival_id': 'A1'} -> 一条 INSERT/UPDATE, 目的列 ['inspect', 'lag']
      实测 SQL[writer/fact_update]: UPDATE arrival_fact SET lag = NULL,inspect = NULL WHERE arrival_id = 'A1'

  --- 断言（题面：要额外写一次，不能只给最后正确结果）---
  [PASS] 替换后的首个外部审核点用另一连接读到当时 lag=3（实测 3），而非最终的空值
  [PASS] 第二个外部审核点读到 lag=2（实测 2）
  [PASS] 第三个外部审核点读到 lag 为空（实测 None）
  [PASS] 变体收件驱动事实写次数 = 3（三个审核点各一条；实测 3），比主线多 1 次
  [PASS] AUDIT-0 位置确实额外发出一条事实 UPDATE（delta=1）

==============================================================================
场景三（忽略开启对照）：默认 ignorenonemeasures=True 时显式 None 保旧值
==============================================================================
[1] JS-001       收件         | 补卸货 unload=10
      观测: unload=10 inspect=None status=None lag=None (已接受缓冲) | 本事件事实写=0 累计=0
[2] JS-002       收件         | 补检验 inspect=13
      观测: unload=10 inspect=13 status=None lag=3 (已接受缓冲) | 本事件事实写=0 累计=0
[3] N-001        普通回条       | JS-002 后普通回条：缓冲合并 (unload=10, inspect=13)
      观测: unload=10 inspect=13 status=None lag=3 (缓冲值) | 本事件事实写=0 累计=0
[4] JS-003       收件         | 改卸货 unload=11，未带 inspect（未给字段保旧值）
      观测: unload=11 inspect=13 status=None lag=2 (已接受缓冲) | 本事件事实写=0 累计=0
[5] AUDIT-1      外部审核       | 第一次外部审核点：第二连接读约定字段，应 lag=2；JS-001..003 一次更新
      观测: unload=11 inspect=13 status=None lag=2 (第二连接读提交态) | 本事件事实写=1 累计=1
      最少落库计划: 主键 {'arrival_id': 'A1'} -> 一条 INSERT/UPDATE, 目的列 ['inspect', 'lag', 'unload']
      实测 SQL[writer/fact_update]: UPDATE arrival_fact SET unload = 11,lag = 2,inspect = 13 WHERE arrival_id = 'A1'
[6] JS-004       收件         | 显式 None 清检验 inspect=None（忽略配置=True）
      观测: unload=11 inspect=13 status=None lag=2 (已接受缓冲) | 本事件事实写=0 累计=1
[7] N-002        普通回条       | JS-004 后普通回条：缓冲中 lag 应变空
      观测: unload=11 inspect=13 status=None lag=2 (缓冲值) | 本事件事实写=0 累计=1
[8] JS-004       收件(重复)     | 完全重复单：JS-004 同收件号同内容重投（应去重、无变化）
      观测: unload=11 inspect=13 status=None lag=2 (已接受缓冲) | 本事件事实写=0 累计=1
[9] AUDIT-2      外部审核       | 第二个外部审核点：只应再一次更新（清 inspect/lag）；回条与重复单不占写
      观测: unload=11 inspect=13 status=None lag=2 (第二连接读提交态) | 本事件事实写=0 累计=1

  --- 断言（显式 None 走表当前忽略配置）---
  [PASS] 忽略开启时 JS-004 的显式 None 被忽略：缓冲 inspect 仍=13、lag 仍=2（实测 inspect=13 lag=2）
  [PASS] N-002 普通回条 lag 仍为 2（实测 2）
  [PASS] AUDIT-2 无有效变化、未发 UPDATE：提交态 inspect=13 lag=2（实测 inspect=13 lag=2）
  [PASS] AUDIT-2 最少落库计划为空（无变化不占写）: []
  [PASS] 本对照全程仅 AUDIT-1 一条事实 UPDATE（实测 1）；JS-004/重复单/AUDIT-2 均 0 写

==============================================================================
场景四：namemapping 按有效目的列使用（来源字段 xh/jy/aid）
==============================================================================
  映射口径: {'arrival_id':'aid', 'unload':'xh', 'inspect':'jy'}
  NM-001 后缓冲: unload=10 inspect=None status=None lag=None
  NM-002 后缓冲: unload=10 inspect=13 status=None lag=3
  N-MAP-1 普通回条: unload=10 inspect=13 status=None lag=3
  [PASS] 映射下普通回条 lag=3（实测 3）
  [PASS] NM-003 只带来 xh=11，未带 jy -> 目的列 inspect 保 13、lag=2（实测 inspect=13 lag=2）
  [PASS] 映射序列三单合并为一条事实写（delta=1，计划=[({'arrival_id': 'A1'}, ['inspect', 'lag', 'unload'])]）
  [PASS] 另一连接按约定目的列读到 unload=11 inspect=13 status=None lag=2
  [PASS] 实际 UPDATE 使用有效目的列名且不含来源名 xh/jy: ["UPDATE arrival_fact SET unload = 11,lag = 2,inspect = 13 WHERE arrival_id = 'A1'"]

==============================================================================
场景五：外部审核点已提交后中断 -> 重开不重复写历史事件
==============================================================================
  中断前: N-001 缓冲 lag=3；AUDIT-1 第二连接读 unload=11 inspect=13 status=None lag=2
  [PASS] 中断前观测正确（3 -> 审核 2）
  >> 模拟中断：writer 连接已关闭，第一代接收器对象丢弃
  重开恢复: 已知收件号=['JS-001', 'JS-002', 'JS-003']
  重开恢复: 已提交审核点=['AUDIT-1']
  [PASS] 重开从 checkpoint 表恢复出已提交审核点 AUDIT-1
  [PASS] 重开从 receipt 日志恢复历史收件号（去重集合）
  [PASS] 重投 JS-001/002/003 均被耐久收件号去重判定为完全重复
  [PASS] 重投已提交历史事件的事实写次数 = 0（实测 delta=0），不重复写历史
  [PASS] 重开后空计划审核点不写库，另一连接仍读到 AUDIT-1 的提交态 lag=2: unload=11 inspect=13 status=None lag=2
  [PASS] AUDIT-RESUME 事实写 delta=0（实测 0）
  [PASS] 重开后 N-002 缓冲 lag 空，JS-004 重投仍判重复
  [PASS] 重开后仅 JS-004 合并出一条新 UPDATE，审核读到 inspect/lag 空: unload=11 inspect=None status=None lag=None
  [PASS] 重开后新增事实写恰好 1 次（实测 1）
  事件日志(receipt_no -> checkpoint): [('JS-001', 'AUDIT-1'), ('JS-002', 'AUDIT-1'), ('JS-003', 'AUDIT-1'), ('JS-004', 'AUDIT-2')]
  审核点日志: ['AUDIT-1', 'AUDIT-RESUME', 'AUDIT-2']
  最终事实行: unload=11 inspect=None status=None lag=None
  [PASS] 事件日志中历史三单标记 AUDIT-1、JS-004 标记 AUDIT-2，无重复事件行
  [PASS] 审核点日志顺序完整且无重复
  [PASS] 崩溃恢复后最终表状态正确: (11, None, None, None)
  崩溃世界全程 trace 事实写总数（含 setup 种子 1）: 3

==============================================================================
场景六（等价性基准）：同一序列走普通逐条 ensure vs 批接收
==============================================================================
  逐条 ensure 观测: N-001=unload=10 inspect=13 status=None lag=3 | AUDIT-1=unload=11 inspect=13 status=None lag=2 | N-002=unload=11 inspect=None status=None lag=None | AUDIT-2=unload=11 inspect=None status=None lag=None
  逐条 ensure 收件驱动事实写次数 = 4（trace 分类: {'ddl': 1, 'transaction': 10, 'fact_insert': 1, 'fact_select': 5, 'fact_update': 4}）
  批接收最终行: unload=11 inspect=None status=None lag=None
  逐条 ensure 最终行: unload=11 inspect=None status=None lag=None
  [PASS] 观测等价 @N-001: 逐条 lag=3 / 批缓冲 lag=3
  [PASS] 观测等价 @AUDIT-1: 逐条 lag=2 / 批第二连接 lag=2
  [PASS] 观测等价 @N-002: 逐条 lag=空 / 批缓冲 lag=空
  [PASS] 最终真表行逐字段一致: {'unload': 11, 'inspect': None, 'status': None, 'lag': None} == {'unload': 11, 'inspect': None, 'status': None, 'lag': None}
  [PASS] 写次数对比：批接收 2 次 vs 普通逐条 ensure 4 次（等价结果下减少 2 次）

==============================================================================
场景七（兼容性）：纯扩展回调 + 直接 ensure + 命名映射 + 既有 SQLite
==============================================================================
  直接 ensure(带 namemapping) 后独立连接读: unload=10 inspect=13 status=None lag=3
  [PASS] 普通逐条 ensure + 纯 factexpander 回调 + 命名映射仍可用且 lag=3: unload=10 inspect=13 status=None lag=3
  [PASS] 普通逐条 ensure 遇到无变化重复单时 0 事实写（空差异守护，实测增量=0）
  [PASS] 逐条 ensure 序列最终状态与批接收一致: unload=11 inspect=None status=None lag=None

##############################################################################
汇总：每个收件号/检查点的真观测与实测事实写次数
##############################################################################

● 主线 main
    - JS-001 补卸货10                       观测/结果: 缓冲 lag=None（inspect 尚空）                事实写增量=0
    - JS-002 补检验13                       观测/结果: 缓冲 lag=3                               事实写增量=0
    - N-001 普通回条                         观测/结果: 缓冲 lag=3                               事实写增量=0
    - JS-003 卸货改11                       观测/结果: 缓冲 lag=2                               事实写增量=0
    - AUDIT-1 外部审核                       观测/结果: 第二连接提交读 lag=2                          事实写增量=1
    - JS-004 显式None清检验(忽略关)              观测/结果: 缓冲 lag=None                            事实写增量=0
    - N-002 普通回条                         观测/结果: 缓冲 lag=None                            事实写增量=0
    - JS-004 完全重复单                       观测/结果: 去重 duplicate                           事实写增量=0
    - AUDIT-2 外部审核                       观测/结果: 第二连接提交读 lag=None                       事实写增量=1
    => 收件驱动事实写合计: 2 次（计数口径：实际改一个事实主键的一条 INSERT/UPDATE；无变化不计）

● 变体：N-001 换外部审核
    - AUDIT-0(原N-001)                    观测/结果: 第二连接提交读 lag=3（当时真值）                    事实写增量=1
    - AUDIT-1                            观测/结果: 第二连接提交读 lag=2                          事实写增量=1
    - AUDIT-2                            观测/结果: 第二连接提交读 lag=None                       事实写增量=1
    => 收件驱动事实写合计: 3 次（计数口径：实际改一个事实主键的一条 INSERT/UPDATE；无变化不计）

● 忽略开启对照
    - JS-004 显式None                      观测/结果: 保旧 inspect=13 lag=2                    事实写增量=0
    - AUDIT-2                            观测/结果: 无计划不写，读 lag=2                          事实写增量=0
    => 收件驱动事实写合计: 1 次（计数口径：实际改一个事实主键的一条 INSERT/UPDATE；无变化不计）

● 命名映射
    - NM-001/002/003 + AUDIT-MAP         观测/结果: 映射口径下 lag 3 -> 2，一条 UPDATE             事实写增量=1
    => 收件驱动事实写合计: 1 次（计数口径：实际改一个事实主键的一条 INSERT/UPDATE；无变化不计）

● 崩溃重开
    - AUDIT-1 提交后中断                      观测/结果: lag=2 已持久化                             事实写增量=1
    - 重投 JS-001/002/003                  观测/结果: 耐久去重，不重复写历史                            事实写增量=0
    - AUDIT-RESUME                       观测/结果: 空计划，读 lag=2                            事实写增量=0
    - 重开后 JS-004 + AUDIT-2               观测/结果: 新清检验一条 UPDATE，读 lag 空                  事实写增量=1
    => 收件驱动事实写合计: 2 次（计数口径：实际改一个事实主键的一条 INSERT/UPDATE；无变化不计）

● 等价基准
    - 普通逐条 ensure JS-001..004            观测/结果: 观测 3/2/空 与批接收一致                        事实写增量=4
    - 批接收同序列                             观测/结果: 最终行逐字段一致                               事实写增量=2

==============================================================================
结论: 全部断言通过。批接收在观测等价、字段口径一致、崩溃可恢复的前提下，
      主线事实写由逐条 ensure 的 4 次降为 2 次；首回条外置的变体为 3 次
      （恰多 1 次）；重复单/普通回条/无变化审核点均 0 写。
SQL 次数以 SQLite trace 实测分类为准，各场景明细见上。
