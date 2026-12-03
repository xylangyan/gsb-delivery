"""题面规定的两版采集代码固定方案（小单）。

两版都 options_first=False；收件键读取清单两版相同，都是两个位置：
  1. ParsedOptions 的实际属性 station_id
  2. 原样字典键 "<station_id>"
新版额外把 --station-id=<src> 在 Options 登记为取值且无默认。
"""

from __future__ import annotations

from .engine import CodeVersion
from .engine import ParseScheme
from .engine import ReadManifest
from .engine import ReadPosition

OPTIONS_FIRST = False

OLD_USAGE = """Usage:
    intake <station_id>
"""

NEW_USAGE = """Usage:
    intake <station_id> [--station-id=<src>]
"""

NEW_OPTIONS_TABLE = """Options:
    --station-id=<src>  Source station id.
"""

OLD_OPTIONS_TABLE = ""

SMALL_MANIFEST = ReadManifest(
    manifest_id="small-manifest-v1",
    code_version="",
    positions=(
        ReadPosition.attr("station_id"),
        ReadPosition.dict("<station_id>"),
    ),
)


def old_version() -> CodeVersion:
    scheme = ParseScheme(
        usage=OLD_USAGE,
        options_table=OLD_OPTIONS_TABLE,
        options_first=OPTIONS_FIRST,
    )
    manifest = ReadManifest(
        manifest_id="small-manifest-v1",
        code_version="old",
        positions=SMALL_MANIFEST.positions,
    )
    return CodeVersion(code_version="old", scheme=scheme, manifest=manifest)


def new_version() -> CodeVersion:
    scheme = ParseScheme(
        usage=NEW_USAGE,
        options_table=NEW_OPTIONS_TABLE,
        options_first=OPTIONS_FIRST,
    )
    manifest = ReadManifest(
        manifest_id="small-manifest-v1",
        code_version="new",
        positions=SMALL_MANIFEST.positions,
    )
    return CodeVersion(code_version="new", scheme=scheme, manifest=manifest)
