require "spec_helper"

describe Gyoku::NamespacedHash do
  SI = "http://www.w3.org/2001/XMLSchema-instance"
  TAGS = "urn:tags"
  LOCAL = "urn:local"

  describe ".to_xml" do
    it "keeps the original sampling attribute and tag attribute on every item" do
      hash = {
        "root" => {
          "@xmlns:i" => SI,
          "@xmlns:xsi" => TAGS,
          "reading" => [nil, "", 5],
          attributes!: {
            "reading" => {"sample" => ["R1", "R2", "R3"], "xsi:quality" => "q"}
          }
        }
      }

      xml = described_class.to_xml(hash)

      expect(xml).to include(
        '<reading sample="R1" xsi:quality="q" i:nil="true"/>',
        '<reading sample="R2" xsi:quality="q"></reading>',
        '<reading sample="R3" xsi:quality="q">5</reading>'
      )
    end

    it "distinguishes nil from an explicitly blank value" do
      hash = {"a" => "", "b" => nil}
      xml = described_class.to_xml(hash)

      expect(xml).to include("<a></a>")
      expect(xml).to include('xmlns:nil="http://www.w3.org/2001/XMLSchema-instance" nil:nil="true"')
    end

    it "treats an explicit :content! => nil as missing and :content! => '' as filled" do
      hash = {"root" => {"reading" => [{content!: nil}, {content!: ""}]}}
      xml = described_class.to_xml(hash)

      expect(xml).to include('<reading xmlns:nil="http://www.w3.org/2001/XMLSchema-instance" nil:nil="true"/>')
      expect(xml).to include("<reading></reading>")
    end

    it "uses an already bound Schema Instance prefix without rebinding it" do
      hash = {
        "root" => {
          "@xmlns:i" => SI,
          "@xmlns:xsi" => TAGS,
          "reading" => [nil]
        }
      }
      xml = described_class.to_xml(hash)

      expect(xml).to eq(
        '<root xmlns:i="http://www.w3.org/2001/XMLSchema-instance" xmlns:xsi="urn:tags">' \
        '<reading i:nil="true"/></root>'
      )
    end

    it "uses another available prefix inside a subgroup and restores the outer binding afterwards" do
      hash = {
        "root" => {
          "@xmlns:i" => SI,
          "@xmlns:xsi" => TAGS,
          "group" => {"@xmlns:i" => LOCAL, "scalar" => nil, "items" => [nil, nil]},
          "later" => nil
        }
      }
      xml = described_class.to_xml(hash)

      expect(xml).to include('<group xmlns:i="urn:local">')
      expect(xml).to match(/<scalar xmlns:nil="http:\/\/www\.w3\.org\/2001\/XMLSchema-instance" nil:nil="true"\/>/)
      expect(xml).to match(/<items xmlns:nil="http:\/\/www\.w3\.org\/2001\/XMLSchema-instance" nil:nil="true"\/>/)
      expect(xml).not_to match(/<items[^>]*i:nil/)
      expect(xml).to match(/<\/group><later i:nil="true"\/>/)
    end

    it "keeps business attributes named nil in other namespaces" do
      hash = {
        "root" => {
          "@xmlns:i" => SI,
          "@xmlns:xsi" => TAGS,
          "reading" => nil,
          attributes!: {"reading" => {"xsi:nil" => "archived"}}
        }
      }
      xml = described_class.to_xml(hash)

      expect(xml).to include('<reading xsi:nil="archived" i:nil="true"/>')
    end

    it "keeps a single existing true or 1 marker verbatim" do
      %w[true 1].each do |value|
        hash = {
          "root" => {
            "@xmlns:q" => SI,
            "reading" => nil,
            attributes!: {"reading" => {"q:nil" => value}}
          }
        }
        xml = described_class.to_xml(hash)

        expect(xml).to include(%(<reading q:nil="#{value}"/>))
        expect(xml.scan("q:nil=").length).to eq(1)
      end
    end

    it "raises for an explicit false or 0 marker and reports the position" do
      %w[false 0].each do |value|
        hash = {
          "root" => {
            "@xmlns:q" => SI,
            "reading" => [5, nil],
            attributes!: {"reading" => {"q:nil" => [nil, value]}}
          }
        }
        expect { described_class.to_xml(hash) }.to raise_error(Gyoku::NilConflictError, /position 2 \(index 1\)/)
      end
    end

    it "applies effective namespaces before deciding whether an attribute wins" do
      hash = {
        "root" => {
          "@xmlns:i" => SI,
          "@xmlns:j" => SI,
          "reading" => [
            {"@j:nil" => "1", content!: nil},
            {"@xmlns:j" => LOCAL, "@j:nil" => "1", content!: nil}
          ],
          attributes!: {"reading" => {"i:nil" => %w[0 0], "sample" => %w[R1 R2]}}
        }
      }

      expect { described_class.to_xml(hash) }.to raise_error(Gyoku::NilConflictError, /position 2/)
    end

    it "lets a Schema Instance explicit attribute override a positional marker" do
      hash = {
        "root" => {
          "@xmlns:i" => SI,
          "@xmlns:j" => SI,
          "reading" => [
            {"@j:nil" => "1", content!: nil},
            {"@xmlns:j" => LOCAL, "@j:nil" => "1", content!: nil}
          ],
          attributes!: {"reading" => {"i:nil" => %w[1 1], "sample" => %w[R1 R2]}}
        }
      }
      xml = described_class.to_xml(hash)

      expect(xml).to include('<reading sample="R1" j:nil="1"/>')
      expect(xml).to match(/<reading[^>]*sample="R2"[^>]*xmlns:j="urn:local"[^>]*j:nil="1"/)
      expect(xml.scan("i:nil=").length).to eq(1)
    end

    it "chooses the same prefix for the same input on repeated runs" do
      hash = {"root" => {"reading" => [nil, nil, nil]}}
      expect(described_class.to_xml(hash)).to eq(described_class.to_xml(hash))
    end

    it "honors namespaces declared by an unwrapped item" do
      hash = {
        "root" => {
          "items" => [
            {"@xmlns:k" => SI, "value" => nil}
          ],
          unwrap: true
        }
      }
      xml = described_class.to_xml(hash, unwrap: true)

      expect(xml).to include('k:nil="true"')
    end

    it "does not let an item-level prefix rebinding leak into a later element" do
      hash = {
        "root" => {
          "@xmlns:i" => SI,
          "@xmlns:j" => SI,
          "@xmlns:xsi" => TAGS,
          "reading" => [nil, nil, nil],
          attributes!: {
            "reading" => {
              "j:nil" => ["1", "pending", nil],
              "xsi:nil" => ["archived", nil, nil],
              "xmlns:j" => [nil, LOCAL, nil]
            }
          }
        }
      }
      xml = described_class.to_xml(hash)

      expect(xml).to include('<reading j:nil="1" xsi:nil="archived"/>')
      expect(xml).to include('<reading j:nil="pending" xmlns:j="urn:local" i:nil="true"/>')
      expect(xml).to end_with('<reading i:nil="true"/></root>')
    end

    it "accepts an initial namespace map instead of a wrapper element" do
      xml = described_class.to_xml(
        {reading: nil},
        namespace_aware: true,
        namespaces: {"i" => SI}
      )

      expect(xml).to eq('<reading i:nil="true"/>')
    end
  end

  describe ".to_xml_array" do
    it "renders a top-level Array with the given key and attributes" do
      array = [nil, "", 5]
      xml = described_class.to_xml_array(array, "reading", true, {"sample" => %w[R1 R2 R3]}, {})

      expect(xml).to include(
        '<reading sample="R1" xmlns:nil="http://www.w3.org/2001/XMLSchema-instance" nil:nil="true"/>',
        '<reading sample="R2"></reading>',
        '<reading sample="R3">5</reading>'
      )
    end
  end
end
