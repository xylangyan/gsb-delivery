module EDTF
  describe MonthlyReport do
    def interval(string)
      EDTF.parse!(string)
    end

    let(:window) { '2024-02/2024-03' }

    describe '#day_counts' do
      it 'counts inclusive days with month-start and day-end boundaries' do
        report = interval('2024-02/2024-03-02').monthly_report(window)

        expect(report.day_counts).to eq({ '2024-02' => 29, '2024-03' => 2 })
        expect(report.total_days).to eq(31)
      end

      it 'uses the actual length of the start month in a common year' do
        report = interval('2023-02/2023-03-02').monthly_report('2023-02/2023-03')

        expect(report.day_counts).to eq({ '2023-02' => 28, '2023-03' => 2 })
      end

      it 'counts a full month start followed by a day-precision end' do
        report = interval('2024-02/2024-03-02').monthly_report('2024-02')

        expect(report.day_counts).to eq({ '2024-02' => 29 })
      end
    end

    describe 'rows and provenance' do
      subject(:report) { interval('2024-02/2024-03-02').monthly_report(window) }

      it 'exposes one frozen row per window month with the counted day span' do
        february, march = report.entries

        expect(report.size).to eq(2)
        expect(report.map(&:month_literal)).to eq(%w[2024-02 2024-03])

        expect(february).to be_frozen
        expect(february.days).to eq(29)
        expect(february.first_day).to eq(Date.new(2024, 2, 1))
        expect(february.last_day).to eq(Date.new(2024, 2, 29))
        expect(february.status).to eq(:confirmed)

        expect(march.days).to eq(2)
        expect(march.first_day).to eq(Date.new(2024, 3, 1))
        expect(march.last_day).to eq(Date.new(2024, 3, 2))
        expect(march.status).to eq(:confirmed)
      end

      it 'points each number back to the original literals and adopted boundaries' do
        row = report.entries.last

        expect(row.start_literal).to eq('2024-02')
        expect(row.end_literal).to eq('2024-03-02')
        expect(row.start_boundary).to eq(Date.new(2024, 2, 1))
        expect(row.end_boundary).to eq(Date.new(2024, 3, 2))

        expect(report.start_literal).to eq('2024-02')
        expect(report.end_literal).to eq('2024-03-02')
        expect(report.start_boundary).to eq(Date.new(2024, 2, 1))
        expect(report.end_boundary).to eq(Date.new(2024, 3, 2))
      end

      it 'supports symbol and string hash access and export to a hash' do
        row = report[1]

        expect(row[:days]).to eq(2)
        expect(row['days']).to eq(2)
        expect(row[:month]).to be_an(EDTF::Date)
        expect(row.to_h[:days]).to eq(2)
        expect(report[0][:month_literal]).to eq('2024-02')
        expect(report['2024-03'].days).to eq(2)
        expect(report.to_h[:entries].length).to eq(2)
      end
    end

    describe 'the bounded query window' do
      it 'accepts an EDTF interval, period, date range, pair or date' do
        i = interval('2024-02/2024-03-02')

        expect(i.monthly_report(EDTF.parse('2024-02/2024-03')).day_counts)
          .to eq({ '2024-02' => 29, '2024-03' => 2 })
        expect(i.monthly_report(Date.new(2024, 2, 1)..Date.new(2024, 3, 31)).day_counts)
          .to eq({ '2024-02' => 29, '2024-03' => 2 })
        expect(i.monthly_report([Date.new(2024, 2, 1), Date.new(2024, 3, 31)]).day_counts)
          .to eq({ '2024-02' => 29, '2024-03' => 2 })
        expect(i.monthly_report(EDTF.parse('2024-02')..EDTF.parse('2024-03')).day_counts)
          .to eq({ '2024-02' => 29, '2024-03' => 2 })
      end

      it 'clips counts to the window instead of the whole interval' do
        report = interval('2024-02/2024-03-02')
                 .monthly_report(Date.new(2024, 2, 10)..Date.new(2024, 3, 5))

        expect(report.day_counts).to eq({ '2024-02' => 20, '2024-03' => 2 })
        expect(report.entries.first.first_day).to eq(Date.new(2024, 2, 10))
        expect(report.entries.last.last_day).to eq(Date.new(2024, 3, 2))
      end

      it 'includes every window month, with zero counts outside the interval' do
        report = interval('2024-02/2024-03-02').monthly_report('2024-01/2024-04')

        expect(report.day_counts).to eq({
          '2024-01' => 0, '2024-02' => 29, '2024-03' => 2, '2024-04' => 0
        })
        expect(report.entries.map(&:status)).to eq(%i[none confirmed confirmed none])
      end

      it 'rejects windows it cannot bound' do
        i = interval('2024-02/2024-03-02')

        expect { i.monthly_report(123) }.to raise_error(ArgumentError, /query window/)
        expect { i.monthly_report(Date.new(2024, 3, 1)..Date.new(2024, 2, 1)) }
          .to raise_error(ArgumentError, /reversed query window/)
        expect { i.monthly_report('2024-02/..') }
          .to raise_error(ArgumentError, /bounded on both ends/)
      end
    end

    describe 'explicitly open ends' do
      it 'counts confirmable coverage through the query window end' do
        report = interval('2024-02/..').monthly_report(window)

        expect(report).not_to be_pending
        expect(report.day_counts).to eq({ '2024-02' => 29, '2024-03' => 31 })

        last = report.entries.last
        expect(last.status).to eq(:open)
        expect(last.last_day).to eq(Date.new(2024, 3, 31))
        expect(last.last_day).to eq(report.end_date)
        expect(report.end_literal).to eq('..')
        expect(report.end_boundary).to be_nil
      end

      it 'finishes for a long bounded window without enumerating the open interval' do
        report = interval('2000-01/..').monthly_report('2000-01/2024-12')

        expect(report.size).to eq(300)
        expect(report.total_days).to eq(
          (Date.new(2000, 1, 1)..Date.new(2024, 12, 31)).count
        )
        expect(report.entries.last.days).to eq(31)
      end

      it 'treats an open start symmetrically from the window head' do
        report = interval('../2024-03-02').monthly_report(window)

        expect(report.day_counts).to eq({ '2024-02' => 29, '2024-03' => 2 })
        expect(report.entries.first.status).to eq(:open)
        expect(report.start_literal).to eq('..')
      end
    end

    describe 'unknown ends' do
      it 'lists the confirmed start month and a pending range for the rest' do
        report = interval('2024-02/').monthly_report(window)

        february, march = report.entries

        expect(report).to be_pending
        expect(report.end_literal).to eq('')
        expect(report.end_boundary).to be_nil
        expect(report.total_days).to eq(29)

        expect(february.days).to eq(29)
        expect(february.status).to eq(:confirmed)
        expect(february.pending_range).to be_nil

        expect(march.days).to eq(0)
        expect(march.status).to eq(:pending)
        expect(march.pending_range).to eq(Date.new(2024, 3, 1)..Date.new(2024, 3, 31))
        expect(march.pending_days).to eq(31)

        expect(report.pending_range).to eq(Date.new(2024, 3, 1)..Date.new(2024, 3, 31))
      end

      it 'anchors a day-precision start to its single day and pends the rest' do
        report = interval('2024-02-15/').monthly_report(window)
        february, march = report.entries

        expect(february.days).to eq(1)
        expect(february.first_day).to eq(Date.new(2024, 2, 15))
        expect(february.last_day).to eq(Date.new(2024, 2, 15))
        expect(february.pending_range).to eq(Date.new(2024, 2, 16)..Date.new(2024, 2, 29))
        expect(march.pending_range).to eq(Date.new(2024, 3, 1)..Date.new(2024, 3, 31))
      end

      it 'anchors an unknown start to the registered end period' do
        report = interval('/2024-03-02').monthly_report(window)
        february, march = report.entries

        expect(report.start_literal).to eq('')
        expect(february.days).to eq(0)
        expect(february.pending_range).to eq(Date.new(2024, 2, 1)..Date.new(2024, 2, 29))

        expect(march.days).to eq(1)
        expect(march.first_day).to eq(Date.new(2024, 3, 2))
        expect(march.last_day).to eq(Date.new(2024, 3, 2))
        expect(march.pending_range).to eq(Date.new(2024, 3, 1)..Date.new(2024, 3, 1))
      end

      it 'does not invent a day when both ends are unwritten' do
        report = interval('/').monthly_report(window)

        expect(report.total_days).to eq(0)
        expect(report.entries.map(&:days)).to eq([0, 0])
        expect(report.pending_range).to eq(Date.new(2024, 2, 1)..Date.new(2024, 3, 31))
      end
    end

    describe 'integration with the existing iteration' do
      it 'keeps Interval#each unit iteration unchanged' do
        expect(interval('2024-02/2024-03').map(&:edtf)).to eq(%w[2024-02 2024-03])
        expect(interval('2024-02/..').first(3).map(&:edtf))
          .to eq(%w[2024-02 2024-03 2024-04])
        expect(interval('2024-02/..').count).to eq(Float::INFINITY)
      end

      it 'does not iterate the interval while building the report' do
        counting = Class.new(Interval) do
          attr_reader :each_calls

          def each(&block)
            @each_calls = (@each_calls || 0) + 1
            super
          end
        end

        i = counting.new(EDTF.parse!('2024-02'), :open)
        report = i.monthly_report(window)

        expect(i.each_calls).to be_nil
        expect(report.day_counts).to eq({ '2024-02' => 29, '2024-03' => 31 })
      end
    end
  end

  describe Interval do
    describe '#monthly_report' do
      it 'returns an EDTF::MonthlyReport and aliases monthly_coverage' do
        i = EDTF.parse!('2024-02/2024-03-02')

        expect(i.monthly_report('2024-02/2024-03')).to be_a(MonthlyReport)
        expect(i.monthly_coverage('2024-02/2024-03').day_counts)
          .to eq({ '2024-02' => 29, '2024-03' => 2 })
      end
    end
  end
end
