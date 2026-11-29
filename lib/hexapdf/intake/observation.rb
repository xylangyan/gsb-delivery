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

    # Contains the verified content and structure of one version of the intake file.
    #
    # An Observation is created by reading the relevant objects of the exact version of the PDF
    # file (i.e. a byte-range prefix of the archive).
    #
    # == Values
    #
    # The +values+ hash contains the verified text value for each column
    # (+:front_sample+, +:front_reading+, +:back_sample+, +:back_reading+, +:unit+) if that column
    # could be verified. A missing key means that the column couldn't be verified (either because
    # of a conflict or because the field is missing).
    #
    # == Signatures
    #
    # The +signatures+ array contains the signatures that are actually present in this version of
    # the PDF file. Each entry is a hash with the keys +:field+, +:value+ and +:column+ (the
    # column the signature is attached to).
    class Observation

      # Maps a concrete column to the logical group used for signature handling and conflict
      # reporting.
      COLUMN_GROUP = {
        front_sample: :sample,
        back_sample: :sample,
        front_reading: :reading,
        back_reading: :reading,
        unit: :unit,
      }.freeze

      # The index of the version this observation belongs to.
      attr_reader :version_index

      # The absolute end offset of the version.
      attr_reader :end_offset

      # A hash from column name to verified text value.
      attr_reader :values

      # The widgets found for each column.
      #
      # A hash from column name to an array of hashes describing the widgets. Each widget hash
      # contains +:page+, +:rect+, +:oid+ (if available), +:field+ (the full name of the field the
      # widget is bound to, or +nil+) and +:text+ (the decoded text value of the field).
      attr_reader :widgets

      # The fields found per column.
      #
      # A hash from column name to a hash with the keys +:field+, +:value+, +:oids+ and
      # +:name_count+.
      attr_reader :fields

      # All conflicts found while verifying this version.
      attr_reader :conflicts

      # The signatures present in this version.
      attr_reader :signatures

      # The number of pages of the document.
      attr_reader :page_count

      def initialize(version_index:, end_offset:, values:, widgets:, fields:, conflicts:,
                     signatures:, page_count:)
        @version_index = version_index
        @end_offset = end_offset
        @values = values.freeze
        @widgets = widgets.freeze
        @fields = fields.freeze
        @conflicts = conflicts.freeze
        @signatures = signatures.freeze
        @page_count = page_count
        freeze
      end

      # Returns +true+ if the given column was verified without any conflict.
      def verified?(column)
        @values.key?(column) && !@conflicts.any? {|conflict| conflict.column == column }
      end

      # Returns +true+ if a signature is present in this version which is attached to the given
      # column.
      def signed?(column)
        @signatures.any? {|sig| sig[:column] == column }
      end

      # Returns the signature for the given column, or +nil+.
      def signature_for(column)
        @signatures.find {|sig| sig[:column] == column }
      end

      # Returns the verified value for the given column or +nil+.
      def value(column)
        @values[column]
      end

      # Returns the conflicts for the given column.
      def conflicts_for(column)
        group = COLUMN_GROUP[column] || column
        @conflicts.select {|conflict| conflict.group == group }
      end

      # Returns a hash with the most important attributes.
      def to_h
        {
          version_index: @version_index,
          end_offset: @end_offset,
          values: @values.dup,
          page_count: @page_count,
          conflicts: @conflicts.map(&:to_h),
        }
      end

    end

  end
end
