# frozen_string_literal: true

require "spec_helper"

describe BSON::Decimal128::ColumnAcceptance do

  let(:column) do
    described_class.new(integer_digits: 2, decimal_digits: 2)
  end

  def decimal(string)
    BSON::Decimal128.new(string)
  end

  def row_for(string, label: string)
    column.accept(decimal(string), label: label)
  end

  describe "#initialize" do

    it "accepts positional integer and decimal digits" do
      checker = described_class.new(2, 2)
      expect(checker.integer_digits).to eq(2)
      expect(checker.decimal_digits).to eq(2)
    end

    it "derives integer digits from precision and scale" do
      checker = described_class.new(precision: 5, scale: 2)
      expect(checker.integer_digits).to eq(3)
      expect(checker.decimal_digits).to eq(2)
    end

    it "rejects negative digit counts" do
      expect do
        described_class.new(integer_digits: -1, decimal_digits: 2)
      end.to raise_error(ArgumentError, /integer_digits/)
    end
  end

  describe "exact fixed-point acceptance" do

    it "accepts 1.20 and 1.2 with the same integer encoding" do
      one_point_two_zero = row_for("1.20")
      one_point_two = row_for("1.2")

      expect(one_point_two_zero).to be_accepted
      expect(one_point_two).to be_accepted
      expect(one_point_two_zero.scaled_integer).to eq(120)
      expect(one_point_two.scaled_integer).to eq(120)
      expect(one_point_two_zero.stored_value).to eq("1.20")
      expect(one_point_two.stored_value).to eq("1.20")
    end

    it "keeps the scale declared by the original exponent" do
      expect(row_for("1.20").declared_decimal_digits).to eq(2)
      expect(row_for("1.2").declared_decimal_digits).to eq(1)
      expect(row_for("1.20").exponent).to eq(-2)
      expect(row_for("1.2").exponent).to eq(-1)
    end

    it "normalizes trailing zeros without treating them as rounding" do
      row = row_for("1.2000")
      expect(row).to be_accepted
      expect(row.scaled_integer).to eq(120)
      expect(row.declared_decimal_digits).to eq(4)
      expect(row.reason_code).to be_nil
    end

    it "accepts zero with positive exponents" do
      row = row_for("0E+3")
      expect(row).to be_accepted
      expect(row.scaled_integer).to eq(0)
      expect(row.exponent).to eq(3)
      expect(row.declared_decimal_digits).to eq(0)
    end

    it "accepts the maximum integer value for the column" do
      row = row_for("99.99")
      expect(row).to be_accepted
      expect(row.scaled_integer).to eq(9999)
    end
  end

  describe "rejection reasons" do

    it "rejects nonzero digits below the target scale" do
      row = row_for("1.201")
      expect(row.status).to eq(:nonzero_remainder)
      expect(row.reason_code).to eq(:nonzero_remainder)
      expect(row.remainder).to eq(1)
      expect(row.extra_decimal_digits).to eq(1)
      expect(row.reason).to match(/nonzero digits below scale 2/)
      expect(row.scaled_integer).to be_nil
    end

    it "rejects an integer part that exceeds the column" do
      row = row_for("100.00")
      expect(row.status).to eq(:integer_overflow)
      expect(row.reason_code).to eq(:integer_overflow)
      expect(row.integer_digits_used).to eq(3)
      expect(row.reason).to match(/allows at most 2/)
      expect(row.scaled_integer).to be_nil
    end

    it "uses distinct reasons for 1.201 and 100.00" do
      expect(row_for("1.201").reason_code).to eq(:nonzero_remainder)
      expect(row_for("100.00").reason_code).to eq(:integer_overflow)
    end

    it "does not confuse exponent notation with rounding" do
      row = row_for("1.201E+1")
      expect(row).to be_accepted
      expect(row.exponent).to eq(-2)
      expect(row.coefficient).to eq(1201)
      expect(row.scaled_integer).to eq(1201)

      padded = row_for("1.2000E+1")
      expect(padded).to be_accepted
      expect(padded.declared_decimal_digits).to eq(3)
      expect(padded.scaled_integer).to eq(1200)
      expect(padded.reason_code).to be_nil
    end
  end

  describe "special values" do

    it "reports NaN without counting it as zero" do
      row = row_for("NaN")
      expect(row.nan?).to be true
      expect(row.status).to eq(:nan)
      expect(row.scaled_integer).to be_nil
    end

    it "reports infinities separately" do
      expect(row_for("Infinity").status).to eq(:infinity)
      expect(row_for("-Infinity").status).to eq(:infinity)
      expect(row_for("-Infinity").negative?).to be true
    end

    it "excludes special values from the normal total" do
      report = column.check([
        [ "amount", decimal("1.20") ],
        [ "missing", decimal("NaN") ],
        [ "overflow", decimal("Infinity") ]
      ])

      expect(report.total).to eq("1.20")
      expect(report.total_scaled).to eq(120)
      expect(report.counts[:special]).to eq(2)
      expect(report.counts[:nan]).to eq(1)
      expect(report.counts[:infinity]).to eq(1)
      expect(report.summary[:special][:excluded_from_total]).to eq(2)
    end
  end

  describe "original source recovery" do

    it "keeps the exact 16 byte payload for every row" do
      row = row_for("1.20")
      expect(row.raw_bytes.bytesize).to eq(16)
      expect(row.raw_hex).to eq("78000000000000000000000000003c30")
      expect(row.original_value.to_s).to eq("1.20")
      expect(row.source_intact?).to be true
    end

    it "distinguishes equal values with different raw representations" do
      report = column.check([
        [ "voucher-a", decimal("1.2") ],
        [ "voucher-b", decimal("1.20") ]
      ])

      rows = report.rows
      expect(rows.map(&:scaled_integer)).to eq([ 120, 120 ])
      expect(rows.map(&:raw_hex).uniq.length).to eq(2)
      expect(rows[0]).not_to be_same_source_as(rows[1])
      expect(report.same_value_different_scales.map { |group| group.map(&:label) })
        .to include(%w[voucher-a voucher-b])
    end

    it "recovers the source from raw bytes as well as from a value" do
      original = decimal("100.00")
      raw = original.to_bson.to_s

      row = column.accept_raw(raw, label: "raw")
      expect(row.status).to eq(:integer_overflow)
      expect(row.raw_hex).to eq(raw.unpack1("H*"))
      expect(row.original_value.to_s).to eq("100.00")
    end

    it "recovers rows that came from a decoded BSON document" do
      document = BSON::Document.new(
        "a" => decimal("1.2"),
        "b" => decimal("1.20")
      )
      buffer = BSON::ByteBuffer.new
      document.to_bson(buffer)
      decoded = BSON::Document.from_bson(
        BSON::ByteBuffer.new(buffer.to_s), mode: :bson
      )

      report = column.check([
        [ "a", decoded["a"] ],
        [ "b", decoded["b"] ]
      ])

      expect(report.rows.map(&:scaled_integer)).to eq([ 120, 120 ])
      expect(report.rows.map(&:origin_bytes).uniq.length).to eq(2)
      report.rows.each do |row|
        expect(row.original_value.to_bson.to_s).to eq(row.raw_bytes)
      end
    end
  end

  describe "zero signs" do

    it "keeps negative zero distinct from positive zero" do
      negative = row_for("-0.00")
      positive = row_for("0.00")

      expect(negative.zero?).to be true
      expect(negative.zero_sign).to eq(:negative)
      expect(negative.negative_zero?).to be true
      expect(positive.zero_sign).to eq(:positive)
      expect(negative.raw_hex).not_to eq(positive.raw_hex)
    end

    it "keeps the raw zero sign in the row hash" do
      expect(row_for("-0").to_h[:zero_sign]).to eq(:negative)
    end
  end

  describe "#check" do

    it "returns a report with every row and an accepted total" do
      report = column.check([
        [ "a", decimal("1.20") ],
        [ "b", decimal("1.2") ],
        [ "c", decimal("1.201") ],
        [ "d", decimal("100.00") ]
      ])

      expect(report.rows.length).to eq(4)
      expect(report.accepted.length).to eq(2)
      expect(report.rejected.length).to eq(2)
      expect(report.total).to eq("2.40")
      expect(report).not_to be_ok
    end

    it "accepts raw bytes and a ByteBuffer as input" do
      raw = decimal("1.20").to_bson.to_s

      expect(column.check(raw).rows.first.raw_hex).to eq(raw.unpack1("H*"))
      expect(column.check(BSON::ByteBuffer.new(raw)).rows.first.status)
        .to eq(:accepted)
    end

    it "supports a label => value hash" do
      report = column.check("a" => decimal("1.2"), "b" => decimal("2.34"))
      expect(report.total).to eq("3.54")
      expect(report.rows.map(&:label)).to eq(%w[a b])
    end

    it "raises with the report when finite rows are rejected" do
      expect do
        column.check!([ [ "a", decimal("1.201") ] ])
      end.to raise_error(BSON::Error::ColumnRejected) do |error|
        expect(error.report.rejected.length).to eq(1)
      end
    end

    it "renders a checklist including reasons and source bytes" do
      report = column.check([
        [ "a", decimal("1.20") ],
        [ "b", decimal("1.201") ],
        [ "c", decimal("NaN") ]
      ])

      expect(report.to_s).to include("a accepted")
      expect(report.to_s).to include("b nonzero_remainder")
      expect(report.to_s).to include("c nan")
      expect(report.to_s).to include("total=1.20")
    end
  end
end
