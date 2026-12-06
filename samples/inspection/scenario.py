"""City-inspection sample: two neighbor zones, one overview, two east revisions.

This is the *small worked sample* requested by the task.  It defines the
handover sheet (shifts with half-open time ranges, authorized rectangles with
half-open area boundaries, per-source Region/Lod pixel thresholds and source
priority), the fixed local viewport set used to exercise the pixel thresholds,
and the readback checks for:

1. a viewport sitting exactly at the pixel threshold crossing (239 -> 240);
2. a viewport spanning both neighboring zones and touching the high-layer
   intersection (E1 cap E2);
3. the single switch after the revision rollback (16:00 half-open boundary);
4. landmark de-duplication at every checked instant;
5. the shift change (night map only carries the overview and no prior view
   state).

Run it with either interpreter::

    .venv/bin/python samples/inspection/build_sample.py
    python3 samples/inspection/verify_readback.py

The check suite only uses the standard library plus ``simplekml`` and reads the
KML files that were actually written to ``output/``.
"""

from __future__ import annotations

import struct
import sys
import zlib
from dataclasses import dataclass, field
from datetime import datetime, timedelta
from pathlib import Path

# Allow running directly from a checkout without installing simplekml.
_SAMPLE_DIR = Path(__file__).resolve().parent
_REPO_ROOT = _SAMPLE_DIR.parents[1]
for _path in (str(_REPO_ROOT), str(_SAMPLE_DIR)):
    if _path not in sys.path:
        sys.path.insert(0, _path)

from simplekml import inspection as ins  # noqa: E402

SAMPLE_DIR = _SAMPLE_DIR
REPO_ROOT = _REPO_ROOT
DEFAULT_OUTPUT_DIR = SAMPLE_DIR / "output"

# ---------------------------------------------------------------------------
# Scenario geography (fictional city, degrees)
# ---------------------------------------------------------------------------

CITY_NAME = "临江城市巡检交接小样"
RIG = ins.ProjectionRig()

#: Whole inspection district covered by the single overview source.
DISTRICT = ins.Rect(116.300, 116.440, 39.910, 39.950)
#: West neighbor zone (half-open at the 116.370 meridian).
WEST_ZONE = ins.Rect(116.300, 116.370, 39.910, 39.950)
#: East neighbor zone.
EAST_ZONE = ins.Rect(116.370, 116.440, 39.910, 39.950)
MID_MERIDIAN = 116.370

#: East high layer v1: full east zone (the original overlapping box).
EAST_V1_BOX = EAST_ZONE
#: East high layer v2 revision: overlapping, with the actual east border
#: shrunk westward (and slight north/south inset).  E1 intersect E2 == E2.
EAST_V2_BOX = ins.Rect(116.370, 116.408, 39.918, 39.942)
#: Eastern strip that the v2 revision shrinks out of the east authorization.
EAST_SHRUNK_STRIP = ins.Rect(116.408, 116.440, 39.910, 39.950)

SHIFT_DAY_ID = "S1-DAY-20261207"
SHIFT_NIGHT_ID = "S2-NIGHT-20261207"
DAY_BEGIN = "2026-12-07T08:00:00+08:00"
DAY_END = "2026-12-07T20:00:00+08:00"
NIGHT_BEGIN = "2026-12-07T20:00:00+08:00"
NIGHT_END = "2026-12-08T08:00:00+08:00"
REVISION_BEGIN = "2026-12-07T12:00:00+08:00"
ROLLBACK_AT = "2026-12-07T16:00:00+08:00"

#: Handover pixel thresholds (minLodPixels of the high sources).
T_E1_MIN = 240
T_E2_MIN = 200

SOURCE_OV = "SRC-OV-DISTRICT"
SOURCE_E1 = "SRC-EAST-V1"
SOURCE_E2 = "SRC-EAST-V2-REV"

#: Scale at which the E1 box projects to exactly T_E1_MIN rig pixels.
_MPP_AT_THRESHOLD = EAST_V1_BOX.width_deg * RIG.meters_per_degree_lon / T_E1_MIN

FIXED_VIEWPORTS: list[ins.Viewport] = [
    ins.Viewport(
        "VP-FAR-全区拉远",
        1280,
        800,
        MID_MERIDIAN,
        39.930,
        120.0,
        "拉远视口：全区框投影约 99px，东框约 50px，高层均未达阈值，只见上层示意",
    ),
    ins.Viewport(
        "VP-T-LOW-阈值下",
        1280,
        800,
        MID_MERIDIAN,
        39.930,
        24.85,
        "E1 东框整数像素 239，恰好低于 minLodPixels=240",
    ),
    ins.Viewport(
        "VP-T-AT-刚跨阈值",
        1280,
        800,
        MID_MERIDIAN,
        39.930,
        _MPP_AT_THRESHOLD,
        "E1 东框投影恰为 240，达到 minLodPixels=240（刚跨阈值）",
    ),
    ins.Viewport(
        "VP-T-HIGH-阈值之上",
        1280,
        800,
        MID_MERIDIAN,
        39.930,
        24.0,
        "E1 东框约 248px，高层稳定可见",
    ),
    ins.Viewport(
        "VP-CROSS-跨两邻区触交集",
        1600,
        1000,
        MID_MERIDIAN,
        39.930,
        15.0,
        "视口地理窗同时跨西区/东区，并触及 E1∩E2 高层交集（E2 框）",
    ),
]
VIEWPORT_BY_NAME = {vp.name: vp for vp in FIXED_VIEWPORTS}

