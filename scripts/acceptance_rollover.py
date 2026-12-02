#!/usr/bin/env python3
"""Independent acceptance checks for the GSB1109-PERSONAL-59924 rollover entry.

Runs the exact scenarios from the handover prompt against the delivered
``charset_normalizer.rollover`` API and the ``charset_normalizer.cli.rollover``
command line. Prints one line per check with PASS/FAIL and exits non-zero when
any check fails.

Usage:
    .venv/bin/python scripts/acceptance_rollover.py [--out DIR]

The script only uses the Python standard library plus the repository sources.
"""

from __future__ import annotations

import argparse
import json
import os
import subprocess
import sys
import tempfile
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parent.parent
SRC_DIR = REPO_ROOT / "src"
FIXTURE_DIR = REPO_ROOT / "tests" / "fixtures" / "rollover"

sys.path.insert(0, str(SRC_DIR))

from charset_normalizer.rollover import (  # noqa: E402
    canonical_codec,
    extract_body,
    read_two_stations,
    rollover,
)

FAILURES = 0
CHECKS = 0


def check(name: str, condition: bool, detail: str = "") -> None:
    global FAILURES, CHECKS
    CHECKS += 1
    if condition:
        print(f"  ✓ {name}")
    else:
        FAILURES += 1
        print(f"  ✗ {name}" + (f" -- {detail}" if detail else ""))


def section(title: str) -> None:
    print(f"\n=== {title} ===")


FLAGSHIP_PAGE = (FIXTURE_DIR / "legacy-comment-cp1252.html").read_bytes()
CLEAN_UTF8_PAGE = (FIXTURE_DIR / "clean-utf8-short.html").read_bytes()
LEGACY_COMMENT = b"<!-- charset=windows-1252 -->"


def scenario_one_flagship(out_dir: Path) -> None:
    section("场景一：Windows-1252 陷阱页（页首注释 + head 真声明 + €=0x80）")

    result = rollover(
        FLAGSHIP_PAGE,
        source_encoding="windows-1252",
        target_encodings=["utf-8", "iso-8859-1", "windows-1252"],
        protected_regions=[LEGACY_COMMENT],
        output_path=out_dir / "flagship-published.html",
    )

    check("三候选按序尝试后整体成功", result.ok, result.message)
    check(
        "选中第三候选 Windows-1252",
        result.selected_target == "windows-1252",
        str(result.selected_target),
    )
    check(
        "等价编码名核对为 cp1252",
        result.selected_canonical == "cp1252",
        str(result.selected_canonical),
    )
    check("只改 meta：成品与原字节一致（meta 拼写未变）", result.data == FLAGSHIP_PAGE)
    check("页首注释原字节逐字保留", LEGACY_COMMENT in (result.data or b""))
    check(
        "保护段 SHA-256 前后一致",
        result.regions[0].sha256(FLAGSHIP_PAGE)
        == result.regions[0].sha256(result.data or b""),
    )
    check(
        "发布文件已写出",
        (out_dir / "flagship-published.html").read_bytes() == FLAGSHIP_PAGE,
    )

    station_a, station_b = read_two_stations(result.data or b"")
    check(
        "旧台（CN 现成查找）从成品实际找到 cp1252",
        canonical_codec(station_a.encoding) == "cp1252",
        str(station_a.declaration_raw),
    )
    check(
        "旧台解码正文与原件一致（€）",
        station_a.body() == "<p>€</p>",
        repr(station_a.body()),
    )
    check(
        "新台（head 首个真 meta，忽略注释）找到 windows-1252",
        station_b.declaration_raw == "windows-1252",
        str(station_b.declaration_raw),
    )
    check(
        "新台解码正文与原件一致（€）",
        station_b.body() == "<p>€</p>",
        repr(station_b.body()),
    )

    utf8_attempt = result.attempts[0]
    check(
        "UTF-8 候选被两台核对拦截（旧台仍读注释的 cp1252）",
        not utf8_attempt.accepted and utf8_attempt.stage == "declaration_equivalence",
        str(utf8_attempt.stage),
    )
    check(
        "UTF-8 候选中新台读对 €、旧台读到乱码",
        utf8_attempt.station_b is not None
        and utf8_attempt.station_b.body() == "<p>€</p>"
        and utf8_attempt.station_a is not None
        and utf8_attempt.station_a.body() != "<p>€</p>",
    )

    iso_attempt = result.attempts[1]
    check(
        "ISO-8859-1 候选在编码阶段拒绝 €",
        not iso_attempt.accepted and iso_attempt.stage == "encode",
        str(iso_attempt.stage),
    )
    check(
        "报告定位到字符 U+20AC 与原字节 0x80",
        iso_attempt.detail.get("codepoint") == "U+20AC"
        and iso_attempt.detail.get("source_byte_hex") == "80",
        json.dumps(iso_attempt.detail, ensure_ascii=False),
    )
    check("未用问号或实体改写充当结果（失败候选无产物）", iso_attempt.product is None)

    print("\n  -- 撤掉最后一项许可（目标仅剩 UTF-8、ISO-8859-1）--")
    blocked_output = out_dir / "no-new-volume.html"
    blocked = rollover(
        FLAGSHIP_PAGE,
        source_encoding="cp1252",
        target_encodings=["utf-8", "iso-8859-1"],
        protected_regions=[LEGACY_COMMENT],
        output_path=blocked_output,
    )
    check("所有允许项均不合时返回失败", not blocked.ok)
    check(
        "失败原因逐项可报告（声明 + 正文编码）",
        [a.stage for a in blocked.attempts] == ["declaration_equivalence", "encode"],
    )
    check("不给新卷：目标文件未创建", not blocked_output.exists())
    report = json.dumps(blocked.to_report(), ensure_ascii=False)
    check(
        "报告 JSON 含 U+20AC 与原字节 80",
        "U+20AC" in report and '"source_byte_hex": "80"' in report,
    )


