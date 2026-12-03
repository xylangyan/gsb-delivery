"""演示台账：把题面各场景登记成可复算的对账数据。"""

from __future__ import annotations

from reconcile import CodeVersion
from reconcile import ParseScheme
from reconcile import ReadManifest
from reconcile import ReadPosition
from reconcile import ReconciliationLedger
from reconcile.presets import new_version
from reconcile.presets import old_version


def build_small_ledger() -> ReconciliationLedger:
    """题面小单：F / F+--station-id=G，及两版对照。"""
    ledger = ReconciliationLedger()
    ledger.register_version(old_version())
    ledger.register_version(new_version())

    ledger.register_template("T-F", ["F"])
    ledger.register_template("T-FG", ["F", "--station-id=G"])
    ledger.register_template("T-A", ["A"])

    ledger.admit_batch("B001", source="S1", period="2026-09", template_id="T-F")
    ledger.admit_batch("B002", source="S1", period="2026-09", template_id="T-FG")
    ledger.admit_batch("B003", source="S2", period="2026-10", template_id="T-A")
    return ledger


def build_swap_ledger() -> ReconciliationLedger:
    """两张不同编号批单在版本间互换收件键，方向相反，各出一条调档。"""
    usage_x = """Usage:
    pick <a> <b>
"""
    usage_y = """Usage:
    pick <b> <a>
"""
    positions = (ReadPosition.attr("a"),)
    vx = CodeVersion(
        code_version="pick-x",
        scheme=ParseScheme(usage_x, "", False),
        manifest=ReadManifest("pick-m", "pick-x", positions),
    )
    vy = CodeVersion(
        code_version="pick-y",
        scheme=ParseScheme(usage_y, "", False),
        manifest=ReadManifest("pick-m", "pick-y", positions),
    )
    ledger = ReconciliationLedger()
    ledger.register_version(vx)
    ledger.register_version(vy)
    ledger.register_template("T-P1", ["K1", "K2"])
    ledger.register_template("T-P2", ["K2", "K1"])
    ledger.admit_batch("B101", source="S3", period="2026-10", template_id="T-P1")
    ledger.admit_batch("B102", source="S3", period="2026-10", template_id="T-P2")
    return ledger


V3_USAGE = """Usage:
    hub --station-id=<src> sync <station_id> [--tag=<t>...]
    hub sync <station_id> [--station-id=<src>] [--tag=<t>...]
"""

V4_USAGE = """Usage:
    hub sync <station_id> [--station-id=<src>] [--tag=<t>...]
    hub purge <node>
"""

V4R_USAGE = """Usage:
    hub sync <station_id> [--station-id=<src>] [--tag=<t>...]
    hub purge <node>
    hub inspect <x>
"""

ARCHIVE_POSITIONS = (
    ReadPosition.attr("station_id"),
    ReadPosition.dict("<station_id>"),
    ReadPosition.dict("--tag"),
    ReadPosition.dict("<node>"),
)


def build_archive_ledger() -> ReconciliationLedger:
    """长档：分支移除换仓、待处理转受理、缺失键、列表顺序、清单撤回、补规则。"""
    ledger = ReconciliationLedger()

    v3 = CodeVersion(
        code_version="hub-v3",
        scheme=ParseScheme(V3_USAGE, "", False),
        manifest=ReadManifest("hub-m3", "hub-v3", ARCHIVE_POSITIONS),
    )
    v4 = CodeVersion(
        code_version="hub-v4",
        scheme=ParseScheme(V4_USAGE, "", False),
        manifest=ReadManifest("hub-m4", "hub-v4", ARCHIVE_POSITIONS),
    )
    v4r = CodeVersion(
        code_version="hub-v4r",
        scheme=ParseScheme(V4R_USAGE, "", False),
        manifest=ReadManifest("hub-m4", "hub-v4r", ARCHIVE_POSITIONS),
    )
    v4c = CodeVersion(
        code_version="hub-v4c",
        scheme=ParseScheme(V4R_USAGE, "", False),
        manifest=ReadManifest("hub-m5", "hub-v4c", ARCHIVE_POSITIONS),
    )
    ledger.register_version(v3)
    ledger.register_version(v4)
    ledger.register_version(v4r)
    ledger.register_version(v4c)

    ledger.register_template("T-syncF", ["sync", "F"])
    ledger.register_template("T-syncFG", ["--station-id=G", "sync", "F"])
    ledger.register_template("T-tags", ["sync", "F", "--tag=a", "--tag=b"])
    ledger.register_template("T-purge", ["purge", "n9"])

    for idx, batch_no in enumerate(("B201", "B202", "B205")):
        ledger.admit_batch(
            batch_no,
            source="S4",
            period="2026-11",
            template_id="T-syncF",
        )
    ledger.admit_batch("B203", source="S4", period="2026-11", template_id="T-syncFG")
    ledger.admit_batch("B204", source="S5", period="2026-11", template_id="T-tags")
    ledger.admit_batch("B206", source="S5", period="2026-12", template_id="T-purge")
    return ledger


def build_option_table_ledger() -> ReconciliationLedger:
    """同 argv、同属性名，历史选项表版本不同，真实结果不同。"""
    usage = """Usage:
    hub sync <station_id> [--station-id=<src>]
"""
    table_with_default = """Options:
    --station-id=<src>  Src [default: D]
"""
    table_no_default = """Options:
    --station-id=<src>  Src
"""
    positions = (ReadPosition.attr("station_id"), ReadPosition.dict("--station-id"))
    v_default = CodeVersion(
        code_version="opt-default",
        scheme=ParseScheme(usage, table_with_default, False),
        manifest=ReadManifest("opt-m1", "opt-default", positions),
    )
    v_nodefault = CodeVersion(
        code_version="opt-nodefault",
        scheme=ParseScheme(usage, table_no_default, False),
        manifest=ReadManifest("opt-m2", "opt-nodefault", positions),
    )
    ledger = ReconciliationLedger()
    ledger.register_version(v_default)
    ledger.register_version(v_nodefault)
    ledger.register_template("T-sync", ["sync", "F"])
    ledger.admit_batch("B301", source="S6", period="2026-12", template_id="T-sync")
    ledger.admit_batch("B302", source="S7", period="2026-12", template_id="T-sync")
    return ledger
