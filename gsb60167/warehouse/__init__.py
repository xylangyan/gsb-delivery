"""GSB1109-PERSONAL-60167 仪表仓获批一维直方图合库交付工具链。

模块划分：
- model:    批准行 / 票 / 逐字正文 / 落点 / 规划方案等数据结构
- tables:   读取批准表 CSV 与票 JSON
- sources:  用 Uproot 核验源库周期与正文，并抽取原样字节
- planner:  枚举多路径方案、按改派票数最少选择、路径-周期冲突检测
- builder:  把获批正文按真实周期逐字搬迁进重建的合库 ROOT
- archive:  打包“压缩正文” tar.gz（原样字节 + 清单 + 合库）
- verify:   独立重开校验（Uproot）与证据报告
- pipeline: 串起 装载→核验→规划→抽取→建库→打包→清单
"""

__version__ = "1.0.0"
QUESTION_ID = "GSB1109-PERSONAL-60167"
MERGED_LIBRARY_NAME = "merged_instrument_library.root"
BODY_ARCHIVE_NAME = "approved_bodies.tar.gz"
CHECKLIST_NAME = "checklist.csv"
MANIFEST_NAME = "manifest.json"
VERIFICATION_REPORT_NAME = "verification_report.json"
STRICT_REPORT_NAME = "strict_conflict_report.json"
