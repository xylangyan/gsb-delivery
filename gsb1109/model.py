"""Data model and tolerant JSON normalization for the GSB1109 archive.

The canonical schema is documented in ``gsb1109/SCHEMA.md``.  The normalizer
also accepts the common Chinese/English key aliases used by archive exports so
the solver can be replayed directly against the task package data.
"""

from __future__ import annotations

import re
from dataclasses import dataclass, field
from datetime import date
from typing import Any, Iterable


WEEKDAY_NAMES = {
    "mon": 0, "monday": 0, "周一": 0, "星期一": 0, "一": 0,
    "tue": 1, "tuesday": 1, "周二": 1, "星期二": 1, "二": 1,
    "wed": 2, "wednesday": 2, "周三": 2, "星期三": 2, "三": 2,
    "thu": 3, "thursday": 3, "周四": 3, "星期四": 3, "四": 3,
    "fri": 4, "friday": 4, "周五": 4, "星期五": 4, "五": 4,
    "sat": 5, "saturday": 5, "周六": 5, "星期六": 5, "六": 5,
    "sun": 6, "sunday": 6, "周日": 6, "星期日": 6, "周日 ": 6, "日": 6, "天": 6,
}

CLOSED_WORDS = {
    "closed", "close", "closure", "stop", "stopped", "halt", "suspended",
    "停办", "停业", "关闭", "休业", "停", "true", "1", "yes", "y",
}
OPEN_WORDS = {
    "open", "opened", "operating", "business", "营业", "开业", "上班",
    "开放", "开", "false", "0", "no", "n",
}

CLOSURE_KINDS = {
    "closure", "close", "closed", "fixed_closure", "temporary_closure",
    "temp_closure", "stop", "new_closure",
    "停办", "临时停办", "固定停办", "新增停办", "停办公告",
}
CANCEL_KINDS = {
    "cancel_makeup", "cancel", "cancel_observed", "cancel_substitute",
    "cancel_make_up", "no_makeup",
    "取消补休", "取消补", "取消假日的补休", "取消指定假日补休",
}


def parse_date(value: Any) -> date:
    if isinstance(value, date):
        return value
    if isinstance(value, (list, tuple)):
        parts = [int(part) for part in value]
        if len(parts) == 3:
            return date(parts[0], parts[1], parts[2])
        if len(parts) == 2:
            return date(2025, parts[0], parts[1])
        raise ValueError(f"Unrecognized date tuple: {value!r}")
    if isinstance(value, (int, float)):
        return date.fromordinal(int(value))
    text = str(value).strip()
    chinese = re.match(r"^\s*(\d{4})\s*年\s*(\d{1,2})\s*月\s*(\d{1,2})\s*日?\s*$", text)
    if chinese:
        return date(int(chinese.group(1)), int(chinese.group(2)), int(chinese.group(3)))
    for fmt in ("%Y-%m-%d", "%Y/%m/%d", "%Y.%m.%d", "%Y%m%d", "%m/%d/%Y", "%d/%m/%Y"):
        try:
            from datetime import datetime

            return datetime.strptime(text, fmt).date()
        except ValueError:
            continue
    raise ValueError(f"Unrecognized date value: {value!r}")


def parse_weekend(value: Any) -> frozenset[int]:
    if value is None:
        return frozenset({5, 6})
    if isinstance(value, (int, str)):
        value = [value]
    days: set[int] = set()
    for item in value:
        if isinstance(item, int):
            days.add(item % 7)
        else:
            key = str(item).strip().lower()
            if key in WEEKDAY_NAMES:
                days.add(WEEKDAY_NAMES[key])
            elif key.isdigit():
                days.add(int(key) % 7)
            else:
                raise ValueError(f"Unrecognized weekend weekday: {item!r}")
    return frozenset(days)


def parse_closed(value: Any) -> bool:
    if isinstance(value, bool):
        return value
    if isinstance(value, (int, float)):
        return int(value) == 1
    text = str(value).strip().lower()
    if text in CLOSED_WORDS:
        return True
    if text in OPEN_WORDS:
        return False
    raise ValueError(f"Unrecognized closed/open status: {value!r}")


def _pick(mapping: dict[str, Any], keys: Iterable[str], default: Any = None) -> Any:
    lowered = {str(k).strip().lower(): v for k, v in mapping.items()}
    for key in keys:
        if key.lower() in lowered:
            return lowered[key.lower()]
    for key in keys:
        for raw_key, value in mapping.items():
            if key.lower() in str(raw_key).strip().lower():
                return value
    return default


@dataclass(frozen=True)
class Holiday:
    hid: str
    date: date
    order: int
    name: str | None = None
    makeup_id: str | None = None


@dataclass(frozen=True)
class BaselineClosure:
    cid: str
    date: date
    name: str | None = None


@dataclass(frozen=True)
class Region:
    rid: str
    year: int
    holidays: tuple[Holiday, ...] = ()
    weekend: frozenset[int] = field(default_factory=lambda: frozenset({5, 6}))
    baseline_closures: tuple[BaselineClosure, ...] = ()
    name: str | None = None

    def holidays_in_order(self) -> tuple[Holiday, ...]:
        return tuple(sorted(self.holidays, key=lambda h: (h.order, h.hid)))


