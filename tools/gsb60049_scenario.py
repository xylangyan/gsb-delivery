"""Concrete intake batch for GSB1109-PERSONAL-60049.

All configuration parameters below are real ``slugify(algorithm='modern')``
arguments.  The trajectories in the answer report are produced by executing
them; nothing here hard-codes the expected outputs.

The batch deliberately registers:

* two archives (``A-GREEN``, ``A-BLUE``) whose original approvals both route
  through the transit name ``hold`` before settling at ``green`` / ``blue``;
* an alternative approval for ``A-BLUE`` routing through the distinct transit
  ``wait`` (the jointly releasable switch);
* ``A-ALPHA`` with one approval that is a genuine alpha <-> beta cycle and one
  stable approval;
* configuration records reused by several archives
  (``cfg-gsb-color`` x3, ``cfg-mist-shared`` x2) and many ``gsb-`` prefixed
  initial short names;
* a signed-alias trap (``A-HARBOR``) and a same-final-name pair
  (``A-MIST-1`` / ``A-MIST-2``).
"""

from __future__ import annotations

from slugify.batch_review import ApprovedConfig, ArchiveItem, BatchRegistry

QUESTION_ID = "GSB1109-PERSONAL-60049"
STATION_ONE = "WS-1"
STATION_TWO = "WS-2"
STATION_LABELS = {STATION_ONE: "工位一（WS-1）", STATION_TWO: "工位二（WS-2）"}

SIGNED_ALIASES = frozenset({"signed-harbor", "legacy-green", "old-blue"})


def build_configs() -> dict[str, ApprovedConfig]:
    return {
        "cfg-green-hold": ApprovedConfig(
            config_id="cfg-green-hold",
            title="绿档原批准：原名经 hold 复核后落 green",
            replacements=(
                ("hold", "green"),
                ("g7-green", "hold"),
            ),
            stopwords=("gsb",),
            max_length=32,
            license_cost=1,
            replacement_stage="post",
        ),
        "cfg-blue-hold": ApprovedConfig(
            config_id="cfg-blue-hold",
            title="蓝档原批准（旧中转）：原名经 hold 复核后落 blue",
            replacements=(
                ("hold", "blue"),
                ("b2-blue", "hold"),
            ),
            stopwords=("gsb",),
            max_length=32,
            license_cost=1,
            replacement_stage="post",
        ),
        "cfg-blue-wait": ApprovedConfig(
            config_id="cfg-blue-wait",
            title="蓝档后批批准：改用另一中转 wait 后落 blue",
            replacements=(
                ("wait", "blue"),
                ("b2-blue", "wait"),
            ),
            stopwords=("gsb",),
            max_length=32,
            license_cost=3,
            replacement_stage="post",
        ),
        "cfg-alpha-cycle": ApprovedConfig(
            config_id="cfg-alpha-cycle",
            title="alpha 档原批准：真实合法二循环 alpha -> beta -> alpha",
            replacements=(
                ("alpha", "be7a"),
                ("beta", "alpha"),
                ("be7a", "beta"),
            ),
            stopwords=(),
            max_length=32,
            license_cost=1,
            replacement_stage="post",
        ),
        "cfg-alpha-settle": ApprovedConfig(
            config_id="cfg-alpha-settle",
            title="alpha 档稳定化批准：alpha 一次落 omega 并保持",
            replacements=(("alpha", "omega"),),
            stopwords=(),
            max_length=24,
            license_cost=2,
            replacement_stage="post",
        ),
        "cfg-gsb-color": ApprovedConfig(
            config_id="cfg-gsb-color",
            title="gsb 前缀颜色档共享批准（珊瑚/沙丘/翡翠三件复用同一配置记录）",
            replacements=(
                ("c3-coral", "coral"),
                ("d4-dune", "dune"),
                ("e5-emerald", "emerald"),
            ),
            stopwords=("gsb",),
            max_length=24,
            license_cost=2,
            replacement_stage="post",
        ),
        "cfg-harbor-via-signed": ApprovedConfig(
            config_id="cfg-harbor-via-signed",
            title="港档旧批准：中转名撞上已签别名 signed-harbor",
            replacements=(
                ("signed-harbor", "harbor"),
                ("h8-harbor", "signed-harbor"),
            ),
            stopwords=("gsb",),
            max_length=24,
            license_cost=1,
            replacement_stage="post",
        ),
        "cfg-harbor-direct": ApprovedConfig(
            config_id="cfg-harbor-direct",
            title="港档直达批准：原名一次落 harbor，不占已签别名",
            replacements=(("h8-harbor", "harbor"),),
            stopwords=("gsb",),
            max_length=24,
            license_cost=2,
            replacement_stage="post",
        ),
        "cfg-mist-shared": ApprovedConfig(
            config_id="cfg-mist-shared",
            title="雾档双件共享批准：两件都落同一终名 mist（同终名占用）",
            replacements=(
                ("m1-mist", "mist"),
                ("m2-mist", "mist"),
            ),
            stopwords=("gsb",),
            max_length=24,
            license_cost=1,
            replacement_stage="post",
        ),
        "cfg-mist-distinct": ApprovedConfig(
            config_id="cfg-mist-distinct",
            title="雾一档分流批准：雾一落 mist-one，避开同终名",
            replacements=(("m1-mist", "mist-one"),),
            stopwords=("gsb",),
            max_length=24,
            license_cost=2,
            replacement_stage="post",
        ),
        "cfg-frost-stop": ApprovedConfig(
            config_id="cfg-frost-stop",
            title="霜档批准：双停词 gsb/f6，替换后由正长度上限 5 硬切到 frost",
            replacements=(("frosting", "frosting-winter"),),
            stopwords=("gsb", "f6"),
            max_length=5,
            license_cost=1,
            replacement_stage="post",
        ),
    }


