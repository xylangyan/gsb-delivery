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

describe HexaPDF::Intake do
  it "is a module" do
    assert_kind_of(Module, HexaPDF::Intake)
  end
end

describe HexaPDF::Intake::Archive do
  before do
    @data = "0123456789abcdef".b
  end

  it "reads from a binary string" do
    archive = HexaPDF::Intake::Archive.new(@data)
    assert_equal(16, archive.size)
    assert_equal('3456', archive.read_at(3, 4))
    assert_equal('cdef', archive.read_at(12, 100))
    assert_equal('', archive.read_at(100, 1))
  end

  it "reads from a file" do
    file = Tempfile.new('intake-archive')
    file.binmode
    file.write(@data)
    file.close
    archive = HexaPDF::Intake::Archive.new(file.path)
    assert_equal(16, archive.size)
    assert_equal('89ab', archive.read_at(8, 4))
    archive.close
  ensure
    file&.unlink
  end

  it "treats long strings as data, not as file names" do
    data = ('x' * 5000).b
    archive = HexaPDF::Intake::Archive.new(data)
    assert_equal(5000, archive.size)
  end

  describe "the IO view" do
    before do
      @archive = HexaPDF::Intake::Archive.new(@data)
    end

    it "limits reads to the given number of bytes" do
      io = @archive.io(limit: 5)
      assert_equal('01234', io.read)
      assert(io.eof?)
    end

    it "supports seeking and reading" do
      io = @archive.io(limit: 8)
      io.seek(2)
      assert_equal('2345', io.read(4))
      assert_equal(6, io.pos)
      io.pos = 0
      assert_equal('01', io.read(2))
    end

    it "supports seeking relative to the current position and the end" do
      io = @archive.io(limit: 8)
      io.seek(4)
      io.seek(-2, IO::SEEK_CUR)
      assert_equal('23', io.read(2))
      io.seek(-2, IO::SEEK_END)
      assert_equal('67', io.read)
    end

    it "supports reading with an output buffer" do
      io = @archive.io(limit: 4)
      buffer = +'old'
      io.read(2, buffer)
      assert_equal('01', buffer)
    end

    it "provides the IO compatibility methods" do
      io = @archive.io(limit: 4)
      assert_same(io, io.binmode)
      assert(io.binmode?)
      assert_same(io, io.flush)
      assert_nil(io.close)
      assert_equal(0, io.rewind)
      assert_equal('0123', io.read)
    end

    it "raises for invalid whence values" do
      io = @archive.io(limit: 4)
      assert_raises(ArgumentError) { io.seek(0, 42) }
    end
  end

  it "supports sources with positional reads" do
    source = Object.new
    def source.size
      8
    end
    def source.read_at(offset, length)
      "abcdefgh"[offset, length]
    end
    archive = HexaPDF::Intake::Archive.new(source)
    assert_equal('cdef', archive.read_at(2, 4))
  end

  it "supports byte range readers with read(offset, length)" do
    source = Object.new
    def source.size
      8
    end
    def source.read(offset, length)
      "abcdefgh"[offset, length]
    end
    archive = HexaPDF::Intake::Archive.new(source)
    assert_equal('defg', archive.read_at(3, 4))
  end

  it "supports plain IO sources" do
    archive = HexaPDF::Intake::Archive.new(StringIO.new(@data))
    assert_equal('4567', archive.read_at(4, 4))
  end

  it "raises for unsupported sources" do
    assert_raises(ArgumentError) { HexaPDF::Intake::Archive.new(Object.new) }
  end
end

describe HexaPDF::Intake::Version do
  it "normalizes the signature descriptions" do
    version = HexaPDF::Intake::Version.new(0, 100, [
                                             'sig1',
                                             [:sig2, [:front_sample]],
                                             {field: 'sig3', columns: [:back_reading], name: 'x'},
                                           ])
    assert_equal(0, version.index)
    assert_equal(100, version.end_offset)
    assert_equal([:sample, :reading, :unit], version.signatures[0][:columns])
    assert_equal([:sample], version.signatures[1][:columns])
    assert_equal([:reading], version.signatures[2][:columns])
    assert_equal('x', version.signatures[2][:name])
    assert_equal('sig2', version.signatures[1][:name])
  end

  it "returns signatures per logical column" do
    version = HexaPDF::Intake::Version.new(0, 100, [{field: 's', columns: [:front_sample]}])
    refute_nil(version.signature_for(:sample))
    assert_nil(version.signature_for(:unit))
    assert(version.signed?(:sample))
    refute(version.signed?(:reading))
    assert_equal(1, version.signatures_for(:sample).size)
  end

  it "raises for unsupported signature descriptions" do
    assert_raises(ArgumentError) { HexaPDF::Intake::Version.new(0, 100, [42]) }
  end
