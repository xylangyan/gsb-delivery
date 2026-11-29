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

module HexaPDF
  module Intake

    # Represents a published intake record.
    #
    # A publication is created when, after a received version, all three logical columns (sample,
    # reading, unit) can be verified and all columns that changed relative to the previous
    # publication are covered by a valid signature.
    #
    # The +sources+ hash maps each logical group (+:sample+, +:reading+, +:unit+) to the signature
    # that was used for the publication. The signature hash contains the +:field+ name and the
    # +:columns+ the signature approves. Additionally the actual widgets and fields that were used
    # at publication time are recorded in +widgets+ and +fields+.
    class Publication

      # The index of the version in which the publication happened.
      attr_reader :version_index

      # The one-based version number in which the publication happened.
      def version_number
        @version_index + 1
      end

      # The end offset of the version in which the publication happened.
      attr_reader :end_offset

      # The published record (a FormContent instance).
      attr_reader :record

      # The signatures used per logical group.
      attr_reader :sources

      # The widgets used per column at publication time.
      attr_reader :widgets

      # The fields used per column at publication time.
      attr_reader :fields

      def initialize(version_index:, end_offset:, record:, sources:, widgets: {}, fields: {})
        @version_index = version_index
        @end_offset = end_offset
        @record = record
        @sources = sources.freeze
        @widgets = widgets.freeze
        @fields = fields.freeze
        freeze
      end

      # Returns the sample number.
      def sample
        @record.front_sample
      end

      # Returns the reading.
      def reading
        @record.front_reading
      end

      # Returns the unit.
      def unit
        @record.unit
      end

      # Returns the signature used for the given group (:sample, :reading or :unit).
      def source(group)
        @sources[group]
      end

      # Returns the value for the given key of #to_h.
      def [](key)
        to_h[key]
      end

      # Returns the version index that supplied the signature for the given group, or +nil+.
      def source_version(group)
        @sources.dig(group, :version_index)
      end

      # Returns a hash with the record values and the provenance information.
      def to_h
        {
          version: @version_index,
          version_number: version_number,
          end_offset: @end_offset,
          sample: sample,
          reading: reading,
          unit: unit,
          record: {
            front_sample: @record.front_sample,
            front_reading: @record.front_reading,
            back_sample: @record.back_sample,
            back_reading: @record.back_reading,
            unit: @record.unit,
          },
          sources: @sources.transform_values do |source|
            next nil unless source
            {field: source[:field], name: source[:name], columns: source[:columns],
             version: source[:version_index]}
          end,
          widgets: @widgets,
          fields: @fields,
        }
      end

      def inspect # :nodoc:
        "#<Publication version=#{@version_index} sample=#{sample.inspect} " \
          "reading=#{reading.inspect} unit=#{unit.inspect}>"
      end

    end

  end
end
