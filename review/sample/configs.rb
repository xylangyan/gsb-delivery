# frozen_string_literal: true

# 题面小样中有限个“经过核准的 SmarterCSV 读入配置”。
# 共同约定：
#   - remove_empty_values: false  → 统一保留空值键（空栏对应的键不被默认逻辑删除）
#   - convert_values_to_numeric: { only: [:金额] } → 仅金额列自动转数值；
#     货号列不转换，"001" 始终是文本 String。
# 三个候选只在“零值如何处理”和“NA 是否判 nil”上不同。
common = {
  verbose: :quiet,
  remove_empty_values: false,
  convert_values_to_numeric: { only: [:金额] }
}

[
  {
    id: 'A',
    label: '去掉零（remove_zero_values: true）且把 NA 判为 nil（nil_values_matching，键保留）',
    options: common.merge(
      remove_zero_values: true,
      nil_values_matching: /\ANA\z/
    )
  },
  {
    id: 'B',
    label: '不去零（remove_zero_values: false），把 0 与 NA 都判为 nil（键保留）',
    options: common.merge(
      remove_zero_values: false,
      nil_values_matching: /\A(?:0|NA)\z/
    )
  },
  {
    id: 'C',
    label: '去掉零（remove_zero_values: true），不把 NA 判为 nil（NA 留字符串）',
    options: common.merge(
      remove_zero_values: true
    )
  }
]