end

describe HexaPDF::Intake::Template do
  it "provides the default template" do
    template = HexaPDF::Intake::Template.default
    assert_equal([:front_sample, :front_reading, :back_sample, :back_reading],
                 template.slots.map(&:column))
    assert_equal([0, 0, 1, 1], template.slots.map(&:page))
    assert_equal('intake.unit', template.unit_field)
    assert_equal([:front_sample, :front_reading, :back_sample, :back_reading, :unit],
                 template.columns)
    assert_same(template, HexaPDF::Intake::Template.default)
  end

  it "finds slots by column and location" do
    template = HexaPDF::Intake::Template.default
    assert_equal(0, template.slot_for(:front_sample).page)
    assert_equal(1, template.slot_at(1, [10, 700, 210, 730]).page)
    assert_nil(template.slot_at(0, [0, 0, 1, 1]))
  end

  it "finds sample and reading slots by side" do
    template = HexaPDF::Intake::Template.default
    assert_equal(:front_sample, template.sample_slot(:front).column)
    assert_equal(:back_sample, template.sample_slot(:back).column)
    assert_equal(:front_reading, template.reading_slot(:front).column)
    assert_equal(:back_reading, template.reading_slot(:back).column)
    assert_equal(2, template.sample_slots.size)
    assert_equal(2, template.reading_slots.size)
  end

  it "can be created from hashes" do
    template = HexaPDF::Intake::Template.new(
      [{page: 0, rect: [1, 2, 3, 4], field: 'a', column: :front_sample, role: :sample}],
      unit_field: 'u'
    )
    assert_equal([1.0, 2.0, 3.0, 4.0], template.slots[0].rect)
    assert_equal('u', template.unit_field)
    assert_equal([:front_sample, :unit], template.columns)
  end
end

describe HexaPDF::Intake::Conflict do
  it "exposes its data" do
    conflict = HexaPDF::Intake::Conflict.new(:missing_widget, column: :sample, slot: :front_sample,
                                             page: 0, rect: [1, 2, 3, 4], field: 'f',
                                             message: 'msg')
    assert_equal(:missing_widget, conflict.kind)
    assert_equal(:sample, conflict.column)
    assert_equal(1, conflict.page_number)
    assert_equal([1.0, 2.0, 3.0, 4.0], conflict.rect)
    assert_equal('f', conflict.field)
    assert_equal({kind: :missing_widget, column: :sample, group: :sample, message: 'msg',
                  slot: :front_sample, page: 0, page_number: 1, rect: [1.0, 2.0, 3.0, 4.0],
                  field: 'f'}, conflict.to_h)
    assert_match(/missing_widget/, conflict.inspect)
  end

  it "handles conflicts without page or rect" do
    conflict = HexaPDF::Intake::Conflict.new(:duplicate_field, column: :unit, message: 'msg')
    assert_nil(conflict.page_number)
    refute(conflict.to_h.key?(:page))
    refute(conflict.to_h.key?(:rect))
    refute(conflict.to_h.key?(:field))
  end
end

describe HexaPDF::ParseCache do
  it "stores and retrieves revisions and object streams" do
    cache = HexaPDF::ParseCache.new
    assert_nil(cache.fetch_revision(10))
    assert_nil(cache.fetch_object_stream([1, 10]))

    xref = HexaPDF::XRefSection.new
    xref.add_in_use_entry(1, 0, 10)
    cache.store_revision(10, xref, {Size: 2})
    result = cache.fetch_revision(10)
    assert_equal(10, result[0][1, 0].pos)
    assert_equal({Size: 2}, result[1])
    assert_equal(1, cache.revision_count)

    data = Object.new
    cache.store_object_stream([1, 10], data)
    assert_same(data, cache.fetch_object_stream([1, 10]))
    assert_equal(1, cache.object_stream_count)

    cache.clear
    assert_equal(0, cache.revision_count)
    assert_equal(0, cache.object_stream_count)
  end
end
