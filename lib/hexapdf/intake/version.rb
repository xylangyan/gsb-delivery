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

    # Describes one received version ("revision") of the intake PDF file.
    #
    # Each version consists of the absolute end offset of the complete version in the archive and
    # the signatures that were handed over with it. For each signature the checked/approved
    # columns are recorded.
    #
    # == Signature descriptions
    #
    # The +signatures+ argument is an array of signature descriptions. Each description can be
    #
    # * a hash with the keys below,
    # * a String/Symbol which is interpreted as signature field name approving all three columns,
    # * a two element array consisting of the field name and the approved columns.
    #
    # Supported hash keys:
    #
    # :field::    The full name of the signature field (or the plain field name if it is a root
    #             field). This identifies the signature.
    # :name::     A human readable signer name. Defaults to the field name.
    # :columns::  An array of approved column names. The logical column names +:sample+,
    #             +:reading+ and +:unit+ are the canonical names. The concrete names
    #             +:front_sample+, +:back_sample+, +:front_reading+ and +:back_reading+ are
    #             accepted as aliases for +:sample+ and +:reading+.
    # :value::    The raw signature value (e.g. the +/Contents+ byte string) if known. Optional.
    # :oid::
    # :gen::      The object identifier of the signature field. Optional.
    #
    # The +index+ is the zero-based position of the version (0 for the first version).
    class Version

      # Maps all accepted column names to the canonical logical column names.
      COLUMN_ALIASES = {
        sample: :sample, front_sample: :sample, back_sample: :sample,
        reading: :reading, front_reading: :reading, back_reading: :reading,
        unit: :unit
      }.freeze

      # The zero-based index of the version.
      attr_reader :index

      # The absolute end offset of this complete version in the archive.
      attr_reader :end_offset

      # The signatures handed over with this version.
      attr_reader :signatures

      def initialize(index, end_offset, signatures)
        @index = index
        @end_offset = end_offset
        @signatures = normalize_signatures(signatures)
        freeze
      end

      # Returns the signatures that approve the given logical column.
      def signatures_for(column)
        column = Version.canonical_column(column)
        @signatures.select {|sig| sig[:columns].include?(column) }
      end

      # Returns the first signature that approves the given logical column, or +nil+.
      def signature_for(column)
        signatures_for(column).first
      end

      # Returns +true+ if at least one signature approves the given logical column.
      def signed?(column)
        !signature_for(column).nil?
      end

      # Returns the canonical logical column name for the given name or +nil+.
      def self.canonical_column(name)
        COLUMN_ALIASES[name.to_s.downcase.to_sym]
      end

      private

      def normalize_signatures(signatures)
        Array(signatures).map do |sig|
          sig = normalize_signature(sig)
          sig[:columns] = Array(sig[:columns]).map do |column|
            Version.canonical_column(column) || column.to_sym
          end.uniq
          sig[:field] = sig[:field].to_s
          sig[:name] ||= sig[:field]
          sig.freeze
        end.freeze
      end

      def normalize_signature(sig)
        case sig
        when Hash
          sig.transform_keys {|key| key.respond_to?(:to_sym) ? key.to_sym : key }
        when Array
          {field: sig[0], columns: sig[1]}
        when String, Symbol
          {field: sig, columns: [:sample, :reading, :unit]}
        else
          raise ArgumentError, "Unsupported signature description #{sig.inspect}"
        end
      end

    end

  end
end
