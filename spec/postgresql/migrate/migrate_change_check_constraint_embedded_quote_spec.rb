# frozen_string_literal: true

describe 'Ridgepole::Client#diff -> migrate' do
  context 'when a check constraint string value contains a double quote' do
    # The archive table constraint admits exactly two raw customer flags.
    # One flag value contains a double quote inside the string literal
    # ('A"B'). The retrieved database declaration keeps that quote, and
    # editing it to the flag without the quote ('AB') must be reported as a
    # real expression change. Re-comparing the same applied definition must
    # not produce any duplicate action.
    let(:actual_dsl) do
      erbh(<<-ERB)
        create_table "archive_records", force: :cascade do |t|
          t.text "customer_flag", null: false
          t.check_constraint "customer_flag IN ('A\\"B', 'C')", name: "archive_customer_flag_check"
        end
      ERB
    end

    subject { client }

    before { subject.diff(actual_dsl).migrate }

    it 'detects the value change through dump/diff and stays idempotent after apply' do
      retrieved_dsl = subject.dump

      # The dump renders the expression through String#inspect, so the
      # embedded double quote appears escaped as A\"B in the DSL text.
      expect(retrieved_dsl).to include('A\\"B')

      # The incident workflow: edit the retrieved declaration itself and
      # replace the quoted flag A"B with AB.
      expected_dsl = retrieved_dsl.sub('A\\"B', 'AB')

      delta = subject.diff(expected_dsl)
      expect(delta.differ?).to be_truthy
      expect(delta.script).to include('remove_check_constraint("archive_records"')
      expect(delta.script).to include('add_check_constraint("archive_records"')
      expect(delta.script).to match(/A\\"B/)
      expect(delta.script).to match(/ARRAY\['AB'/)

      delta.migrate

      recheck = subject.diff(expected_dsl)
      expect(recheck.differ?).to be_falsey
      expect(recheck.script).to be_empty

      expect(subject.dump).to match_ruby expected_dsl
    end
  end

  context 'when a check constraint differs only by optional identifier quotes around status' do
    let(:actual_dsl) do
      erbh(<<-ERB)
        create_table "archive_records", force: :cascade do |t|
          t.integer "status", null: false
          t.check_constraint '"status" > 0', name: "archive_status_check"
        end
      ERB
    end

    let(:expected_dsl) do
      erbh(<<-ERB)
        create_table "archive_records", force: :cascade do |t|
          t.integer "status", null: false
          t.check_constraint "status > 0", name: "archive_status_check"
        end
      ERB
    end

    before { subject.diff(expected_dsl).migrate }
    subject { client }

    it 'produces no change for the meaningless quote difference' do
      delta = subject.diff(actual_dsl)
      expect(delta.differ?).to be_falsey
      expect(delta.script).to be_empty

      delta.migrate
      expect(subject.dump).to match_ruby expected_dsl

      recheck = subject.diff(expected_dsl)
      expect(recheck.differ?).to be_falsey
      expect(recheck.script).to be_empty
    end
  end
end
