# encoding: utf-8
# frozen_string_literal: true
require 'spec_helper'

RSpec.describe Mail::ResentReconciliation do
  def raw_mail(resent_headers)
    "From: origin@example.org\r\nTo: archive@example.org\r\nSubject: trace\r\n" \
      "#{resent_headers}\r\nbody\r\n"
  end

  let(:copy_a) do
    raw_mail(
      "Resent-From: intake@example.org\r\n" \
      "Resent-To: west@example.org,\r\n" \
      " east@example.org\r\n" \
      "Resent-From: relay@example.org\r\n" \
      "Resent-Message-ID: <route-3@example.org>"
    )
  end

  let(:copy_b) do
    raw_mail(
      "Resent-Date: Mon, 02 Nov 2026 10:03:00 +0000\r\n" \
      "Resent-To: north@example.org\r\n" \
      "Resent-Date: Mon, 02 Nov 2026 10:00:00 +0000\r\n" \
      "Resent-Date: Mon, 02 Nov 2026 10:06:00 +0000"
    )
  end

  let(:copy_c) do
    raw_mail(
      "Resent-Date: Mon, 02 Nov 2026 10:03:00 +0000\r\n" \
      "Resent-Date: Mon, 02 Nov 2026 10:00:00 +0000\r\n" \
      "Resent-To: south@example.org\r\n" \
      "Resent-Date: Mon, 02 Nov 2026 10:06:00 +0000"
    )
  end

  let(:registrations) { %w[R1 R2 R3] }

  def record(report, copy_index, field_type, value = nil)
    report.field_records_for_copy(copy_index).find do |entry|
      entry.field_type == field_type && (value.nil? || entry.value == value)
    end
  end

  describe '.build via Mail.reconcile_resent' do
    it 'accepts raw strings and Mail::Message objects interchangeably' do
      expect(Mail.reconcile_resent([copy_a, Mail.new(copy_b)], registrations)).to be_compatible
    end

    it 'rejects an empty registration list' do
      expect { Mail.reconcile_resent([copy_a], []) }.to raise_error(ArgumentError)
    end

    it 'rejects duplicate registration identifiers' do
      expect { Mail.reconcile_resent([copy_a], %w[R1 R1]) }.to raise_error(ArgumentError)
    end
  end

  describe 'one export in isolation' do
    let(:report) { Mail.reconcile_resent([copy_a], registrations) }

    it 'splits the contiguous segment into ordered blocks' do
      expect(report.field_records.map(&:segment)).to eq [0, 0, 1, 1]
    end

    it 'keeps every field ambiguous with its structural candidate registrations' do
      folded = record(report, 0, 'Resent-To')
      relay = record(report, 0, 'Resent-From', ['relay@example.org'])
      expect(report.assignment_for(folded).candidates).to eq %w[R1 R2]
      expect(report.assignment_for(folded)).to be_ambiguous
      expect(report.assignment_for(relay).candidates).to eq %w[R2 R3]
    end

    it 'reads folded address lists as ordered addresses' do
      folded = record(report, 0, 'Resent-To')
      expect(folded.value).to eq %w[west@example.org east@example.org]
    end

    it 'rejects two claims that cannot hold jointly' do
      folded = record(report, 0, 'Resent-To')
      relay = record(report, 0, 'Resent-From', ['relay@example.org'])
      expect(report.workable_claim?(folded => 'R2', relay => 'R2')).to eq false
    end

    it 'produces a full grouping for a workable joint claim' do
      folded = record(report, 0, 'Resent-To')
      relay = record(report, 0, 'Resent-From', ['relay@example.org'])
      grouping = report.grouping_for(folded => 'R1', relay => 'R2')
      expect(grouping).not_to be_nil
      expect(grouping.to_h.values.flatten.size).to eq report.field_records.size
    end

    it 'lists field kinds completely absent from the export' do
      expect(report.missing_fields(0)).to eq %w[Resent-Date]
    end
  end

  describe 'two compatible exports' do
    let(:report) { Mail.reconcile_resent([copy_a, copy_b], registrations) }

    it 'is compatible and determines the previously ambiguous fields' do
      expect(report).to be_compatible
      folded = record(report, 0, 'Resent-To')
      relay = record(report, 0, 'Resent-From', ['relay@example.org'])
      expect(report.assignment_for(folded).registration).to eq 'R2'
      expect(report.assignment_for(relay).registration).to eq 'R3'
    end

    it 'honours block order even when date instants run backwards' do
      dates = report.field_records_for_copy(1).select { |entry| entry.field_type == 'Resent-Date' }
      mapped = dates.to_h { |entry| [entry.value.iso8601, report.assignment_for(entry).registration] }
      expect(mapped).to eq(
        '2026-11-02T10:03:00+00:00' => 'R1',
        '2026-11-02T10:00:00+00:00' => 'R2',
        '2026-11-02T10:06:00+00:00' => 'R3'
      )
    end

    it 'reaches the same conclusion when the copy order is reversed' do
      reversed = Mail.reconcile_resent([copy_b, copy_a], registrations)
      signature = lambda do |result|
        result.groupings.map do |grouping|
          registrations.map do |registration|
            evidence = grouping.records_for(registration)
                              .map { |entry| [entry.field_type, entry.value.inspect] }.sort
            [registration, evidence]
          end
        end.map(&:inspect).sort
      end
      expect(signature.call(reversed)).to eq signature.call(report)
    end
  end

  describe 'a second pairing that shifts the determination' do
    it 'pins the folded field to R1 instead of R2' do
      report = Mail.reconcile_resent([copy_a, copy_c], registrations)
      folded = record(report, 0, 'Resent-To')
      south = record(report, 1, 'Resent-To')
      expect(report.assignment_for(folded).registration).to eq 'R1'
      expect(report.assignment_for(south).registration).to eq 'R2'
    end

    it 'finds the two date-heavy exports mutually compatible' do
      expect(Mail.reconcile_resent([copy_b, copy_c], registrations)).to be_compatible
    end
  end

  describe 'three incompatible exports' do
    let(:report) { Mail.reconcile_resent([copy_a, copy_b, copy_c], registrations) }

    it 'reports incompatibility and marks every field unmatched' do
      expect(report).to be_incompatible
      expect(report.field_records.map { |entry| report.assignment_for(entry) })
        .to all(be_unmatched)
    end

    it 'names the folded field and the two blocking export fields' do
      expect(report.incompatibility.core).to include(
        have_attributes(copy_number: 1, field_type: 'Resent-To'),
        have_attributes(copy_number: 2, field_type: 'Resent-To'),
        have_attributes(copy_number: 3, field_type: 'Resent-To')
      )
    end

    it 'states which registrations block each disputed field' do
      folded = report.incompatibility.blocked.find do |entry|
        entry[:field].copy_number == 1 && entry[:field].field_type == 'Resent-To'
      end
      expect(folded[:blocked_registrations]).to eq %w[R1 R2]
      blockers = folded[:blockers].map { |entry| [entry[:field].copy_number, entry[:registration]] }
      expect(blockers).to include([2, 'R1'], [3, 'R2'])
    end
  end

  describe 'byte ranges' do
    let(:report) { Mail.reconcile_resent([copy_a, copy_b], registrations) }

    it 'covers folding continuation lines and original line breaks' do
      folded = record(report, 0, 'Resent-To')
      start_position, finish_position = folded.byte_range
      expect(copy_a.byteslice(start_position, finish_position - start_position))
        .to eq "Resent-To: west@example.org,\r\n east@example.org\r\n"
      expect(folded.raw_text).to eq "Resent-To: west@example.org,\r\n east@example.org\r\n"
    end

    it 'round-trips every field through its recorded range' do
      sources = [copy_a, copy_b]
      report.field_records.each do |entry|
        start_position, finish_position = entry.byte_range
        expect(sources[entry.copy_index].byteslice(start_position, finish_position - start_position))
          .to eq entry.raw_text
      end
    end

    it 'preserves LF-only line endings verbatim' do
      lf_copy = copy_a.gsub("\r\n", "\n")
      lf_report = Mail.reconcile_resent([lf_copy], registrations)
      folded = lf_report.field_records.find { |entry| entry.field_type == 'Resent-To' }
      start_position, finish_position = folded.byte_range
      expect(lf_copy.byteslice(start_position, finish_position - start_position))
        .to eq "Resent-To: west@example.org,\n east@example.org\n"
    end
  end

  describe 'value comparison rules' do
    let(:two_blocks_one) do
      raw_mail(
        "Resent-Date: Mon, 02 Nov 2026 10:00:00 +0000\r\nResent-To: x@example.org, y@example.org\r\n" \
        "Resent-Message-ID: <z@example.org>\r\n" \
        "Resent-Date: Mon, 02 Nov 2026 11:00:00 +0000"
      )
    end

    it 'compares dates by their actual instant across time zones' do
      other = raw_mail(
        "Resent-Date: Mon, 02 Nov 2026 12:00:00 +0200\r\n" \
        "Resent-Message-ID:<z@example.org>\r\n" \
        "Resent-Date: Mon, 02 Nov 2026 11:00:00 +0000"
      )
      report = Mail.reconcile_resent([two_blocks_one, other], registrations[0, 2])
      first_date = report.field_records.find { |entry| entry.copy_index == 1 && entry.field_type == 'Resent-Date' }
      expect(report.assignment_for(first_date).registration).to eq 'R1'
    end

    it 'treats differently ordered address lists as different values' do
      first = raw_mail('Resent-To: x@example.org, y@example.org')
      other = raw_mail('Resent-To: y@example.org, x@example.org')
      report = Mail.reconcile_resent([first, other], registrations[0, 2])
      expect(report).to be_compatible
      expect(report.assignment_for(report.field_records_for_copy(0).first).candidates).to eq %w[R1 R2]
    end

    it 'allows the same address to recur in different resends' do
      repeated = raw_mail(
        "Resent-From: dup@example.org\r\nResent-To: a@example.org\r\nResent-From: dup@example.org"
      )
      report = Mail.reconcile_resent([repeated], registrations)
      expect(report.field_records.select { |entry| entry.field_type == 'Resent-From' }.map(&:segment)).to eq [0, 1]
      expect(report).to be_compatible
    end

    it 'reports incompatibility when an export has more blocks than registrations' do
      overflow = raw_mail(
        (0..3).map { |index| "Resent-Date: Mon, 02 Nov 2026 10:0#{index}:00 +0000" }.join("\r\n")
      )
      report = Mail.reconcile_resent([overflow], registrations)
      expect(report).to be_incompatible
      expect(report.field_records.map { |entry| report.assignment_for(entry) }).to all(be_unmatched)
    end

    it 'returns an empty compatible report when no resent fields exist' do
      plain = "From: o@example.org\r\nTo: a@example.org\r\nSubject: s\r\n\r\nbody\r\n"
      report = Mail.reconcile_resent([plain], registrations[0, 1])
      expect(report).to be_compatible
      expect(report.field_records).to be_empty
      expect(report.missing_fields(0).size).to eq 4
    end
  end

  describe 'ordinary headers' do
    it 'still reads plain To and From in the usual way' do
      message = Mail.new(copy_a)
      expect(message.to).to eq ['archive@example.org']
      expect(message.from).to eq ['origin@example.org']
    end
  end

  describe 'backlogs with sparse exports' do
    let(:four_registrations) { %w[R1 R2 R3 R4] }
    let(:copy_d) do
      raw_mail(
        "Resent-Date: Mon, 02 Nov 2026 09:00:00 +0000\r\nResent-From: hop1@example.org\r\n" \
        "Resent-Date: Mon, 02 Nov 2026 09:05:00 +0000\r\n" \
        "Resent-Date: Mon, 02 Nov 2026 09:10:00 +0000\r\nResent-Message-ID: <m3@example.org>"
      )
    end
    let(:copy_e) do
      raw_mail(
        "Resent-From: hop1@example.org\r\nResent-To: sink1@example.org\r\n" \
        "Resent-To: sink2@example.org\r\nResent-Message-ID: <m3@example.org>"
      )
    end

    it 'keeps under-determined fields ambiguous' do
      report = Mail.reconcile_resent([copy_d, copy_e], four_registrations)
      hop1 = report.field_records.find { |entry| entry.value == ['hop1@example.org'] }
      expect(report.assignment_for(hop1).candidates).to eq %w[R1 R2]
    end

    it 'answers targeted claims without enumerating all groupings' do
      report = Mail.reconcile_resent([copy_d, copy_e], four_registrations)
      sink1 = report.field_records.find { |entry| entry.value == ['sink1@example.org'] }
      expect(report.workable_claim?(sink1 => 'R3')).to eq false
      grouping = report.grouping_for(sink1 => 'R1')
      expect(grouping.to_h.values.flatten.size).to eq report.field_records.size
    end

    it 'pins every block once a complete export joins the set' do
      copy_f = raw_mail(
        "Resent-Date: Mon, 02 Nov 2026 09:00:00 +0000\r\n" \
        "Resent-Date: Mon, 02 Nov 2026 09:05:00 +0000\r\n" \
        "Resent-Date: Mon, 02 Nov 2026 09:10:00 +0000\r\n" \
        "Resent-Date: Mon, 02 Nov 2026 09:15:00 +0000"
      )
      report = Mail.reconcile_resent([copy_d, copy_e, copy_f], four_registrations)
      sink2 = report.field_records.find { |entry| entry.value == ['sink2@example.org'] }
      message_id = report.field_records.find { |entry| entry.field_type == 'Resent-Message-ID' }
      expect(report.assignment_for(sink2).registration).to eq 'R3'
      expect(report.assignment_for(message_id).registration).to eq 'R3'
    end
  end
end