@dataclass(frozen=True)
class Announcement:
    aid: str
    order: int
    kind: str
    regions: tuple[str, ...]
    date: date | None = None
    dates: dict[str, date] | None = None
    target: str | None = None
    targets: dict[str, str] | None = None
    name: str | None = None

    def is_closure(self) -> bool:
        return self.kind in CLOSURE_KINDS or (self.date is not None and not self.target)

    def closure_date(self, rid: str) -> date | None:
        if self.dates and rid in self.dates:
            return self.dates[rid]
        return self.date

    def cancel_target(self, rid: str) -> str | None:
        if self.targets and rid in self.targets:
            return self.targets[rid]
        return self.target


@dataclass(frozen=True)
class Check:
    cid: str | None
    rid: str
    date: date
    closed: bool
    holder: str | None = None
    note: str | None = None


@dataclass
class Instance:
    regions: dict[str, Region]
    announcements: list[Announcement]
    checks: list[Check]
    meta: dict[str, Any] = field(default_factory=dict)

    def announcement_by_id(self) -> dict[str, Announcement]:
        return {a.aid: a for a in self.announcements}


def _normalize_holiday(raw: dict[str, Any], index: int, year: int) -> Holiday:
    hid = str(_pick(raw, ["id", "编号", "假日编号", "holiday_id", "hid", "code", "key"], index))
    raw_date = _pick(raw, ["date", "日期", "假日日期", "day", "when"])
    hdate = parse_date(raw_date) if raw_date is not None else date(year, 1, 1)
    order_raw = _pick(raw, ["order", "补休顺序", "顺序", "makeup_order", "seq", "sequence", "rank", "index"], index)
    order = int(order_raw)
    name = _pick(raw, ["name", "名称", "名字", "label", "title"])
    makeup_id = _pick(raw, ["makeup_id", "补休编号", "observed_id", "substitute_id"])
    return Holiday(hid=hid, date=hdate, order=order, name=name, makeup_id=makeup_id)


def _normalize_region(raw: dict[str, Any], index: int) -> Region:
    rid = str(_pick(raw, ["id", "编号", "地区编号", "region_id", "rid", "code", "key", "region"], f"R{index}"))
    year_raw = _pick(raw, ["year", "年份", "当年", "annual_year"])
    year = int(year_raw) if year_raw is not None else 2025
    weekend_raw = _pick(raw, ["weekend", "周末", "weekends", "nonworking", "non_working_days", "rest_days"])
    workdays_raw = _pick(raw, ["workdays", "work_days", "工作日", "working_days", "business_days"])
    if weekend_raw is not None:
        weekend = parse_weekend(weekend_raw)
    elif workdays_raw is not None:
        workdays = parse_weekend(workdays_raw)
        weekend = frozenset(set(range(7)) - set(workdays))
    else:
        weekend = frozenset({5, 6})
    name = _pick(raw, ["name", "名称", "地区名", "label"])

    holidays_raw = _pick(raw, ["holidays", "原假日", "原休", "holiday_list", "sources", "calendar", "days"], [])
    holidays: list[Holiday] = []
    if isinstance(holidays_raw, dict):
        iterable = [dict(v, **{"id": k}) if isinstance(v, dict) else {"id": k, "date": v} for k, v in holidays_raw.items()]
    else:
        iterable = holidays_raw or []
    for i, item in enumerate(iterable):
        if isinstance(item, str):
            item = {"date": item}
        holidays.append(_normalize_holiday(item, i, year))

    baseline_raw = _pick(raw, ["baseline_closures", "base_closures", "other_closures", "原有停办", "extra_closures"], [])
    baselines: list[BaselineClosure] = []
    for i, item in enumerate(baseline_raw or []):
        if isinstance(item, str):
            item = {"date": item}
        cid = str(_pick(item, ["id", "编号", "cid"], f"B{rid}-{i}"))
        baselines.append(BaselineClosure(cid=cid, date=parse_date(_pick(item, ["date", "日期"])),
                                         name=_pick(item, ["name", "名称"])))
    return Region(rid=rid, year=year, holidays=tuple(holidays), weekend=weekend,
                  baseline_closures=tuple(baselines), name=name)


