# typed: false
# coding: utf-8

describe PDF::Reader::Page, "#text_audit" do
  describe "nested ActualText" do
    let(:page) { PDF::Reader.new(pdf_spec_file("actual_text_nested_sum")).page(1) }

    it "delivers the outermost replacement once and leaves later text alone" do
      audit = page.text_audit

      expect(audit.formal_text).to eql("SUM\n\n\nE")
      expect(audit.formal_ledger.map(&:text)).to eql(["SUM", "E"])
      expect(audit.formal_ledger.map(&:occurrence)).to eql([1, 5])
    end

    it "retains every underlying original draw as separate evidence" do
      audit = page.text_audit

      expect(audit.evidence.map(&:text)).to eql(["A", "B", "C", "D", "E"])
      expect(audit.evidence.map(&:occurrence)).to eql([1, 2, 3, 4, 5])
      expect(audit.evidence.map { |draw| draw.marker&.tag }).to eql(
        [:SUM, :Plain, :Note, :SUM, nil]
      )
    end

    it "records the inner replacement as a shadowed declaration" do
      audit = page.text_audit
      note = audit.declarations.detect { |marker| marker.actual_text == "NOTE" }

      expect(note).to be_shadowed
      expect(note.overridden_by.actual_text).to eql("SUM")
      expect(note.draw_occurrences).to eql([3])
      expect(note).not_to be_consumed
    end

    it "does not let a plain BMC change outer ownership" do
      audit = page.text_audit
      plain = audit.markers.detect { |marker| marker.tag == :Plain }

      expect(plain.actual_text).to be_nil
      expect(plain.draw_occurrences).to eql([2])
    end
  end

  describe "standalone ActualText" do
    let(:page) { PDF::Reader.new(pdf_spec_file("actual_text_standalone_note")).page(1) }

    it "delivers the replacement formally when there is no outer declaration" do
      audit = page.text_audit

      expect(audit.formal_text).to eql("NOTE\nE")
      expect(audit.formal_ledger.map(&:text)).to eql(["NOTE", "E"])
      expect(audit.evidence.map(&:text)).to eql(["C", "E"])
    end
  end

  describe "repeated Form invocations" do
    let(:page) { PDF::Reader.new(pdf_spec_file("actual_text_form_repeat")).page(1) }

    it "registers each actual invocation separately" do
      audit = page.text_audit

      expect(audit.form_invocations.size).to eql(2)
      expect(audit.form_invocations.map(&:occurrence)).to eql([1, 2])
      expect(audit.form_invocations.map(&:draw_occurrences)).to eql([[1], [2]])
    end

    it "applies the outer replacement only to the invocation inside it" do
      audit = page.text_audit

      expect(audit.formal_text).to eql("BUM")
      expect(audit.formal_ledger.map(&:text)).to eql(["SUM", "B"])
      expect(audit.evidence.map(&:text)).to eql(["B", "B"])
      expect(audit.evidence.map(&:occurrence)).to eql([1, 2])
    end
  end
end