def scenario_two_clean_page(out_dir: Path) -> None:
    section("场景二：无干扰声明的 UTF-8 短页（保护段为无 charset 字样的注释）")

    protected_marker = (
        b"<!-- protected-audit-marker GSB1109-PERSONAL-59924 "
        b"keep this region verbatim -->"
    )
    result = rollover(
        CLEAN_UTF8_PAGE,
        source_encoding="utf-8",
        target_encodings=["utf-8"],
        protected_regions=["comments"],
        output_path=out_dir / "clean-utf8-published.html",
    )
    check("UTF-8 短页换卷成功", result.ok, result.message)
    check("成品逐字节等于原页（同编码同声明）", result.data == CLEAN_UTF8_PAGE)
    check("保护注释段未被改变", protected_marker in (result.data or b""))

    original_body = extract_body(CLEAN_UTF8_PAGE.decode("utf-8"))
    station_a, station_b = read_two_stations(result.data or b"")
    check(
        "旧台从成品找到 utf-8 并读回中文正文",
        canonical_codec(station_a.encoding) == "utf-8"
        and station_a.body() == original_body,
        repr(station_a.body()),
    )
    check(
        "新台从 head 真 meta 找到 utf-8 并读回中文正文",
        station_b.declaration_raw == "utf-8" and station_b.body() == original_body,
        repr(station_b.body()),
    )
    check(
        "两台正文均含『你好，世界』",
        "你好，世界" in (station_a.body() or "")
        and "你好，世界" in (station_b.body() or ""),
    )

    print("\n  -- 同一张短页再换 GB18030（多字节目标 + 声明变长 + 保护段拼接）--")
    gb_result = rollover(
        CLEAN_UTF8_PAGE,
        source_encoding="utf-8",
        target_encodings=["gb18030"],
        protected_regions=["comments"],
        output_path=out_dir / "clean-gb18030-published.html",
    )
    check("中文短页可换 GB18030", gb_result.ok, gb_result.message)
    gb_product = gb_result.data or b""
    check(
        "meta 声明改写为 gb18030 且引号保留", b'<meta charset="gb18030">' in gb_product
    )
    check("中文以 GB18030 原字节落盘", "你好，世界".encode("gb18030") in gb_product)
    check("UTF-8 中文字节已不存在", "你好，世界".encode("utf-8") not in gb_product)
    check("保护注释段在多字节换卷后仍为原字节", protected_marker in gb_product)
    gb_a, gb_b = read_two_stations(gb_product)
    check(
        "GB18030 成品两台均读回同一中文正文",
        canonical_codec(gb_a.encoding) == "gb18030"
        and gb_b.declaration_raw == "gb18030"
        and gb_a.body() == original_body
        and gb_b.body() == original_body,
        f"A={gb_a.body()!r} B={gb_b.body()!r}",
    )


