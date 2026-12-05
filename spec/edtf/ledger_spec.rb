module EDTF
  describe Ledger do
    # The five tickets of the inspection scenario:
    # jia (甲) is the local T24 stamp, yi (乙) and bing (丙) carry Z,
    # ding (丁) is a floating midnight and wu (戊) an explicit-Z midnight.
    let(:station) { 'station-7' }
    let(:batch) { 'batch-9' }

    let(:ledger) do
      Ledger.new.tap do |ledger|
        ledger.add(:jia, '2025-06-30T24:00:00+02:00', station: station, batch: batch)
        ledger.add(:yi, '2025-06-30T22:00:00Z')
        ledger.add(:bing, '2025-06-30T21:59Z')
        ledger.add(:ding, '2025-07-01T00:00:00', station: station, batch: batch)
        ledger.add(:wu, '2025-07-01T00:00:00Z', station: station, batch: batch)
      end
    end

    let(:first_window) do
      Ledger::Window.new(
        ::Time.utc(2025, 6, 30, 21, 59, 59),
        ::Time.utc(2025, 6, 30, 22, 0, 0)
      )
    end

    let(:second_window) do
      Ledger::Window.new(
        ::Time.utc(2025, 6, 30, 22, 0, 0),
        ::Time.utc(2025, 6, 30, 22, 0, 1)
      )
    end

    describe 'original tickets' do
      it 'keeps two tickets that resolve to the same UTC instant' do
        jia = ledger.find_ticket(:jia)
        yi = ledger.find_ticket(:yi)
        expect(jia.stamp.to_r).to eq(yi.stamp.to_r)
        expect(jia.stamp).not_to eql(yi.stamp)
        expect(ledger.tickets.map(&:number)).to eq(%i[jia yi bing ding wu])
      end

      it 'never merges tickets sharing a Time value' do
        ledger.add(:jia_copy, '2025-07-01T00:00:00+02:00')
        expect(ledger.tickets.map(&:number)).to include(:jia, :jia_copy)
      end

      it 'rejects duplicate ticket numbers' do
        expect { ledger.add(:jia, '2025-07-01T00:00:00Z') }
          .to raise_error(ArgumentError, /duplicate ticket/)
      end

      it 'rejects stamps that are not date-times' do
        expect { ledger.add(:day, '2025-07-01') }
          .to raise_error(ArgumentError, /not a date-time stamp/)
      end

      it 'keeps the T24 spelling though parsing normalizes it' do
        jia = ledger.find_ticket(:jia)
        expect(jia.original).to eq('2025-06-30T24:00:00+02:00')
        expect(jia).to be_t24
        expect(jia.stamp.edtf).to eq('2025-07-01T00:00:00+02:00')
      end

      it 'assigns T24 to the day it was written on' do
        expect(ledger.find_ticket(:jia).written_date)
          .to eq(::Date.iso8601('2025-06-30'))
      end

      it 'assigns ordinary stamps to their own calendar date' do
        expect(ledger.find_ticket(:ding).written_date)
          .to eq(::Date.iso8601('2025-07-01'))
      end

      it 'is frozen with the rest of the gem' do
        expect(ledger.find_ticket(:jia)).to be_frozen
      end
    end

    describe 'the old local book' do
      it 'finds the T24 ticket under its written day' do
        expect(ledger.local_day_numbers('2025-06-30'))
          .to match_array(%i[jia yi bing])
      end

      it 'keeps the floating midnight under July 1, before and after the roster' do
        expect(ledger.local_day_numbers('2025-07-01')).to match_array(%i[ding wu])
        ledger.confirm_offset(station, batch, '+02:00')
        expect(ledger.local_day_numbers('2025-07-01')).to match_array(%i[ding wu])
      end

      it 'accepts Date objects and written literals independently of editions' do
        expect(ledger.on_local_date(::Date.iso8601('2025-06-30')).map(&:number))
          .to include(:jia)
        ledger.confirm_offset(station, batch, '+03:00')
        expect(ledger.local_day_numbers('2025-06-30')).to include(:jia)
      end

      it 'looks the original T24 literal up verbatim' do
        expect(ledger.with_original('2025-06-30T24:00:00+02:00').map(&:number))
          .to eq([:jia])
        expect(ledger.with_original('2025-07-01T00:00:00+02:00')).to be_empty
      end
    end

    describe 'UTC window queries before the roster' do
      it 'matches only bing in the [21:59:59, 22:00:00) window' do
        groups = ledger.query_groups(first_window)
        expect(groups.values.flatten.map(&:number)).to eq([:bing])
        expect(groups[:partial].map(&:number)).to eq([:bing])
        expect(groups[:full]).to be_empty
      end

      it 'matches jia and yi, but not ding, at [22:00:00, 22:00:01)' do
        groups = ledger.query_groups(second_window)
        expect(groups[:full].map(&:number)).to match_array(%i[jia yi])
        expect(groups.values.flatten.map(&:number)).to match_array(%i[jia yi])
      end

      it 'keeps the floating ticket pending and without UTC coverage' do
        ding = ledger.edition(0).find { |entry| entry.ticket.number == :ding }
        expect(ding).to be_pending
        expect(ding.utc_coverage).to be_nil
      end

      it 'surfaces a pending ticket only on its kept local range' do
        local_window = Ledger::Window.new(
          ::Time.utc(2025, 7, 1, 0, 0, 0),
          ::Time.utc(2025, 7, 1, 0, 0, 1)
        )
        expect(ledger.query_groups(local_window)[:pending].map(&:number))
          .to eq([:ding])
        expect(ledger.query(second_window).map(&:number)).not_to include(:ding)
      end
    end

    describe 'roster confirmation' do
      before { ledger.confirm_offset(station, batch, '+02:00') }

      it 'opens a new edition and leaves the old one intact' do
        expect(ledger.revision_count).to eq(2)
        expect(ledger.query(second_window, revision: 0).map(&:number))
          .not_to include(:ding)
      end

      it 'moves the floating ticket into the UTC book with jia and yi' do
        groups = ledger.query_groups(second_window, revision: 1)
        expect(groups[:full].map(&:number)).to match_array(%i[jia yi ding])
      end

      it 'computes the UTC range from the confirmed offset' do
        ding = ledger.edition(1).find { |entry| entry.ticket.number == :ding }
        expect(ding).to be_ready
        expect(ding.offset).to eq(120)
        expect(ding.utc_coverage.first_time.utc.iso8601)
          .to eq('2025-06-30T22:00:00Z')
      end

      it 'keeps the original stamp and written day' do
        ding = ledger.find_ticket(:ding)
        expect(ding.original).to eq('2025-07-01T00:00:00')
        expect(ding.written_date).to eq(::Date.iso8601('2025-07-01'))
      end

      it 'does not change the explicit-Z midnight ticket' do
        wu = ledger.edition(1).find { |entry| entry.ticket.number == :wu }
        expect(wu.utc_coverage.first_time.utc.iso8601)
          .to eq('2025-07-01T00:00:00Z')
        expect(ledger.query(second_window).map(&:number)).not_to include(:wu)
      end

      it 'records revisions on the roster' do
        revision = ledger.roster.revisions.last
        expect([revision.station, revision.batch, revision.offset])
          .to eq([station, batch, 120])
      end
    end

    describe 'roster corrections and editions' do
      it 'adds editions instead of rewriting earlier ranges' do
        ledger.confirm_offset(station, batch, '+02:00')
        ledger.confirm_offset(station, batch, '+03:00')

        expect(ledger.revision_count).to eq(3)
        expect(ledger.edition(1).find { |entry| entry.ticket.number == :ding }
          .utc_coverage.first_time.utc.iso8601)
          .to eq('2025-06-30T22:00:00Z')
        expect(ledger.edition(2).find { |entry| entry.ticket.number == :ding }
          .utc_coverage.first_time.utc.iso8601)
          .to eq('2025-06-30T21:00:00Z')
      end

      it 'leaves explicit-offset tickets alone when the batch is corrected' do
        ledger.confirm_offset(station, batch, '+03:00')
        jia = ledger.edition(1).find { |entry| entry.ticket.number == :jia }
        expect(jia.utc_coverage.first_time.utc.iso8601)
          .to eq('2025-06-30T22:00:00Z')
        expect(jia.offset).to eq(120)
      end

      it 'exposes the per-ticket compared bounds of every edition' do
        ledger.confirm_offset(station, batch, '+02:00')
        history = ledger.ticket_editions(:ding).map { |revision, entry|
          [revision, entry.status, entry.utc_coverage&.first_time&.utc&.iso8601]
        }
        expect(history).to eq([
          [0, :pending, nil],
          [1, :ready, '2025-06-30T22:00:00Z']
        ])
      end
    end

    describe 'stamp precision' do
      before do
        ledger.add(:hour_stamp, '2025-06-30T22Z')
        ledger.add(:minute_stamp, '2025-06-30T21:59Z')
      end

      it 'treats a second stamp as a point' do
        point = ledger.find_ticket(:yi).stamp
        expect(EDTF::DateTime.span(point)).to eq(0)
      end

      it 'fully contains a stamp only when the whole unit is inside' do
        minute_window = Ledger::Window.new(
          ::Time.utc(2025, 6, 30, 21, 59, 0),
          ::Time.utc(2025, 6, 30, 22, 0, 0)
        )
        expect(ledger.query_groups(minute_window)[:full].map(&:number))
          .to match_array(%i[bing minute_stamp])
      end

      it 'reports a partial overlap for a wider unit' do
        partial_window = Ledger::Window.new(
          ::Time.utc(2025, 6, 30, 22, 30, 0),
          ::Time.utc(2025, 6, 30, 22, 45, 0)
        )
        expect(ledger.query_groups(partial_window)[:partial].map(&:number))
          .to eq([:hour_stamp])
      end

      it 'excludes the right end of an hour or minute unit' do
        at_end = Ledger::Window.new(
          ::Time.utc(2025, 6, 30, 23, 0, 0),
          ::Time.utc(2025, 6, 30, 23, 0, 1)
        )
        expect(ledger.query(at_end).map(&:number)).to be_empty
      end
    end

    describe 'continuous local runs and isolated corrections' do
      # Many stations, each with a continuous run of local-day tickets and
      # some tickets sharing the same written instant.
      let(:run_ledger) do
        Ledger.new.tap do |ledger|
          (1..4).each do |station_index|
            (1..3).each do |day|
              2.times do |copy|
                number = "s#{station_index}-d#{day}-#{copy}".to_sym
                ledger.add(
                  number,
                  format('2025-07-%02dT00:00:00', day),
                  station: "station-#{station_index}", batch: 'batch-1'
                )
              end
            end
          end
        end
      end

      it 'keeps parallel tickets separate in every edition' do
        run_ledger.confirm_offset('station-1', 'batch-1', '+02:00')
        run_ledger.confirm_offset('station-2', 'batch-1', '+02:00')

        expect(run_ledger.tickets.size).to eq(24)
        day = run_ledger.on_local_date(::Date.iso8601('2025-07-01'))
        expect(day.size).to eq(8)
        expect(day.map(&:number).uniq.size).to eq(8)
      end

      it 'changes only the confirmed station and batch' do
        run_ledger.confirm_offset('station-1', 'batch-1', '+02:00')

        current = run_ledger.edition(1)
        station_one = current.select { |entry| entry.ticket.station == 'station-1' }
        others = current.reject { |entry| entry.ticket.station == 'station-1' }

        expect(station_one).to all(be_ready)
        expect(others).to all(be_pending)
        expect(station_one.map { |entry| entry.utc_coverage.first_time.utc.hour }.uniq)
          .to eq([22])
      end

      it 'leaves earlier edition ranges and ordering intact' do
        run_ledger.confirm_offset('station-1', 'batch-1', '+02:00')
        edition_one = run_ledger.edition(1).map { |entry|
          [entry.ticket.number, entry.status, entry.utc_coverage&.first]
        }
        run_ledger.confirm_offset('station-1', 'batch-1', '+03:00')

        expect(run_ledger.edition(1).map { |entry|
          [entry.ticket.number, entry.status, entry.utc_coverage&.first]
        }).to eq(edition_one)
        expect(run_ledger.tickets.map(&:number))
          .to eq(run_ledger.tickets.map(&:number).uniq)
      end
    end

    describe Ledger::Coverage do
      it 'renders a point and a half-open range' do
        point = ledger.edition(0).find { |entry| entry.ticket.number == :yi }.utc_coverage
        expect(point).to be_point
        expect(point.to_s).to eq('2025-06-30T22:00:00+00:00')

        ledger.add(:hour_stamp, '2025-06-30T22Z')
        span = ledger.edition(0).find { |entry| entry.ticket.number == :hour_stamp }.utc_coverage
        expect(span).not_to be_point
        expect(span.to_s).to include('right end excluded')
        expect(span.last_time.utc.iso8601).to eq('2025-06-30T23:00:00Z')
      end
    end

    describe Ledger::Window do
      it 'parses EDTF strings into UTC bounds' do
        window = Ledger::Window.parse(
          '2025-06-30T21:59:59Z', '2025-06-30T22:00:00Z'
        )
        expect(::Time.at(window.start, in: 0).utc.iso8601)
          .to eq('2025-06-30T21:59:59Z')
      end

      it 'rejects a reversed window' do
        expect {
          Ledger::Window.new(
            ::Time.utc(2025, 7, 1), ::Time.utc(2025, 6, 30)
          )
        }.to raise_error(ArgumentError, /reversed window/)
      end
    end

    describe Ledger::Roster do
      it 'parses offset strings and keeps whole minutes' do
        roster = Ledger::Roster.new
        expect(roster.confirm('s', 'b', '+02:00')).to eq(1)
        expect(roster.offset('s', 'b')).to eq(120)
        expect(roster.confirm('s', 'b', 'Z')).to eq(2)
        expect(roster.offset('s', 'b')).to eq(0)
        expect(roster).to be_confirmed('s', 'b')
      end

      it 'appends revisions instead of overwriting them' do
        roster = Ledger::Roster.new
        roster.confirm('s', 'b', '+02:00')
        roster.confirm('s', 'b', '+03:00')
        expect(roster.revisions.map(&:offset)).to eq([120, 180])
      end

      it 'rejects a missing offset instead of confirming UTC by accident' do
        roster = Ledger::Roster.new
        expect { roster.confirm('s', 'b', nil) }
          .to raise_error(ArgumentError, /missing offset/)
        expect(roster).not_to be_confirmed('s', 'b')
      end

      it 'rejects unparseable offset strings' do
        roster = Ledger::Roster.new
        expect { roster.confirm('s', 'b', 'two hours') }
          .to raise_error(ArgumentError, /invalid offset/)
      end
    end
  end
end
