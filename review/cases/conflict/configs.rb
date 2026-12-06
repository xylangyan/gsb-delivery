# frozen_string_literal: true

# 冲突演示案件：两条已知核查记录合起来与任何核准配置都不相容。
# 原件唯一数据行金额原文为 "0"，货号 "001" 不转数值。
common = {
  verbose: :quiet,
  remove_empty_values: false,
  convert_values_to_numeric: { only: [:金额] }
}

[
  {
    id: 'X',
    label: '去掉零：remove_zero_values → 金额键不出现（absent）',
    options: common.merge(remove_zero_values: true)
  },
  {
    id: 'Y',
    label: '把 0 判为 nil 且保留键：金额为 NilClass（键存在）',
    options: common.merge(nil_values_matching: /\A0\z/)
  }
]
