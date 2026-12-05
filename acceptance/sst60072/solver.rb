# frozen_string_literal: true

require "json"
require "fileutils"
require "zip"

# Single-scan planner for the fixed shared-string catalog.
# Enumeration runs on the in-memory model; only the selected plan is ever
# written, and only the affected zip entries are replaced.
class SstPlanner
  MARK_ORDER = %w[sub sup b i u].freeze

  def initialize(case_dir)
    @case_dir = case_dir
    @order = JSON.parse(File.read(File.join(case_dir, "change_order.json")))
    @receipts_doc = JSON.parse(File.read(File.join(case_dir, "local_receipts.json")))
    @fragments = @order.fetch("approved_fragments")
    scan_workbook
  end

  # One pass over the archive: shared strings plus every shared-string pointer.
  def scan_workbook
    Zip::File.open(File.join(@case_dir, @order.fetch("workbook"))) do |zip|
      sst = Nokogiri::XML(zip.read("xl/sharedStrings.xml")).remove_namespaces!
      @slot_si = sst.xpath("/sst/si").map { |si| compact(si.to_xml) }
      @pointers = {}
      @sheet_entries = {}
      zip.entries.map(&:name).grep(%r{\Axl/worksheets/sheet\d+\.xml\z}).sort.each do |entry_name|
        doc = Nokogiri::XML(zip.read(entry_name)).remove_namespaces!
        sheet_name = sheet_name_for(entry_name, zip)
        @sheet_entries[sheet_name] = entry_name
        doc.xpath("//c[@t='s']").each do |cell|
          ref = cell.attribute("r").value
          pointer = cell.at_xpath("./v").content.to_i
          @pointers["#{sheet_name}!#{ref}"] = pointer
        end
      end
    end
    @slot_fragment = @slot_si.map { |si| fragment_id_for(si) }
  end

  def sheet_name_for(entry_name, zip)
    rid_to_target = rels_map(zip)
    wb = Nokogiri::XML(zip.read("xl/workbook.xml")).remove_namespaces!
    wb.xpath("//sheet").each do |sheet|
      rid = sheet.attribute_with_ns("id", "http://schemas.openxmlformats.org/officeDocument/2006/relationships")&.value ||
            sheet.attributes.values.find { |a| a.name == "id" }&.value
      target = rid_to_target[rid]
      return sheet.attribute("name").value if target && entry_name.end_with?(target)
    end
    raise "sheet name not found for #{entry_name}"
  end

  def rels_map(zip)
    doc = Nokogiri::XML(zip.read("xl/_rels/workbook.xml.rels")).remove_namespaces!
    doc.xpath("//Relationship").each_with_object({}) do |rel, hash|
      hash[rel.attribute("Id").value] = rel.attribute("Target").value
    end
  end

  def fragment_id_for(si_xml)
    hit = @fragments.find { |_, f| compact(f.fetch("si_xml")) == si_xml }
    hit ? hit.first : "EXTERNAL::#{si_xml}"
  end

  def compact(xml)
    xml.gsub(/\s+/, "").gsub(%r{<\?xml[^>]*\?>}, "")
  end

  # Mirror Roo::Excelx::SharedStrings readings from the approved fragment spec.
  def plain_reading(fragment_id)
    fragment(fragment_id).fetch("text")
  end

  def default_reading(fragment_id)
    marks = fragment(fragment_id).fetch("marks")
    text = fragment(fragment_id).fetch("text")
    return text if marks.empty?

    opens = MARK_ORDER.select { |m| marks.include?(m) }.map { |m| "<#{m}>" }.join
    closes = MARK_ORDER.select { |m| marks.include?(m) }.reverse.map { |m| "</#{m}>" }.join
    "<html>#{opens}#{text}#{closes}</html>"
  end

  def fragment(fragment_id)
    @fragments.fetch(fragment_id) { { "text" => fragment_id.sub("EXTERNAL::", ""), "marks" => [] } }
  end

  def cells
    @pointers.keys
  end

  # Legal move space, derived from the order rather than brute force:
  # - a default-reading receipt pins its locked slot to its current fragment;
  # - blacklisted slots cannot serve a correction (slot 2 is never lent);
  # - only correction allowed_pointers are reachable; other cells stay locked.
  def candidate_slots
    correction = @order.fetch("corrections").first
    pinned = default_receipt_slots
    correction.fetch("allowed_pointers").reject do |slot|
      pinned.include?(slot) ||
        (@order.fetch("pointer_blacklist", {})[correction.fetch("cell")] || []).include?(slot)
    end
  end

  def default_receipt_slots
    @receipts_doc.fetch("receipts").select { |r| r.fetch("mode") == "default_roo" }
                       .map { |r| @pointers.fetch(r.fetch("cell")) }
  end

  # Enumerate candidate plans without touching the filesystem.
  def plans
    correction = @order.fetch("corrections").first
    slots = candidate_slots
    fragment_choices = [nil] + @fragments.keys # nil = keep current fragment

    slot_combos = if slots.empty?
                    [[]]
                  else
                    per_slot = slots.map { |slot| fragment_choices.map { |frag_id| { slot: slot, fragment_id: frag_id } } }
                    per_slot.first.product(*per_slot[1..]).map { |combo| Array(combo).flatten }
                  end

    Enumerator.new do |yielder|
      correction.fetch("allowed_pointers").each do |pointer|
        slot_combos.each do |assignments|
          slot_fragment = @slot_fragment.dup
          assignments.each { |a| slot_fragment[a.fetch(:slot)] = a.fetch(:fragment_id) || @slot_fragment[a.fetch(:slot)] }
          yielder.yield(build_plan(correction.fetch("cell"), pointer, slot_fragment))
        end
      end
    end
  end

  def build_plan(target_cell, target_pointer, slot_fragment)
    pointers = @pointers.dup
    pointers[target_cell] = target_pointer
    receipts = evaluate_receipts(pointers, slot_fragment)
    corrections = evaluate_corrections(pointers, slot_fragment)
    pointer_fee = pointers.count { |cell, pointer| pointer != @pointers[cell] }
    slot_fee = slot_fragment.each_with_index.count { |frag, slot| frag != @slot_fragment[slot] }
    {
      "pointers" => pointers,
      "slot_fragment" => slot_fragment,
      "fee" => pointer_fee + slot_fee,
      "pointer_fee" => pointer_fee,
      "slot_fee" => slot_fee,
      "receipt_verdicts" => receipts,
      "correction_verdicts" => corrections,
      "feasible" => (receipts + corrections).all? { |v| v.fetch("ok") }
    }
  end

  def evaluate_receipts(pointers, slot_fragment)
    @receipts_doc.fetch("receipts").map do |receipt|
      slot = pointers.fetch(receipt.fetch("cell"))
      frag = slot_fragment.fetch(slot)
      plain = plain_reading(frag)
      default = default_reading(frag)
      ok =
        case receipt.fetch("mode")
        when "default_roo"
          default == receipt.fetch("expect_default")
        when "plaintext"
          plain == receipt.fetch("expect_plain")
        when "plaintext_only"
          plain == receipt.fetch("expect_plain") &&
            !default.include?("<") &&
            fragment(frag).fetch("marks").empty?
        else
          raise "unknown receipt mode #{receipt.fetch('mode')}"
        end
      {
        "receipt_id" => receipt.fetch("id"),
        "cell" => receipt.fetch("cell"),
        "slot" => slot,
        "fragment_id" => frag,
        "plain_reading" => plain,
        "default_reading" => default,
        "ok" => ok
      }
    end
  end

  def evaluate_corrections(pointers, slot_fragment)
    @order.fetch("corrections").map do |correction|
      cell = correction.fetch("cell")
      pointer = pointers.fetch(cell)
      frag = slot_fragment.fetch(pointer)
      default = default_reading(frag)
      plain = plain_reading(frag)
      ok = default == correction.fetch("want_default_reading") &&
           plain == "QA" &&
           correction.fetch("allowed_pointers").include?(pointer) &&
           pointer_allowed?(cell, pointer)
      {
        "correction_id" => correction.fetch("id"),
        "cell" => cell,
        "slot" => pointer,
        "fragment_id" => frag,
        "plain_reading" => plain,
        "default_reading" => default,
        "ok" => ok
      }
    end
  end

  def pointer_allowed?(cell, pointer)
    return false if @order.fetch("pointer_locks", {}).key?(cell) &&
                    @order.fetch("pointer_locks").fetch(cell) != pointer
    return false if (@order.fetch("pointer_blacklist", {})[cell] || []).include?(pointer)

    true
  end

  def best_plan
    all = plans.to_a.uniq { |plan| state_signature(plan) }
    feasible, blocked = all.partition { |plan| plan.fetch("feasible") }
    chosen = feasible.min_by { |plan| [plan.fetch("fee"), plan.fetch("pointer_fee"), state_signature(plan)] }
    relaxed = all.select do |plan|
      plan.fetch("correction_verdicts").all? { |v| v.fetch("ok") } &&
        plan.fetch("receipt_verdicts").reject { |v| v.fetch("receipt_id") == "R3-C1-plain-only" }
            .all? { |v| v.fetch("ok") }
    end.min_by { |plan| [plan.fetch("fee"), plan.fetch("pointer_fee"), state_signature(plan)] }
    {
      "original_pointers" => @pointers,
      "original_slot_fragment" => @slot_fragment,
      "slot_si" => @slot_si,
      "candidate_count" => all.length,
      "candidate_ledger" => all.sort_by { |p| [p.fetch("fee"), p.fetch("pointer_fee"), state_signature(p)] }
                              .map { |p| ledger_row(p) },
      "feasible_plan" => chosen,
      "relaxed_min_fee_plan" => relaxed,
      "blocked_by" => blocked.map { |p| failing_ids(p) }.tally.sort_by(&:last).reverse
    }
  end

  def state_signature(plan)
    [plan.fetch("pointers").fetch("表一!A1"), plan.fetch("slot_fragment").fetch(1)].join("/")
  end

  def ledger_row(plan)
    {
      "a1_pointer" => plan.fetch("pointers").fetch("表一!A1"),
      "slot1_fragment" => plan.fetch("slot_fragment").fetch(1),
      "fee" => plan.fetch("fee"),
      "pointer_fee" => plan.fetch("pointer_fee"),
      "slot_fee" => plan.fetch("slot_fee"),
      "receipts" => plan.fetch("receipt_verdicts").map { |v| [v.fetch("receipt_id"), v.fetch("ok")] }.to_h,
      "correction" => plan.fetch("correction_verdicts").map { |v| [v.fetch("correction_id"), v.fetch("ok")] }.to_h,
      "feasible" => plan.fetch("feasible")
    }
  end

  def failing_ids(plan)
    (plan.fetch("receipt_verdicts").reject { |v| v.fetch("ok") }.map { |v| v.fetch("receipt_id") } +
     plan.fetch("correction_verdicts").reject { |v| v.fetch("ok") }.map { |v| v.fetch("correction_id") }).sort
  end

  # Write exactly one copy, replacing only affected zip entries.
  def emit(plan, destination)
    FileUtils.cp(File.join(@case_dir, @order.fetch("workbook")), destination)
    tempfiles = []
    Zip::File.open(destination, create: false) do |zip|
      plan.fetch("slot_fragment").each_with_index do |frag_id, slot|
        next if frag_id == @slot_fragment.fetch(slot)

        si_xml = @fragments.fetch(frag_id).fetch("si_xml")
        replace_shared_strings(zip, slot, si_xml, tempfiles)
      end
      plan.fetch("pointers").each do |cell, pointer|
        next if pointer == @pointers.fetch(cell)

        sheet_name, ref = cell.split("!", 2)
        replace_pointer(zip, @sheet_entries.fetch(sheet_name), ref, pointer, tempfiles)
      end
    end
    destination
  ensure
    tempfiles&.each { |tmp| tmp.close unless tmp.closed?; tmp.unlink }
  end

  def replace_shared_strings(zip, slot, si_xml, tempfiles)
    doc = Nokogiri::XML(zip.read("xl/sharedStrings.xml"))
    nodes = doc.xpath("/*[local-name()='sst']/*[local-name()='si']")
    nodes[slot].replace(doc.fragment(si_xml))
    stage_entry(zip, "xl/sharedStrings.xml", doc.to_xml, tempfiles)
  end

  def replace_pointer(zip, entry_name, ref, pointer, tempfiles)
    doc = Nokogiri::XML(zip.read(entry_name))
    cell = doc.at_xpath("//*[local-name()='c' and @r='#{ref}']")
    cell.at_xpath("./*[local-name()='v']").content = pointer.to_s
    stage_entry(zip, entry_name, doc.to_xml, tempfiles)
  end

  # rubyzip reads the replacement path on commit, so temp files must outlive
  # the open block; callers unlink them after the archive closes.
  def stage_entry(zip, entry_name, content, tempfiles)
    tmp = Tempfile.new(["entry", ".xml"])
    tmp.binmode
    tmp.write(content)
    tmp.flush
    tempfiles << tmp
    zip.replace(entry_name, tmp.path)
  end
end

if __FILE__ == $PROGRAM_NAME
  require "nokogiri"
  case_dir = ARGV[0] || File.join(__dir__, "case")
  planner = SstPlanner.new(case_dir)
  result = planner.best_plan
  out_dir = File.join(__dir__, "out")
  FileUtils.mkdir_p(out_dir)
  File.write(File.join(out_dir, "plan_audit.json"), JSON.pretty_generate(result))
  if result.fetch("feasible_plan")
    dest = File.join(out_dir, "batch_qa_delivered.xlsx")
    planner.emit(result.fetch("feasible_plan"), dest)
    puts "feasible plan emitted: #{dest} fee=#{result.fetch('feasible_plan').fetch('fee')}"
  else
    relaxed = result.fetch("relaxed_min_fee_plan")
    dest = File.join(out_dir, "batch_qa_candidate_min_fee.xlsx")
    planner.emit(relaxed, dest)
    puts "no fully feasible plan; min-fee candidate (fee=#{relaxed.fetch('fee')}) at #{dest}"
  end
end
