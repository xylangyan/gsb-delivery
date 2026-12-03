"""Sign field values provisionally while a JSON stream is still fragmenting.

The receiving desk holds an authentic, possibly incomplete prefix plus a finite
plan of continuation tickets. This example reproduces two classic cases:

1. A string cut on a trailing backslash: only the common codepoint prefix can be
   signed until an actual dispatch arrives and confirms the escape.
2. An explicit ``null`` versus a field that never appears: the two must not be
   filed as the same blank.
"""

from __future__ import annotations

import json

from json_repair import ContinuationTicket, StreamSignOff


def main() -> None:
    prefix = '{"key": "val\\'
    desk = StreamSignOff(
        prefix,
        [
            ContinuationTicket("newline", 'n"}', position=len(prefix), terminal=True),
            ContinuationTicket("backslash", '\\"}', position=len(prefix), terminal=True),
        ],
    )

    report = desk.sign_off([("key",)])
    field = report.for_path(("key",))
    print("stream_stable preview:", json.dumps(report.preview, ensure_ascii=False))
    print("signable before confirmation:", json.dumps(field.signed_value, ensure_ascii=False))
    print("suffix still unconfirmed:", field.unconfirmed_suffix)
    for witness in field.witnesses:
        print("  witness", witness.dispatch_chain, "->", json.dumps(witness.value, ensure_ascii=False))

    # The newline dispatch actually arrives: narrow the plan and sign the whole value.
    sealed = desk.advance('n"}', "newline")
    confirmed = sealed.sign_off([("key",)]).for_path(("key",))
    print("after the real dispatch:", json.dumps(confirmed.signed_value, ensure_ascii=False))

    # Explicit null and an absent field are always accounted separately.
    object_prefix = '{"a": 1'
    null_vs_absent = StreamSignOff(
        object_prefix,
        [
            ContinuationTicket("null", ', "b": null}', position=len(object_prefix), terminal=True),
            ContinuationTicket("absent", "}", position=len(object_prefix), terminal=True),
        ],
    ).sign_off([("b",)])
    blank = null_vs_absent.for_path(("b",))
    print("null versus absent field status:", blank.status)
    for witness in blank.witnesses:
        print("  witness", witness.dispatch_chain, "->", witness.category, repr(witness.value))


if __name__ == "__main__":
    main()
