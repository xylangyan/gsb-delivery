require "bundler/setup"
require "minitest/autorun"
require "active_record"
require "active_support/core_ext/array/extract_options"
require_relative "../lib/strong_migrations"

# Database-independent coverage for the safe_by_default path of
# change_column_null. A small connection double supplies check constraints, so
# this runs without Postgres. The real adapter path is covered by
# safe_by_default_test.rb when a database is available.
class SafeChangeColumnNullTest < Minitest::Test
  def setup
    StrongMigrations.safe_by_default = true
  end

  def teardown
    StrongMigrations.safe_by_default = false
  end

  def test_quoted_column_check_is_not_evidence_for_another_column
    constraints = [double_constraint("users", %("a b" IS NOT NULL), "space_check", true)]

    steps = run_change(constraints, :users, :qty)
    names = steps.select { |step| step.first == :add_check_constraint }.map { |step| step[2][:name] }

    refute_empty names
    refute_equal "space_check", names.first
  end

  def test_check_on_the_quoted_column_is_evidence
    constraints = [double_constraint("users", %("a b" IS NOT NULL), "space_check", true)]

    steps, ran = run_change(constraints, :users, "a b", record_run: true)

    assert_empty steps
    assert ran
  end

  def test_same_column_validated_check_is_evidence
    constraints = [double_constraint("users", "price IS NOT NULL", "test", true), double_constraint("users", "qty IS NOT NULL", "qty_check", true)]

    steps, ran = run_change(constraints, :users, :qty, record_run: true)

    assert_empty steps
    assert ran
  end

  def test_check_on_another_column_is_not_evidence
    constraints = [double_constraint("users", "price IS NOT NULL", "test", true)]

    steps = run_change(constraints, :users, :qty)
    names = steps.select { |step| step.first == :add_check_constraint }.map { |step| step[2][:name] }

    refute_empty names
    assert_match(/\Astrong_migrations_[0-9a-f]+_null\z/, names.first)
  end

  def test_same_named_constraint_on_another_table_is_not_evidence
    constraints = [double_constraint("other.users", "qty IS NOT NULL", "other_qty", true)]

    steps = run_change(constraints, :users, :qty)
    names = steps.select { |step| step.first == :remove_check_constraint }.map { |step| step[2][:name] }

    refute_empty names
    refute_equal "other_qty", names.first
    assert_equal ["other_qty"], constraints.map(&:name)
  end

  def test_resume_from_interrupted_add
    constraints = [double_constraint("users", "price IS NOT NULL", "test", true)]
    first_steps = run_change(constraints, :users, :qty)
    helper_name = first_steps.find { |step| step.first == :add_check_constraint }[2][:name]

    # simulate a process exit right after adding the auxiliary constraint
    constraints << double_constraint("users", "qty IS NOT NULL", helper_name, false)

    second_steps = run_change(constraints, :users, :qty)
    refute steps_include_add?(second_steps)

    assert_equal :validate_check_constraint, second_steps[0].first
    assert_equal helper_name, second_steps[0][2][:name]
    assert_equal :change_column_null, second_steps[1].first
    assert_equal :remove_check_constraint, second_steps[2].first
    assert_equal helper_name, second_steps[2][2][:name]
    assert_equal ["test", helper_name], constraints.map(&:name)
  end

  def test_validated_helper_is_not_validated_again
    constraints = [double_constraint("users", "price IS NOT NULL", "test", true)]
    first_steps = run_change(constraints, :users, :qty)
    helper_name = first_steps.find { |step| step.first == :add_check_constraint }[2][:name]
    constraints << double_constraint("users", "qty IS NOT NULL", helper_name, true)

    second_steps = run_change(constraints, :users, :qty)

    refute second_steps.any? { |step| step.first == :validate_check_constraint }
    assert_equal :change_column_null, second_steps[0].first
    assert_equal :remove_check_constraint, second_steps[1].first
    assert_equal helper_name, second_steps[1][2][:name]
  end

  def test_same_named_constraint_with_different_definition_is_not_ours
    constraints = [double_constraint("users", "price IS NOT NULL", "test", true)]
    first_steps = run_change(constraints, :users, :qty)
    helper_name = first_steps.find { |step| step.first == :add_check_constraint }[2][:name]

    constraints << double_constraint("users", "note IS NOT NULL", helper_name, true)

    second_steps = run_change(constraints, :users, :qty)
    new_name = second_steps.find { |step| step.first == :add_check_constraint }[2][:name]

    refute_equal helper_name, new_name
    assert_equal ["test", helper_name], constraints.map(&:name)
  end

  def test_auxiliary_name_fits_adapter_limit
    limit = 27
    name = name_for_limit(limit)

    assert_operator name.bytesize, :<=, limit
    assert_match(/\Astrong_migrations_[0-9a-f]+_null\z/, name)

    other = name_for_limit(limit, variant: 1)
    assert_operator other.bytesize, :<=, limit
    refute_equal name, other
  end

  def test_names_are_stable_across_calls
    first = name_for(:users, :qty)
    second = name_for(:users, :qty)

    assert_equal first, second
    refute_equal first, name_for(:users, :name)
  end

  def test_without_safe_by_default_uses_advisory
    StrongMigrations.safe_by_default = false
    constraints = [double_constraint("users", "price IS NOT NULL", "test", true)]

    error = assert_raises(StrongMigrations::UnsafeMigration) do
      run_change(constraints, :users, :qty)
    end

    assert_match "change_column_null", error.message
  end

  private

  DoubleConstraint = Struct.new(:table_name, :expression, :options) do
    def name
      options[:name]
    end

    def validate?
      options[:validate]
    end
  end

  class DoubleConnection
    attr_reader :constraints

    def initialize(constraints)
      @constraints = constraints
    end

    def adapter_name
      "PostgreSQL"
    end

    def quote_column_name(value)
      %("#{value}")
    end

    def quote_table_name(value)
      value.to_s
    end

    def current_schema
      "public"
    end

    # Model Active Record's behavior of matching by table name across the
    # search path, including same-named tables in other schemas.
    def check_constraints(table)
      name = table.to_s.split(".").last
      constraints.select { |constraint| constraint.table_name.to_s.split(".").last == name }
    end

    def check_constraint_options(_table, _expression, options)
      options.merge(name: "chk_rails_double")
    end

    def pool
      Struct.new(:db_config).new(Struct.new(:name).new(:primary))
    end

    def open_transactions
      0
    end

    def select_all(sql)
      if sql.to_s.include?("server_version_num")
        [{"server_version_num" => "160000"}]
      elsif sql.to_s.include?("SHOW lock_timeout")
        [{"lock_timeout" => "0"}]
      else
        []
      end
    end

    def execute(_sql)
    end

    def begin_db_transaction
    end

    def commit_db_transaction
    end
  end

  class DoubleMigration
    attr_reader :connection, :steps

    def initialize(connection)
      @connection = connection
      @steps = []
    end

    def version
      123
    end

    def reverting?
      false
    end

    def say(_message)
    end

    def stop!(message, header:)
      raise StrongMigrations::UnsafeMigration, message
    end

    def reversible
      direction = Struct.new(:up_block, :down_block) do
        def up(&block)
          self.up_block = block
        end

        def down(&block)
          self.down_block = block
        end
      end.new

      yield direction
      direction.up_block&.call
    end

    def method_missing(method, *args, **options)
      steps << [method, args, options]
    end

    def respond_to_missing?(method, include_private = false)
      true
    end
  end

  def double_constraint(table, expression, name, validated)
    DoubleConstraint.new(table, expression, {name: name, validate: validated})
  end

  def run_change(constraints, table, column, record_run: false)
    connection = DoubleConnection.new(constraints)
    migration = DoubleMigration.new(connection)
    checker = StrongMigrations::Checker.new(migration)
    checker.direction = :up
    ran = false

    catch(:safe) do
      checker.perform(:change_column_null, table, column, false) do
        ran = true
      end
    end

    record_run ? [migration.steps, ran] : migration.steps
  end

  def steps_include_add?(steps)
    steps.any? { |step| step.first == :add_check_constraint }
  end

  def name_for(table, column)
    steps = run_change([], table, column)
    steps.find { |step| step.first == :add_check_constraint }[2][:name]
  end

  def name_for_limit(limit, variant: 0)
    checker = StrongMigrations::Checker.new(DoubleMigration.new(DoubleConnection.new([])))
    adapter = StrongMigrations::Adapters::PostgreSQLAdapter.new(checker)
    adapter.define_singleton_method(:max_constraint_name_length) { limit }
    checker.define_singleton_method(:adapter) { adapter }

    checker.send(:helper_check_constraint_name, :users, :qty, variant)
  end
end
