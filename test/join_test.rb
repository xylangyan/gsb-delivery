require_relative "test_helper"

class JoinTest < Minitest::Test
  def test_inner_join
    df = Rover::DataFrame.new({
      a: [1, 2, 3],
      b: ["one", "two", "three"]
    })

    other_df = Rover::DataFrame.new({
      a: [1, 1, 2],
      c: ["c1", "c2", "c3"]
    })

    expected = Rover::DataFrame.new({
      a: [1, 1, 2],
      b: ["one", "one", "two"],
      c: ["c1", "c2", "c3"]
    })

    assert_equal expected, df.inner_join(other_df)
  end

  def test_inner_join_on_hash
    df = Rover::DataFrame.new({
      a: [1, 2, 3],
      b: ["one", "two", "three"]
    })

    other_df = Rover::DataFrame.new({
      a2: [1, 1, 2],
      c: ["c1", "c2", "c3"]
    })

    expected = Rover::DataFrame.new({
      a: [1, 1, 2],
      b: ["one", "one", "two"],
      a2: [1, 1, 2],
      c: ["c1", "c2", "c3"]
    })

    assert_equal expected, df.inner_join(other_df, on: {a: :a2})
  end

  def test_inner_join_empty
    df = Rover::DataFrame.new({
      a: [1, 2, 3],
      b: ["one", "two", "three"]
    })

    other_df = Rover::DataFrame.new({
      a: [4],
      c: ["c1"]
    })

    result = df.inner_join(other_df)
    assert_equal 0, result.size
    assert_equal ["a", "b", "c"], result.keys
  end

  def test_inner_join_nil
    df = Rover::DataFrame.new({
      a: [1, 2, 3],
      b: [nil, nil, nil]
    }, types: {b: :object})

    other_df = Rover::DataFrame.new({
      a: [1, 1, 2]
    })

    expected = Rover::DataFrame.new({
      a: [1, 1, 2],
      b: [nil, nil, nil]
    }, types: {b: :object})

    assert_equal expected, df.inner_join(other_df)
  end

  def test_inner_join_on_bad
    df = Rover::DataFrame.new({
      a: [1, 2, 3],
      b: ["one", "two", "three"]
    })

    error = assert_raises(ArgumentError) do
      df.inner_join(df, on: :bad)
    end
    assert_equal "Missing keys: bad", error.message
  end

  def test_left_join
    df = Rover::DataFrame.new({
      a: [1, 2, 3],
      b: ["one", "two", "three"]
    })

    other_df = Rover::DataFrame.new({
      a: [1, 1, 2],
      c: ["c1", "c2", "c3"]
    })

    expected = Rover::DataFrame.new({
      a: [1, 1, 2, 3],
      b: ["one", "one", "two", "three"],
      c: ["c1", "c2", "c3", nil]
    })

    assert_equal expected, df.left_join(other_df)
  end

  def test_left_join_shared_column_is_key_by_default
    df = Rover::DataFrame.new({
      sku: ["s1"],
      shippable: [true]
    })

    other_df = Rover::DataFrame.new({
      sku: ["s1"],
      shippable: [false]
    })

    # shippable is used as a join key by default, so the rows do not match
    expected = Rover::DataFrame.new({
      sku: ["s1"],
      shippable: [true]
    })

    assert_equal expected, df.left_join(other_df)
  end

  def test_left_join_overwrite
    df = Rover::DataFrame.new({
      sku: ["s1", "s2", "s3"],
      shippable: [true, true, true]
    })

    other_df = Rover::DataFrame.new({
      sku: ["s1", "s2"],
      shippable: [false, nil]
    })

    # false overwrites, nil clears, unmatched left row keeps its value
    expected = Rover::DataFrame.new({
      sku: ["s1", "s2", "s3"],
      shippable: [false, nil, true]
    })

    assert_equal expected, df.left_join(other_df, overwrite: :shippable)
  end

  def test_left_join_overwrite_with_on
    df = Rover::DataFrame.new({
      sku: ["s1", "s2"],
      shippable: [true, true]
    })

    other_df = Rover::DataFrame.new({
      sku: ["s1"],
      shippable: [nil]
    }, types: {shippable: :object})

    expected = Rover::DataFrame.new({
      sku: ["s1", "s2"],
      shippable: [nil, true]
    }, types: {shippable: :object})

    assert_equal expected, df.left_join(other_df, on: "sku", overwrite: ["shippable"])
  end

  def test_left_join_overwrite_column_missing
    df = Rover::DataFrame.new({
      sku: ["s1", "s2"],
      shippable: [true, true]
    })

    other_df = Rover::DataFrame.new({
      sku: ["s1"],
      note: ["n1"]
    })

    # right frame does not have the column, so a match does not clear it
    expected = Rover::DataFrame.new({
      sku: ["s1", "s2"],
      shippable: [true, true],
      note: ["n1", nil]
    })

    assert_equal expected, df.left_join(other_df, overwrite: :shippable)
  end

  def test_left_join_overwrite_multiple_matches
    df = Rover::DataFrame.new({
      sku: ["s1"],
      shippable: [true]
    })

    other_df = Rover::DataFrame.new({
      sku: ["s1", "s1"],
      shippable: [false, nil],
      note: ["r1", "r2"]
    })

    # one result row per matched right row, tagged by its own note
    expected = Rover::DataFrame.new({
      sku: ["s1", "s1"],
      shippable: [false, nil],
      note: ["r1", "r2"]
    })

    assert_equal expected, df.left_join(other_df, overwrite: :shippable)
  end

  def test_inner_join_overwrite
    df = Rover::DataFrame.new({
      sku: ["s1", "s2"],
      shippable: [true, true]
    })

    other_df = Rover::DataFrame.new({
      sku: ["s1"],
      shippable: [false]
    })

    expected = Rover::DataFrame.new({
      sku: ["s1"],
      shippable: [false]
    })

    assert_equal expected, df.inner_join(other_df, overwrite: :shippable)
  end

  def test_left_join_overwrite_no_keys
    df = Rover::DataFrame.new({
      a: [1, 2, 3]
    })

    error = assert_raises(ArgumentError) do
      df.left_join(df, overwrite: :a)
    end
    assert_equal "No keys", error.message
  end

  def test_left_join_overwrite_bad
    df = Rover::DataFrame.new({
      a: [1, 2, 3]
    })

    error = assert_raises(ArgumentError) do
      df.left_join(df, overwrite: 1)
    end
    assert_equal "Key must be a String or Symbol, given Integer", error.message
  end
end