def build_items() -> tuple[ArchiveItem, ...]:
    return (
        ArchiveItem(
            item_id="A-GREEN",
            title="绿色小件：实际初始短名 gsb-g7-green",
            initial="gsb-g7-green",
            option_config_ids=("cfg-green-hold",),
            station=STATION_ONE,
        ),
        ArchiveItem(
            item_id="A-BLUE",
            title="蓝色小件：实际初始短名 gsb-b2-blue",
            initial="gsb-b2-blue",
            option_config_ids=("cfg-blue-hold", "cfg-blue-wait"),
            station=STATION_TWO,
        ),
        ArchiveItem(
            item_id="A-ALPHA",
            title="alpha/beta 循环件：实际初始短名 alpha",
            initial="alpha",
            option_config_ids=("cfg-alpha-cycle", "cfg-alpha-settle"),
            station=STATION_ONE,
        ),
        ArchiveItem(
            item_id="A-CORAL",
            title="珊瑚件（共享 cfg-gsb-color）",
            initial="gsb-c3-coral",
            option_config_ids=("cfg-gsb-color",),
            station=STATION_ONE,
        ),
        ArchiveItem(
            item_id="A-DUNE",
            title="沙丘件（共享 cfg-gsb-color）",
            initial="gsb-d4-dune",
            option_config_ids=("cfg-gsb-color",),
            station=STATION_TWO,
        ),
        ArchiveItem(
            item_id="A-EMERALD",
            title="翡翠件（共享 cfg-gsb-color）",
            initial="gsb-e5-emerald",
            option_config_ids=("cfg-gsb-color",),
            station=STATION_ONE,
        ),
        ArchiveItem(
            item_id="A-HARBOR",
            title="港件：旧批准经已签别名，新批准直达",
            initial="gsb-h8-harbor",
            option_config_ids=("cfg-harbor-via-signed", "cfg-harbor-direct"),
            station=STATION_TWO,
        ),
        ArchiveItem(
            item_id="A-MIST-1",
            title="雾一件：旧共享批准与雾二同终名",
            initial="gsb-m1-mist",
            option_config_ids=("cfg-mist-shared", "cfg-mist-distinct"),
            station=STATION_ONE,
        ),
        ArchiveItem(
            item_id="A-MIST-2",
            title="雾二件（共享 cfg-mist-shared）",
            initial="gsb-m2-mist",
            option_config_ids=("cfg-mist-shared",),
            station=STATION_TWO,
        ),
        ArchiveItem(
            item_id="A-FROST",
            title="霜件：双停词 + 正长度上限",
            initial="gsb-f6-frosting",
            option_config_ids=("cfg-frost-stop",),
            station=STATION_ONE,
        ),
    )


def build_registry() -> BatchRegistry:
    return BatchRegistry(
        question_id=QUESTION_ID,
        configs=build_configs(),
        items=build_items(),
        signed_aliases=SIGNED_ALIASES,
        stations=(STATION_ONE, STATION_TWO),
    )


def build_hold_pair_registry() -> BatchRegistry:
    """Scoped two-workstation registry for the hold conflict/switch witnesses."""
    full = build_registry()
    green = full.item("A-GREEN")
    blue = full.item("A-BLUE")
    return BatchRegistry(
        question_id=f"{QUESTION_ID}-hold-pair",
        configs={
            "cfg-green-hold": full.config("cfg-green-hold"),
            "cfg-blue-hold": full.config("cfg-blue-hold"),
            "cfg-blue-wait": full.config("cfg-blue-wait"),
        },
        items=(green, blue),
        signed_aliases=frozenset(),
        stations=(STATION_ONE, STATION_TWO),
    )


# The unmodified “pick the first/cheapest approval for every archive” assignment,
# used only to diagnose the original batch before the cost-minimal safe switch.
ORIGINAL_CHEAPEST_CHOICES: dict[str, str] = {
    "A-GREEN": "cfg-green-hold",
    "A-BLUE": "cfg-blue-hold",
    "A-ALPHA": "cfg-alpha-cycle",
    "A-CORAL": "cfg-gsb-color",
    "A-DUNE": "cfg-gsb-color",
    "A-EMERALD": "cfg-gsb-color",
    "A-HARBOR": "cfg-harbor-via-signed",
    "A-MIST-1": "cfg-mist-shared",
    "A-MIST-2": "cfg-mist-shared",
    "A-FROST": "cfg-frost-stop",
}

# The forced old-transit plan for the two headline archives.
OLD_HOLD_CHOICES: dict[str, str] = {
    "A-GREEN": "cfg-green-hold",
    "A-BLUE": "cfg-blue-hold",
}

# The jointly releasable switch: blue uses the new distinct transit.
SWITCHED_HOLD_CHOICES: dict[str, str] = {
    "A-GREEN": "cfg-green-hold",
    "A-BLUE": "cfg-blue-wait",
}
