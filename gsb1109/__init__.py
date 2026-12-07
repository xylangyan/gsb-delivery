# -*- coding: utf-8; -*-
"""GSB1109 夜班阶段码批更新：本机替身与历史重建工具包。

业务合同只依据本仓库内 ``crate.client.cursor.Cursor`` 的真实执行与
``rowcount`` 读法（见 ``src/crate/client/cursor.py``），不依赖远端 CrateDB。

模块划分：

- :mod:`gsb1109.contract` —— 条件更新（CAS）业务合同、内存阶段台账，
  以及驱动真实 ``Cursor`` 的假连接/假 Client（Crate 形状的响应）。
- :mod:`gsb1109.historian` —— 证据模型与穷尽式历史重建（初始阶段候选 ×
  原子参数拓扑交错），以及不相容时的次序环诊断。
- :mod:`gsb1109.scenarios` —— 题面样本一、``[-2, 0]`` 读法核验、
  样本二及其冲突回执变体。
- :mod:`gsb1109.reconstruct` —— 命令行入口，打印并落盘核验经过。
"""

__all__ = ["contract", "historian", "scenarios"]
