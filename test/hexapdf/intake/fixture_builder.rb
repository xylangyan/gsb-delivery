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

require 'stringio'
require 'hexapdf/document'

module HexaPDF
  module Intake

    # Builds the incremental intake PDF fixtures for the tests.
    #
    # The builder creates a two-page PDF file with two text fields per page
    # (+intake.front.sample+, +intake.front.reading+, +intake.back.sample+, +intake.back.reading+)
    # and the catalog level unit field (+intake.unit+). It can append arbitrary incremental
    # updates to the file.
    #
    # All methods that append a version return the absolute end offset of the new version.
    module TestFixture

      SAMPLE_RECT = [10, 700, 210, 730].freeze
      READING_RECT = [10, 660, 210, 690].freeze
      UNIT_RECT = [300, 700, 400, 730].freeze
      BACK_UNIT_RECT = [300, 660, 400, 690].freeze

      # Turns a list of logical column names into signature descriptions, one signature per
      # column.
      def self.signatures(*columns)
        columns.flatten.map do |column|
          {field: "sig-#{column}", name: column.to_s, columns: [column]}
        end
      end

      module_function

      # Creates a new builder instance.
      def builder
        Builder.new
      end

      # Convenience method creating the full five version scenario described by the task.
      #
      # Returns a hash with the builder, the archive data and the version end offsets.
      def five_versions
        b = builder
        v1 = b.create(sample: 'S17', reading: '20', unit: '°C',
                      signatures: signatures(:sample, :reading, :unit))
        v2 = b.update(sample: 'S18', reading: '68', unit: '°F',
                      signatures: signatures(:sample, :reading))
        v3 = b.corrupt(sample: 'S18', reading: '68', unit: '°F')
        v4 = b.revert_corruption(signatures: signatures(:unit))
        v5 = b.update(sample: 'S18', reading: '68', unit: '°F', signatures: signatures(:reading))
        {builder: b, versions: [v1, v2, v3, v4, v5]}
      end

      # Builds the PDF incrementally.
      class Builder

        # The current binary data of the whole PDF file.
        attr_reader :data

        # The end offsets of all versions.
        attr_reader :versions

        def initialize
          @data = ''.b
          @versions = []
          @doc = nil
        end

        # Creates the first version.
        #
        # If +optimize+ is +true+, object streams and cross-reference streams are used (the form
        # fields then reside in an object stream).
        def create(sample:, reading:, unit:, signatures: [], optimize: false)
          @doc = HexaPDF::Document.new
          form = @doc.acro_form(create: true)
          @pages = [@doc.pages.add, @doc.pages.add]
          @fields = {}
          @pages.each_with_index do |page, index|
            %w[sample reading].each do |kind|
              name = "intake.#{index.zero? ? 'front' : 'back'}.#{kind}"
              field = form.create_text_field(name)
              field.create_widget(page, Rect: (kind == 'sample' ? SAMPLE_RECT : READING_RECT))
              @fields[name] = field
            end
          end
          @unit = form.create_text_field('intake.unit')
          @unit.create_widget(@pages[0], Rect: UNIT_RECT)
          set_values(sample: sample, reading: reading, unit: unit)
          if optimize
            io = StringIO.new
            @doc.write(io, compact: false, optimize: true)
            @data = io.string
            @versions << @data.bytesize
            @data.bytesize
          else
            append_version(signatures)
          end
        end

        # Appends an update that only changes the field values.
        def update(sample:, reading:, unit:, signatures: [])
          reopen
          set_values(sample: sample, reading: reading, unit: unit)
          append_version(signatures)
        end

        # Appends the third version: no signatures, extra widget at the back reading rectangle
        # bound to the original back reading field (updating the back page's annotation array), and
        # a second unit field with the same name and value added to the field tree (updating the
        # Kids array of the intake namespace field).
        def corrupt(sample:, reading:, unit:, signatures: [])
          reopen
          set_values(sample: sample, reading: reading, unit: unit)

          back_reading = @fields['intake.back.reading']
          extra = @doc.add({Type: :Annot, Subtype: :Widget, Rect: READING_RECT,
                            Parent: back_reading, FT: :Tx})
          @extra_widget_oid = extra.oid
          @pages[1][:Annots] << extra

          namespace = @doc.acro_form.field_by_name('intake')
          duplicate_unit = @doc.add({FT: :Tx, T: 'unit', Parent: namespace, V: unit},
                                    type: :XXAcroFormField, subtype: :Tx)
          @duplicate_field_oid = duplicate_unit.oid
          (namespace[:Kids] ||= []) << duplicate_unit

          append_version(signatures)
        end

        # Reverts the extra widget and duplicate field of the third version.
        def revert_corruption(signatures: [])
          reopen
          @pages[1][:Annots].value.reject! {|ref| ref.respond_to?(:oid) && ref.oid == @extra_widget_oid }
          namespace = @doc.acro_form.field_by_name('intake')
          namespace[:Kids].value.reject! do |ref|
            ref.respond_to?(:oid) && ref.oid == @duplicate_field_oid
          end
          append_version(signatures)
        end

        private

        def reopen
          @doc = HexaPDF::Document.new(io: StringIO.new(@data))
          @pages = [@doc.pages[0], @doc.pages[1]]
          @fields = {}
          @doc.acro_form.each_field {|field| @fields[field.full_field_name] = field }
          @unit = @fields['intake.unit']
        end

        def set_values(sample:, reading:, unit:)
          @fields['intake.front.sample'].field_value = sample
          @fields['intake.back.sample'].field_value = sample
          @fields['intake.front.reading'].field_value = reading
          @fields['intake.back.reading'].field_value = reading
          @unit.field_value = unit
        end

        def append_version(signatures)
          io = StringIO.new
          @doc.write(io, incremental: true, compact: false)
          @data = io.string
          @versions << @data.bytesize
          @data.bytesize
        end

      end

    end

  end
end
