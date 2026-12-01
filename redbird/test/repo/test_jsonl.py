
import json
from typing import Optional

from redbird.repos import JSONLinesRepo
from pydantic import BaseModel


class Item(BaseModel):
    id: str
    name: str
    age: Optional[int]


def test_filecontent(tmp_path):
    file = tmp_path / "test.jsonl"
    repo = JSONLinesRepo(filename=file, model=Item)

    repo.add(Item(id="a", name="Jack", age=20))
    repo.add(Item(id="b", name="John"))
    repo.add(Item(id="c", name="James", age=30))

    lines = file.read_text(encoding="UTF-8").splitlines()
    assert lines == [
        '{"id": "a", "name": "Jack", "age": 20}',
        '{"id": "b", "name": "John", "age": null}',
        '{"id": "c", "name": "James", "age": 30}',
    ]
    assert [json.loads(line)["id"] for line in lines] == ["a", "b", "c"]

    repo.filter_by(id="b").update(age=40)
    assert [json.loads(line) for line in file.read_text(encoding="UTF-8").splitlines()] == [
        {"id": "a", "name": "Jack", "age": 20},
        {"id": "b", "name": "John", "age": 40},
        {"id": "c", "name": "James", "age": 30},
    ]

    repo.filter_by(id="b").delete()
    assert [json.loads(line)["id"] for line in file.read_text(encoding="UTF-8").splitlines()] == ["a", "c"]

    repo.filter_by().delete()
    assert file.read_text(encoding="UTF-8") == ""


def test_none_read(tmp_path):
    file = tmp_path / "test.jsonl"
    repo = JSONLinesRepo(filename=file, model=Item)

    assert [] == repo.filter_by().all()
    assert file.exists()


def test_order_is_line_order(tmp_path):
    file = tmp_path / "order.jsonl"
    repo = JSONLinesRepo(filename=file)
    for transfer_id in ["DB-1", "DB-2", "DB-3", "DB-4"]:
        repo.add({"transfer_id": transfer_id, "region": "华东"})

    # The physical line order is the returned order (stable pagination)
    assert [item["transfer_id"] for item in repo.filter_by().all()] == ["DB-1", "DB-2", "DB-3", "DB-4"]
    assert [item["transfer_id"] for item in repo.filter_by(region="华东").limit(2)] == ["DB-1", "DB-2"]
    assert [item["transfer_id"] for item in repo.filter_by(region="华东").all()[1:3]] == ["DB-2", "DB-3"]


def test_missing_null_empty_are_distinct(tmp_path):
    file = tmp_path / "states.jsonl"
    file.write_text(
        "\n".join([
            json.dumps({"id": "missing-key"}),
            json.dumps({"id": "explicit-null", "location": None}),
            json.dumps({"id": "blank", "location": ""}),
            json.dumps({"id": "bin", "location": "B-07-03"}),
        ]) + "\n",
        encoding="UTF-8",
    )
    repo = JSONLinesRepo(filename=file)

    items = {item["id"]: item for item in repo.filter_by().all()}
    assert "location" not in items["missing-key"]
    assert items["explicit-null"]["location"] is None
    assert items["blank"]["location"] == ""
    assert items["bin"]["location"] == "B-07-03"

    # Query matching: None matches the explicit null and the missing key
    # (QueryMatcher maps KeyError to None) but NOT the empty string.
    assert {item["id"] for item in repo.filter_by(location=None).all()} == {
        "missing-key", "explicit-null"
    }
    assert [item["id"] for item in repo.filter_by(location="B-07-03").all()] == ["bin"]


def test_dict_operations(tmp_path):
    file = tmp_path / "dict.jsonl"
    repo = JSONLinesRepo(filename=file)

    repo.add(dict(id="a", name="Jack", age=20))
    repo.add(dict(id="b", name="Jack"))
    repo.add(dict(id="c", name="James", age=30))

    assert repo.filter_by().all() == [
        dict(id="a", name="Jack", age=20),
        dict(id="b", name="Jack"),
        dict(id="c", name="James", age=30),
    ]
    assert repo.filter_by(name="Jack").all() == [
        dict(id="a", name="Jack", age=20),
        dict(id="b", name="Jack"),
    ]
    assert repo.filter_by(age=30).all() == [dict(id="c", name="James", age=30)]
    assert repo.filter_by(age="30").all() == []

    repo.filter_by(name="Jack").update(age=50)
    assert repo.filter_by().all() == [
        dict(id="a", name="Jack", age=50),
        dict(id="b", name="Jack", age=50),
        dict(id="c", name="James", age=30),
    ]

    repo.filter_by(name="Jack").delete()
    assert repo.filter_by().all() == [dict(id="c", name="James", age=30)]


def test_operation_in_query(tmp_path):
    from redbird.oper import in_

    file = tmp_path / "op.jsonl"
    repo = JSONLinesRepo(filename=file)
    for row in [
        {"id": "1", "region": "华东", "location": "B-07-03"},
        {"id": "2", "region": "华东", "location": ""},
        {"id": "3", "region": "华东"},
        {"id": "4", "region": "华南", "location": "B-07-03"},
    ]:
        repo.add(row)

    result = repo.filter_by(region="华东", location=in_([None, "B-07-03"]))
    # Faithful JSON loading keeps "" distinct: the blank row is not matched
    assert [item["id"] for item in result.all()] == ["1", "3"]
    assert result.limit(1) == [{"id": "1", "region": "华东", "location": "B-07-03"}]
    assert result.count() == 2
