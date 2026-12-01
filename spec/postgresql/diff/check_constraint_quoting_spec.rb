# frozen_string_literal: true

describe 'Ridgepole::Client.diff check constraint quote normalization' do
  before do
    allow(Ridgepole::ConnectionAdapters).to receive(:postgresql?).and_return(true)
  end

  subject { Ridgepole::Client }

  # The archive table constraint admits only two raw customer flags. One
  # flag value contains a double quote inside the string literal ('A"B').
  # The comparison must treat quotation marks around column identifiers as
  # insignificant style, while quote characters that are part of a string
  # value are real data and must not be normalized away.

  context 'when the old and new rules differ only by optional double quotes around status' do
    let(:actual_dsl) do
      <<-RUBY
        create_table "archive_records", force: :cascade do |t|
          t.string "status", null: false
          t.check_constraint "status IN ('active', 'archived')", name: "archive_status_check"
        end
      RUBY
    end

    let(:expected_dsl) do
      <<-RUBY
        create_table "archive_records", force: :cascade do |t|
          t.string "status", null: false
          t.check_constraint "\\"status\\" IN ('active', 'archived')", name: "archive_status_check"
        end
      RUBY
    end

    it 'produces an empty plan' do
      delta = subject.diff(actual_dsl, expected_dsl)
      expect(delta).to_not be_differ
      expect(delta.script).to be_empty
    end

    it 'is also empty when the quote style is swapped in the other direction' do
      delta = subject.diff(expected_dsl, actual_dsl)
      expect(delta).to_not be_differ
      expect(delta.script).to be_empty
    end

    it 'has no repeated action when the same definition is compared again' do
      delta = subject.diff(expected_dsl, expected_dsl)
      expect(delta).to_not be_differ
      expect(delta.script).to be_empty
    end
  end

  context 'when the string value A"B is replaced by AB' do
    # The `actual_dsl` expression is written in the shape produced by the
    # PostgreSQL dump path (pg_get_constraintdef pretty output with the
    # IN list deparsed as ANY (ARRAY[...]) and ::text casts).
    let(:actual_dsl) do
      <<-RUBY
        create_table "archive_records", force: :cascade do |t|
          t.text "customer_flag", null: false
          t.check_constraint "customer_flag = ANY (ARRAY['A\\"B'::text, 'C'::text])", name: "archive_customer_flag_check"
        end
      RUBY
    end

    let(:expected_dsl) do
      <<-RUBY
        create_table "archive_records", force: :cascade do |t|
          t.text "customer_flag", null: false
          t.check_constraint "customer_flag = ANY (ARRAY['AB'::text, 'C'::text])", name: "archive_customer_flag_check"
        end
      RUBY
    end

    it 'reports the expression value change instead of ignoring the embedded quote' do
      delta = subject.diff(actual_dsl, expected_dsl)
      expect(delta).to be_differ

      script = delta.script
      expect(script).to include('remove_check_constraint("archive_records"')
      expect(script).to include('add_check_constraint("archive_records"')
      expect(script).to match(/ARRAY\['A\\"B'::text/)
      expect(script).to match(/ARRAY\['AB'::text/)
    end

    it 'does not confuse the embedded quote with identifier quoting on the same expression' do
      changed = subject.diff(
        <<-RUBY,
          create_table "archive_records", force: :cascade do |t|
            t.text "customer_flag", null: false
            t.check_constraint "\\"customer_flag\\" = 'A\\"B'", name: "archive_customer_flag_check"
          end
        RUBY
        <<-RUBY
          create_table "archive_records", force: :cascade do |t|
            t.text "customer_flag", null: false
            t.check_constraint "customer_flag = 'AB'", name: "archive_customer_flag_check"
          end
        RUBY
      )

      expect(changed).to be_differ
      expect(changed.script).to include('remove_check_constraint("archive_records"')
      expect(changed.script).to include('add_check_constraint("archive_records"')
    end

    it 'is idempotent once the new value definition is compared with itself' do
      delta = subject.diff(expected_dsl, expected_dsl)
      expect(delta).to_not be_differ
      expect(delta.script).to be_empty
    end
  end

  context 'when an existing NOT VALID check constraint is changed to validated' do
    let(:actual_dsl) do
      <<-RUBY
        create_table "archive_records", force: :cascade do |t|
          t.string "status", null: false
          t.check_constraint "status IN ('active', 'archived')", name: "archive_status_check", validate: false
        end
      RUBY
    end

    let(:expected_dsl) do
      <<-RUBY
        create_table "archive_records", force: :cascade do |t|
          t.string "status", null: false
          t.check_constraint "status IN ('active', 'archived')", name: "archive_status_check"
        end
      RUBY
    end

    it 'emits VALIDATE CONSTRAINT only instead of DROP plus re-ADD' do
      delta = subject.diff(actual_dsl, expected_dsl)
      expect(delta).to be_differ
      expect(delta.script).to match_ruby(<<-RUBY)
        validate_check_constraint("archive_records", name: "archive_status_check")
      RUBY
      expect(delta.script).to_not include('remove_check_constraint')
      expect(delta.script).to_not include('add_check_constraint')
    end

    it 'keeps the validate-only plan when the expression also has redundant identifier quotes' do
      quoted_expected = <<-RUBY
        create_table "archive_records", force: :cascade do |t|
          t.string "status", null: false
          t.check_constraint "\\"status\\" IN ('active', 'archived')", name: "archive_status_check"
        end
      RUBY

      delta = subject.diff(actual_dsl, quoted_expected)
      expect(delta).to be_differ
      expect(delta.script).to include('validate_check_constraint("archive_records", name: "archive_status_check")')
      expect(delta.script).to_not include('remove_check_constraint')
      expect(delta.script).to_not include('add_check_constraint')
    end
  end

  context 'with nested parentheses around conditions' do
    let(:quoted_dsl) do
      <<-RUBY
        create_table "archive_records", force: :cascade do |t|
          t.string "status", null: false
          t.check_constraint "((\\"status\\" = 'A\\"B') OR (\\"status\\" = 'C'))", name: "archive_nested_check"
        end
      RUBY
    end

    let(:unquoted_dsl) do
      <<-RUBY
        create_table "archive_records", force: :cascade do |t|
          t.string "status", null: false
          t.check_constraint "((status = 'A\\"B') OR (status = 'C'))", name: "archive_nested_check"
        end
      RUBY
    end

    it 'ignores the identifier quote style while preserving the quote inside the string literal' do
      delta = subject.diff(quoted_dsl, unquoted_dsl)
      expect(delta).to_not be_differ
      expect(delta.script).to be_empty
    end
  end

  context 'with two distinct conditions sharing the same column' do
    let(:fully_quoted_dsl) do
      <<-RUBY
        create_table "archive_records", force: :cascade do |t|
          t.string "status", null: false
          t.check_constraint "\\"status\\" = 'active' OR \\"status\\" = 'archived'", name: "archive_shared_column_check"
        end
      RUBY
    end

    let(:unquoted_dsl) do
      <<-RUBY
        create_table "archive_records", force: :cascade do |t|
          t.string "status", null: false
          t.check_constraint "status = 'active' OR status = 'archived'", name: "archive_shared_column_check"
        end
      RUBY
    end

    let(:mixed_quote_style_dsl) do
      <<-RUBY
        create_table "archive_records", force: :cascade do |t|
          t.string "status", null: false
          t.check_constraint "\\"status\\" = 'active' OR status = 'archived'", name: "archive_shared_column_check"
        end
      RUBY
    end

    it 'treats both quoted and unquoted occurrences of the shared column as equal' do
      expect(subject.diff(fully_quoted_dsl, unquoted_dsl)).to_not be_differ
      expect(subject.diff(mixed_quote_style_dsl, unquoted_dsl)).to_not be_differ
      expect(subject.diff(fully_quoted_dsl, mixed_quote_style_dsl)).to_not be_differ
    end
  end
end
