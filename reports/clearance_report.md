# 双清册借阅批准报告 (Two-manifest loan clearance report)

识别口径: 仅使用 pycountry 精确字段 get()，禁止 lookup() 宽松匹配。

## 运行: baseline

- 交付书数: 2 / 3; 宏语言替代: 1; 可行整批解: 6; 同成本见证数: 2
- 无效卡(精确字段不成立): ['C_BAD_ALPHA3_GER']
- 同成本见证(交付书 -> 批准卡):
  - G_YI->C_GER, M_JIA->C_ZHO_AUTHORIZED
  - G_JIA->C_GER, M_JIA->C_ZHO_AUTHORIZED
- 复核错误: 无

### 旧检索台 alpha_2 清册 (`old_retrieval_desk`)

| book | requester | 书记录 | scope | 卡解析记录 | 原数据属性 | 批准卡 | 宏替代 | 保留原语种 |
|---|---|---|---|---|---|---|---|---|
| G_YI | 乙 | deu (German) | I | deu | alpha_3=deu | C_GER (bibliographic=ger) | 否 | alpha_3=deu |
| M_JIA | 甲 | cmn (Mandarin Chinese) | I | zho | alpha_3=cmn | C_ZHO_AUTHORIZED (alpha_2=zh) | 是 | alpha_3=cmn |

### 数字仓 alpha_3/bibliographic 清册 (`digital_warehouse`)

| book | requester | 书记录 | scope | 卡解析记录 | 原数据属性 | 批准卡 | 宏替代 | 保留原语种 |
|---|---|---|---|---|---|---|---|---|
| G_YI | 乙 | deu (German) | I | deu | alpha_3=deu | C_GER (bibliographic=ger) | 否 | alpha_3=deu |
| M_JIA | 甲 | cmn (Mandarin Chinese) | I | zho | alpha_3=cmn | C_ZHO_AUTHORIZED (alpha_2=zh) | 是 | alpha_3=cmn |

### 不能交付的书

- G_JIA: 候选卡 ['C_GER']; 原因 C_GER: quota of 1 exhausted in the optimal allocation; used by ['G_YI']; C_ZHO_AUTHORIZED: macrolanguage substitution not authorized for deu; C_ZHO_GENERIC: macrolanguage substitution not authorized for deu; C_CMN_DIRECT: macrolanguage substitution not authorized for deu; C_BAD_ALPHA3_GER: exact field validation failed

### 卡快照

- `C_GER`: {'card_field': 'bibliographic', 'card_value': 'ger', 'quota': 1, 'macro_allowed': False, 'eligible_requesters': ['乙', '甲'], 'resolved_alpha_3': 'deu', 'origin': 'catalog_original'}
- `C_ZHO_AUTHORIZED`: {'card_field': 'alpha_2', 'card_value': 'zh', 'quota': 1, 'macro_allowed': True, 'eligible_requesters': ['甲'], 'resolved_alpha_3': 'zho', 'origin': 'work_order'}
- `C_ZHO_GENERIC`: {'card_field': 'alpha_3', 'card_value': 'zho', 'quota': 1, 'macro_allowed': False, 'eligible_requesters': ['甲'], 'resolved_alpha_3': 'zho', 'origin': 'work_order'}
- `C_CMN_DIRECT`: {'card_field': 'alpha_3', 'card_value': 'cmn', 'quota': 1, 'macro_allowed': False, 'eligible_requesters': ['甲'], 'resolved_alpha_3': 'cmn', 'origin': 'work_order'}
- `C_BAD_ALPHA3_GER`: {'card_field': 'alpha_3', 'card_value': 'ger', 'quota': 1, 'macro_allowed': False, 'eligible_requesters': ['乙', '甲'], 'resolved_alpha_3': None, 'origin': 'work_order'}

## 运行: reissued

- 交付书数: 3 / 3; 宏语言替代: 1; 可行整批解: 14; 同成本见证数: 2
- 无效卡(精确字段不成立): ['C_BAD_ALPHA3_GER']
- 同成本见证(交付书 -> 批准卡):
  - G_JIA->C_GER_SUPPLEMENT, G_YI->C_GER, M_JIA->C_ZHO_AUTHORIZED
  - G_JIA->C_GER, G_YI->C_GER_SUPPLEMENT, M_JIA->C_ZHO_AUTHORIZED
- 复核错误: 无

### 旧检索台 alpha_2 清册 (`old_retrieval_desk`)

| book | requester | 书记录 | scope | 卡解析记录 | 原数据属性 | 批准卡 | 宏替代 | 保留原语种 |
|---|---|---|---|---|---|---|---|---|
| G_JIA | 甲 | deu (German) | I | deu | alpha_2=de | C_GER_SUPPLEMENT (bibliographic=ger) | 否 | alpha_2=de |
| G_YI | 乙 | deu (German) | I | deu | alpha_3=deu | C_GER (bibliographic=ger) | 否 | alpha_3=deu |
| M_JIA | 甲 | cmn (Mandarin Chinese) | I | zho | alpha_3=cmn | C_ZHO_AUTHORIZED (alpha_2=zh) | 是 | alpha_3=cmn |

### 数字仓 alpha_3/bibliographic 清册 (`digital_warehouse`)

