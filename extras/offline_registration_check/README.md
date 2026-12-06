# 离线登记实装核对

供方切换 Ruby 采集规则时，用 Zeitwerk 以顺序登记几组根。新根优先，但可能
遮住旧模块里要保留的常量。本目录是给"离线登记"增加的一项实装核对：在
同一份配法里，对候选登记依次验证三个阶段，全部在可复跑的本地子进程里、
用无副作用的规则夹具执行。

## 运行

```sh
ruby extras/offline_registration_check/check.rb
```

夹具每次运行重新生成在临时目录里（`KEEP_FIXTURES=1` 可保留以便检查），
仓库文件不被改动，可反复执行。

## 输入

`registration.rb` 固定了核对的输入：

- 可信本地规则目录与以顺序登记的根模块（`candidate/main` 新根优先，
  `candidate/spare` 旧根在后，见 `fixtures.rb`）。
- 允许一起采用的选项组及每组费用：`collapse_main_codecs`（2）、
  `ignore_misplaced_check`（1）、`supplementary_extra`（4，整组）、
  `supplementary_extra_legacy`（1，整组，陈旧副本诱饵）、
  `adopt_external_root`（0，把可信外部目录登记为候选根）。
- 已签的保留项：`Dock::Bin` 已签换（换版前 `bin-v1`、换版后 `bin-v2`，
  均须来自 `candidate/main/codecs/bin.rb`）；`Dock::Codecs::Check` 旧签
  保留（始终 `check-v1`，须来自补充根的同版本副本
  `candidate/extra/codecs/check.rb`）。
- 预先存在的显式命名空间签名：`Dock::Codecs` 必须有同一个外部所有者
  （`OWNER == "external-rules"`，来源 `rules/external/dock/codecs.rb`），
  且既有子规则 `EXTERNAL_RULE` 在换版后仍在。

## 阶段

`check.rb`（编排方）枚举全部选项组合，对每组配法在两个场景下用
`runner.rb`（子进程执行器）依次验证，前一阶段不过则短路：

1. `first`：首轮按实际常量序列取用（最终登记再用相反顺序复跑一次，
   证据必须一致）。查实际常量、源文件、固定版本标记；external 场景还查
   外部所有者。
2. `eager`：整组 eager_load。查加载不报错，且常量名集合与签署完全一致
   （不多不少）。
3. `reload`：一次受控文件换版（`swap/bin_v2.rb` 整体覆盖
   `candidate/main/codecs/bin.rb`）后的 unload/reload。查旧签的 Check 仍
   来自原版本、已签换的 Bin 出现在新版本；external 场景还查外部模块
   `Dock::Codecs` 不被卸载重建（object_id 保持、卸载归属不落入候选
   loader、既有子规则存活）。

两个场景：`external`（`Dock::Codecs` 由已启动的外部规则文件提供）与
`implicit`（由候选根隐式建立）。

## 输出

- 候选登记枚举表（每组配法的费用、可行性、首个问题）。
- 满足各阶段的最低费用登记。
- 实际遮蔽清单（来自 loader 实际记录的 `shadowed_files`，而非静态推断）。
- 只看首轮常量源会漏掉的配法（首轮与 eager_load 全过、reload 才拒绝）。
- 与 live 规则当前配置的对比：若 live 也取得同样的名字，从实际来源和
  卸载归属解释候选能否替换它。