def _normalize_announcement(raw: dict[str, Any], index: int) -> Announcement:
    aid = str(_pick(raw, ["id", "编号", "公告编号", "announcement_id", "aid", "code"], f"A{index}"))
    order_raw = _pick(raw, ["order", "顺序", "编号顺序", "seq", "sequence", "index", "no", "number"], index + 1)
    order = int(order_raw)
    kind_raw = str(_pick(raw, ["kind", "type", "类型", "公告类型", "effect_type", "action"], "closure")).strip()
    kind = kind_raw.lower()
    if kind in CANCEL_KINDS or "cancel" in kind or "取消" in kind_raw:
        kind = "cancel_makeup"
    elif kind in CLOSURE_KINDS or "closure" in kind or "停办" in kind_raw:
        kind = "closure"
    else:
        kind = "closure"

    regions_raw = _pick(raw, ["regions", "适用地区", "地区", "applies_to", "applies", "region_ids", "areas"], [])
    if isinstance(regions_raw, str):
        regions = tuple(r.strip() for r in regions_raw.replace("，", ",").split(",") if r.strip())
    else:
        regions = tuple(str(r) for r in (regions_raw or []))

    date_raw = _pick(raw, ["date", "日期", "停办日期", "closure_date", "day"])
    adate = parse_date(date_raw) if date_raw is not None else None

    dates_raw = _pick(raw, ["dates", "per_region_dates", "地区日期"])
    dates = None
    if isinstance(dates_raw, dict):
        dates = {str(k): parse_date(v) for k, v in dates_raw.items()}

    target_raw = _pick(raw, ["target", "target_holiday", "holiday", "holiday_id", "cancel_target",
                             "指定假日", "取消对象", "原假日编号"])
    target = str(target_raw) if target_raw is not None else None

    targets_raw = _pick(raw, ["targets", "per_region_targets"])
    targets = None
    if isinstance(targets_raw, dict):
        targets = {str(k): str(v) for k, v in targets_raw.items()}

    name = _pick(raw, ["name", "名称", "标题", "title", "label"])
    return Announcement(aid=aid, order=order, kind=kind, regions=regions, date=adate,
                        dates=dates, target=target, targets=targets, name=name)


def _normalize_check(raw: dict[str, Any], index: int) -> Check:
    cid = _pick(raw, ["id", "编号", "check_id", "cid", "表项编号"], f"C{index}")
    rid = str(_pick(raw, ["region", "region_id", "地区", "地区编号", "rid", "area"], ""))
    cdate = parse_date(_pick(raw, ["date", "日期", "核查日期", "day"]))
    status_raw = _pick(raw, ["closed", "status", "state", "停办状态", "状态", "expected_status", "expected"], True)
    if isinstance(status_raw, dict):
        status_raw = _pick(status_raw, ["closed", "status", "state"], True)
    closed = parse_closed(status_raw)
    holder_raw = _pick(raw, ["holder", "holder_holiday", "holiday", "holiday_id", "source_holiday",
                              "原假日", "原假日编号", "归属", "补休所属", "is_makeup_of"])
    holder = str(holder_raw) if holder_raw is not None and holder_raw != "" else None
    note = _pick(raw, ["note", "备注", "说明"])
    return Check(cid=str(cid), rid=rid, date=cdate, closed=closed, holder=holder,
                 note=str(note) if note is not None else None)


def normalize_instance(obj: dict[str, Any]) -> Instance:
    """Build an :class:`Instance` from a parsed archive JSON object."""
    if not isinstance(obj, dict):
        raise ValueError("Instance root must be a JSON object")

    regions_raw = _pick(obj, ["regions", "地区", "各地", "region_list", "areas", "calendars"], {})
    regions: dict[str, Region] = {}
    if isinstance(regions_raw, dict):
        entries = list(regions_raw.items())
        for i, (key, raw) in enumerate(entries):
            if isinstance(raw, dict):
                raw = dict(raw)
                raw.setdefault("id", key)
                region = _normalize_region(raw, i)
            else:
                region = _normalize_region({"id": key, "year": raw if isinstance(raw, int) else 2025}, i)
            regions[region.rid] = region
    elif isinstance(regions_raw, list):
        for i, raw in enumerate(regions_raw):
            region = _normalize_region(raw, i)
            regions[region.rid] = region
    else:
        raise ValueError("`regions` must be an object or a list")

    announcements_raw = _pick(obj, ["announcements", "公告", "候选公告", "drafts", "草案",
                                    "announcement_list", "notices"], [])
    announcements = [_normalize_announcement(raw, i) for i, raw in enumerate(announcements_raw or [])]
    announcements.sort(key=lambda a: (a.order, a.aid))

    checks_raw = _pick(obj, ["checks", "approval_tables", "approvals", "签单", "批准表",
                             "tables", "verifications", "observations", "checked"], [])
    checks: list[Check] = []
    if isinstance(checks_raw, dict):
        for table_key, table in checks_raw.items():
            table_region = table_key if not isinstance(table, dict) else _pick(
                table, ["region", "region_id", "地区"], table_key)
            rows = table if isinstance(table, list) else _pick(
                table, ["checks", "rows", "items", "entries", "dates"], [])
            for i, row in enumerate(rows or []):
                if isinstance(row, dict):
                    row = dict(row)
                    row.setdefault("region", table_region)
                else:
                    row = {"region": table_region, "date": row}
                checks.append(_normalize_check(row, len(checks)))
    elif isinstance(checks_raw, list):
        for i, raw in enumerate(checks_raw):
            checks.append(_normalize_check(raw, i))

    meta = {k: v for k, v in obj.items() if k not in {
        "regions", "地区", "announcements", "公告", "checks", "approval_tables", "签单", "tables"}}

    return Instance(regions=regions, announcements=announcements, checks=checks, meta=meta)
