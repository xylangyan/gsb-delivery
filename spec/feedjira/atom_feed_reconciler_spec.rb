# frozen_string_literal: true

require "spec_helper"

describe Feedjira::AtomFeedReconciler do
  let(:entry_class) do
    Class.new do
      attr_reader :entry_id, :url, :updated, :published, :content
      attr_writer :entry_id

      def initialize(entry_id, url, content)
        @entry_id = entry_id
        @url = url
        @content = content
      end
    end
  end

  it "matches entries that only expose a url" do
    old_entry = entry_class.new(nil, "https://press.example/only-url", "old")
    new_entry = entry_class.new(nil, "https://press.example/only-url", "new")

    result = described_class.new([old_entry], [new_entry]).call

    expect(result[:new_entries]).to eq []
    expect(old_entry.content).to eq "new"
  end
end
