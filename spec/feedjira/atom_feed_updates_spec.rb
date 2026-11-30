# frozen_string_literal: true

require "spec_helper"

describe "Atom feed updates" do
  let(:feed_namespaces) do
    'xmlns="http://www.w3.org/2005/Atom" ' \
      'xmlns:feedburner="http://rssnamespace.org/feedburner/ext/1.0"'
  end

  def atom_feed(*entries)
    <<~XML
      <?xml version="1.0" encoding="utf-8"?>
      <feed #{feed_namespaces}>
        <title>Press</title>
        <link rel="alternate" type="text/html" href="https://press.example/"/>
        <link rel="self" type="application/atom+xml" href="https://press.example/feed"/>
        #{entries.join}
      </feed>
    XML
  end

  def atom_entry(id: nil, links:, updated:, content: "body", orig_link: nil)
    id_tag = id ? "<id>#{id}</id>" : ""
    origin = orig_link ? "<feedburner:origLink>#{orig_link}</feedburner:origLink>" : ""
    alternate = if links.empty?
                  ""
                else
                  links.map do |link|
                    %(<link rel="alternate" type="text/html" href="#{link}"/>)
                  end.join
                end
    "<entry>#{id_tag}#{alternate}<updated>#{updated}</updated>" \
      "<content>#{content}</content>#{origin}</entry>"
  end

  def original_entries
    [
      atom_entry(id: "urn:news:a", links: ["https://press.example/x"],
                 updated: "2026-11-01T00:00:00Z", content: "A original"),
      atom_entry(links: ["https://press.example/y"],
                 updated: "2026-11-01T00:00:00Z", content: "P original"),
      atom_entry(links: ["https://press.example/z"],
                 updated: "2026-11-01T00:00:00Z", content: "Q original")
    ]
  end

  def feedburner_entries(include_b_y_link: true)
    [
      atom_entry(id: "urn:news:a", links: ["https://press.example/x"],
                 updated: "2026-11-02T00:00:00Z", content: "A updated",
                 orig_link: "https://press.example/z"),
      atom_entry(id: "urn:news:b",
                 links: include_b_y_link ? ["https://press.example/y", "https://press.example/z"] : ["https://press.example/z"],
                 updated: "2026-11-02T00:00:00Z", content: "B"),
      atom_entry(id: "urn:news:c", links: ["https://press.example/z"],
                 updated: "2026-11-02T00:00:00Z", content: "C")
    ]
  end

  def parse_original
    feed = Feedjira.parse(atom_feed(*original_entries))
    [feed, *feed.entries]
  end

  it "reads ids without turning the display url into a publisher id" do
    feed, = parse_original
    p_entry = feed.entries[1]
    q_entry = feed.entries[2]

    expect(p_entry.id).to eq "https://press.example/y"
    expect(q_entry.id).to eq "https://press.example/z"
    expect(p_entry.entry_id).to be_nil
    expect(q_entry.entry_id).to be_nil
  end

  it "matches by real ID and by addresses without archiving matched entries" do
    feed, a_entry, p_entry, q_entry = parse_original

    feed.update_from_feed(Feedjira.parse(atom_feed(*feedburner_entries)))

    expect(feed.new_entries).to eq []
    expect(a_entry.entry_id).to eq "urn:news:a"
    expect(a_entry.content).to eq "A updated"
    expect(a_entry.url).to eq "https://press.example/z"
    expect(p_entry.entry_id).to eq "urn:news:b"
    expect(p_entry.url).to eq "https://press.example/y"
    expect(q_entry.entry_id).to eq "urn:news:c"
    expect(q_entry.url).to eq "https://press.example/z"
    expect(feed.entries.size).to eq 3
  end

  it "reaches the same result when the update entries are reordered" do
    feed, a_entry, p_entry, q_entry = parse_original
    reordered = feedburner_entries.reverse

    feed.update_from_feed(Feedjira.parse(atom_feed(*reordered)))

    expect(feed.new_entries).to eq []
    expect(a_entry.url).to eq "https://press.example/z"
    expect(p_entry.entry_id).to eq "urn:news:b"
    expect(q_entry.entry_id).to eq "urn:news:c"
  end

  it "defers ambiguous address matches and resolves them on later evidence" do
    feed, a_entry, p_entry, q_entry = parse_original

    feed.update_from_feed(Feedjira.parse(atom_feed(*feedburner_entries(include_b_y_link: false))))
    expect(feed.new_entries).to eq []
    expect(p_entry.entry_id).to be_nil
    expect(q_entry.entry_id).to be_nil
    expect(a_entry.content).to eq "A updated"

    feed.update_from_feed(Feedjira.parse(atom_feed(*feedburner_entries)))
    expect(feed.new_entries).to eq []
    expect(p_entry.entry_id).to eq "urn:news:b"
    expect(q_entry.entry_id).to eq "urn:news:c"
  end

  it "archives an unseen real id even when it shares an address with an old entry" do
    feed, a_entry = parse_original
    unseen = atom_entry(id: "urn:news:d", links: ["https://press.example/x"],
                        updated: "2026-11-03T00:00:00Z", content: "D")

    feed.update_from_feed(Feedjira.parse(atom_feed(unseen)))
    expect(feed.new_entries.map(&:entry_id)).to eq ["urn:news:d"]
    expect(a_entry.entry_id).to eq "urn:news:a"

    feed.new_entries.clear
    feed.update_from_feed(Feedjira.parse(atom_feed(unseen)))
    expect(feed.new_entries).to eq []
    expect(feed.entries.size).to eq 4
  end

  it "ignores relative and malformed addresses when matching" do
    feed, a_entry = parse_original
    relative = atom_entry(links: ["/relative"], updated: "2026-11-02T00:00:00Z")
    malformed = atom_entry(links: ["http://[invalid"], updated: "2026-11-02T00:00:00Z")

    feed.update_from_feed(Feedjira.parse(atom_feed(relative, malformed)))

    expect(feed.new_entries).to eq []
    expect(a_entry.entry_id).to eq "urn:news:a"
  end

  it "does not roll a matched entry back to an earlier copy" do
    feed, a_entry, p_entry, q_entry = parse_original
    feed.update_from_feed(Feedjira.parse(atom_feed(*feedburner_entries)))

    stale = feedburner_entries.map do |entry|
      entry.gsub("2026-11-02T00:00:00Z", "2026-10-01T00:00:00Z")
           .gsub("A updated", "A stale")
           .gsub(">B<", ">B stale<")
           .gsub(">C<", ">C stale<")
    end
    feed.update_from_feed(Feedjira.parse(atom_feed(*stale)))

    expect(a_entry.content).to eq "A updated"
    expect(a_entry.url).to eq "https://press.example/z"
    expect(a_entry.entry_id).to eq "urn:news:a"
    expect(p_entry.content).to eq "B"
    expect(p_entry.entry_id).to eq "urn:news:b"
    expect(q_entry.content).to eq "C"
    expect(q_entry.entry_id).to eq "urn:news:c"
  end
end
