"""Incoming texts for the GSB1109-PERSONAL-62510 receiving scenario.

Atom values follow the question statement exactly:

* ticket ``A`` normal pairs ``a/n`` and ``b/s``, supplement ``c/e``
  -> codes ``a,b c`` and bins ``n/s\\ne``;
* the embedded check subgroup uses ``u/x`` and ``v/y``
  -> ``u+v`` and ``x:y`` with its own ``+`` / ``:`` joins;
* the second independent ticket also displays number ``A`` but has no parent
  stamp while its subgroup is stamped.
"""

from __future__ import annotations

BASIC_A_TEXT = """\
票号: A
备注: 同一备注
备注: 同一备注
普通明细 a/n
普通明细 b/s
补充明细 c/e
"""

SWAPPED_A_TEXT = """\
票号: A
备注: 同一备注
普通明细 n/a
普通明细 s/b
补充明细 e/c
"""

TICKET_A_WITH_CHECK_TEXT = """\
票号: A
备注: 检查票备注
普通明细 a/n
【检查子组】
检查组 CK-A1
检查明细 u/x
检查明细 v/y
子章: OK
【/检查子组】
普通明细 b/s
补充明细 c/e
父章: OK
"""

TICKET_A_NO_PARENT_STAMP_TEXT = """\
票号: A
备注: 独立票备注
普通明细 m/o
【检查子组】
检查组 CK-A2
检查明细 w/k
检查明细 z/l
子章: OK
【/检查子组】
普通明细 n/p
补充明细 q/r
"""

EXPECTED_BASIC_CODES = "a,b c"
EXPECTED_BASIC_BINS = "n/s\ne"
EXPECTED_CHECK_CODES = "u+v"
EXPECTED_CHECK_BINS = "x:y"
