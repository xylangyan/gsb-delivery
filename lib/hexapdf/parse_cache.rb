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
require 'hexapdf/object'
require 'hexapdf/xref_section'

module HexaPDF

  # Caches already parsed cross-reference sections and object streams so that they don't need to
  # be parsed again.
  #
  # This is useful when the same underlying file is parsed multiple times, for example when
  # looking at different snapshots of an append-only PDF file: Each snapshot is a prefix of the
  # file and therefore shares all cross-reference sections and object streams with the snapshots
  # before it.
  #
  # The cache uses absolute file positions as keys. It is deliberately *not* tied to a specific
  # Document instance and can be shared between multiple documents.
  #
  # See: Parser, Revisions.from_io
  class ParseCache

    def initialize # :nodoc:
      @revisions = {}
      @object_streams = {}
    end

    # Returns a two-element array consisting of a fresh XRefSection and the trailer hash for the
    # cross-reference section at the given position, or +nil+ if nothing is cached.
    #
    # The returned XRefSection is a new object so that the caller can merge further entries into it
    # without changing the cached data.
    def fetch_revision(pos)
      data = @revisions[pos]
      return nil unless data

      xref_section = XRefSection.new
      data[0].each {|oid, gen, entry| xref_section.send(:[]=, oid, gen, entry) }
      [xref_section, Object.deep_copy(data[1])]
    end

    # Stores the cross-reference section and trailer for the given position in the cache.
    def store_revision(pos, xref_section, trailer)
      @revisions[pos] = [xref_section.each.to_a.freeze,
                         Object.deep_copy(trailer)].freeze
      true
    end

    # Returns the cached ObjectStream::Data object for the given key, or +nil+.
    def fetch_object_stream(key)
      @object_streams[key]
    end

    # Stores the ObjectStream::Data object for the given key in the cache.
    def store_object_stream(key, data)
      @object_streams[key] = data
      true
    end

    # Returns the number of cached cross-reference sections.
    def revision_count
      @revisions.size
    end

    # Returns the number of cached object streams.
    def object_stream_count
      @object_streams.size
    end

    # Clears all cached data.
    def clear
      @revisions.clear
      @object_streams.clear
      self
    end

  end

end
