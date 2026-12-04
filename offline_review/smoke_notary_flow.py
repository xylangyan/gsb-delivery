#!/usr/bin/env python3
"""GSB1109-PERSONAL-59997 — 普通 Notebook 审签读写照旧的冒烟复核。

使用一次性临时 data_dir（内含本次随机生成的临时 secret 与 nbsignatures.db），
不接触资料室真实密钥/数据库，不运行 Notebook 单元格。验证未修改的
nbformat.sign.NotebookNotary 的 sign -> check(True) -> unsign -> check(False)
链路在本次复核环境中保持可用。

运行：.venv/bin/python offline_review/smoke_notary_flow.py
"""

from __future__ import annotations

import sys
import tempfile
from pathlib import Path

WORKSPACE = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(WORKSPACE))

import nbformat  # noqa: E402
from nbformat.sign import NotebookNotary  # noqa: E402


def main() -> int:
    data_dir = tempfile.mkdtemp(prefix="gsb59997-notary-smoke-")
    nb = nbformat.v4.new_notebook()
    nb.cells.append(nbformat.v4.new_code_cell(source="print('archive review smoke')"))

    with NotebookNotary(data_dir=data_dir) as notary:
        assert notary.algorithm == "sha256"
        assert Path(data_dir, "nbsignatures.db").exists()
        assert not notary.check_signature(nb), "fresh notebook must be untrusted"
        notary.sign(nb)
        assert notary.check_signature(nb), "signed notebook must verify True"
        # Re-sign is idempotent at the store level (existing key -> last_seen UPDATE).
        notary.sign(nb)
        assert notary.check_signature(nb)
        notary.unsign(nb)
        assert not notary.check_signature(nb), "unsigned notebook must verify False"
        notary.unsign(nb)  # remove must not raise when absent

    db = Path(data_dir, "nbsignatures.db")
    print(f"SMOKE OK: sign/check/unsign round-trip passed; temp data_dir={data_dir}")
    print(f"sqlite db present after close: {db.exists()} ({db.stat().st_size} bytes)")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
