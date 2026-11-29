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
require 'hexapdf/document'
require 'hexapdf/parse_cache'
require 'hexapdf/intake/archive'
require 'hexapdf/intake/version'
require 'hexapdf/intake/template'
require 'hexapdf/intake/conflict'
require 'hexapdf/intake/observation'
require 'hexapdf/intake/publication'

module HexaPDF
  module Intake

    # The immutable content of the intake form as verified from the PDF file itself.
    #
    # The front/back sample and reading values are stored separately so that the consistency of the
    # two sides can be checked. The unit is shared by both sides.
    FormContent = Struct.new(:front_sample, :front_reading, :back_sample, :back_reading, :unit,
                             keyword_init: true) do
      # Returns the value for the given column name.
      def [](column)
        public_send(column)
      end

      # Returns the sample number (front and back are equal after verification).
      def sample
        front_sample
      end

      # Returns the reading (front and back are equal after verification).
      def reading
        front_reading
      end

      # Returns a hash with all values.
      def to_h
        {front_sample: front_sample, front_reading: front_reading, back_sample: back_sample,
         back_reading: back_reading, unit: unit}
      end
    end

    # :call-seq:
    #   Intake.open(archive, **options)    -> query
    #
    # Creates a new Query for the given archive (a file name, a binary string or an IO object).
    #
    # See Query#initialize for the supported options.
    def self.open(archive, **options)
      Query.new(archive, **options)
    end

    # :call-seq:
    #   Intake.run(archive, versions, **options)    -> query
    #
    # Creates a new Query for the given archive and adds all +versions+ at once (see
    # Query#add_versions). Returns the query.
    def self.run(archive, versions, **options)
      Query.new(archive, **options).tap {|query| query.add_versions(versions) }
    end

    # Implements the read-only intake query for an append-only (incremental) PDF file.
    #
    # == Overview
    #
    # An intake file is a normal, unencrypted PDF file that is incrementally updated. Each received
    # version ("revision" in the domain sense) is complete in the sense that it is a prefix of the
    # archive. The Query provides:
    #
    # * #latest (aliases #published, #last_publication): the last published record (sample number,
    #   reading, unit), or +nil+ if nothing has been published yet.
    # * #publication(index): the published record in effect after the version with the given index,
    #   or +nil+.
    # * #observation(index): the content of the given version together with all conflicts and the
    #   signatures present in that version.
    # * #status(index): a complete report of the given version including the published record,
    #   missing signature columns and conflicts.
    #
    # == Usage
    #
    #   archive = HexaPDF::Intake::Archive.new("intake.pdf")
    #   query = HexaPDF::Intake::Query.new(archive)
    #   query.add_version(end_offset: 5_000, signatures: [{field: "sig1", columns: [:front_sample]}])
    #   query.latest
    #
    # The template that describes the expected widget locations is either given explicitly (see
    # Template) or automatically derived from the first version. Since the first version is a
    # complete, signed record, its widgets define the expected locations for all later versions.
    #
    # == Signature handling
    #
    # For every version the signatures handed over with it are recorded. A signature allows the
    # publication of the columns it approves. A signature stays valid for a column only if, in
    # every following version, the same widgets, the same actual field and the same text can be
    # verified for that column. For readings, the signature additionally depends on the then
    # current sample number and unit (and their bindings). If one version cannot verify a column or
    # changes its content, all still valid signatures for that column are invalidated. Other
    # columns are unaffected.
    #
    # A publication happens for a version when all three logical columns (sample, reading, unit) can
    # be verified and all columns that changed compared to the previous publication have a valid
    # signature. Signatures used for a publication are consumed, i.e. they are not carried into the
    # next publication round.
    class Query

      # The columns of a logical record in canonical order.
      COLUMNS = [:front_sample, :front_reading, :back_sample, :back_reading, :unit].freeze

      # The logical groups used for signature evaluation. Sample, reading and unit are the columns
      # that need to be signed; the front and back values of a group must always match.
      SIGNATURE_GROUPS = {
        sample: [:front_sample, :back_sample],
        reading: [:front_reading, :back_reading],
        unit: [:unit],
      }.freeze

      # The logical groups in canonical order.
      GROUP_ORDER = SIGNATURE_GROUPS.keys.freeze

      # The archive to read from.
      attr_reader :archive

      # The ParseCache shared by all documents created for the different versions.
      attr_reader :parse_cache

      # Creates a new query for the given archive (an Intake::Archive, a file name, a binary string
      # or an IO object).
      #
      # The +template+ argument can be
      #
      # * +nil+ (the default) in which case the template is derived from the first version,
      # * a Template instance,
      # * a hash mapping column names to hashes with :page, :rect, :field (and optionally :role),
      # * an array of slot hashes (see Template#initialize).
      def initialize(archive, template: nil)
        @archive = archive.kind_of?(Archive) ? archive : Archive.new(archive)
        @template_spec = template
        @template = template if template.kind_of?(Template)
        @parse_cache = ParseCache.new
        @versions = []
        @observations = {}
        @publications = {}
        @statuses = {}
        @last_publication = nil
        @state = {}
      end

      # Returns the template. If it is derived from the first version, this returns +nil+ until the
      # first version has been added.
      attr_reader :template

      # Returns the number of received versions.
      def version_count
        @versions.size
      end
      alias count version_count
      alias size version_count

      # Returns the received versions (an array of Version objects).
      def versions
        @versions.dup
      end

      # Returns the end offsets of all received versions.
      def end_offsets
        @versions.map(&:end_offset)
      end

      # Returns the version with the given index.
      def version(index)
        @versions.fetch(index)
      end

      # :call-seq:
      #   query.add_version(end_offset:, signatures: [])    -> version
      #   query.add_version(end_offset, signatures)         -> version
      #
      # Adds a new received version to the query and updates the publication state.
      #
      # The +end_offset+ is the absolute end offset of the complete version in the archive (i.e.
      # the byte after the last byte belonging to the version). The +signatures+ are the
      # signatures handed over with this version (see Version for the supported keys).
      #
      # Versions have to be added in increasing order. Adding the same version twice is a no-op
      # that returns the already registered version.
      def add_version(end_offset = nil, signatures = nil, **kwargs)
        end_offset ||= kwargs[:end_offset] || kwargs[:offset] || kwargs[:limit]
        signatures ||= kwargs[:signatures] || kwargs[:signature] || []
        signatures = [signatures] if signatures.kind_of?(Hash)
        end_offset = Integer(end_offset)

        if (existing = @versions.find {|version| version.end_offset == end_offset })
          return existing
        end

        if @versions.any? && end_offset <= @versions.last.end_offset
          raise HexaPDF::Error, "Versions have to be added in increasing end offset order"
        end
        if end_offset > @archive.size
          raise HexaPDF::Error, "Version end offset #{end_offset} is beyond the archive size"
        end

        version = Version.new(@versions.size, end_offset, signatures)
        @versions << version
        update_publication(version)
        version
      end
      alias add add_version
      alias << add_version

      # :call-seq:
      #   query.add_versions(versions)    -> query
      #
      # Adds multiple versions at once. The +versions+ argument is an array where each element is
      # either
      #
      # * an Integer interpreted as end offset,
      # * a Version object,
      # * a hash with the keys :end_offset (or :offset) and :signatures,
      # * a two element array consisting of end offset and signatures.
      def add_versions(versions)
        versions.each do |version|
          case version
          when Version
            add_version(end_offset: version.end_offset, signatures: version.signatures)
          when Hash
            add_version(**version)
          when Array
            add_version(end_offset: version[0], signatures: version[1] || [])
          else
            add_version(end_offset: version)
          end
        end
        self
      end

      # Returns the observation for the given version index, reading and verifying the
      # corresponding version of the PDF file if necessary.
      def observation(index)
        @observations[index] ||= observe(@versions.fetch(index))
      end

      # Returns the publication that is in effect after the given version index, or +nil+ if no
      # record has been published up to and including that version.
      def publication(index)
        return nil if index < 0
        key = @publications.keys.select {|pub_index| pub_index <= index }.max
        key && @publications[key]
      end
      alias publication_for publication

      # Returns the last published record, or +nil+ if nothing has been published yet.
      def latest
        @last_publication
      end
      alias published latest
      alias last_publication latest
      alias current latest

      # Returns the published record as a hash (sample, reading, unit) or +nil+.
      def latest_record
        @last_publication&.record
      end

      # Returns the published record that was in effect after the given version index as a hash,
      # or +nil+.
      def record_at(index)
        publication(index)&.record
      end

      # Returns the conflicts of the version with the given index.
      def conflicts(index)
        observation(index).conflicts
      end

      # Returns the source signatures per logical group of the given publication (or of the latest
      # publication when no index is given).
      #
      # The return value is a hash mapping +:sample+, +:reading+ and +:unit+ to the signature
      # description that was used, including the version index that supplied it.
      def provenance(index = nil)
        publication = index.nil? ? @last_publication : publication(index)
        publication&.sources
      end

      # Returns the widgets used at publication time for the given column and publication (or the
      # latest publication when no index is given).
      def provenance_widgets(index = nil)
        publication = index.nil? ? @last_publication : publication(index)
        publication&.widgets
      end

      # Returns all publications in version order.
      def publications
        @publications.keys.sort.map {|index| @publications[index] }
      end

      # Returns the published record after the given version index (same as #publication).
      def at(index)
        publication(index)&.record
      end

      # :call-seq:
      #   query.status(index)    -> hash
      #
      # Returns a complete report for the version with the given index.
      #
      # The returned hash contains:
      #
      # :version::           The version index.
      # :end_offset::        The end offset of the version.
      # :published::         The publication in effect after this version or +nil+.
      # :observation::       The observation for this version.
      # :conflicts::         All conflicts of this version.
      # :missing_columns::   The logical columns that are not covered by a valid signature (only
      #                      non-empty if no publication happened for this version).
      # :values::            The verified values (if any).
      # :published_record::  The published record or +nil+.
      def status(index)
        data = @statuses.fetch(index)
        data.merge(missing_columns: data[:missing_columns].dup)
      end
      alias report status
      alias version_status status

      # Returns the logical columns for which no valid signature is available after the given
      # version. These are the columns that prevent a publication.
      def missing_columns(index)
        @statuses.fetch(index)[:missing_columns]
      end
      alias missing_signatures missing_columns

      # Returns a hash mapping each logical group to the signature in effect after the given
      # version (+nil+ if no valid signature is available).
      def signature_state(index)
        state_after(index).transform_values {|data| data[:signature] }
      end

      # Returns the signature carry-over state after the given version. The returned hash maps
      # +:sample+, +:reading+ and +:unit+ to a hash with +:fingerprint+ and +:signature+.
      def state_after(index)
        return {} if index < 0
        state = {}
        (0..index).each {|i| state = merge_signature_state(state, i, apply_signature: true) }
        state
      end

      private

      # Returns the template, deriving it from the document if necessary.
      def resolve_template(doc)
        return @template if @template

        @template = if @template_spec.kind_of?(Template)
                      @template_spec
                    elsif @template_spec
                      build_template(@template_spec)
                    else
                      derive_template(doc)
                    end
      end

      # Builds a template from a hash or an array of slot descriptions.
      def build_template(spec)
        return Template.new(spec) if spec.kind_of?(Array)
        slots = spec.map do |column, data|
          data = data.dup
          {page: data[:page], rect: data[:rect], field: data[:field] || data[:name],
           column: column.to_sym, role: data[:role]}
        end
        Template.new(slots, unit_field: spec.dig(:unit, :field) || Template::UNIT_FIELD)
      end

      # Derives the template from the widgets actually present in the document.
      #
      # For each expected non-unit field name the unique widget attached to a page is searched.
      # If all four sample/reading widgets can be found, a template with those locations is
      # created; otherwise the default template is used.
      def derive_template(doc)
        slots = []
        Template::DEFAULT_SLOTS.each do |column, field_name, role|
          page, widget = find_field_widget(doc, field_name)
          next unless widget
          slots << Template::Slot.new(page, rect_of(widget), field_name, column, role)
        end
        if slots.size < 4
          Template.default
        else
          Template.new(slots, unit_field: unit_field_name(doc) || Template::UNIT_FIELD)
        end
      end

      # Finds the page index and widget of the unique widget attached to the field with the given
      # name, or +nil+.
      def find_field_widget(doc, field_name)
        fields = all_fields_with_name(doc, field_name)
        return if fields.empty?
        field = fields.first
        result = []
        doc.pages.each_with_index do |page, page_index|
          Array(page[:Annots]).each do |annot|
            next unless annot.respond_to?(:key?)
            next unless annot.key?(:Subtype) && annot[:Subtype] == :Widget
            result << [page_index, annot] if widget_field(doc, annot)&.oid == field.oid
          end
        end
        result.first if result.size == 1
      end

      # Returns the name of the unit field if exactly one text field named like the default unit
      # field exists, otherwise +nil+.
      def unit_field_name(doc)
        return Template::UNIT_FIELD unless all_fields_with_name(doc, Template::UNIT_FIELD).empty?
        nil
      end

      # Reads the version and returns an Observation.
      def observe(version)
        doc = HexaPDF::Document.new(io: @archive.io(limit: version.end_offset),
                                    parse_cache: @parse_cache)
        resolve_template(doc) unless @template

        values = {}
        widgets = {}
        fields = {}
        conflicts = []

        COLUMNS.each do |column|
          next if column == :unit
          inspect_slot_column(doc, column, values, widgets, fields, conflicts)
        end
        inspect_unit_column(doc, values, widgets, fields, conflicts)
        check_column_consistency(values, conflicts)
        sanitize_values(values, conflicts)

        signatures = version.signatures.map(&:dup)
        Observation.new(version_index: version.index,
                        end_offset: version.end_offset,
                        values: values, widgets: widgets, fields: fields,
                        conflicts: conflicts, signatures: signatures,
                        page_count: safe_page_count(doc))
      end

      # Removes values of columns that have a conflict so that only verified values remain.
      def sanitize_values(values, conflicts)
        conflicted = conflicts.each_with_object({}) do |conflict, hash|
          hash[conflict.column] = true
        end
        values.delete_if do |column, _value|
          group = Observation::COLUMN_GROUP[column]
          conflicted[column] || conflicted[group]
        end
      end

      # Inspects all slots belonging to the given (non-unit) column.
      def inspect_slot_column(doc, column, values, widgets, fields, conflicts)
        slots = @template.slots.select {|slot| slot.column == column }
        widgets[column] = []
        texts = []

        slots.each do |slot|
          page = page_at(doc, slot.page)
          unless page
            conflicts << Conflict.new(:missing_page, column: column, slot: column, page: slot.page,
                                      message: "Page #{slot.page + 1} is missing")
            next
          end

          candidates = matching_widgets(doc, page, slot.rect)
          if candidates.empty?
            conflicts << Conflict.new(:missing_widget, column: column, slot: column,
                                      page: slot.page, rect: slot.rect,
                                      message: "No widget at the expected location")
            next
          elsif candidates.size > 1
            conflicts << Conflict.new(:multiple_widgets, column: column, slot: column,
                                      page: slot.page, rect: slot.rect,
                                      locations: candidates.map {|w| [slot.page, slot.rect] },
                                      message: "#{candidates.size} widgets at the same location")
          end

          candidates.each do |widget|
            info = describe_widget(doc, widget, slot)
            widgets[column] << info
            if info[:field] != slot.field
              conflicts << Conflict.new(:wrong_field, column: column, slot: column,
                                        page: slot.page, rect: slot.rect, field: info[:field],
                                        message: "Widget is bound to #{info[:field].inspect} " \
                                                 "instead of #{slot.field.inspect}")
            elsif info[:text].nil?
              conflicts << Conflict.new(:missing_value, column: column, slot: column,
                                        page: slot.page, rect: slot.rect, field: info[:field],
                                        message: "Field #{info[:field].inspect} has no value")
            elsif candidates.size == 1
              texts << info[:text]
            end
          end
        end

        fields[column] = field_info(doc, column)
        check_duplicate_field(conflicts, column, fields[column])

        return unless texts.size == slots.size && texts.uniq.size == 1

        values[column] = texts.first
      end

      # Inspects the shared unit field.
      def inspect_unit_column(doc, values, widgets, fields, conflicts)
        field_name = @template.unit_field
        fields[:unit] = field_info(doc, :unit, field_name: field_name)
        check_duplicate_field(conflicts, :unit, fields[:unit])

        if fields[:unit][:name_count] == 0
          conflicts << Conflict.new(:missing_field, column: :unit, field: field_name,
                                    message: "Field #{field_name.inspect} is missing")
          return
        end

        field = fields[:unit][:field_object]
        widgets[:unit] = describe_field_widgets(doc, field)
        unless text_field?(field)
          conflicts << Conflict.new(:wrong_field_type, column: :unit, field: field_name,
                                    message: "Field #{field_name.inspect} is not a text field")
          return
        end

        value = decoded_text(field)
        if value.nil?
          conflicts << Conflict.new(:missing_value, column: :unit, field: field_name,
                                    message: "Field #{field_name.inspect} has no value")
          return
        end

        values[:unit] = value
      end

      # Adds a duplicate_field conflict if the field with the given name exists multiple times.
      def check_duplicate_field(conflicts, column, info)
        return if info[:name_count] <= 1
        conflicts << Conflict.new(:duplicate_field, column: column, field: info[:field],
                                  locations: info[:oids],
                                  message: "Field #{info[:field].inspect} exists " \
                                           "#{info[:name_count]} times")
      end

      # Adds an :inconsistent_values conflict if the front and back values of a group differ.
      def check_column_consistency(values, conflicts)
        {sample: [:front_sample, :back_sample],
         reading: [:front_reading, :back_reading]}.each do |group, columns|
          next unless columns.all? {|column| values.key?(column) }
          next if values[columns[0]] == values[columns[1]]
          conflicts << Conflict.new(:inconsistent_values, column: group,
                                    message: "Front and back values differ: " \
                                             "#{values[columns[0]].inspect} != " \
                                             "#{values[columns[1]].inspect}")
        end
      end

      # Returns all widgets on the page whose rectangle matches the given rectangle.
      def matching_widgets(doc, page, rect)
        expected = rect.map {|v| v.to_f.round(4) }
        Array(page[:Annots]).each_with_object([]) do |annot, result|
          next unless annot.respond_to?(:key?)
          next unless annot.key?(:Subtype) && annot[:Subtype] == :Widget
          next unless annot.key?(:Rect)
          actual = Array(annot[:Rect]).map {|v| v.to_f.round(4) }
          result << annot if actual == expected
        end
      end

      # Returns a hash describing the widget and the field it is bound to.
      def describe_widget(doc, widget, slot)
        field = widget_field(doc, widget)
        {page: slot.page, rect: slot.rect, oid: widget.oid, gen: widget.gen,
         field: field && full_field_name(doc, field), text: field && decoded_text(field)}
      end

      # Returns all widgets attached to the given field.
      def describe_field_widgets(doc, field)
        result = []
        doc.pages.each_with_index do |page, page_index|
          Array(page[:Annots]).each do |annot|
            next unless annot.respond_to?(:key?)
            next unless annot.key?(:Subtype) && annot[:Subtype] == :Widget
            next unless widget_field(doc, annot)&.oid == field.oid
            result << {page: page_index, rect: rect_of(annot), oid: annot.oid, gen: annot.gen,
                       field: field.full_field_name, text: decoded_text(field)}
          end
        end
        result
      end

      # Returns the terminal field the widget belongs to.
      def widget_field(doc, widget)
        field = doc.wrap(widget, type: :XXAcroFormField, subtype: widget[:FT])
        field = field[:Parent] while field[:Parent] && !field.terminal_field?
        field
      end

      # Returns the full field name of the given field.
      def full_field_name(_doc, field)
        name = field[:T]
        while field[:Parent]
          field = field[:Parent]
          name = [field[:T], name].compact.join('.')
        end
        name
      end

      # Returns the decoded text of a text field or +nil+.
      def decoded_text(field)
        return unless text_field?(field)
        value = field[:V]
        value = value.stream if value.kind_of?(HexaPDF::Stream)
        value.kind_of?(String) ? value : nil
      end

      # Returns +true+ if the field is a text field.
      def text_field?(field)
        field.kind_of?(HexaPDF::Dictionary) && field[:FT] == :Tx
      end

      # Returns the rect of the given annotation as an array of floats.
      def rect_of(annot)
        Array(annot[:Rect]).map(&:to_f)
      end

      # Returns all fields in the catalog's form tree with the given fully qualified name.
      def all_fields_with_name(doc, name)
        result = []
        form = doc.acro_form
        return result unless form
        form.each_field {|field| result << field if field.full_field_name == name }
        result
      end

      # Returns information about the given column's field.
      def field_info(doc, column, field_name: nil)
        field_name ||= @template.slot_for(column)&.field
        fields = all_fields_with_name(doc, field_name)
        if fields.empty?
          {field: field_name, value: nil, oids: [], name_count: 0, field_object: nil}
        else
          field = fields.first
          {field: field_name, value: decoded_text(field), oids: fields.map {|f| [f.oid, f.gen] },
           name_count: fields.size, field_object: field}
        end
      end

      # Returns the page at the given index or +nil+.
      def page_at(doc, index)
        return if index >= doc.pages.count
        doc.pages[index]
      end

      # Returns the number of pages or 0.
      def safe_page_count(doc)
        doc.pages.count
      rescue HexaPDF::Error
        0
      end

      # Computes the publication after the given version was added.
      def update_publication(version)
        obs = observation(version.index)
        update_state(version, obs)
        published = try_publish(version, obs)
        missing = published ? [] : unsigned_groups(obs)
        @statuses[version.index] = {
          version: version.index,
          end_offset: version.end_offset,
          published: @last_publication,
          published_record: @last_publication&.record,
          observation: obs,
          values: obs.values.dup,
          conflicts: obs.conflicts,
          missing_columns: missing,
        }.freeze
      end

      # Returns the logical groups that are missing a valid signature in the given observation.
      #
      # A group is missing if any of its columns cannot be verified (a conflict on that column
      # invalidates its signature). Otherwise a group is missing if its values changed relative to
      # the last publication (or if nothing has been published yet) and no valid signature is
      # available.
      def unsigned_groups(obs)
        pending = pending_columns(obs)
        GROUP_ORDER.select do |group|
          columns = SIGNATURE_GROUPS[group]
          if columns.all? {|column| obs.verified?(column) }
            pending.include?(group) && !signature_state?(group)
          else
            true
          end
        end
      end

      # Returns +true+ if a valid signature is available for the given group.
      def signature_state?(group)
        @state.dig(group, :signature) ? true : false
      end

      # Updates the signature carry-over state with the observations of the given version.
      def update_state(version, obs)
        @state = merge_signature_state(@state, version.index, apply_signature: true)
      end

      # Merges the signature state of one version into the given state and returns the new state.
      #
      # If +apply_signature+ is +true+, signatures declared for the version are applied and a
      # change of the fingerprint invalidates the signature. The version index that supplied a
      # signature is stored in the signature hash under :version_index.
      def merge_signature_state(state, index, apply_signature: false)
        obs = observation(index)
        version = @versions[index]
        new_state = state.dup

        SIGNATURE_GROUPS.each do |group, columns|
          ready = columns.all? {|column| obs.verified?(column) }
          if group == :reading
            ready &&= [:front_sample, :back_sample, :unit].all? {|column| obs.verified?(column) }
          end

          inner = (new_state[group] || {}).dup
          unless ready
            inner[:signature] = nil
            new_state[group] = inner
            next
          end

          fingerprint = group_fingerprint(obs, group)
          inner[:signature] = nil if inner[:fingerprint] && inner[:fingerprint] != fingerprint
          inner[:fingerprint] = fingerprint
          if apply_signature && (signature = signature_for_group(version, group))
            inner[:signature] = signature.merge(version_index: index, version_number: index + 1)
          end
          new_state[group] = inner
        end

        new_state
      end

      # Computes the fingerprint of a group of columns in the observation.
      #
      # The fingerprint describes the actual widgets (page, rectangle and bound field) and the text
      # value. It deliberately doesn't use object numbers so that renumbered but structurally
      # identical widgets keep signatures valid.
      def group_fingerprint(obs, group)
        columns = SIGNATURE_GROUPS[group]
        columns = columns + SIGNATURE_GROUPS[:sample] + SIGNATURE_GROUPS[:unit] if group == :reading
        columns.uniq.sort.map do |column|
          [column, obs.values[column],
           obs.widgets[column].map {|w| [w[:page], w[:rect].map {|v| v.to_f.round(4)}, w[:field]] }]
        end
      end

      # Returns the signature declared for the group in the version, or +nil+.
      def signature_for_group(version, group)
        version.signatures.find {|sig| sig[:columns].include?(group) }
      end

      # Publishes the record if possible and returns +true+ on publication.
      def try_publish(version, obs)
        return false unless COLUMNS.all? {|column| obs.verified?(column) }

        pending = pending_columns(obs)
        return false if pending.empty?
        return false unless pending.all? {|group| signature_state?(group) }

        record = FormContent.new(front_sample: obs.values[:front_sample],
                                 front_reading: obs.values[:front_reading],
                                 back_sample: obs.values[:back_sample],
                                 back_reading: obs.values[:back_reading],
                                 unit: obs.values[:unit])
        sources = {}
        GROUP_ORDER.each do |group|
          next unless pending.include?(group)
          sources[group] = @state.dig(group, :signature)
        end
        widgets = {}
        fields = {}
        sources.each_key do |group|
          SIGNATURE_GROUPS[group].each do |column|
            widgets[column] = obs.widgets[column]
            fields[column] = obs.fields[column].reject {|key, _| key == :field_object }
          end
        end

        publication = Publication.new(version_index: version.index,
                                      end_offset: version.end_offset,
                                      record: record,
                                      sources: sources,
                                      widgets: widgets,
                                      fields: fields)
        @publications[version.index] = publication
        @last_publication = publication
        @state = {}
        true
      end

      # Returns the groups that changed since the last publication.
      def pending_columns(obs)
        return GROUP_ORDER if @last_publication.nil?
        previous = @last_publication.record
        result = []
        result << :sample if previous.front_sample != obs.values[:front_sample]
        result << :unit if previous.unit != obs.values[:unit]
        if previous.front_reading != obs.values[:front_reading] ||
            previous.front_sample != obs.values[:front_sample] ||
            previous.unit != obs.values[:unit]
          result << :reading
        end
        result
      end

    end

  end
end