| book | requester | 书记录 | scope | 卡解析记录 | 原数据属性 | 批准卡 | 宏替代 | 保留原语种 |
|---|---|---|---|---|---|---|---|---|
| G_JIA | 甲 | deu (German) | I | deu | alpha_2=de | C_GER_SUPPLEMENT (bibliographic=ger) | 否 | alpha_2=de |
| G_YI | 乙 | deu (German) | I | deu | alpha_3=deu | C_GER (bibliographic=ger) | 否 | alpha_3=deu |
| M_JIA | 甲 | cmn (Mandarin Chinese) | I | zho | alpha_3=cmn | C_ZHO_AUTHORIZED (alpha_2=zh) | 是 | alpha_3=cmn |

### 不能交付的书

- 无


### 卡快照

- `C_GER`: {'card_field': 'bibliographic', 'card_value': 'ger', 'quota': 1, 'macro_allowed': False, 'eligible_requesters': ['乙', '甲'], 'resolved_alpha_3': 'deu', 'origin': 'catalog_original'}
- `C_ZHO_AUTHORIZED`: {'card_field': 'alpha_2', 'card_value': 'zh', 'quota': 1, 'macro_allowed': True, 'eligible_requesters': ['甲'], 'resolved_alpha_3': 'zho', 'origin': 'work_order'}
- `C_ZHO_GENERIC`: {'card_field': 'alpha_3', 'card_value': 'zho', 'quota': 1, 'macro_allowed': False, 'eligible_requesters': ['甲'], 'resolved_alpha_3': 'zho', 'origin': 'work_order'}
- `C_CMN_DIRECT`: {'card_field': 'alpha_3', 'card_value': 'cmn', 'quota': 1, 'macro_allowed': False, 'eligible_requesters': ['甲'], 'resolved_alpha_3': 'cmn', 'origin': 'work_order'}
- `C_BAD_ALPHA3_GER`: {'card_field': 'alpha_3', 'card_value': 'ger', 'quota': 1, 'macro_allowed': False, 'eligible_requesters': ['乙', '甲'], 'resolved_alpha_3': None, 'origin': 'work_order'}
- `C_GER_SUPPLEMENT`: {'card_field': 'bibliographic', 'card_value': 'ger', 'quota': 1, 'macro_allowed': False, 'eligible_requesters': ['乙', '甲'], 'resolved_alpha_3': 'deu', 'origin': 'supplementary_issuance'}

## 运行: revoked

- 交付书数: 1 / 3; 宏语言替代: 0; 可行整批解: 3; 同成本见证数: 2
- 无效卡(精确字段不成立): ['C_BAD_ALPHA3_GER']
- 同成本见证(交付书 -> 批准卡):
  - G_YI->C_GER
  - G_JIA->C_GER
- 复核错误: 无

### 旧检索台 alpha_2 清册 (`old_retrieval_desk`)

| book | requester | 书记录 | scope | 卡解析记录 | 原数据属性 | 批准卡 | 宏替代 | 保留原语种 |
|---|---|---|---|---|---|---|---|---|
| G_YI | 乙 | deu (German) | I | deu | alpha_3=deu | C_GER (bibliographic=ger) | 否 | alpha_3=deu |

### 数字仓 alpha_3/bibliographic 清册 (`digital_warehouse`)

| book | requester | 书记录 | scope | 卡解析记录 | 原数据属性 | 批准卡 | 宏替代 | 保留原语种 |
|---|---|---|---|---|---|---|---|---|
| G_YI | 乙 | deu (German) | I | deu | alpha_3=deu | C_GER (bibliographic=ger) | 否 | alpha_3=deu |

### 不能交付的书

- G_JIA: 候选卡 ['C_GER']; 原因 C_GER: quota of 1 exhausted in the optimal allocation; used by ['G_YI']; C_ZHO_AUTHORIZED: macrolanguage substitution not authorized for deu; C_ZHO_GENERIC: macrolanguage substitution not authorized for deu; C_CMN_DIRECT: macrolanguage substitution not authorized for deu; C_BAD_ALPHA3_GER: exact field validation failed
- M_JIA: 候选卡 ['C_ZHO_AUTHORIZED']; 原因 C_ZHO_AUTHORIZED: lending quota is zero (revoked or exhausted); C_GER: macrolanguage substitution not authorized for cmn; C_ZHO_GENERIC: macrolanguage substitution not authorized for cmn; C_CMN_DIRECT: record lacks a field licensed by one desk; C_BAD_ALPHA3_GER: exact field validation failed

### 卡快照

- `C_GER`: {'card_field': 'bibliographic', 'card_value': 'ger', 'quota': 1, 'macro_allowed': False, 'eligible_requesters': ['乙', '甲'], 'resolved_alpha_3': 'deu', 'origin': 'catalog_original'}
- `C_ZHO_AUTHORIZED`: {'card_field': 'alpha_2', 'card_value': 'zh', 'quota': 0, 'macro_allowed': True, 'eligible_requesters': ['甲'], 'resolved_alpha_3': 'zho', 'origin': 'work_order'}
- `C_ZHO_GENERIC`: {'card_field': 'alpha_3', 'card_value': 'zho', 'quota': 1, 'macro_allowed': False, 'eligible_requesters': ['甲'], 'resolved_alpha_3': 'zho', 'origin': 'work_order'}
- `C_CMN_DIRECT`: {'card_field': 'alpha_3', 'card_value': 'cmn', 'quota': 1, 'macro_allowed': False, 'eligible_requesters': ['甲'], 'resolved_alpha_3': 'cmn', 'origin': 'work_order'}
- `C_BAD_ALPHA3_GER`: {'card_field': 'alpha_3', 'card_value': 'ger', 'quota': 1, 'macro_allowed': False, 'eligible_requesters': ['乙', '甲'], 'resolved_alpha_3': None, 'origin': 'work_order'}