CHECK_TIMES: dict[str, datetime] = {
    "before_shift": ins.parse_iso("2026-12-07T07:59:59+08:00"),
    "day_start_0800": ins.parse_iso(DAY_BEGIN),
    "segment_a_1000": ins.parse_iso("2026-12-07T10:00:00+08:00"),
    "revision_start_1200": ins.parse_iso(REVISION_BEGIN),
    "revision_mid_1400": ins.parse_iso("2026-12-07T14:00:00+08:00"),
    "before_rollback_155959": ins.parse_iso("2026-12-07T15:59:59+08:00"),
    "rollback_1600": ins.parse_iso(ROLLBACK_AT),
    "day_end_2000": ins.parse_iso(DAY_END),
    "night_mid_2200": ins.parse_iso("2026-12-07T22:00:00+08:00"),
    "night_end_0800": ins.parse_iso(NIGHT_END),
}

#: Probe points used by the readback matrix.
PROBES: dict[str, tuple[float, float, str]] = {
    "west_device": (116.335, 39.930, "西区 W 内设备 DEV-W-01"),
    "shared_core": (116.385, 39.930, "共用业务地标 DEV-SHARED-E07（OV∩E1∩E2）"),
    "boundary_meridian": (116.370, 39.930, "W/E 半开分界经线 116.370（按规则归东侧）"),
    "shrunk_strip": (116.420, 39.930, "v2 缩出的东条带 DEV-E-EDGE-09"),
    "e2_north_outside": (116.385, 39.945, "E2 北缘外、E1 内的北条带"),
}

BUSINESS_SHARED = "DEV-SHARED-E07"
BUSINESS_EDGE = "DEV-E-EDGE-09"
BUSINESS_WEST = "DEV-W-01"
BUSINESS_BOUNDARY = "DEV-BOUNDARY-11637"


def build_sheet() -> ins.HandoverSheet:
    """Construct the canonical handover sheet for the sample."""
    shifts = [
        ins.Shift(
            SHIFT_DAY_ID,
            "白班巡检 12-07 08:00–20:00",
            DAY_BEGIN,
            DAY_END,
        ),
        ins.Shift(
            SHIFT_NIGHT_ID,
            "夜班巡检 12-07 20:00 – 12-08 08:00",
            NIGHT_BEGIN,
            NIGHT_END,
        ),
    ]
    overview = ins.SourceLayer(
        id=SOURCE_OV,
        name="全区示意层（覆盖两个邻区）",
        image="images/overview.png",
        box=DISTRICT,
        priority=10,
        shift_ids=(SHIFT_DAY_ID, SHIFT_NIGHT_ID),
        min_lod_pixels=0,
        max_lod_pixels=-1,
        role="overview",
        note="上层示意源图，两个班次均生效，授权矩形为全区 D",
    )
    east_v1 = ins.SourceLayer(
        id=SOURCE_E1,
        name="东区现场画面 v1（全东框）",
        image="images/east_v1.png",
        box=EAST_V1_BOX,
        priority=100,
        shift_ids=(SHIFT_DAY_ID,),
        min_lod_pixels=T_E1_MIN,
        max_lod_pixels=-1,
        role="detail",
        note="仅白班启用；覆盖东邻区全框；达到 240px 阈值替换东侧",
    )
    east_v2 = ins.SourceLayer(
        id=SOURCE_E2,
        name="东区现场画面 v2 修订（东边框内缩）",
        image="images/east_v2.png",
        box=EAST_V2_BOX,
        priority=200,
        shift_ids=(SHIFT_DAY_ID,),
        min_lod_pixels=T_E2_MIN,
        max_lod_pixels=-1,
        time_ranges=(ins.TimeRange.of(REVISION_BEGIN, ROLLBACK_AT),),
        supersedes=(SOURCE_E1,),
        role="revision",
        note="同一白班 12:00 发布、16:00 回退；缩窄实际东边框，生效期取代 v1",
    )
    landmarks = [
        ins.BusinessLandmark(
            BUSINESS_WEST,
            "西城区巡检设备 W-01",
            116.335,
            39.930,
            source_ids=(SOURCE_OV,),
            note="仅上层示意原图包含",
        ),
        ins.BusinessLandmark(
            BUSINESS_SHARED,
            "东区共用业务地标 E-CORE（同一台设备）",
            116.385,
            39.930,
            source_ids=(SOURCE_OV, SOURCE_E1, SOURCE_E2),
            note="上层、v1、v2 原图共用；独立导出会画三遍，成品只保留一处",
        ),
        ins.BusinessLandmark(
            BUSINESS_BOUNDARY,
            "分界经线设备 B-11637",
            MID_MERIDIAN,
            39.930,
            source_ids=(SOURCE_OV, SOURCE_E1, SOURCE_E2),
            note="坐标恰在 W/E 分界与 E2 西缘；半开规则归东侧",
        ),
        ins.BusinessLandmark(
            BUSINESS_EDGE,
            "东条带设备 E-EDGE-09",
            116.420,
            39.930,
            source_ids=(SOURCE_OV, SOURCE_E1),
            note="位于修订缩出的东条带；修订期归上层，回退后随 v1 恢复",
        ),
    ]
    return ins.HandoverSheet(
        name=CITY_NAME,
        district=DISTRICT,
        shifts=shifts,
        sources=[overview, east_v1, east_v2],
        landmarks=landmarks,
        rig=RIG,
        viewports=FIXED_VIEWPORTS,
    )


# ---------------------------------------------------------------------------
# Tiny deterministic placeholder PNG writer (no third-party dependency)
# ---------------------------------------------------------------------------

