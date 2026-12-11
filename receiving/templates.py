"""Load the receiving TTP templates and run them through the TTP engine."""

from __future__ import annotations

from pathlib import Path
from typing import Any

from ttp import ttp

TEMPLATE_DIR = Path(__file__).resolve().parent / "templates"

CANONICAL_PARENT_TEMPLATE = (TEMPLATE_DIR / "parent_canonical.ttp").read_text(
    encoding="utf-8"
)
SWAPPED_PARENT_TEMPLATE = (TEMPLATE_DIR / "parent_swapped.ttp").read_text(
    encoding="utf-8"
)
CHECK_GROUP_TEMPLATE = (TEMPLATE_DIR / "check_group.ttp").read_text(encoding="utf-8")


def run_ttp(template_text: str, data_text: str, log_level: str = "error") -> Any:
    """Parse ``data_text`` with ``template_text`` and return raw TTP results."""
    parser = ttp(data=data_text, template=template_text, log_level=log_level)
    parser.parse()
    return parser.result()


def single_group_dict(result: Any, group_name: str) -> dict[str, Any]:
    """Extract the sole top-level group dict from TTP's nested list result."""
    return result[0][0][group_name]
