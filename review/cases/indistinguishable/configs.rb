# frozen_string_literal: true

# 不可区分对演示案件：原件第一行金额是空栏（空字符串 token）。
# P 用 SmarterCSV 默认 remove_empty_values: true → 空值键被删除（absent）。
# Q 保留空值键，并用 nil_values_matching 把空串判为 nil → 键存在、值为 NilClass。
# 现存票联与全部可补查票都只有 paper 粒度：absent 与 nil 的纸面投影都是“空栏”，
# 因此即使买齐所有票，P 与 Q 仍无法分开，必须在报告中列出这一对。
common = {
  verbose: :quiet,
  convert_values_to_numeric: { only: [:金额] }
}

[
  {
    id: 'P',
    label: '默认删除空值键：第一行金额键不出现（absent）',
    options: common.merge(remove_empty_values: true)
  },
  {
    id: 'Q',
    label: '保留空值键且空串判 nil：第一行金额为 NilClass（键存在）',
    options: common.merge(
      remove_empty_values: false,
      nil_values_matching: /\A\z/
    )
  }
]
