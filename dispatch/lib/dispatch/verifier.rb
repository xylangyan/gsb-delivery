# frozen_string_literal: true

require "zip_kit"
require "zip"
require "fileutils"

require_relative "model"
require_relative "replay"

module Dispatch
  # Result of driving the REAL frozen ZipKit write port for one sequence:
  # the bytes of the produced archive plus the per-item ground truth read
  # from the Streamer's own registered entries.
  SealRow = Struct.new(
    :item_id, :requested, :wire_name, :port_hit, :role, :entry_order,
    :ok, :error_class, :error_message, keyword_init: true
  )

  SealResult = Struct.new(:path, :bytes, :rows, :reopened, :receipt_checks, keyword_init: true)

  # Seals a real ordinary ZIP through +ZipKit::Streamer+ with
  # +auto_rename_duplicate_filenames: true+ (the frozen sending port), then
  # reopens it with rubyzip and checks every receipt path and body byte.
  #
  # Failed entries are caught per item exactly as the desk would observe
  # them: the Streamer rolls the failed attempt back and the archive keeps
  # the successfully registered originals only.
  class Verifier
    def self.seal(work_order, sequence, path)
      FileUtils.mkdir_p(File.dirname(path))
      buffer = StringIO.new(+"".b)
      rows = []
      entry_order = 0

      ZipKit::Streamer.open(buffer, auto_rename_duplicate_filenames: true) do |zip|
        sequence.each do |item_id|
          item = work_order.item(item_id)
          row = SealRow.new(item_id: item.id, requested: item.requested, wire_name: item.wire_name,
                            role: item.directory? ? :directory : :file, ok: false)
          begin
            if item.directory?
              zip.add_empty_directory(dirname: item.requested)
            else
              zip.write_file(item.wire_name) { |sink| sink << item.body }
            end
            entry = zip.instance_variable_get(:@files).reject(&:filler?).last
            entry_order += 1
            row.port_hit = entry&.filename
            row.entry_order = entry_order
            row.ok = true
          rescue => error
            row.error_class = error.class.name
            row.error_message = error.message.lines.first&.strip
          end
          rows << row
        end
      end

      File.binwrite(path, buffer.string)
      reopened = reopen(path)
      checks = check_receipts(work_order, rows, reopened)
      SealResult.new(path: path, bytes: buffer.string.bytesize, rows: rows,
                     reopened: reopened, receipt_checks: checks)
    end

    # Reopens the archive with rubyzip (central directory reader, not the
    # streaming writer) and returns plain entry descriptors plus bodies.
    def self.reopen(path)
      entries = []
      Zip::File.open(path) do |archive|
        archive.entries.each do |entry|
          body = nil
          if entry.file?
            body = entry.get_input_stream { |stream| stream.read }
          end
          entries << {
            name: normalize_zip_name(entry.name),
            raw_name: entry.name,
            directory: entry.directory?,
            size: entry.size,
            crc: entry.crc,
            body: body
          }
        end
      end
      entries
    rescue Zip::Error => error
      [{ reopen_error: "#{error.class}: #{error.message}" }]
    end

    # rubyzip may hand back EFS names as ASCII-8BIT bytes; present valid
    # UTF-8 names as UTF-8 strings while keeping byte-exact fallback.
    def self.normalize_zip_name(name)
      string = name.to_s
      if string.encoding == Encoding::ASCII_8BIT || string.encoding == Encoding::US_ASCII
        forced = string.dup.force_encoding(Encoding::UTF_8)
        return forced if forced.valid_encoding?
      end
      string
    end

    def self.name_matches?(entry_name, signed_path)
      normalized_entry = normalize_zip_name(entry_name).delete_suffix("/")
      normalized_signed = Item.normalize_path(signed_path)
      normalized_entry == normalized_signed ||
        normalize_zip_name(entry_name).b == normalized_signed.b
    end

    def self.check_receipts(work_order, rows, reopened)
      work_order.items.map do |item|
        row = rows.find { |r| r.item_id == item.id }
        signed = item.normalized_signed_path
        entry = reopened.find do |e|
          next false if e[:reopen_error]
          name_matches?(e[:raw_name] || e[:name], item.signed_path) ||
            name_matches?(e[:name], item.signed_path)
        end
        check = {
          item_id: item.id,
          signed_path: item.signed_path,
          port_hit: row&.port_hit,
          port_ok: row&.ok,
          entry_found: !entry.nil?,
          role_matches: nil,
          bytes_match: nil,
          readable_at_signed_path: false
        }

        if entry
          if item.directory?
            check[:role_matches] = entry[:directory] == true || reopened.any? { |e| e[:name].start_with?("#{signed}/") }
            check[:bytes_match] = true
          else
            check[:role_matches] = entry[:directory] == false
            check[:bytes_match] = entry[:body] == item.body
          end
          check[:readable_at_signed_path] = check[:role_matches] && check[:bytes_match]
        end
        check
      end
    end

    # Convenience: seal an ad-hoc item list (used by probe cases).
    def self.seal_items(items, path)
      order = items.map { |item| item[:id] }
      work_order = AdHocWorkOrder.new(items)
      seal(work_order, order, path)
    end
  end

  # Minimal WorkOrder-shaped adapter for ad-hoc probe lists.
  class AdHocWorkOrder
    def initialize(items)
      @items = items.map do |raw|
        Item.new(
          id: raw[:id].to_s,
          approval_index: 0,
          requested: raw[:name].to_s,
          kind: raw[:dir] ? :directory : :file,
          body: (raw[:body] || +"").b,
          group_id: nil,
          receipt: raw[:receipt] || raw[:name],
          must_be_first: false
        )
      end
      @by_id = @items.each_with_object({}) { |item, map| map[item.id] = item }
    end

    def item(id)
      @by_id.fetch(id.to_s)
    end

    def items
      @items
    end
  end
end
