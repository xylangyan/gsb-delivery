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

require 'hexapdf/intake/observation'

module HexaPDF
  module Intake

    # Describes one conflict found while verifying a version of the intake file.
    #
    # The +kind+ is one of:
    #
    # :missing_widget::       No widget is attached at the expected location.
    # :multiple_widgets::     More than one widget is attached at the expected location (even if
    #                         they are bound to the same field).
    # :wrong_field::          The widget at the expected location is bound to a different field.
    # :wrong_field_type::     The field found is not a text field.
    # :duplicate_field::      More than one field with a required name exists.
    # :missing_field::        A required field doesn't exist.
    # :missing_value::        A field exists but has no value.
    # :inconsistent_values::  The front and back value of the same logical column differ.
    # :missing_page::         The page required by the template doesn't exist.
    class Conflict

      # The kind of conflict (see the class documentation).
      attr_reader :kind

      # The concrete column affected by the conflict (e.g. +:back_reading+), or the logical group
      # for conflicts that affect a whole group (e.g. +:reading+).
      attr_reader :column

      # The logical group affected by the conflict (+:sample+, +:reading+ or +:unit+).
      attr_reader :group

      # The concrete template slot affected by the conflict, if any.
      attr_reader :slot

      # The zero-based page number, if applicable.
      attr_reader :page

      # The expected rectangle, if applicable.
      attr_reader :rect

      # The field name involved in the conflict, if applicable.
      attr_reader :field

      # A human readable description.
      attr_reader :message

      # Additional locations involved in the conflict.
      attr_reader :locations

      def initialize(kind, column:, message:, slot: nil, page: nil, rect: nil, field: nil,
                     locations: [], group: nil)
        @kind = kind
        @column = column
        @group = group || Observation::COLUMN_GROUP[column] || column
        @slot = slot
        @page = page
        @rect = rect&.map(&:to_f)&.freeze
        @field = field&.to_s
        @message = message
        @locations = locations.freeze
        freeze
      end

      # Returns the one-based page number or +nil+.
      def page_number
        @page && @page + 1
      end

      # Returns a hash describing the conflict.
      def to_h
        result = {kind: @kind, column: @column, group: @group, message: @message}
        result[:slot] = @slot if @slot
        result[:page] = @page unless @page.nil?
        result[:page_number] = page_number unless @page.nil?
        result[:rect] = @rect.map(&:to_f) if @rect
        result[:field] = @field if @field
        result[:locations] = @locations.map {|loc| loc.dup } unless @locations.empty?
        result
      end

      def inspect # :nodoc:
        "#<Conflict #{@kind} column=#{@column} slot=#{@slot} page=#{page_number} " \
          "rect=#{@rect.inspect} field=#{@field.inspect}>"
      end

    end

  end
end
