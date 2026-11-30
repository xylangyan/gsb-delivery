require File.dirname(__FILE__) + "/../spec_helper"
require "active_support/time"

module IceCube
  describe ScheduleDiff do
    let(:window_start) { Time.utc(2026, 12, 1, 8, 0) }
    let(:window_end) { Time.utc(2026, 12, 1, 9, 0) }

    def t(hour, min)
      Time.utc(2026, 12, 1, hour, min)
    end

    def shift(start_time, minutes)
      Schedule.new(start_time, duration: minutes * IceCube::ONE_MINUTE)
    end

    def times(segments)
      segments.map { |segment| [segment.start_time, segment.end_time] }
    end

    describe ".compare" do
      it "builds the worked example: only 08:30-08:35 is added, totals 30m vs 35m" do
        old_schedules = [
          shift(t(7, 50), 25), # 07:50-08:15
          shift(t(8, 10), 20) # 08:10-08:30
        ]
        new_schedules = [
          shift(t(8, 0), 20), # 08:00-08:20
          shift(t(8, 20), 15) # 08:20-08:35
        ]

        result = ScheduleDiff.compare(old_schedules, new_schedules, window_start, window_end)

        expect(times(result.added_segments)).to eq([[t(8, 30), t(8, 35)]])
        expect(result.removed_segments).to eq([])
        expect(result.old_total_duration).to eq(30 * IceCube::ONE_MINUTE)
        expect(result.new_total_duration).to eq(35 * IceCube::ONE_MINUTE)
        expect(result.added_duration).to eq(5 * IceCube::ONE_MINUTE)
        expect(result.removed_duration).to eq(0)
      end

      it "clips a shift spanning the window start instead of dropping it" do
        old_schedules = [shift(t(7, 45), 25)] # 07:45-08:10
        new_schedules = []

        result = ScheduleDiff.compare(old_schedules, new_schedules, window_start, window_end)

        expect(result.added_segments).to eq([])
        expect(times(result.removed_segments)).to eq([[t(8, 0), t(8, 10)]])
        expect(result.old_total_duration).to eq(10 * IceCube::ONE_MINUTE)
        expect(result.new_total_duration).to eq(0)
      end

      it "ignores a shift scheduled only at the exclusive window end" do
        new_schedules = [shift(window_end, 20)] # 09:00-09:20

        result = ScheduleDiff.compare([], new_schedules, window_start, window_end)

        expect(result.added_segments).to eq([])
        expect(result.removed_segments).to eq([])
        expect(result.new_total_duration).to eq(0)
      end

      it "ignores a shift ending exactly on the window start (half-open interval)" do
        old_schedules = [shift(t(7, 30), 30)] # 07:30-08:00

        result = ScheduleDiff.compare(old_schedules, [], window_start, window_end)

        expect(result.removed_segments).to eq([])
        expect(result.old_total_duration).to eq(0)
      end

      it "counts overlapping shifts in one edition only once and merges abutting changes" do
        old_schedules = [
          shift(t(8, 0), 30), # 08:00-08:30
          shift(t(8, 20), 25) # 08:20-08:45, overlaps the first
        ]
        new_schedules = [
          shift(t(8, 45), 5), # 08:45-08:50
          shift(t(8, 50), 10) # 08:50-09:00, abuts the previous one
        ]

        result = ScheduleDiff.compare(old_schedules, new_schedules, window_start, window_end)

        expect(times(result.removed_segments)).to eq([[t(8, 0), t(8, 45)]])
        expect(times(result.added_segments)).to eq([[t(8, 45), t(9, 0)]])
        expect(result.old_total_duration).to eq(45 * IceCube::ONE_MINUTE)
        expect(result.new_total_duration).to eq(15 * IceCube::ONE_MINUTE)
      end

      it "splits removed coverage around retained coverage" do
        old_schedules = [shift(t(8, 0), 60)] # 08:00-09:00
        new_schedules = [shift(t(8, 15), 30)] # 08:15-08:45

        result = ScheduleDiff.compare(old_schedules, new_schedules, window_start, window_end)

        expect(times(result.removed_segments)).to eq([[t(8, 0), t(8, 15)], [t(8, 45), t(9, 0)]])
        expect(result.added_segments).to eq([])
      end

      it "treats calendars labelled in different local zones covering one actual period as identical" do
        utc_zone = ActiveSupport::TimeZone["UTC"]
        shanghai_zone = ActiveSupport::TimeZone["Asia/Shanghai"]
        old_schedules = [
          Schedule.new(utc_zone.local(2026, 12, 1, 10, 0), duration: IceCube::ONE_HOUR)
        ]
        new_schedules = [
          Schedule.new(shanghai_zone.local(2026, 12, 1, 18, 0), duration: IceCube::ONE_HOUR)
        ]

        result = ScheduleDiff.compare(
          old_schedules,
          new_schedules,
          Time.utc(2026, 12, 1, 10, 0),
          Time.utc(2026, 12, 1, 12, 0)
        )

        expect(result.added_segments).to eq([])
        expect(result.removed_segments).to eq([])
        expect(result.old_total_duration).to eq(IceCube::ONE_HOUR)
        expect(result.new_total_duration).to eq(IceCube::ONE_HOUR)
        expect(new_schedules.first.start_time.zone).to eq("CST")
        expect(old_schedules.first.start_time.zone).to eq("UTC")
      end

      it "does not mutate the input calendars or their zones" do
        old_schedules = [shift(t(7, 50), 25)]
        new_schedules = [shift(t(8, 0), 20)]
        original_start = new_schedules.first.start_time

        ScheduleDiff.compare(old_schedules, new_schedules, window_start, window_end)

        expect(new_schedules.first.start_time).to equal(original_start)
        expect(new_schedules.first.duration).to eq(20 * IceCube::ONE_MINUTE)
      end

      it "expands recurrence rules without scanning the window second by second" do
        day_start = Time.utc(2026, 12, 1, 8, 0)
        day_end = Time.utc(2026, 12, 2, 8, 0)
        old_schedule = Schedule.new(day_start, duration: 10 * IceCube::ONE_MINUTE)
        old_schedule.add_recurrence_rule Rule.hourly
        new_schedule = Schedule.new(day_start, duration: 10 * IceCube::ONE_MINUTE)
        new_schedule.add_recurrence_rule Rule.hourly
        new_schedule.add_recurrence_time(day_start + 30 * IceCube::ONE_MINUTE)

        result = ScheduleDiff.compare([old_schedule], [new_schedule], day_start, day_end)

        expect(times(result.added_segments)).to eq([
          [day_start + 30 * IceCube::ONE_MINUTE, day_start + 40 * IceCube::ONE_MINUTE]
        ])
        expect(result.removed_segments).to eq([])
        expect(result.old_total_duration).to eq(24 * 10 * IceCube::ONE_MINUTE)
        expect(result.new_total_duration).to eq(25 * 10 * IceCube::ONE_MINUTE)
      end

      it "is independent of the current wall clock" do
        old_schedules = [shift(t(7, 50), 25)]
        new_schedules = [shift(t(8, 0), 20)]
        compare = -> { ScheduleDiff.compare(old_schedules, new_schedules, window_start, window_end) }

        allow(Time).to receive(:now).and_return(Time.utc(1999, 1, 1))
        past_result = compare.call
        allow(Time).to receive(:now).and_return(Time.utc(2099, 1, 1))
        future_result = compare.call

        expect(future_result).to eq(past_result)
      end

      it "raises when the window is empty or reversed" do
        expect {
          ScheduleDiff.compare([], [], window_end, window_start)
        }.to raise_error(ArgumentError, /window_end/)
        expect {
          ScheduleDiff.compare([], [], window_start, window_start)
        }.to raise_error(ArgumentError, /window_end/)
      end
    end

    describe ScheduleDiff::Segment do
      it "exposes its duration and half-open range" do
        segment = ScheduleDiff::Segment.new(t(8, 0), t(8, 20))

        expect(segment.duration).to eq(20 * IceCube::ONE_MINUTE)
        expect(segment.to_range).to eq(t(8, 0)...t(8, 20))
        expect(segment.to_range.cover?(t(8, 20))).to be false
      end
    end
  end
end