def write_placeholder_png(path: Path, rgb: tuple[int, int, int], size: int = 128) -> None:
    """Write a valid solid-with-border RGB PNG so hrefs resolve in a folder."""
    rows = bytearray()
    base = rgb
    for y in range(size):
        rows.append(0)  # filter type 0 (None) per scanline
        for x in range(size):
            color = base
            if x < 5 or y < 5 or x >= size - 5 or y >= size - 5:
                color = (245, 245, 245)
            elif (x // 16 + y // 16) % 2 == 0:
                color = tuple(min(255, channel + 18) for channel in base)  # type: ignore[return-value]
            rows.extend(color)
    raw = bytes(rows)

    def chunk(tag: bytes, data: bytes) -> bytes:
        return (
            struct.pack(">I", len(data))
            + tag
            + data
            + struct.pack(">I", zlib.crc32(tag + data) & 0xFFFFFFFF)
        )

    png = b"\x89PNG\r\n\x1a\n"
    png += chunk(b"IHDR", struct.pack(">IIBBBBB", size, size, 8, 2, 0, 0, 0))
    png += chunk(b"IDAT", zlib.compress(raw, level=9))
    png += chunk(b"IEND", b"")
    path.write_bytes(png)


def build_sample_output(out_dir: str | Path = DEFAULT_OUTPUT_DIR) -> dict[str, object]:
    """Generate placeholder images, both shift KMLs and manifest JSON files."""
    out = Path(out_dir)
    images = out / "images"
    images.mkdir(parents=True, exist_ok=True)
    write_placeholder_png(images / "overview.png", (46, 102, 164))
    write_placeholder_png(images / "east_v1.png", (214, 122, 32))
    write_placeholder_png(images / "east_v2.png", (196, 58, 58))

    sheet = build_sheet()
    results = ins.export_all_shifts(sheet, out)
    return {
        "out_dir": out,
        "sheet": sheet,
        "results": results,
        "kml_paths": [result.kml_path for result in results],
    }


# ---------------------------------------------------------------------------
# Readback verification
# ---------------------------------------------------------------------------

@dataclass
class Check:
    name: str
    ok: bool
    detail: str = ""


@dataclass
class CheckReport:
    output_dir: Path
    checks: list[Check] = field(default_factory=list)

    def check(self, condition: bool, name: str, detail: str = "") -> bool:
        self.checks.append(Check(name=name, ok=bool(condition), detail=detail))
        return bool(condition)

    @property
    def ok(self) -> bool:
        return all(check.ok for check in self.checks)

    def format_text(self) -> str:
        lines = [
            "=" * 78,
            f"城市巡检可切换 KML 本机回读报告  ·  产物目录: {self.output_dir}",
            "=" * 78,
        ]
        for check in self.checks:
            mark = "PASS" if check.ok else "FAIL"
            lines.append(f"[{mark}] {check.name}")
            if check.detail:
                for detail_line in str(check.detail).splitlines():
                    lines.append(f"        {detail_line}")
        passed = sum(1 for check in self.checks if check.ok)
        lines.append("-" * 78)
        lines.append(f"合计 {len(self.checks)} 项检查，通过 {passed}，失败 {len(self.checks) - passed}")
        lines.append("结论：" + ("全部符合预期 ✅" if self.ok else "存在不符合项 ❌"))
        return "\n".join(lines)


def _find_layers(readback: ins.KmlReadback, **filters: str) -> list[ins.ReadbackLayer]:
    result = []
    for layer in readback.layers:
        if all(layer.ext.get(key) == value for key, value in filters.items()):
            result.append(layer)
    return result


def _layer_metric(state: ins.ReadbackState, layer_id: str) -> int:
    layer = ins.layer_by_id(state.readback, layer_id)
    if layer is None:
        return -1
    return state.visibility_of(layer).lod_metric_px


def run_readback_checks(out_dir: str | Path = DEFAULT_OUTPUT_DIR) -> CheckReport:
    """Read the written KMLs back and assert every required behavior."""
    out = Path(out_dir)
    report = CheckReport(output_dir=out)
    sheet = build_sheet()
    source_by_id = {source.id: source for source in sheet.sources}

    day_path = out / f"inspection_{SHIFT_DAY_ID}.kml"
    night_path = out / f"inspection_{SHIFT_NIGHT_ID}.kml"
    report.check(day_path.exists(), "产物存在：白班 KML", str(day_path))
    report.check(night_path.exists(), "产物存在：夜班 KML", str(night_path))
    if not (day_path.exists() and night_path.exists()):
        return report

    day = ins.read_kml(day_path)
    night = ins.read_kml(night_path)
    day_text = day_path.read_text(encoding="utf-8")
    night_text = night_path.read_text(encoding="utf-8")

    seg_a = f"{SHIFT_DAY_ID}-SEG-00"
    seg_b = f"{SHIFT_DAY_ID}-SEG-01"
    seg_c = f"{SHIFT_DAY_ID}-SEG-02"

    # -- structure: Region / Lod / TimeSpan on every product feature --------
    report.check(
        len(day.layers) == 12,
        "白班成品图层数量=12（A 段 3 + B 段 6 + C 段 3；每个高层实幅配一条互补填补带）",
        f"实际 GroundOverlay 数: {len(day.layers)}",
    )
    report.check(
        len(night.layers) == 1,
        "夜班成品图层数量=1（仅全区示意一个实幅）",
        f"实际 GroundOverlay 数: {len(night.layers)}",
    )
    report.check(
        len(day.landmarks) == 12 and len(night.landmarks) == 4,
        "业务地标 Placemark 数：白班 4 地标×3 时段=12；夜班 4",
        f"白班 {len(day.landmarks)}，夜班 {len(night.landmarks)}",
    )
    missing_time = [
        layer.layer_id for layer in day.layers + night.layers if layer.begin is None or layer.end is None
    ]
    report.check(not missing_time, "每个图层都带半开 TimeSpan（begin/end 齐全）", f"缺失: {missing_time}")
    missing_region = [
        layer.layer_id for layer in day.layers + night.layers if layer.lod_min is None
    ]
    report.check(not missing_region, "每个图层都带 Region + Lod 像素范围", f"缺失: {missing_region}")
    report.check(
        all(tag in day_text for tag in ("<Region", "<Lod", "<TimeSpan"))
        and all(tag in night_text for tag in ("<Region", "<Lod", "<TimeSpan")),
        "实际写出的 KML 使用现有 Region、Lod、TimeSpan 元素（含 id 属性形式）",
    )
    report.check(
        "<Camera" not in day_text and "<LookAt" not in day_text
        and "<Camera" not in night_text and "<LookAt" not in night_text,
        "新班地图不携带任何 Camera/LookAt 视图状态（每次导出全新 Kml）",
    )

    # -- provenance: every product layer names its authorized source ---------
    bad_provenance = []
    for readback in (day, night):
        for layer in readback.layers:
            source_id = layer.ext.get(ins.DATA_SOURCE_ID, "")
            image = layer.ext.get(ins.DATA_SOURCE_IMAGE, "")
            if source_id not in source_by_id and source_id != "UNAUTHORIZED-GAP":
                bad_provenance.append((layer.layer_id, source_id))
            elif source_id in source_by_id and source_by_id[source_id].image != image:
                bad_provenance.append((layer.layer_id, f"image mismatch {image}"))
            if not layer.ext.get(ins.DATA_DERIVATION):
                bad_provenance.append((layer.layer_id, "missing derivation"))
    report.check(not bad_provenance, "每个成品图层都能指出实际来自哪份授权源图（ExtendedData）",
                 "问题: " + "; ".join(map(str, bad_provenance)) if bad_provenance else
                 "全部图层 sourceId/sourceImage/derivation 与交接单一致")

    for shift_id, kml_path, readback in (
        (SHIFT_DAY_ID, day_path, day),
        (SHIFT_NIGHT_ID, night_path, night),
    ):
        manifest = out / (kml_path.stem + ".manifest.json")
        report.check(manifest.exists(), f"Manifest 旁车文件存在：{manifest.name}")
        if manifest.exists():
            data = json_loads(manifest)
            tile_sources = {tile["source_id"] for tile in data.get("tiles", [])}
            report.check(
                all(tile["source_id"] in source_by_id or tile["source_id"] == "UNAUTHORIZED-GAP"
                    for tile in data.get("tiles", [])),
                f"{shift_id} manifest 中每个 tile 记录授权来源",
                f"来源集合: {sorted(tile_sources)}",
            )

    # -- half-open time boundaries ------------------------------------------
    def state_day(vp_name: str, time_key: str) -> ins.ReadbackState:
        return ins.evaluate(day, VIEWPORT_BY_NAME[vp_name], CHECK_TIMES[time_key], RIG)

    def state_night(vp_name: str, time_key: str) -> ins.ReadbackState:
        return ins.evaluate(night, VIEWPORT_BY_NAME[vp_name], CHECK_TIMES[time_key], RIG)

    pre = state_day("VP-CROSS-跨两邻区触交集", "before_shift")
    report.check(
        len(pre.visible_layers) == 0 and len(pre.time_active_landmarks) == 0,
        "时间半开规则：07:59:59 早于白班 begin=08:00，白班 KML 无任何时段生效",
        f"可见图层 {len(pre.visible_layers)}，时段内地标 {len(pre.time_active_landmarks)}",
    )
    at_day_start = state_day("VP-CROSS-跨两邻区触交集", "day_start_0800")
    seg_a_layers = [
        layer for layer in at_day_start.readback.layers
        if layer.ext.get(ins.DATA_SEGMENT_ID) == seg_a
    ]
    report.check(
        all(at_day_start.visibility_of(layer).time_ok for layer in seg_a_layers),
        "时间半开规则：恰在 08:00:00（begin 含）A 段全部图层生效",
        f"A 段图层 {len(seg_a_layers)} 个",
    )
    at_rev_start = state_day("VP-CROSS-跨两邻区触交集", "revision_start_1200")
    e1_seg_a = _find_layers(day, **{ins.DATA_LAYER_ID: f"PL-{SHIFT_DAY_ID}-S00-T00"})
    e2_seg_b = _find_layers(day, **{ins.DATA_LAYER_ID: f"PL-{SHIFT_DAY_ID}-S01-T00"})
    e1_c = _find_layers(day, **{ins.DATA_LAYER_ID: f"PL-{SHIFT_DAY_ID}-S02-T00"})
    report.check(
        bool(e2_seg_b) and at_rev_start.visibility_of(e2_seg_b[0]).time_ok
        and e1_seg_a and not at_rev_start.visibility_of(e1_seg_a[0]).time_ok,
        "时间半开规则：恰在 12:00:00，B 修订段 begin 生效、A 段 end 排除",
    )
    at_rollback = state_day("VP-CROSS-跨两邻区触交集", "rollback_1600")
    report.check(
        bool(e2_seg_b) and not at_rollback.visibility_of(e2_seg_b[0]).time_ok
        and bool(e1_c) and at_rollback.visibility_of(e1_c[0]).time_ok,
        "时间半开规则：恰在 16:00:00 回退点，B 段 end 排除（v2 退场）、C 段 v1 恢复",
    )
    at_day_end = state_day("VP-FAR-全区拉远", "day_end_2000")
    night_at_20 = state_night("VP-FAR-全区拉远", "day_end_2000")
    report.check(
        len(at_day_end.time_active_landmarks) == 0
        and all(not vis.time_ok for vis in at_day_end.layer_visibility.values()),
        "时间半开规则：恰在 20:00:00 白班 end，白班全部时段失效",
    )
    report.check(
        len(night_at_20.visible_layers) == 1
        and night_at_20.visible_layers[0].ext.get(ins.DATA_SOURCE_ID) == SOURCE_OV,
        "班次交接：恰在 20:00:00 夜班 begin，夜班全区示意层生效",
    )
    night_end = state_night("VP-FAR-全区拉远", "night_end_0800")
    report.check(
        all(not vis.time_ok for vis in night_end.layer_visibility.values()),
        "时间半开规则：次日 08:00:00 夜班 end 排除",
    )

    # -- special check 1: pixel just crossing the threshold -----------------
    threshold_details = []
    winners_by_vp: dict[str, str] = {}
    for vp_name, time_key in (
        ("VP-T-LOW-阈值下", "segment_a_1000"),
        ("VP-T-AT-刚跨阈值", "segment_a_1000"),
        ("VP-T-HIGH-阈值之上", "segment_a_1000"),
    ):
        state = state_day(vp_name, time_key)
        e1_layer = e1_seg_a[0]
        fb_layer = _find_layers(day, **{ins.DATA_LAYER_ID: f"PL-{SHIFT_DAY_ID}-S00-T00-FB"})[0]
        e1_vis = state.visibility_of(e1_layer)
        fb_vis = state.visibility_of(fb_layer)
        winner = state.winner_at(*PROBES["shared_core"][:2])
        winners_by_vp[vp_name] = winner.winner.ext.get(ins.DATA_SOURCE_ID, "") if winner.winner else ""
        covering_ids = [layer.layer_id for layer in winner.covering]
        threshold_details.append(
            f"{vp_name}: E1 metric={e1_vis.lod_metric_px}px (w={e1_vis.lod_width_px:.1f},"
            f"h={e1_vis.lod_height_px:.1f}) lod_ok={e1_vis.lod_ok}; "
            f"OV填补带 metric={fb_vis.lod_metric_px} lod_ok={fb_vis.lod_ok}; "
            f"shared_core 胜者={winners_by_vp[vp_name]}; 同点覆盖层={covering_ids}"
        )
    low_state = state_day("VP-T-LOW-阈值下", "segment_a_1000")
    at_state = state_day("VP-T-AT-刚跨阈值", "segment_a_1000")
    report.check(
        _layer_metric(low_state, f"PL-{SHIFT_DAY_ID}-S00-T00") == T_E1_MIN - 1
        and _layer_metric(at_state, f"PL-{SHIFT_DAY_ID}-S00-T00") == T_E1_MIN,
        "像素刚跨阈值：固定视口下 E1 东框整数像素 239（阈值下）→ 240（恰好阈值）",
        "\n".join(threshold_details),
    )
    low_winner = low_state.winner_at(*PROBES["shared_core"][:2])
    at_winner = at_state.winner_at(*PROBES["shared_core"][:2])
    report.check(
        low_winner.winner is not None
        and low_winner.winner.ext.get(ins.DATA_SOURCE_ID) == SOURCE_OV
        and low_winner.winner.ext.get(ins.DATA_PRODUCT_KIND) == "lod_fallback"
        and len(low_winner.covering) == 1,
        "阈值下（239<240）：共用地标所在东侧由上层 OV 互补填补带显示，且同点仅一层",
        f"胜者={low_winner.winner.layer_id if low_winner.winner else None}",
    )
    report.check(
        at_winner.winner is not None
        and at_winner.winner.ext.get(ins.DATA_SOURCE_ID) == SOURCE_E1
        and at_winner.winner.ext.get(ins.DATA_PRODUCT_KIND) == "owner"
        and len(at_winner.covering) == 1,
        "刚跨阈值（240≥240）：切换到 E1 高层实幅，OV 填补带 Lod 上界 239 退出，同点仅一层",
        f"胜者={at_winner.winner.layer_id if at_winner.winner else None}",
    )

    # -- special check 2: cross viewport touching the high intersection ----
    cross = VIEWPORT_BY_NAME["VP-CROSS-跨两邻区触交集"]
    vp_rect = ins.viewport_ground_rect(cross, RIG)
    report.check(
        vp_rect.overlaps_closed(WEST_ZONE) and vp_rect.overlaps_closed(EAST_ZONE)
        and vp_rect.overlaps_closed(EAST_V2_BOX)
        and EAST_ZONE.intersection(EAST_V2_BOX) == EAST_V2_BOX,
        "VP-CROSS 地理窗跨 W/E 两个邻区，并触及 E1∩E2 高层交集（=E2 缩框）",
        f"视口地理窗 {vp_rect.compact()}；E1∩E2={EAST_V2_BOX.compact()}",
    )
    cross_b = state_day("VP-CROSS-跨两邻区触交集", "revision_mid_1400")
    cross_a = state_day("VP-CROSS-跨两邻区触交集", "segment_a_1000")
    cross_metrics = []
    for layer_id in (
        f"PL-{SHIFT_DAY_ID}-S00-T00",
        f"PL-{SHIFT_DAY_ID}-S01-T00",
        f"PL-{SHIFT_DAY_ID}-S01-T02",
    ):
        layer = ins.layer_by_id(day, layer_id)
        if layer:
            vis = cross_b.visibility_of(layer)
            cross_metrics.append(f"{layer_id}: metric={vis.lod_metric_px} lod_ok={vis.lod_ok} active={vis.active}")
    report.check(
        cross_b.visibility_of(e2_seg_b[0]).lod_ok
        and cross_b.visibility_of(e2_seg_b[0]).active,
        "VP-CROSS 缩放档下 E2 交集框达到其 200px 阈值并处于激活",
        "\n".join(cross_metrics),
    )

    def winner_source(state: ins.ReadbackState, probe: str) -> tuple[str, str, list[str]]:
        lon, lat, _ = PROBES[probe]
        result = state.winner_at(lon, lat)
        source = result.winner.ext.get(ins.DATA_SOURCE_ID, "") if result.winner else ""
        layer_id = result.winner.layer_id if result.winner else ""
        return source, layer_id, [layer.layer_id for layer in result.covering]

    w_west_b, id_west_b, cov_west_b = winner_source(cross_b, "west_device")
    w_shared_b, id_shared_b, cov_shared_b = winner_source(cross_b, "shared_core")
    w_bound_b, id_bound_b, cov_bound_b = winner_source(cross_b, "boundary_meridian")
    w_strip_b, id_strip_b, cov_strip_b = winner_source(cross_b, "shrunk_strip")
    w_north_b, id_north_b, _ = winner_source(cross_b, "e2_north_outside")
    report.check(
        w_west_b == SOURCE_OV and id_west_b == f"PL-{SHIFT_DAY_ID}-S01-T01",
        "跨框视口·修订段：西邻区探针 → 上层 OV 西框成品（S01-T01）",
        f"source={w_west_b} layer={id_west_b} covering={cov_west_b}",
    )
    report.check(
        w_shared_b == SOURCE_E2 and id_shared_b == f"PL-{SHIFT_DAY_ID}-S01-T00",
        "跨框视口·修订段：高层交集内共用地标探针 → E2 修订高层（S01-T00）",
        f"source={w_shared_b} layer={id_shared_b} covering={cov_shared_b}",
    )
    report.check(
        w_bound_b == SOURCE_E2 and id_bound_b == f"PL-{SHIFT_DAY_ID}-S01-T00",
        "半开边界：恰在 116.370 分界经线的地标归东侧 E2（west 边含），不落入西区",
        f"source={w_bound_b} layer={id_bound_b}",
    )
    report.check(
        w_strip_b == SOURCE_OV and id_strip_b == f"PL-{SHIFT_DAY_ID}-S01-T02"
        and len(cov_strip_b) == 1,
        "修订缩框：缩出去的东条带在修订段重新见到仍生效的上层 OV（S01-T02 东条带）",
        f"source={w_strip_b} layer={id_strip_b} covering={cov_strip_b}",
    )
    report.check(
        w_north_b == SOURCE_OV,
        "修订缩框：E2 北缘外的北条带同样由上层 OV 填补",
        f"source={w_north_b} layer={id_north_b}",
    )
    w_shared_a, id_shared_a, _ = winner_source(cross_a, "shared_core")
    w_strip_a, id_strip_a, _ = winner_source(cross_a, "shrunk_strip")
    w_west_a, id_west_a, _ = winner_source(cross_a, "west_device")
    report.check(
        w_shared_a == SOURCE_E1 and id_shared_a == f"PL-{SHIFT_DAY_ID}-S00-T00"
        and w_strip_a == SOURCE_E1 and id_strip_a == f"PL-{SHIFT_DAY_ID}-S00-T00"
        and w_west_a == SOURCE_OV and id_west_a == f"PL-{SHIFT_DAY_ID}-S00-T01",
        "跨框视口·班初 A 段：东框全部由 E1 接管，西区仍为 OV",
        f"shared={w_shared_a}/{id_shared_a}; strip={w_strip_a}/{id_strip_a}; west={w_west_a}/{id_west_a}",
    )

    # -- landmark de-duplication at every checked instant ------------------
    dup_details = []
    dedup_ok = True
    assignment_trace = []
    for time_key, instant in CHECK_TIMES.items():
        active_marks = ins.time_active_landmarks(day, instant)
        groups: dict[str, list[ins.ReadbackLandmark]] = {}
        for mark in active_marks:
            groups.setdefault(mark.business_id, []).append(mark)
        for business_id, marks in groups.items():
            if len(marks) > 1:
                dedup_ok = False
                dup_details.append(f"{time_key}: {business_id} 出现 {len(marks)} 次")
        for business_id in (BUSINESS_SHARED, BUSINESS_EDGE):
            marks = groups.get(business_id, [])
            if len(marks) == 1:
                assignment_trace.append(
                    f"{time_key:28s} {business_id}: {marks[0].ext.get(ins.DATA_SOURCE_ID)} "
                    f"<- {marks[0].ext.get(ins.DATA_SEGMENT_ID)}"
                )
            elif time_key in ("segment_a_1000", "revision_mid_1400", "rollback_1600"):
                dedup_ok = False
                dup_details.append(f"{time_key}: {business_id} 激活数={len(marks)}")
    report.check(
        dedup_ok,
        "业务地标去重：白班每个检查时刻同一 businessId 至多一个 TimeSpan 生效（无同处画两次）",
        "\n".join(dup_details) if dup_details else "全部 10 个时刻、4 个业务地标均唯一",
    )
    shared_at_b = [m for m in ins.time_active_landmarks(day, CHECK_TIMES["revision_mid_1400"])
                   if m.business_id == BUSINESS_SHARED]
    shared_at_c = [m for m in ins.time_active_landmarks(day, CHECK_TIMES["rollback_1600"])
                   if m.business_id == BUSINESS_SHARED]
    edge_at_b = [m for m in ins.time_active_landmarks(day, CHECK_TIMES["revision_mid_1400"])
                 if m.business_id == BUSINESS_EDGE]
    edge_at_c = [m for m in ins.time_active_landmarks(day, CHECK_TIMES["rollback_1600"])
                 if m.business_id == BUSINESS_EDGE]
    report.check(
        len(shared_at_b) == 1 and shared_at_b[0].ext.get(ins.DATA_SOURCE_ID) == SOURCE_E2
        and len(shared_at_c) == 1 and shared_at_c[0].ext.get(ins.DATA_SOURCE_ID) == SOURCE_E1,
        "共用地标随时段唯一安排：14:00 归 E2 交集层；16:00 回退后归恢复的 E1",
        "\n".join(assignment_trace),
    )
    report.check(
        len(edge_at_b) == 1 and edge_at_b[0].ext.get(ins.DATA_SOURCE_ID) == SOURCE_OV
        and len(edge_at_c) == 1 and edge_at_c[0].ext.get(ins.DATA_SOURCE_ID) == SOURCE_E1,
        "东条带地标 DEV-E-EDGE-09：修订期安排到上层 OV，回退点切回 E1",
        f"14:00 source={edge_at_b[0].ext.get(ins.DATA_SOURCE_ID) if edge_at_b else None}; "
        f"16:00 source={edge_at_c[0].ext.get(ins.DATA_SOURCE_ID) if edge_at_c else None}",
    )

    # -- special check 3: the single switch after rollback ------------------
    scan_start = CHECK_TIMES["before_rollback_155959"].replace(minute=0, second=0, microsecond=0)
    scan_end = scan_start + timedelta(hours=3)  # 15:00 -> 18:00
    changes: list[tuple[datetime, str, str]] = []
    previous: tuple[str, str] | None = None
    cursor = scan_start
    while cursor < scan_end:
        state = ins.evaluate(day, cross, cursor, RIG)
        source, layer_id, _ = winner_source(state, "shrunk_strip")
        current = (source, layer_id)
        if previous is not None and current != previous:
            changes.append((cursor, previous[0], current[0]))
        previous = current
        cursor += timedelta(minutes=1)
    report.check(
        len(changes) == 1 and changes[0][0] == CHECK_TIMES["rollback_1600"]
        and changes[0][1] == SOURCE_OV and changes[0][2] == SOURCE_E1,
        "修订回退后的一次切换：15:00–18:00 逐分钟回读，东条带仅在 16:00 由 OV 切回 E1 一次",
        "切换序列: " + "; ".join(
            f"{when.isoformat()} {old} -> {new}" for when, old, new in changes
        ) if changes else "窗口内无切换",
    )

    # -- shift change isolation --------------------------------------------
    night_sources = {layer.ext.get(ins.DATA_SOURCE_ID) for layer in night.layers}
    night_segments = {layer.ext.get(ins.DATA_SEGMENT_ID) for layer in night.layers}
    night_groups: dict[str, int] = {}
    for mark in ins.time_active_landmarks(night, CHECK_TIMES["night_mid_2200"]):
        night_groups[mark.business_id] = night_groups.get(mark.business_id, 0) + 1
    night_state = state_night("VP-CROSS-跨两邻区触交集", "night_mid_2200")
    night_winners = {
        probe: winner_source(night_state, probe)[0]
        for probe in PROBES
    }
    report.check(
        night_sources == {SOURCE_OV},
        "班次变化：夜班 KML 只含全区示意 OV 图层，不含任何白班 E1/E2 高层",
        f"夜班图层来源集合: {night_sources}; segment 集合: {night_segments}",
    )
    report.check(
        all(count == 1 for count in night_groups.values()) and len(night_groups) == 4,
        "夜班地图业务地标仍各仅一处（4 个设备，全部安排给 OV），不迁白班重复状态",
        f"夜班 22:00 地标计数: {night_groups}",
    )
    report.check(
        all(source == SOURCE_OV for source in night_winners.values()),
        "夜班 VP-CROSS 所有探针（含东框/分界/条带）均由 OV 示意层应答",
        f"探针胜者来源: {night_winners}",
    )
    report.check(
        "PL-S1-" not in night_text and "S1-DAY" not in night_text
        and "PLM-S1-" not in night_text,
        "夜班 KML 不包含任何白班图层/地标 id 或视图状态残留",
    )

    # -- pixel table for the record ----------------------------------------
    table_lines = ["固定视口像素表（本机 rig，整数 metric=floor(max(w,h))）:"]
    for vp in FIXED_VIEWPORTS:
        for box_name, box, threshold in (
            ("E1", EAST_V1_BOX, T_E1_MIN),
            ("E2", EAST_V2_BOX, T_E2_MIN),
            ("D", DISTRICT, 0),
        ):
            width_px, height_px, metric = ins.projected_pixels(box, vp, RIG)
            table_lines.append(
                f"  {vp.name:28s} {box_name:2s} w={width_px:7.1f} h={height_px:7.1f} "
                f"metric={metric:4d} threshold={threshold}"
            )
    report.check(True, "附：固定视口像素阈值表（供人工复核）", "\n".join(table_lines))

    # -- full viewport x time matrix artifact --------------------------------
    matrix_path = build_readback_matrix(out)
    import json as _json

    matrix = _json.loads(matrix_path.read_text(encoding="utf-8"))
    day_cells = matrix["shifts"].get(SHIFT_DAY_ID, {}).get("cells", [])
    night_cells = matrix["shifts"].get(SHIFT_NIGHT_ID, {}).get("cells", [])
    report.check(
        len(day_cells) == len(FIXED_VIEWPORTS) * len(CHECK_TIMES)
        and len(night_cells) == len(FIXED_VIEWPORTS) * len(CHECK_TIMES),
        "全矩阵回读产物 readback_matrix.json：每班 5 视口 × 10 时刻 = 50 个单元格",
        str(matrix_path),
    )
    special_cells = [
        ("VP-T-AT-刚跨阈值", "segment_a_1000", "PL-" + SHIFT_DAY_ID + "-S00-T00"),
        ("VP-CROSS-跨两邻区触交集", "revision_mid_1400",
         "PL-" + SHIFT_DAY_ID + "-S01-T00"),
        ("VP-CROSS-跨两邻区触交集", "rollback_1600",
         "PL-" + SHIFT_DAY_ID + "-S02-T00"),
    ]
    cell_index = {(cell["viewport"], cell["time"]): cell for cell in day_cells}
    matrix_ok = True
    matrix_detail = []
    for vp_name, time_key, expected_layer in special_cells:
        cell = cell_index.get((vp_name, time_key))
        active_ids = {layer["layerId"] for layer in cell["activeLayers"]} if cell else set()
        ok = expected_layer in active_ids
        matrix_ok = matrix_ok and ok
        matrix_detail.append(f"{vp_name} @ {time_key}: {expected_layer} active={ok}")
    report.check(matrix_ok, "矩阵关键单元格：阈值跨越/交集/回退后 E1 均为激活图层",
                 "\n".join(matrix_detail))

    return report


def json_loads(path: Path):
    import json

    return json.loads(path.read_text(encoding="utf-8"))


def build_readback_matrix(out_dir: str | Path = DEFAULT_OUTPUT_DIR) -> Path:
    """Evaluate every fixed viewport x every check instant on both KMLs.

    Writes ``readback_matrix.json`` — a deterministic record of the layers and
    business landmarks the offline terminal rig would show for each cell, read
    from the written KML files (not from the planner objects).
    """
    import json

    out = Path(out_dir)
    matrix: dict[str, object] = {"rig": {
        "name": RIG.name,
        "metersPerDegreeLat": RIG.meters_per_degree_lat,
        "metersPerDegreeLon": RIG.meters_per_degree_lon,
    }, "viewports": [asdict_vp(vp) for vp in FIXED_VIEWPORTS],
        "times": {key: value.isoformat() for key, value in CHECK_TIMES.items()},
        "shifts": {}}

    for shift_id, filename in (
        (SHIFT_DAY_ID, f"inspection_{SHIFT_DAY_ID}.kml"),
        (SHIFT_NIGHT_ID, f"inspection_{SHIFT_NIGHT_ID}.kml"),
    ):
        path = out / filename
        if not path.exists():
            continue
        readback = ins.read_kml(path)
        cells = []
        for vp in FIXED_VIEWPORTS:
            for time_key, instant in CHECK_TIMES.items():
                state = ins.evaluate(readback, vp, instant, RIG)
                cells.append({
                    "viewport": vp.name,
                    "time": time_key,
                    "instant": instant.isoformat(),
                    "activeLayers": [
                        {
                            "layerId": layer.layer_id,
                            "sourceId": layer.ext.get(ins.DATA_SOURCE_ID, ""),
                            "segmentId": layer.ext.get(ins.DATA_SEGMENT_ID, ""),
                            "productKind": layer.ext.get(ins.DATA_PRODUCT_KIND, ""),
                            "lodMetricPx": state.visibility_of(layer).lod_metric_px,
                        }
                        for layer in state.visible_layers
                    ],
                    "timeActiveLandmarks": [
                        {
                            "businessId": mark.business_id,
                            "sourceId": mark.ext.get(ins.DATA_SOURCE_ID, ""),
                            "segmentId": mark.ext.get(ins.DATA_SEGMENT_ID, ""),
                        }
                        for mark in state.time_active_landmarks
                    ],
                    "probeWinners": {
                        probe_name: (
                            {
                                "sourceId": state.winner_at(lon, lat).winner.ext.get(
                                    ins.DATA_SOURCE_ID, ""
                                ) if state.winner_at(lon, lat).winner else None,
                                "layerId": state.winner_at(lon, lat).winner.layer_id
                                if state.winner_at(lon, lat).winner else None,
                            }
                        )
                        for probe_name, (lon, lat, _desc) in PROBES.items()
                    },
                })
        matrix["shifts"][shift_id] = {"kml": filename, "cells": cells}

    matrix_path = out / "readback_matrix.json"
    matrix_path.write_text(json.dumps(matrix, ensure_ascii=False, indent=2), encoding="utf-8")
    return matrix_path


def asdict_vp(vp: ins.Viewport) -> dict[str, object]:
    return {
        "name": vp.name,
        "widthPx": vp.width_px,
        "heightPx": vp.height_px,
        "centerLon": vp.center_lon,
        "centerLat": vp.center_lat,
        "metersPerPixel": vp.meters_per_pixel,
        "note": vp.note,
    }


def main(argv: list[str] | None = None) -> int:
    args = list(sys.argv[1:] if argv is None else argv)
    out_dir = DEFAULT_OUTPUT_DIR
    verify_only = "--verify-only" in args
    for index, arg in enumerate(args):
        if arg == "--out" and index + 1 < len(args):
            out_dir = Path(args[index + 1])
    if not verify_only:
        built = build_sample_output(out_dir)
        print(f"已写出小样 KML/图片/manifest 到: {built['out_dir']}")
        for path in built["kml_paths"]:
            print(f"  - {path}")
    report = run_readback_checks(out_dir)
    report_path = Path(out_dir) / "readback_report.txt"
    report_path.write_text(report.format_text(), encoding="utf-8")
    print(report.format_text())
    print(f"\n报告已写入: {report_path}")
    return 0 if report.ok else 1


if __name__ == "__main__":
    raise SystemExit(main())
