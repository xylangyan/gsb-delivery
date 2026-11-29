# -*- encoding: utf-8; frozen_string_literal: true -*-
#
#--
# This file is part of HexaPDF.
#
# HexaPDF - A Versatile PDF Creation and Manipulation Library For Ruby
# Copyright (C) 2014-2026 Thomas Leitner
#
# HexaPDF is free software: you can redistribute it and/or modify it
# under the terms of the GNU Affero General Public License version 3 as
# published by the Free Software Foundation with the addition of the
# following permission added to Section 15 as permitted in Section 7(a):
# FOR ANY PART OF THE COVERED WORK IN WHICH THE COPYRIGHT IS OWNED BY
# THOMAS LEITNER, THOMAS LEITNER DISCLAIMS THE WARRANTY OF NON
# INFRINGEMENT OF THIRD PARTY RIGHTS.
#
# HexaPDF is distributed in the hope that it will be useful, but WITHOUT
# ANY WARRANTY; without even the implied warranty of MERCHANTABILITY or
# FITNESS FOR A PARTICULAR PURPOSE. See the GNU Affero General Public
# License for more details.
#
# You should have received a copy of the GNU Affero General Public
# License along with HexaPDF. If not, see <http://www.gnu.org/licenses/>.
#
# The interactive user interfaces in modified source and object code
# versions of HexaPDF must display Appropriate Legal Notices, as required
# under Section 5 of the GNU Affero General Public License version 3.
#
# In accordance with Section 7(b) of the GNU Affero General Public
# License, a covered work must retain the producer line in every PDF that
# is created or manipulated using HexaPDF.
#
# If the GNU Affero General Public License doesn't fit your need,
# commercial licenses are available at <https://gettalong.at/hexapdf/>.
#++

require 'test_helper'
require 'tempfile'
require 'stringio'
require 'hexapdf/intake'
require_relative 'intake/fixture_builder'