def scenario_three_cli(out_dir: Path) -> None:
    section("场景三：命令行入口端到端（python -m charset_normalizer.cli.rollover）")

    env = dict(os.environ)
    env["PYTHONPATH"] = str(SRC_DIR) + os.pathsep + env.get("PYTHONPATH", "")

    success_output = out_dir / "cli-flagship.html"
    success_report = out_dir / "cli-report.json"
    proc = subprocess.run(
        [
            sys.executable,
            "-m",
            "charset_normalizer.cli.rollover",
            str(FIXTURE_DIR / "legacy-comment-cp1252.html"),
            "--source-encoding",
            "windows-1252",
            "--targets",
            "utf-8,iso-8859-1,windows-1252",
            "--protect-comments",
            "--output",
            str(success_output),
            "--report",
            str(success_report),
        ],
        capture_output=True,
        text=True,
        env=env,
        cwd=str(REPO_ROOT),
        timeout=60,
    )
    check("CLI 成功退出码为 0", proc.returncode == 0, proc.stderr + proc.stdout)
    check(
        "CLI 发布文件与原字节一致",
        success_output.exists() and success_output.read_bytes() == FLAGSHIP_PAGE,
    )
    report_payload = json.loads(success_report.read_text(encoding="utf-8"))
    check(
        "CLI 报告选中 windows-1252",
        report_payload["ok"] is True
        and report_payload["selected"]["target_encoding"] == "windows-1252",
    )

    station_a, station_b = read_two_stations(success_output.read_bytes())
    check(
        "CLI 成品经旧台复核正文为 €",
        station_a.body() == "<p>€</p>",
        repr(station_a.body()),
    )
    check(
        "CLI 成品经新台复核正文为 €",
        station_b.body() == "<p>€</p>",
        repr(station_b.body()),
    )
    check(
        "CLI 成品中注释保护段仍为原字节", LEGACY_COMMENT in success_output.read_bytes()
    )

    failure_output = out_dir / "cli-no-volume.html"
    proc_fail = subprocess.run(
        [
            sys.executable,
            "-m",
            "charset_normalizer.cli.rollover",
            str(FIXTURE_DIR / "legacy-comment-cp1252.html"),
            "-s",
            "cp1252",
            "-t",
            "utf-8,iso-8859-1",
            "--protect",
            f"literal:{LEGACY_COMMENT.decode('ascii')}",
            "--output",
            str(failure_output),
            "--json",
        ],
        capture_output=True,
        text=True,
        env=env,
        cwd=str(REPO_ROOT),
        timeout=60,
    )
    check(
        "CLI 全部候选不合时退出码为 3",
        proc_fail.returncode == 3,
        proc_fail.stderr + proc_fail.stdout,
    )
    check("CLI 失败时不写新卷", not failure_output.exists())
    try:
        payload = json.loads(proc_fail.stdout)
        check(
            "CLI --json 报告含两类不相容原因",
            [a["rejected_at"] for a in payload["attempts"]]
            == ["declaration_equivalence", "encode"],
        )
    except json.JSONDecodeError as exc:
        check("CLI --json 输出可解析", False, str(exc))

    help_proc = subprocess.run(
        [sys.executable, "-m", "charset_normalizer.cli.rollover", "--help"],
        capture_output=True,
        text=True,
        env=env,
        cwd=str(REPO_ROOT),
        timeout=60,
    )
    check(
        "CLI --help 可用",
        help_proc.returncode == 0 and "targets" in help_proc.stdout,
        help_proc.stderr,
    )


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument(
        "--out", default=None, help="Directory for artifact files (default: temp dir)."
    )
    args = parser.parse_args()

    out_dir = (
        Path(args.out)
        if args.out
        else Path(tempfile.mkdtemp(prefix="gsb1109-acceptance-"))
    )
    out_dir.mkdir(parents=True, exist_ok=True)
    print(f"工作目录: {REPO_ROOT}")
    print(f"产物目录: {out_dir}")
    print(f"Python: {sys.version.split()[0]}")

    scenario_one_flagship(out_dir)
    scenario_two_clean_page(out_dir)
    scenario_three_cli(out_dir)

    print(f"\n验收结果：检查项 {CHECKS}，失败 {FAILURES}")
    if FAILURES == 0:
        print(
            "全部验收通过：两台按各自成品声明读回同一正文；注释保护段原字节未变；"
            "候选按序试到第一份合格才发布；全部不合时给出字节/声明/正文级报告且不产新卷。"
        )
        return 0
    print("存在失败检查，请查看上方 ✗ 行。")
    return 1


if __name__ == "__main__":
    raise SystemExit(main())
