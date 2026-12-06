# 配置审阅器(Config Reviewer)

基于本仓库 Psych 的 YAML 配置来源报告与局部更正工具。

## 能力

- **来源报告**:对每份顶层映射(默认表/消费映射)说明每个最终键是
  本地声明、哪条 merge 引用带来,还是多层锚中哪一次原声明被采用;
  已被遮蔽的同名键同样带源行。
- **双口验证**:同一份配置用默认整数模式与 `strict_integer: true` 各验一次。
  若两个字面(如 `1000` 与 `1,000`)在一口同键、另一口独立,
  报告按实际读法分别指出胜出的原声明。
- **局部更正**:操作员签单只授权一个消费范围;允许在其中重写别名
  (`rewrite_alias`)或加入局部覆写(`set`)。原锚、注释与邻接消费范围保留。
  原表与另一份消费映射必须保持通过各自的旧签值(`signature`)。
- **联合可满足性**:若一个命令只能在一口达成目标、在另一口会额外改变未签值,
  报告指出不可联合满足的键及遮蔽链。
- **语法辨析**:带 `!!str` 标签的 `"<<"` 是普通字符串键,与真合并键显示相同、
  语法不同义,报告会显式区分(注意:加引号的 `'<<'` 在 Psych 中仍是合并键)。
- **真实对拍**:解析器语义镜像 `Psych::Visitors::ToRuby#revive_hash`
  (含"合并键在本地键之后会覆盖它"等实际行为),每步都与真实
  `Psych.safe_load(aliases: true, strict_integer: …)` 对拍;出件同样用两种读取验证。

## 支持范围

无循环、普通内置标量(字符串/整数/浮点/布尔/nil)、映射、列表,
以及 `!!str` 等内置显式标签;别名按现有 safe_load 规则启用(`aliases: true`)。
检测到循环别名会抛出 `ConfigReviewer::CycleError`。

## 用法

```console
$ ruby config_reviewer/bin/review config_reviewer/sample/config.yml
$ ruby config_reviewer/bin/review config_reviewer/sample/config.yml \
    --signoff config_reviewer/sample/signoff_timeout.yml \
    --out config_reviewer/out/config_timeout.yml
```

## 签单格式

```yaml
signoff: 标题
target: consumer_one        # 授权的消费范围(顶层键)
signature:                  # 旧签值:这些范围在两口都必须保持不变(子集匹配)
  base_table: {timeout: 30}
  consumer_two: {timeout: 60}
expect:                     # 签署目标:target 的有效值变更(两口同验)
  timeout: 45
changes:                    # 授权操作
  - op: set                 # 局部覆写:有同名字面则就地改写,否则在范围末尾插入
    key: "timeout"
    value: 45
  - op: rewrite_alias       # 重写别名:范围内的 *from 改为 *to
    from: base
    to: derived
```

## 样例

- `sample/config.yml`:基础锚 `&base`、覆盖一个局部键的派生锚 `&derived`、
  两个以不同顺序合并两锚的消费映射;`consumer_one` 含裸键 `1000` 与分组写法
  `1,000`(默认口同键、strict_integer 口独立),以及 `!!str <<` 字符串键。
- `sample/signoff_timeout.yml`:只改 `consumer_one` 的 `timeout` —— 两口联合满足。
- `sample/signoff_thousand.yml`:就地改写裸键 `1000` —— 只能在 strict_integer 口
  达成目标;默认口中 `1,000` 字面仍遮蔽它,强行达成会额外改变 strict_integer 口的
  未签键 `"1,000"`,报告判为不可联合满足并给出遮蔽链。
- `sample/signoff_alias.yml`:重写 `consumer_two` 的合并别名 —— 两口联合满足。

## 测试

```console
$ BUNDLE_GEMFILE=.gsb/Gemfile bundle exec ruby -Ilib -Iconfig_reviewer/lib \
    config_reviewer/test/test_config_reviewer.rb
```