describe HexaPDF::Intake::Query do
  # Runs the standard five version scenario and returns the query and the version offsets.
  def build_five_versions(query = nil)
    fixture = HexaPDF::Intake::TestFixture.five_versions
    query ||= HexaPDF::Intake::Query.new(fixture[:builder].data)
    signatures = [
      HexaPDF::Intake::TestFixture.signatures(:sample, :reading, :unit),
      HexaPDF::Intake::TestFixture.signatures(:sample, :reading),
      [],
      HexaPDF::Intake::TestFixture.signatures(:unit),
      HexaPDF::Intake::TestFixture.signatures(:reading),
    ]
    fixture[:builder].versions.each_with_index do |offset, index|
      query.add_version(end_offset: offset, signatures: signatures[index])
    end
    [query, fixture]
  end

  describe "the standard five version scenario" do
    before do
      @query, @fixture = build_five_versions
    end

    it "publishes the first version with all three columns" do
      publication = @query.publication(0)
      refute_nil(publication)
      assert_equal(0, publication.version_index)
      assert_equal('S17', publication.sample)
      assert_equal('20', publication.reading)
      assert_equal('°C', publication.unit)
      assert_equal({front_sample: 'S17', front_reading: '20', back_sample: 'S17',
                    back_reading: '20', unit: '°C'}, publication.record.to_h)
    end

    it "does not publish the second version because the unit is not signed" do
      assert_equal(@query.publication(0), @query.publication(1))
      assert_equal([:unit], @query.missing_columns(1))
      assert_empty(@query.status(1)[:conflicts])
      assert_equal({front_sample: 'S18', front_reading: '68', back_sample: 'S18',
                    back_reading: '68', unit: '°F'}, @query.status(1)[:values])
    end

    it "reports both conflicts of the third version" do
      status = @query.status(2)
      conflicts = status[:conflicts]
      assert_equal([:duplicate_field, :multiple_widgets], conflicts.map(&:kind).sort)
      multiple = conflicts.find {|c| c.kind == :multiple_widgets }
      assert_equal(:back_reading, multiple.column)
      assert_equal(:reading, multiple.group)
      assert_equal(2, multiple.page_number)
      assert_equal([10.0, 660.0, 210.0, 690.0], multiple.rect)
      duplicate = conflicts.find {|c| c.kind == :duplicate_field }
      assert_equal(:unit, duplicate.column)
      assert_equal('intake.unit', duplicate.field)
      assert_equal([:reading, :unit], @query.missing_columns(2))
      assert_equal('S17', @query.status(2)[:published_record].sample)
    end

    it "only misses the reading signature after the fourth version" do
      assert_equal([:reading], @query.missing_columns(3))
      assert_equal(@query.publication(0), @query.publication(3))
      assert_empty(@query.status(3)[:conflicts])
    end

    it "publishes S18, 68, °F with the fifth version and correct provenance" do
      publication = @query.publication(4)
      refute_nil(publication)
      assert_equal(4, publication.version_index)
      assert_equal(5, publication.version_number)
      assert_equal('S18', @query.latest.sample)
      assert_equal('68', @query.latest.reading)
      assert_equal('°F', @query.latest.unit)
      assert_equal({sample: 1, reading: 4, unit: 3},
                   publication.sources.transform_values {|source| source[:version_index] })
      assert_equal({sample: 2, reading: 5, unit: 4},
                   @query.provenance.transform_values {|source| source[:version_number] })
    end

    it "keeps the historical publications of earlier versions" do
      assert_equal('S17', @query.publication(0).sample)
      assert_equal(@query.publication(0), @query.publication(1))
      assert_equal(@query.publication(0), @query.publication(2))
      assert_equal([:unit], @query.missing_columns(1))
      assert_equal([:reading, :unit], @query.missing_columns(2))
    end

    it "returns the last publication as #latest" do
      assert_equal(@query.publication(4), @query.latest)
      assert_equal('S18', @query.latest_record.front_sample)
      assert_equal(@query.publications.last, @query.latest)
    end
  end

  describe "signature carry-over" do
    it "invalidates a signature when a later version cannot verify the column" do
      fixture = HexaPDF::Intake::TestFixture.five_versions
      query = HexaPDF::Intake::Query.new(fixture[:builder].data)
      hexa = HexaPDF::Intake::TestFixture
      query.add_version(end_offset: fixture[:builder].versions[0],
                        signatures: hexa.signatures(:sample, :reading, :unit))
      query.add_version(end_offset: fixture[:builder].versions[1],
                        signatures: hexa.signatures(:sample, :reading))
      query.add_version(end_offset: fixture[:builder].versions[2])
      assert_equal([:reading, :unit], query.missing_columns(2))
      query.add_version(end_offset: fixture[:builder].versions[3],
                        signatures: hexa.signatures(:reading))
      assert_equal([:unit], query.missing_columns(3))
    end

    it "invalidates the reading signature when the sample changes" do
      fixture = HexaPDF::Intake::TestFixture.five_versions
      builder = fixture[:builder]
      query = HexaPDF::Intake::Query.new(builder.data)
      hexa = HexaPDF::Intake::TestFixture
      query.add_version(end_offset: builder.versions[0],
                        signatures: hexa.signatures(:sample, :reading, :unit))
      query.add_version(end_offset: builder.versions[1],
                        signatures: hexa.signatures(:sample, :reading))
      query.add_version(end_offset: builder.versions[2])
      query.add_version(end_offset: builder.versions[3], signatures: hexa.signatures(:unit))
      assert_equal([:reading], query.missing_columns(3))
    end

    it "requires a new signature for changed columns but keeps unchanged ones" do
      fixture = HexaPDF::Intake::TestFixture.five_versions
      builder = fixture[:builder]
      query = HexaPDF::Intake::Query.new(builder.data)
      hexa = HexaPDF::Intake::TestFixture
      query.add_version(end_offset: builder.versions[0],
                        signatures: hexa.signatures(:sample, :reading, :unit))
      query.add_version(end_offset: builder.versions[1],
                        signatures: hexa.signatures(:sample, :reading))
      query.add_version(end_offset: builder.versions[2])
      query.add_version(end_offset: builder.versions[3], signatures: hexa.signatures(:unit))
      query.add_version(end_offset: builder.versions[4], signatures: [])
      # The sample signature from version 1 is not carried into version 4 because version 3 (the
      # version after the publication baseline) had a conflict on the reading column only.
      assert_equal('S18', query.observation(3).values[:front_sample])
    end
  end

  describe "add_version" do
    it "accepts positional arguments" do
      fixture = HexaPDF::Intake::TestFixture.five_versions
      query = HexaPDF::Intake::Query.new(fixture[:builder].data)
      version = query.add_version(fixture[:builder].versions[0])
      assert_equal(0, version.index)
      assert_equal(1, query.version_count)
    end

    it "is idempotent for the same end offset" do
      @query, @fixture = build_five_versions
      count = @query.version_count
      @query.add_version(end_offset: @fixture[:builder].versions[2], signatures: [])
      assert_equal(count, @query.version_count)
    end

    it "raises for versions that are not in increasing order" do
      query, fixture = build_five_versions
      assert_raises(HexaPDF::Error) do
        query.add_version(end_offset: fixture[:builder].versions[0] - 1, signatures: [])
      end
    end

    it "raises for end offsets beyond the archive" do
      query, fixture = build_five_versions
      assert_raises(HexaPDF::Error) do
        query.add_version(end_offset: fixture[:builder].data.bytesize + 100)
      end
    end
  end

  describe "template derivation" do
    it "derives the template from the widgets of the file" do
      @query, = build_five_versions
      template = @query.template
      assert_equal([:front_sample, :front_reading, :back_sample, :back_reading],
                   template.slots.map(&:column))
      assert_equal([0, 0, 1, 1], template.slots.map(&:page))
      assert_equal([10.0, 700.0, 210.0, 730.0], template.slot_for(:front_sample).rect)
      assert_equal('intake.unit', template.unit_field)
    end

    it "accepts an explicit template hash" do
      fixture = HexaPDF::Intake::TestFixture.five_versions
      template = {
        front_sample: {page: 0, rect: [10, 700, 210, 730], field: 'intake.front.sample'},
        front_reading: {page: 0, rect: [10, 660, 210, 690], field: 'intake.front.reading'},
        back_sample: {page: 1, rect: [10, 700, 210, 730], field: 'intake.back.sample'},
        back_reading: {page: 1, rect: [10, 660, 210, 690], field: 'intake.back.reading'},
      }
      query = HexaPDF::Intake::Query.new(fixture[:builder].data, template: template)
      query.add_version(end_offset: fixture[:builder].versions[0])
      assert_equal('S17', query.status(0)[:values][:front_sample])
    end

    it "accepts an explicit Template object" do
      fixture = HexaPDF::Intake::TestFixture.five_versions
      query = HexaPDF::Intake::Query.new(fixture[:builder].data,
                                         template: HexaPDF::Intake::Template.default)
      assert_same(HexaPDF::Intake::Template.default, query.template)
      query.add_version(end_offset: fixture[:builder].versions[0])
      assert_equal('S17', query.status(0)[:values][:back_sample])
    end
  end

  describe "reading from files" do
    it "works with a file path" do
      fixture = HexaPDF::Intake::TestFixture.five_versions
      file = Tempfile.new('intake-query')
      file.binmode
      file.write(fixture[:builder].data)
      file.close
      query = HexaPDF::Intake::Query.new(file.path)
      fixture[:builder].versions.each do |offset|
        query.add_version(end_offset: offset)
      end
      assert_equal('S17', query.status(0)[:values][:front_sample])
    ensure
      file&.unlink
    end

    it "works with a byte range reading source" do
      fixture = HexaPDF::Intake::TestFixture.five_versions
      data = fixture[:builder].data
      source = Object.new
      source.define_singleton_method(:size) { data.bytesize }
      source.define_singleton_method(:read_at) {|offset, length| data.byteslice(offset, length) }
      query = HexaPDF::Intake::Query.new(source)
      hexa = HexaPDF::Intake::TestFixture
      fixture[:builder].versions.each do |offset|
        query.add_version(end_offset: offset, signatures: hexa.signatures(:sample, :reading, :unit))
      end
      assert_equal('S17', query.status(0)[:values][:front_sample])
      assert_equal('S18', query.latest.sample)
    end

    it "shares the parse cache between versions" do
      @query, @fixture = build_five_versions
      cache = @query.parse_cache
      assert_equal(5, cache.revision_count)
    end

    it "can be created via the module level convenience method" do
      fixture = HexaPDF::Intake::TestFixture.five_versions
      query = HexaPDF::Intake.open(fixture[:builder].data)
      assert_kind_of(HexaPDF::Intake::Query, query)
    end

    it "reuses cached cross-reference sections for later versions" do
      cache = HexaPDF::ParseCache.new
      fixture = HexaPDF::Intake::TestFixture.five_versions
      data = fixture[:builder].data
      original = HexaPDF::Parser.instance_method(:parse_xref_section_and_trailer)
      parsed_offsets = []
      HexaPDF::Parser.class_eval do
        define_method(:parse_xref_section_and_trailer) do |offset|
          parsed_offsets << offset
          original.bind_call(self, offset)
        end
      end
      begin
        fixture[:builder].versions.each do |offset|
          HexaPDF::Document.new(io: HexaPDF::Intake::Archive.new(data).io(limit: offset),
                                parse_cache: cache)
        end
      ensure
        HexaPDF::Parser.class_eval { define_method(:parse_xref_section_and_trailer, original) }
      end
      assert_equal(parsed_offsets.uniq, parsed_offsets)
      assert_equal(5, parsed_offsets.size)
    end
  end

  describe "publications before the first publication" do
    it "returns nil for versions before the first publication" do
      fixture = HexaPDF::Intake::TestFixture.five_versions
      builder = fixture[:builder]
      query = HexaPDF::Intake::Query.new(builder.data,
                                         template: HexaPDF::Intake::Template.default)
      query.add_version(end_offset: builder.versions[1], signatures: [])
      assert_nil(query.latest)
      assert_nil(query.publication(0))
      assert_nil(query.record_at(0))
      assert_equal([:sample, :reading, :unit], query.missing_columns(0))
    end
  end

  describe "conflicts" do
    it "reports a missing widget at the expected location" do
      fixture = HexaPDF::Intake::TestFixture.five_versions
      data = fixture[:builder].data
      doc = HexaPDF::Document.new(io: StringIO.new(data))
      page = doc.pages[0]
      page[:Annots].value.delete_at(0)
      io = StringIO.new
      doc.write(io, incremental: true, compact: false)
      query = HexaPDF::Intake::Query.new(io.string, template: HexaPDF::Intake::Template.default)
      query.add_version(end_offset: io.string.bytesize)
      conflict = query.conflicts(0).first
      assert_equal(:missing_widget, conflict.kind)
      assert_equal(:front_sample, conflict.column)
      assert_equal(1, conflict.page_number)
      refute(query.status(0)[:values].key?(:front_sample))
    end

    it "reports a widget bound to the wrong field" do
      builder = HexaPDF::Intake::TestFixture.builder
      builder.create(sample: 'S17', reading: '20', unit: 'C')
      doc = HexaPDF::Document.new(io: StringIO.new(builder.data))
      doc.pages[0][:Annots][0][:Parent] = doc.acro_form.field_by_name('intake.front.reading')
      io = StringIO.new
      doc.write(io, incremental: true, compact: false)
      query = HexaPDF::Intake::Query.new(io.string, template: HexaPDF::Intake::Template.default)
      query.add_version(end_offset: io.string.bytesize)
      conflict = query.conflicts(0).find {|c| c.kind == :wrong_field }
      refute_nil(conflict)
      assert_equal(:front_sample, conflict.column)
      assert_equal(1, conflict.page_number)
      refute(query.status(0)[:values].key?(:front_sample))
    end

    it "reports front/back values that differ" do
      builder = HexaPDF::Intake::TestFixture.builder
      builder.create(sample: 'S17', reading: '20', unit: 'C')
      doc = HexaPDF::Document.new(io: StringIO.new(builder.data))
      doc.acro_form.field_by_name('intake.back.sample').field_value = 'S18'
      io = StringIO.new
      doc.write(io, incremental: true, compact: false)
      query = HexaPDF::Intake::Query.new(io.string, template: HexaPDF::Intake::Template.default)
      query.add_version(end_offset: io.string.bytesize)
      conflict = query.conflicts(0).find {|c| c.kind == :inconsistent_values }
      refute_nil(conflict)
      assert_equal(:sample, conflict.group)
      refute(query.status(0)[:values].key?(:front_sample))
      refute(query.status(0)[:values].key?(:back_sample))
    end

    it "reports a missing unit field" do
      builder = HexaPDF::Intake::TestFixture.builder
      builder.create(sample: 'S17', reading: '20', unit: 'C')
      doc = HexaPDF::Document.new(io: StringIO.new(builder.data))
      namespace = doc.acro_form.field_by_name('intake')
      namespace[:Kids].value.reject! do |ref|
        doc.deref(ref)[:T] == 'unit'
      end
      io = StringIO.new
      doc.write(io, incremental: true, compact: false)
      query = HexaPDF::Intake::Query.new(io.string, template: HexaPDF::Intake::Template.default)
      query.add_version(end_offset: io.string.bytesize)
      conflict = query.conflicts(0).find {|c| c.kind == :missing_field }
      refute_nil(conflict)
      assert_equal(:unit, conflict.column)
      refute(query.status(0)[:values].key?(:unit))
    end
  end

  describe "reading older revisions" do
    it "interprets each version with its own catalog and objects" do
      builder = HexaPDF::Intake::TestFixture.builder
      hexa = HexaPDF::Intake::TestFixture
      offset1 = builder.create(sample: 'S17', reading: '20', unit: 'C',
                               signatures: hexa.signatures(:sample, :reading, :unit))
      doc = HexaPDF::Document.new(io: StringIO.new(builder.data))
      doc.acro_form.field_by_name('intake.front.sample').field_value = 'S18'
      doc.acro_form.field_by_name('intake.back.sample').field_value = 'S18'
      doc.catalog[:PageMode] = :UseNone
      io = StringIO.new
      doc.write(io, incremental: true, compact: false)
      offset2 = io.string.bytesize

      query = HexaPDF::Intake::Query.new(io.string)
      query.add_version(end_offset: offset1, signatures: hexa.signatures(:sample, :reading, :unit))
      query.add_version(end_offset: offset2, signatures: hexa.signatures(:sample, :reading, :unit))
      assert_equal('S17', query.status(0)[:values][:front_sample])
      assert_equal('S18', query.status(1)[:values][:front_sample])
      assert_equal('S17', query.publication(0).sample)
      assert_equal('S18', query.publication(1).sample)
    end
  end

  describe "object and cross-reference streams" do
    it "reads form fields stored in object streams and handles xref streams" do
      builder = HexaPDF::Intake::TestFixture.builder
      hexa = HexaPDF::Intake::TestFixture
      offset1 = builder.create(sample: 'S17', reading: '20', unit: 'C',
                               signatures: hexa.signatures(:sample, :reading, :unit),
                               optimize: true)
      offset2 = builder.update(sample: 'S18', reading: '68', unit: 'F',
                               signatures: hexa.signatures(:sample, :reading, :unit))
      query = HexaPDF::Intake::Query.new(builder.data)
      query.add_version(end_offset: offset1, signatures: hexa.signatures(:sample, :reading, :unit))
      query.add_version(end_offset: offset2, signatures: hexa.signatures(:sample, :reading, :unit))
      assert_equal('S17', query.status(0)[:values][:front_sample])
      assert_equal('S18', query.status(1)[:values][:front_sample])
      assert_operator(query.parse_cache.revision_count, :>=, 2)
      assert_operator(query.parse_cache.object_stream_count, :>=, 1)
    end
  end
end
