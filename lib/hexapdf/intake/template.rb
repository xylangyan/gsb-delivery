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

require 'hexapdf/error'

module HexaPDF
  module Intake

    # Describes the columns of an intake record and where the corresponding form fields and widgets
    # are expected to be found.
    #
    # A template combines the logical column name (e.g. +:front_sample+) with
    #   * the PDF field that the widgets at the expected locations must be bound to,
    #   * the page and rectangle of the expected widget and
    #   * the role of the column (+:sample+, +:reading+ or +:unit+).
    #
    # == Default Template
    #
    # The default template describes a two-sided form:
    #
    # * Page 0 has one widget for the sample number bound to +intake.front.sample+ and one widget
    #   for the reading bound to +intake.front.reading+.
    # * Page 1 has the same two widgets, but bound to +intake.back.sample+ and
    #   +intake.back.reading+.
    # * The catalog level form contains exactly one text field +intake.unit+.
    #
    # The default rectangles are only used if the location of the widgets cannot be derived from
    # the file itself (see Query). The positions are:
    #
    # * sample:  [10, 700, 210, 730]
    # * reading: [10, 660, 210, 690]
    class Template

      # The definition of one expected widget location.
      Slot = Struct.new(:page, :rect, :field, :column, :role) do
        # Returns the rectangle as an array of four numbers.
        def rect_array
          rect
        end

        def inspect # :nodoc:
          "#<Slot #{column} page=#{page} rect=#{rect.inspect} field=#{field}>"
        end
      end

      # The columns of the default template in a fixed order.
      DEFAULT_COLUMNS = [:front_sample, :front_reading, :back_sample, :back_reading, :unit].freeze

      # The mapping from column name to the role and side of the column.
      COLUMN_INFO = {
        front_sample: {role: :sample, side: :front},
        front_reading: {role: :reading, side: :front},
        back_sample: {role: :sample, side: :back},
        back_reading: {role: :reading, side: :back},
        unit: {role: :unit, side: nil},
      }.freeze

      # The non-unit columns together with their expected field names and roles, in canonical
      # order. Used for deriving a template from an existing document.
      DEFAULT_SLOTS = [
        [:front_sample, 'intake.front.sample', :sample],
        [:front_reading, 'intake.front.reading', :reading],
        [:back_sample, 'intake.back.sample', :sample],
        [:back_reading, 'intake.back.reading', :reading],
      ].freeze

      # The rectangle of the sample slot on both pages (used by the default template).
      SAMPLE_RECT = [10.0, 700.0, 210.0, 730.0].freeze

      # The rectangle of the reading slot on both pages (used by the default template).
      READING_RECT = [10.0, 660.0, 210.0, 690.0].freeze

      # The name of the shared unit field.
      UNIT_FIELD = 'intake.unit'.freeze

      # Returns the static default template.
      def self.default
        @default ||= new(
          [
            Slot.new(0, SAMPLE_RECT.dup, 'intake.front.sample', :front_sample, :sample),
            Slot.new(0, READING_RECT.dup, 'intake.front.reading', :front_reading, :reading),
            Slot.new(1, SAMPLE_RECT.dup, 'intake.back.sample', :back_sample, :sample),
            Slot.new(1, READING_RECT.dup, 'intake.back.reading', :back_reading, :reading),
          ],
          unit_field: UNIT_FIELD
        )
      end

      # The slots of the template (an array of Slot objects).
      attr_reader :slots

      # The full name of the shared unit text field.
      attr_reader :unit_field

      # Creates a new template.
      #
      # The +slots+ argument may contain Slot objects or hashes with the keys :page, :rect,
      # :field, :column and :role.
      def initialize(slots, unit_field: UNIT_FIELD)
        slots = slots.map do |slot|
          slot = Slot.new(*slot.values_at(:page, :rect, :field, :column, :role)) if slot.kind_of?(Hash)
          slot.rect = slot.rect.map(&:to_f).freeze
          slot.freeze
        end
        @slots = slots.freeze
        @unit_field = unit_field.to_s.freeze
        freeze
      end

      # Returns the slot for the given column name.
      def slot_for(column)
        @slots.find {|slot| slot.column == column }
      end

      # Returns the slot for the given page and rectangle, or +nil+.
      def slot_at(page, rect)
        rect = rect.map(&:to_f)
        @slots.find {|slot| slot.page == page && slot.rect == rect }
      end

      # Returns all sample slots.
      def sample_slots
        @slots.select {|slot| slot.role == :sample }
      end

      # Returns all reading slots.
      def reading_slots
        @slots.select {|slot| slot.role == :reading }
      end

      # Returns the sample slot for the given side (:front or :back).
      def sample_slot(side)
        @slots.find {|slot| slot.role == :sample && COLUMN_INFO[slot.column][:side] == side }
      end

      # Returns the reading slot for the given side (:front or :back).
      def reading_slot(side)
        @slots.find {|slot| slot.role == :reading && COLUMN_INFO[slot.column][:side] == side }
      end

      # Returns the columns of the template in their canonical order.
      def columns
        @slots.map(&:column) + [:unit]
      end

    end

  end
end
