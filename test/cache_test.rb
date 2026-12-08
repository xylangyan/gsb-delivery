require_relative "test_helper"

class CacheTest < Minitest::Test
  def setup
    super
    skip "Active Record only" if enumerable?
    Groupdate::Cache.enabled = false
    Groupdate::Cache.max_bytes = Groupdate::Cache::DEFAULT_MAX_BYTES
    Groupdate::Cache.clear
  end

  def teardown
    Groupdate::Cache.enabled = false
    Groupdate::Cache.max_bytes = Groupdate::Cache::DEFAULT_MAX_BYTES
    Groupdate::Cache.clear
  end

  def test_disabled_by_default
    skip if enumerable?

    create_user "2013-05-01"
    result = User.group_by_day(:created_at, series: false).count
    assert_equal 0, Groupdate::Cache.bytes
    assert_equal({Date.parse("2013-05-01") => 1}, result)
  end

  def test_repeated_query
    skip if enumerable?

    create_user "2013-05-01"
    Groupdate::Cache.enabled = true
    options = {series: false}
    first = User.group_by_day(:created_at, **options).count
    second = User.group_by_day(:created_at, **options).count
    assert_equal first, second
    assert_operator Groupdate::Cache.bytes, :>, 0
  end

  def test_different_queries
    skip if enumerable?

    create_user "2013-05-01"
    Groupdate::Cache.enabled = true
    day = User.group_by_day(:created_at, series: false).count
    month = User.group_by_month(:created_at, series: false).count
    assert_equal({Date.parse("2013-05-01") => 1}, day)
    assert_equal({Date.parse("2013-05-01") => 1}, month)
  end

  def test_returned_value_not_shared
    skip if enumerable?

    create_user "2013-05-01"
    Groupdate::Cache.enabled = true
    options = {series: false}
    first = User.group_by_day(:created_at, **options).count
    first[Date.parse("2013-05-01")] = 999
    second = User.group_by_day(:created_at, **options).count
    assert_equal 1, second[Date.parse("2013-05-01")]
  end

  def test_invalidated_by_create
    skip if enumerable?

    create_user "2013-05-01"
    Groupdate::Cache.enabled = true
    options = {series: false}
    assert_equal({Date.parse("2013-05-01") => 1}, User.group_by_day(:created_at, **options).count)
    create_user "2013-05-02"
    assert_equal(
      {Date.parse("2013-05-01") => 1, Date.parse("2013-05-02") => 1},
      User.group_by_day(:created_at, **options).count
    )
  end

  def test_invalidated_by_update
    skip if enumerable?

    create_user "2013-05-01"
    Groupdate::Cache.enabled = true
    options = {series: false}
    assert_equal({Date.parse("2013-05-01") => 1}, User.group_by_day(:created_at, **options).count)
    User.first.update_columns(created_at: Time.utc(2013, 5, 2))
    assert_equal({Date.parse("2013-05-02") => 1}, User.group_by_day(:created_at, **options).count)
  end

  def test_invalidated_by_delete
    skip if enumerable?

    create_user "2013-05-01"
    Groupdate::Cache.enabled = true
    options = {series: false}
    assert_equal({Date.parse("2013-05-01") => 1}, User.group_by_day(:created_at, **options).count)
    User.delete_all
    assert_empty User.group_by_day(:created_at, **options).count
  end

  def test_bounded
    skip if enumerable?

    Groupdate::Cache.enabled = true
    Groupdate::Cache.max_bytes = 1
    create_user "2013-05-01"
    User.group_by_day(:created_at, series: false).count
    assert_operator Groupdate::Cache.bytes, :<=, 1
  end
end
