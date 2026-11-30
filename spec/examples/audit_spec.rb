require File.dirname(__FILE__) + "/../spec_helper"

module IceCube
  describe Audit do
    def at(*args)
      Time.utc(2026, 12, 1, *args)
    end

    def rule(type, id, *args)
      r = Rule.public_send(type, *args)
      r.id = id
      r
    end

    describe "same-instant merging" do
      it "merges recurrence rules, recurrence times and exclusions into one row" do
        t0 = at(0)
        schedule = Schedule.new(t0)
        schedule.add_recurrence_rule(rule(:hourly, "H", 2))
        schedule.add_recurrence_rule(rule(:minutely, "M", 60))
        schedule.add_recurrence_time(t0 + 2 * ONE_HOUR)
        schedule.add_exception_time(t0 + 2 * ONE_HOUR)

        page = schedule.audit_occurrences_between(t0, t0 + 3 * ONE_HOUR)
        merged = page.to_a.find { |candidate| candidate.time == t0 }
        row = page.to_a.find { |candidate| candidate.time == t0 + 2 * ONE_HOUR }

        expect(merged.rule_ids).to eq(["H", "M"])
        expect(merged.departing?).to be true
        expect(row.rule_ids).to eq(["H", "M"])
        expect(row.recurrence_time_ids).to eq([0])
        expect(row.exception_ids).to eq([0])
        expect(row.departing?).to be false
        expect(row.excluded?).to be true
      end

      it "keeps a canceled occurrence in the audit but omits orphan exclusions" do
        t0 = at(0)
        schedule = Schedule.new(t0)
        schedule.add_recurrence_rule(rule(:daily, "D"))
        schedule.add_exception_time(t0 + ONE_DAY)
        schedule.add_exception_time(t0 + 10 * ONE_DAY)

        rows = schedule.audit_occurrences_between(t0, t0 + 2 * ONE_DAY - 1).to_a
        expect(rows.map(&:time)).to eq([t0, t0 + ONE_DAY])
        expect(rows[1].departing?).to be false
        expect(rows[1].exception_ids).to eq([0])
      end
    end

    describe "stable pagination" do
      it "returns only one page on first request" do
        t0 = at(0)
        schedule = Schedule.new(t0)
        schedule.add_recurrence_rule(rule(:hourly, "H"))

        page = schedule.audit_occurrences_between(t0, t0 + 10 * ONE_HOUR, per_page: 3)
        expect(page.size).to eq(3)
        expect(page.has_next?).to be true
      end

      it "resumes from the actual last row even when it was canceled" do
        t0 = at(0)
        schedule = Schedule.new(t0)
        schedule.add_recurrence_rule(rule(:hourly, "H"))
        schedule.add_recurrence_rule(rule(:minutely, "M", 90))
        schedule.add_exception_time(t0 + 2 * ONE_HOUR)

        first = schedule.audit_occurrences_between(t0, t0 + 6 * ONE_HOUR, per_page: 4)
        expect(first.last.time).to eq(t0 + 2 * ONE_HOUR)
        expect(first.last.departing?).to be false

        second = schedule.audit_occurrences_between(t0, t0 + 6 * ONE_HOUR, cursor: first.next_cursor)
        expect(second.map(&:time)).to eq([t0 + 3 * ONE_HOUR, t0 + 4 * ONE_HOUR, t0 + 4 * ONE_HOUR + 30 * ONE_MINUTE, t0 + 5 * ONE_HOUR])
      end

      it "matches a single full-window audit when paging through" do
        t0 = at(0)
        schedule = Schedule.new(t0)
        schedule.add_recurrence_rule(rule(:hourly, "H", 2))
        schedule.add_recurrence_rule(rule(:minutely, "M", 90))
        schedule.add_exception_time(t0 + 2 * ONE_HOUR)

        full = schedule.audit_occurrences_between(t0, t0 + 9 * ONE_HOUR, per_page: 100).to_a
        paged = []
        page = schedule.audit_occurrences_between(t0, t0 + 9 * ONE_HOUR, per_page: 2)
        loop do
          paged.concat(page.to_a)
          break unless page.has_next?
          page = schedule.audit_occurrences_between(t0, t0 + 9 * ONE_HOUR, cursor: page.next_cursor)
        end

        expect(paged.map(&:time)).to eq(full.map(&:time))
        expect(paged.map(&:recurrence_ids)).to eq(full.map(&:recurrence_ids))
        expect(paged.map(&:exception_ids)).to eq(full.map(&:exception_ids))
        expect(paged.map(&:departing?)).to eq(full.map(&:departing?))
      end

      it "accepts a page-size change on continuation without changing order" do
        t0 = at(0)
        schedule = Schedule.new(t0)
        schedule.add_recurrence_rule(rule(:hourly, "H"))

        first = schedule.audit_occurrences_between(t0, t0 + 8 * ONE_HOUR, per_page: 2)
        second = schedule.audit_occurrences_between(
          t0, t0 + 8 * ONE_HOUR, cursor: first.next_cursor, per_page: 3
        )
        expect(second.size).to eq(3)
        expect(second.map(&:time)).to eq([t0 + 2 * ONE_HOUR, t0 + 3 * ONE_HOUR, t0 + 4 * ONE_HOUR])
      end

      it "rejects a cursor whose revision was tampered with" do
        t0 = at(0)
        schedule = Schedule.new(t0)
        schedule.add_recurrence_rule(rule(:daily, "D"))
        page = schedule.audit_occurrences_between(t0, t0 + 5 * ONE_DAY, per_page: 1)

        tampered = page.next_cursor.to_h.merge(revision: "0" * 64)
        expect do
          schedule.audit_occurrences_between(t0, t0 + 5 * ONE_DAY, cursor: tampered)
        end.to raise_error(Audit::StaleCursorError, /stale/)
      end

      it "raises a stale-cursor error when the ruleset changes between pages" do
        t0 = at(0)
        schedule = Schedule.new(t0)
        schedule.add_recurrence_rule(rule(:daily, "D"))
        page = schedule.audit_occurrences_between(t0, t0 + 10 * ONE_DAY, per_page: 1)

        schedule.add_recurrence_rule(rule(:hourly, "H"))

        expect do
          schedule.audit_occurrences_between(t0, t0 + 10 * ONE_DAY, cursor: page.next_cursor)
        end.to raise_error(Audit::StaleCursorError, /stale/)
      end
    end

    describe "wall clock versus actual instant" do
      it "keeps two 01:30 wall-clock occurrences an hour apart and excludes only the second", system_time_zone: "America/Denver" do
        t0 = Time.new(2013, 11, 3, 1, 30, 0, "-06:00")
        second = Time.new(2013, 11, 3, 1, 30, 0, "-07:00")
        schedule = Schedule.new(t0)
        schedule.add_recurrence_time(t0)
        schedule.add_recurrence_time(second)
        schedule.add_exception_time(second)

        rows = schedule.audit_occurrences_between(t0, second).to_a
        expect(rows.size).to eq(2)
        expect(rows.map(&:time)).to eq([t0, second])
        expect(rows.map { |row| row.time.strftime("%H:%M") }).to eq(["01:30", "01:30"])
        expect(rows.map(&:departing?)).to eq([true, false])
        expect(rows.last.exception_ids).to eq([0])
      end
    end

    describe "open-ended rules" do
      it "walks only to the requested window and pages lazily" do
        t0 = at(0)
        schedule = Schedule.new(t0)
        schedule.add_recurrence_rule(rule(:minutely, "M"))

        page = schedule.audit_occurrences_between(t0, t0 + 60 * ONE_MINUTE, per_page: 2)
        expect(page.map(&:time)).to eq([t0, t0 + ONE_MINUTE])
        expect(page.has_next?).to be true

        second = schedule.audit_occurrences_between(t0, t0 + 60 * ONE_MINUTE, cursor: page.next_cursor)
        expect(second.map(&:time)).to eq([t0 + 2 * ONE_MINUTE, t0 + 3 * ONE_MINUTE])
      end
    end

    describe "ordinary occurrences_between" do
      it "still returns a plain array by default" do
        t0 = at(0)
        schedule = Schedule.new(t0)
        schedule.add_recurrence_rule(rule(:daily, "D"))
        result = schedule.occurrences_between(t0, t0 + ONE_DAY)
        expect(result).to eq([t0, t0 + ONE_DAY])
        expect(result).to be_an(Array)
      end
    end
  end
end
