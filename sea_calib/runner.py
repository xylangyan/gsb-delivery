"""Orchestration: materialise a profile fixture, run the analyzer, collect
point-query provenance."""

from __future__ import annotations

from dataclasses import dataclass
from pathlib import Path

from .engine import AnalysisResult, Analyzer
from .scenario import POINT_STATIONS, PROFILE_ORDER, build_spec, load_fixture, write_fixture


@dataclass
class ProfileReport:
    profile: str
    data_dir: Path
    info: dict
    result: AnalysisResult
    point_stations: list[str]


def run_profile(
    profile: str,
    workspace_root: str | Path = ".",
    data_root: str | Path | None = None,
    backend: str = "auto",
    rebuild: bool = True,
) -> ProfileReport:
    root = Path(workspace_root)
    base = Path(data_root) if data_root is not None else root / "scenario_data"
    data_dir = base / profile

    spec = build_spec(profile)
    if rebuild:
        info = write_fixture(spec, data_dir, backend=backend)
    else:
        info = {"requested": backend}

    loaded_spec, directory, cold_store, load_info = load_fixture(data_dir, backend=backend)
    info.update({key: value for key, value in load_info.items() if key not in info})
    info["served_by"] = load_info.get("served_by", info.get("served_by"))

    analyzer = Analyzer(loaded_spec, directory, cold_store)
    result = analyzer.analyze()
    result.points = analyzer.attach_points(POINT_STATIONS[profile])
    directory.close()

    return ProfileReport(
        profile=profile,
        data_dir=data_dir,
        info=info,
        result=result,
        point_stations=list(POINT_STATIONS[profile]),
    )


def run_all(
    workspace_root: str | Path = ".",
    data_root: str | Path | None = None,
    backend: str = "auto",
) -> list[ProfileReport]:
    return [
        run_profile(profile, workspace_root=workspace_root, data_root=data_root, backend=backend)
        for profile in PROFILE_ORDER
    ]
