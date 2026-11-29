"""报价单比对的命令行入口（与旧的单列键 ``csv-diff`` 命令并存）。"""

import json as std_json

import click

from .quote_diff import (
    QuoteDiffError,
    compare_quotes,
    load_confirmations,
    load_quote_file,
)


_DIALECTS = {"csv": "excel", "tsv": "excel-tab"}


def _load_aliases(values):
    aliases = {}
    for standard, actual in values:
        if standard in aliases and aliases[standard] != actual:
            raise click.UsageError(
                "字段 %s 的表头别名被声明成了多个值" % standard
            )
        aliases[standard] = actual
    return aliases or None


def _line_span_text(ref):
    if ref["start_line"] == ref["end_line"]:
        return "物理第 %d 行" % ref["start_line"]
    return "物理第 %d-%d 行" % (ref["start_line"], ref["end_line"])


def _render_human(result):
    documents = result["documents"]
    lines = []
    lines.append(
        "确定对应 %d 对（改价 %d 对），新增 %d 条，删除 %d 条；旧件待核 %d 条，新件待核 %d 条"
        % (
            len(result["matched"]),
            len(result["changed"]),
            len(result["added"]),
            len(result["removed"]),
            len(result["pending"]["previous"]),
            len(result["pending"]["current"]),
        )
    )
    lines.append("")
    lines.append(
        "旧件：%s（摘要 %s，%d 条）"
        % (
            documents["previous"]["name"],
            documents["previous"]["digest"][:12],
            documents["previous"]["rows"],
        )
    )
    lines.append(
        "新件：%s（摘要 %s，%d 条）"
        % (
            documents["current"]["name"],
            documents["current"]["digest"][:12],
            documents["current"]["rows"],
        )
    )

    if result["changed"]:
        lines.append("")
        lines.append("改价（仅确定对应的原行对）")
        for entry in result["changed"]:
            prev_ref = entry["previous"]
            cur_ref = entry["current"]
            lines.append(
                "  旧件原行 %d（%s） => 新件原行 %d（%s）"
                % (
                    prev_ref["position"],
                    _line_span_text(prev_ref),
                    cur_ref["position"],
                    _line_span_text(cur_ref),
                )
            )
            for field, (old_value, new_value) in entry["changes"].items():
                lines.append(
                    '    %s: "%s" => "%s"'
                    % (field, "" if old_value is None else old_value, new_value)
                )

    unchanged_matched = len(result["matched"]) - len(result["changed"])
    if unchanged_matched:
        lines.append("")
        lines.append("确定对应但无改价：%d 对" % unchanged_matched)

    if result["removed"]:
        lines.append("")
        lines.append("删除（任何情形都配不上的旧件原行）")
        for ref in result["removed"]:
            lines.append(
                "  旧件原行 %d（%s）"
                % (ref["position"], _line_span_text(ref))
            )

    if result["added"]:
        lines.append("")
        lines.append("新增（任何情形都配不上的新件原行）")
        for ref in result["added"]:
            lines.append(
                "  新件原行 %d（%s）"
                % (ref["position"], _line_span_text(ref))
            )

    lines.append("")
    lines.append(
        "待核原行：旧件 %d 条、新件 %d 条（按原行列出，见 JSON 输出的 pending）"
        % (
            len(result["pending"]["previous"]),
            len(result["pending"]["current"]),
        )
    )
    return "\n".join(lines)


@click.command(name="csv-diff-quotes")
@click.version_option()
@click.argument(
    "previous",
    type=click.Path(exists=True, file_okay=True, dir_okay=False,
                    allow_dash=False),
)
@click.argument(
    "current",
    type=click.Path(exists=True, file_okay=True, dir_okay=False,
                    allow_dash=False),
)
@click.option(
    "--key",
    "keys",
    type=str,
    multiple=True,
    required=True,
    help="组合键标准字段名，可重复给出；商品号也按文本处理",
)
@click.option(
    "--price",
    "price_field",
    type=str,
    default=None,
    help="新版单价列的标准字段名；整列缺席时原价照用",
)
@click.option(
    "--unreported",
    type=str,
    default=None,
    help="未报码；未报码与整列缺席都算未报，显式空串仍是已报值",
)
@click.option(
    "--previous-alias",
    "previous_aliases",
    type=(str, str),
    multiple=True,
    help="旧件列别名，格式：标准字段名 实际表头，可重复",
)
@click.option(
    "--current-alias",
    "current_aliases",
    type=(str, str),
    multiple=True,
    help="新件列别名，格式：标准字段名 实际表头，可重复",
)
@click.option(
    "--confirmations",
    type=click.Path(exists=True, file_okay=True, dir_okay=False),
    default=None,
    help="复核确认单 JSON；撤回确认即提交不含该条的新确认单",
)
@click.option(
    "--format",
    type=click.Choice(["csv", "tsv"]),
    default=None,
    help="强制输入格式，缺省自动嗅探",
)
@click.option("--json", "as_json", is_flag=True, help="输出 JSON")
def quote_cli(previous, current, keys, price_field, unreported,
              previous_aliases, current_aliases, confirmations, format,
              as_json):
    """按组合键与人工确认比对两份报价 CSV。"""
    dialect = _DIALECTS.get(format)
    try:
        previous_doc = load_quote_file(
            open(previous, encoding="utf-8-sig", newline=""),
            key_fields=keys,
            price_field=price_field,
            aliases=_load_aliases(previous_aliases),
            unreported=unreported,
            name=previous,
            dialect=dialect,
        )
        current_doc = load_quote_file(
            open(current, encoding="utf-8-sig", newline=""),
            key_fields=keys,
            price_field=price_field,
            aliases=_load_aliases(current_aliases),
            unreported=unreported,
            name=current,
            dialect=dialect,
        )
        confirmation_list = (
            load_confirmations(open(confirmations, encoding="utf-8"))
            if confirmations
            else ()
        )
        result = compare_quotes(
            previous_doc, current_doc, confirmations=confirmation_list
        )
    except QuoteDiffError as error:
        click.echo(error.message, err=True)
        if error.problems:
            click.echo(std_json.dumps(error.problems, ensure_ascii=False,
                                      indent=2), err=True)
        raise click.exceptions.Exit(code=1)

    if as_json:
        click.echo(std_json.dumps(result, ensure_ascii=False, indent=2))
    else:
        click.echo(_render_human(result))


if __name__ == "__main__":
    quote_cli()
