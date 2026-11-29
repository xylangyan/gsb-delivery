import json

from click.testing import CliRunner

from csv_diff.quote_cli import quote_cli


OLD_CSV = (
    "product,region,price\n"
    "001,EAST,10\n"
    "001,NORTH,30\n"
    "002,EAST,40\n"
)
NEW_CSV = (
    "product,region,Price\n"
    "001,NA,15\n"
    "001,NA,\n"
    "003,WEST,50\n"
)


def _write(tmpdir, name, content):
    path = tmpdir / name
    path.write(content)
    return str(path)


def _digests(old_path, new_path):
    from csv_diff import quote_file_digest

    with open(old_path, encoding="utf-8") as fp:
        old_digest = quote_file_digest(fp)
    with open(new_path, encoding="utf-8") as fp:
        new_digest = quote_file_digest(fp)
    return old_digest, new_digest


def test_cli_json_without_confirmation(tmpdir):
    old_path = _write(tmpdir, "old.csv", OLD_CSV)
    new_path = _write(tmpdir, "new.csv", NEW_CSV)
    result = CliRunner().invoke(
        quote_cli,
        [
            old_path, new_path,
            "--key", "product", "--key", "region",
            "--price", "price",
            "--current-alias", "price", "Price",
            "--unreported", "NA",
            "--json",
        ],
    )
    assert result.exit_code == 0, result.output
    payload = json.loads(result.output)
    assert payload["changed"] == []
    assert payload["matched"] == []
    assert [row["row"]["product"] for row in payload["removed"]] == ["002"]
    assert [row["row"]["product"] for row in payload["added"]] == ["003"]
    assert len(payload["pending"]["previous"]) == 2
    # 物理行号可回查
    assert payload["removed"][0]["start_line"] == 4


def test_cli_confirmation_and_human_output(tmpdir):
    old_path = _write(tmpdir, "old.csv", OLD_CSV)
    new_path = _write(tmpdir, "new.csv", NEW_CSV)
    old_digest, new_digest = _digests(old_path, new_path)
    confirmations = _write(
        tmpdir,
        "confirm.json",
        json.dumps(
            {
                "confirmations": [
                    {
                        "previous_digest": old_digest,
                        "previous_position": 1,
                        "current_digest": new_digest,
                        "current_position": 1,
                    }
                ]
            }
        ),
    )
    result = CliRunner().invoke(
        quote_cli,
        [
            old_path, new_path,
            "--key", "product", "--key", "region",
            "--price", "price",
            "--current-alias", "price", "Price",
            "--unreported", "NA",
            "--confirmations", confirmations,
            "--json",
        ],
    )
    assert result.exit_code == 0, result.output
    payload = json.loads(result.output)
    matched = {
        (entry["previous"]["position"], entry["current"]["position"])
        for entry in payload["matched"]
    }
    assert matched == {(1, 1), (2, 2)}
    north = next(
        entry for entry in payload["changed"]
        if entry["previous"]["position"] == 2
    )
    assert north["changes"]["price"] == ["30", ""]

    human = CliRunner().invoke(
        quote_cli,
        [
            old_path, new_path,
            "--key", "product", "--key", "region",
            "--price", "price",
            "--current-alias", "price", "Price",
            "--unreported", "NA",
            "--confirmations", confirmations,
        ],
    )
    assert human.exit_code == 0, human.output
    assert "改价" in human.output
    assert "30" in human.output and '=> ""' in human.output


def test_cli_withdrawal_recomputes(tmpdir):
    old_path = _write(tmpdir, "old.csv", OLD_CSV)
    new_path = _write(tmpdir, "new.csv", NEW_CSV)
    args = [
        old_path, new_path,
        "--key", "product", "--key", "region",
        "--price", "price",
        "--current-alias", "price", "Price",
        "--unreported", "NA",
        "--json",
    ]
    result = CliRunner().invoke(quote_cli, args)
    payload = json.loads(result.output)
    assert payload["changed"] == [] and payload["matched"] == []


def test_cli_reports_conflicting_confirmation(tmpdir):
    old_path = _write(tmpdir, "old.csv", OLD_CSV)
    new_path = _write(tmpdir, "new.csv", NEW_CSV)
    old_digest, new_digest = _digests(old_path, new_path)
    # 旧件第 1 行 EAST 对新件第 1 行（区域未报，兼容），
    # 旧件第 2 行 NORTH 又认领同一新行 => 重复认领
    confirmations = _write(
        tmpdir,
        "confirm.json",
        json.dumps(
            {
                "confirmations": [
                    {
                        "previous_digest": old_digest,
                        "previous_position": 1,
                        "current_digest": new_digest,
                        "current_position": 1,
                    },
                    {
                        "previous_digest": old_digest,
                        "previous_position": 2,
                        "current_digest": new_digest,
                        "current_position": 1,
                    },
                ]
            }
        ),
    )
    result = CliRunner().invoke(
        quote_cli,
        [
            old_path, new_path,
            "--key", "product", "--key", "region",
            "--price", "price",
            "--current-alias", "price", "Price",
            "--unreported", "NA",
            "--confirmations", confirmations,
        ],
    )
    assert result.exit_code == 1
    assert "row_claimed_twice" in result.output


def test_cli_requires_key(tmpdir):
    old_path = _write(tmpdir, "old.csv", OLD_CSV)
    new_path = _write(tmpdir, "new.csv", NEW_CSV)
    result = CliRunner().invoke(quote_cli, [old_path, new_path])
    assert result.exit_code != 0
