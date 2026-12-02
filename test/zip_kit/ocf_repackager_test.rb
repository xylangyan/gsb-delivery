# frozen_string_literal: true

require "test_helper"
require "tmpdir"

class OCFRepackagerTest < TestCase
  CONTAINER_XML = <<~XML
    <?xml version="1.0" encoding="UTF-8"?>
    <container version="1.0" xmlns="urn:oasis:names:tc:opendocument:xmlns:container">
      <rootfiles>
        <rootfile full-path="OEBPS/book.opf" media-type="application/oebps-package+xml"/>
      </rootfiles>
    </container>
  XML

  PACKAGE_OPF = <<~XML
    <?xml version="1.0" encoding="UTF-8"?>
    <package xmlns="http://www.idpf.org/2007/opf" version="3.0" unique-identifier="book-id">
      <metadata xmlns:dc="http://purl.org/dc/elements/1.1/">
        <dc:title>Repackaged Book</dc:title>
        <dc:identifier id="book-id">urn:uuid:0a1b2c3d</dc:identifier>
      </metadata>
      <manifest>
        <item id="a" href="Text/a.xhtml" media-type="application/xhtml+xml"/>
        <item id="b" href="Text/b.xhtml" media-type="application/xhtml+xml"/>
        <item id="cover" href="Images/cover.jpg" media-type="image/jpeg"/>
      </manifest>
      <spine>
        <itemref idref="a"/>
        <itemref idref="b"/>
      </spine>
    </package>
  XML

  PAGE_A = <<~XML
    <?xml version="1.0" encoding="UTF-8"?>
    <html xmlns="http://www.w3.org/1999/xhtml">
      <head><title>A</title></head>
      <body>
        <p id="intro">This is the first page.</p>
        <a href="b.xhtml#p">go to b</a>
        <img src="../Images/cover.jpg" alt="cover"/>
      </body>
    </html>
  XML

  PAGE_B = <<~XML
    <?xml version="1.0" encoding="UTF-8"?>
    <html xmlns="http://www.w3.org/1999/xhtml">
      <head><title>B</title></head>
      <body>
        <p id="p">This is the second page.</p>
        <img src="../Images/cover.jpg" alt="cover"/>
        <a href="https://example.com/still-there">external</a>
      </body>
    </html>
  XML

  def build_epub(entries)
    out = StringIO.new(+"")
    ZipKit::Streamer.open(out, ocf: true) do |zip|
      zip.write_mimetype_file("application/epub+zip")
      entries.each { |name, content| zip.write_file(name) { |sink| sink << content } }
    end
    out.string
  end

  def source_entries
    {
      "META-INF/container.xml" => CONTAINER_XML,
      "OEBPS/book.opf" => PACKAGE_OPF,
      "OEBPS/Text/a.xhtml" => PAGE_A,
      "OEBPS/Text/b.xhtml" => PAGE_B,
      "OEBPS/Images/cover.jpg" => "\xFF\xD8\xFF\xE0cover bytes".b
    }
  end

  def source_epub
    @source_epub ||= build_epub(source_entries)
  end

  def repack(renames)
    out = StringIO.new(+"")
    ZipKit::OCFRepackager.new(StringIO.new(source_epub), renames).write_to(out)
    out.string
  end

  def entries_of(epub_bytes)
    io = StringIO.new(epub_bytes)
    ZipKit::FileReader.read_zip_structure(io: io).map do |entry|
      text = +"".b
      reader = entry.extractor_from(io)
      text << reader.extract(65_536) until reader.eof?
      name = entry.filename.b.force_encoding(Encoding::UTF_8)
      [name, text, entry]
    end
  end

  def contents_of(epub_bytes)
    entries_of(epub_bytes).to_h { |name, _content, _entry| [name, buffer_text(_content)] }
  end

  def buffer_text(bytes)
    bytes.b.force_encoding(Encoding::UTF_8)
  end

  def expect_missing(contents, path)
    flunk "expected #{path.inspect} in #{contents.keys.inspect}"
  end

  # Resolves a reference found in a document at `from_path` the way an EPUB reader would, and
  # returns the resolved member path plus its fragment.
  def resolve(ref, from_path)
    path, fragment = ref.split("#", 2)
    path = path.split("?", 2).first
    raise "external reference: #{ref}" if path.match?(/\A\w+:/)

    decoded = path.gsub(/%([0-9A-Fa-f]{2})/) { Regexp.last_match(1).hex.chr }.force_encoding(Encoding::UTF_8)
    base = from_path.split("/")[0...-1] || []
    segments = decoded.start_with?("/") ? [] : base.dup
    decoded.sub(%r{\A/}, "").split("/").each do |segment|
      next if segment.empty? || segment == "."
      segment == ".." ? segments.pop : segments << segment
    end
    [segments.join("/"), fragment]
  end

  def attribute_values(content, attribute)
    content.scan(/(?:\s#{attribute}=")([^"]*)"/).flatten
  end

  # Extracts the value of an id="..." attribute and the attributes of the tag it is on.
  def anchor_ids(content)
    content.scan(/id="([^"]*)"/).flatten
  end

  test "writes mimetype as the first stored entry without extra fields" do
    epub = repack("OEBPS/Text/a.xhtml" => "OEBPS/Text/b.xhtml",
      "OEBPS/Text/b.xhtml" => "OEBPS/Text/a.xhtml")

    entries = entries_of(epub)
    assert_equal "mimetype", entries.first[0]
    assert_equal 0, entries.first[2].storage_mode
    # Byte 38 of the archive is what EPUB readers sniff for, see the OCF test
    assert_equal "application/epub+zip", epub.byteslice(38, 20)
    # The source media type is kept unless it is overridden
    assert_equal "application/epub+zip", buffer_text(entries.first[1])
  end

  test "the media type can be overridden explicitly" do
    out = StringIO.new(+"")
    ZipKit::OCFRepackager.new(StringIO.new(source_epub), {},
      media_type: "application/epub+zip").write_to(out)
    assert_equal "application/epub+zip", out.string.byteslice(38, 20)

    other = StringIO.new(+"")
    ZipKit::OCFRepackager.new(StringIO.new(source_epub), {},
      media_type: "application/x-fictionbook+zip").write_to(other)
    assert_equal "application/x-fictionbook+zip", other.string.byteslice(38, "application/x-fictionbook+zip".bytesize)
  end

  test "the rewrite class method writes in one go" do
    out = StringIO.new(+"")
    repackager = ZipKit::OCFRepackager.rewrite(StringIO.new(source_epub), out,
      "OEBPS/book.opf" => "Package/book.opf")

    assert_equal ["OEBPS/book.opf", "Package/book.opf"], repackager.package_paths
    assert_equal "mimetype", entries_of(out.string).first[0]
  end

  test "swaps two chapters and keeps the cross-chapter fragment link pointing at the same body" do
    epub = repack("OEBPS/Text/a.xhtml" => "OEBPS/Text/b.xhtml",
      "OEBPS/Text/b.xhtml" => "OEBPS/Text/a.xhtml")
    contents = contents_of(epub)

    # Old a is now at b, old b is now at a
    assert_match(/This is the first page/, contents["OEBPS/Text/b.xhtml"])
    assert_match(/This is the second page/, contents["OEBPS/Text/a.xhtml"])
    assert_match(/<p id="p">This is the second page\./, contents["OEBPS/Text/a.xhtml"])

    # The link from the new b (old a) has to enter the new a (old b) at "p"
    target, fragment = resolve(attribute_values(contents["OEBPS/Text/b.xhtml"], "href").first,
      "OEBPS/Text/b.xhtml")
    assert_equal "OEBPS/Text/a.xhtml", target
    assert_equal "p", fragment
    assert_includes anchor_ids(contents[target]), fragment
  end

  test "moves a cover image into another layer, keeping the encoded space and non-ASCII name" do
    new_cover = "OEBPS/Media/扉页 图.jpg"
    epub = repack("OEBPS/Images/cover.jpg" => new_cover)
    contents = contents_of(epub)

    assert contents.key?(new_cover)
    assert_equal "\xFF\xD8\xFF\xE0cover bytes".b, contents[new_cover].b

    # Old page a is now page b, and it has the img referencing the cover
    ref = attribute_values(contents["OEBPS/Text/b.xhtml"], "src").first
    assert_equal "../Media/%E6%89%89%E9%A1%B5%20%E5%9B%BE.jpg", ref
    assert_match(/%20/, ref)
    assert_match(/%E6%89%89/, ref)

    target, = resolve(ref, "OEBPS/Text/b.xhtml")
    assert_equal new_cover, target
    assert contents.key?(target)
  end

  test "moves the package document and repoints container.xml and all manifest hrefs" do
    epub = repack("OEBPS/book.opf" => "Package/book.opf")
    contents = contents_of(epub)

    assert contents.key?("Package/book.opf")
    refute contents.key?("OEBPS/book.opf")
    assert_match(/full-path="Package\/book\.opf"/, contents["META-INF/container.xml"])

    hrefs = attribute_values(contents["Package/book.opf"], "href")
    assert_equal ["../OEBPS/Text/a.xhtml", "../OEBPS/Text/b.xhtml", "../OEBPS/Images/cover.jpg"], hrefs

    hrefs.each do |ref|
      target, = resolve(ref, "Package/book.opf")
      assert contents.key?(target), "manifest href #{ref.inspect} resolves to missing #{target.inspect}"
    end
  end

  test "moves chapters, cover and the package at once and every relative link still opens its original resource" do
    renames = {
      "OEBPS/Text/a.xhtml" => "OEBPS/Text/b.xhtml",
      "OEBPS/Text/b.xhtml" => "OEBPS/Text/a.xhtml",
      "OEBPS/Images/cover.jpg" => "OEBPS/Media/扉页 图.jpg",
      "OEBPS/book.opf" => "Package/book.opf"
    }
    epub = repack(renames)
    contents = contents_of(epub)

    # Since the two names were swapped, old a's text is now at b, and old b's text at a
    assert_match(/This is the first page/, contents.fetch("OEBPS/Text/b.xhtml"))
    assert_match(/This is the second page/, contents.fetch("OEBPS/Text/a.xhtml"))

    # Old a carried the cross-chapter link to b#p, and it now lives at b
    chapter_link = attribute_values(contents["OEBPS/Text/b.xhtml"], "href").first
    target, fragment = resolve(chapter_link, "OEBPS/Text/b.xhtml")
    assert_equal "OEBPS/Text/a.xhtml", target
    assert_equal "p", fragment
    assert_includes anchor_ids(contents[target]), "p"

    # The external reference from old b is carried over verbatim
    assert_includes contents["OEBPS/Text/a.xhtml"], 'href="https://example.com/still-there"'

    # Both chapters reference the cover, and both now point at the new location
    src = attribute_values(contents["OEBPS/Text/b.xhtml"], "src").first
    target, = resolve(src, "OEBPS/Text/b.xhtml")
    assert_equal "OEBPS/Media/扉页 图.jpg", target
    assert contents.key?(target)

    src = attribute_values(contents["OEBPS/Text/a.xhtml"], "src").first
    target, = resolve(src, "OEBPS/Text/a.xhtml")
    assert_equal "OEBPS/Media/扉页 图.jpg", target

    # The package entry is in container.xml and the manifest
    assert_match(/full-path="Package\/book\.opf"/, contents["META-INF/container.xml"])
    manifest_refs = attribute_values(contents["Package/book.opf"], "href")
    assert_includes manifest_refs, "../OEBPS/Text/a.xhtml"
    assert_includes manifest_refs, "../OEBPS/Text/b.xhtml"
    assert_includes manifest_refs, "../OEBPS/Media/%E6%89%89%E9%A1%B5%20%E5%9B%BE.jpg"
    manifest_refs.each do |ref|
      target, = resolve(ref, "Package/book.opf")
      assert contents.key?(target), "manifest href #{ref.inspect} resolves to missing #{target.inspect}"
    end

    assert_equal "mimetype", entries_of(epub).first[0]
  end

  test "keeps mostly untouched members byte identical" do
    epub = repack("OEBPS/Text/a.xhtml" => "OEBPS/Text/z.xhtml")
    contents = contents_of(epub)

    assert_equal "\xFF\xD8\xFF\xE0cover bytes".b, contents["OEBPS/Images/cover.jpg"].b
    assert_equal source_entries["OEBPS/Text/b.xhtml"], contents["OEBPS/Text/b.xhtml"]
  end

  test "does not rewrite absolute or scheme references" do
    entries = source_entries.merge(
      "OEBPS/Text/a.xhtml" => PAGE_A.sub("../Images/cover.jpg", "https://cdn.example.com/cover.jpg")
    )
    epub = build_epub(entries)
    out = StringIO.new(+"")
    ZipKit::OCFRepackager.new(StringIO.new(epub), "OEBPS/Images/cover.jpg" => "OEBPS/Media/扉页 图.jpg").write_to(out)

    # The external reference, and the link which was local and got rewritten - both are on old b,
    # which is now page a. (The img on old a, now b, was replaced with the external URL and is
    # carried over verbatim.)
    contents = contents_of(out.string)
    # Page a is old a: its image URL was replaced with an external one and stays as-is.
    # Page b is old b: its local reference got rewritten, its external link is carried over.
    assert_equal "https://cdn.example.com/cover.jpg",
      attribute_values(contents["OEBPS/Text/a.xhtml"], "src").first
    assert_equal "../Media/%E6%89%89%E9%A1%B5%20%E5%9B%BE.jpg",
      attribute_values(contents["OEBPS/Text/b.xhtml"], "src").first
    assert_equal "https://example.com/still-there",
      attribute_values(contents["OEBPS/Text/b.xhtml"], "href").last
  end

  test "raises before writing when two approved directory prefixes would only differ by case" do
    out = StringIO.new(+"")
    error = assert_raises(ZipKit::OCFRepackager::Conflict) do
      ZipKit::OCFRepackager.new(StringIO.new(source_epub), "OEBPS/Images/cover.jpg" => "oebps/notes.xhtml").write_to(out)
    end

    assert_empty out.string, "nothing must be written for a conflicting layout"
    assert_equal "oebps/notes.xhtml", error.paths.first
    assert_equal error.paths, error.conflicting_paths
    assert_match(/only differ by case or Unicode normalization/, error.message)
    assert_match(/OEBPS/, error.message)
    assert_match(/oebps\/notes\.xhtml/, error.message)
  end

  test "raises a Conflict which names the two colliding approved paths" do
    out = StringIO.new(+"")
    error = assert_raises(ZipKit::OCFRepackager::Conflict) do
      ZipKit::OCFRepackager.new(StringIO.new(source_epub),
        "OEBPS/Images/cover.jpg" => "oebps/notes.xhtml").write_to(out)
    end

    assert_includes error.paths, "oebps/notes.xhtml"
    assert_equal 0, out.size

    # A non-conflicting approved name, on the other hand, goes through
    epub = repack("OEBPS/Images/cover.jpg" => "OEBPS/Notes/oebps-notes.xhtml")
    assert contents_of(epub).key?("OEBPS/Notes/oebps-notes.xhtml")
  end

  test "raises for a rename of a member which is not in the source" do
    error = assert_raises(ZipKit::OCFRepackager::UnknownPath) do
      ZipKit::OCFRepackager.new(StringIO.new(source_epub), "OEBPS/Text/missing.xhtml" => "OEBPS/Text/x.xhtml")
    end
    assert_match(/missing/, error.message)
  end

  test "supports moving a whole directory prefix" do
    epub = repack("OEBPS/Text/" => "Chapters/")
    contents = contents_of(epub)

    assert contents.key?("Chapters/a.xhtml")
    assert contents.key?("Chapters/b.xhtml")

    # Links within the moved directory stay relative to each other
    links = attribute_values(contents["Chapters/a.xhtml"], "href")
    target, fragment = resolve(links.first, "Chapters/a.xhtml")
    assert_equal "Chapters/b.xhtml", target
    assert_equal "p", fragment

    # The image one level down still resolves
    src = attribute_values(contents["Chapters/a.xhtml"], "src").first
    target, = resolve(src, "Chapters/a.xhtml")
    assert contents.key?(target)
    assert_equal "OEBPS/Images/cover.jpg", target

    manifest_refs = attribute_values(contents["OEBPS/book.opf"], "href")
    assert_equal ["../Chapters/a.xhtml", "../Chapters/b.xhtml", "Images/cover.jpg"], manifest_refs
  end

  test "preserves existing percent escapes and only normalizes what it has to" do
    entries = source_entries.merge(
      "OEBPS/Text/a.xhtml" => PAGE_A.sub("../Images/cover.jpg", "../Images/cover%20copy.jpg"),
      "OEBPS/Images/cover copy.jpg" => "cover"
    )
    entries.delete("OEBPS/Images/cover.jpg")
    epub = build_epub(entries)

    out = StringIO.new(+"")
    ZipKit::OCFRepackager.new(StringIO.new(epub),
      "OEBPS/Images/cover copy.jpg" => "OEBPS/Media/café copy.jpg").write_to(out)

    contents = contents_of(out.string)
    # Page b is old a, which referenced the image through an already percent-escaped path; the
    # move decodes it for the lookup and re-encodes the new name, space and diacritic included.
    # Page a is old b, whose reference to the image was not touched at all.
    ref = attribute_values(contents["OEBPS/Text/a.xhtml"], "src").first
    assert_equal "../Media/caf%C3%A9%20copy.jpg", ref
    target, = resolve(ref, "OEBPS/Text/a.xhtml")
    assert_equal "OEBPS/Media/café copy.jpg", target
    assert_equal "../Images/cover.jpg", attribute_values(contents["OEBPS/Text/b.xhtml"], "src").first
  end

  test "keeps a local reference byte identical when neither end moves, escapes included" do
    entries = source_entries.merge(
      "OEBPS/Text/b.xhtml" => PAGE_B.sub("https://example.com/still-there", "../Images/cover%20copy.jpg")
    )
    epub = build_epub(entries)

    out = StringIO.new(+"")
    # Only the package moves, so nothing in the chapters needs rewriting
    ZipKit::OCFRepackager.new(StringIO.new(epub), "OEBPS/book.opf" => "Package/book.opf").write_to(out)

    contents = contents_of(out.string)
    # The chapter text is byte identical to its source, the encoded reference included
    assert_equal entries["OEBPS/Text/b.xhtml"], contents["OEBPS/Text/b.xhtml"]
    assert_equal "../Images/cover%20copy.jpg", attribute_values(contents["OEBPS/Text/b.xhtml"], "href").last
  end

  test "keeps the fragment on a link whose target does not move" do
    epub = repack("OEBPS/Text/a.xhtml" => "OEBPS/Chapters/one.xhtml")
    contents = contents_of(epub)

    # Old a (now Chapters/one.xhtml) still links b.xhtml#p, and both still resolve
    link = attribute_values(contents["OEBPS/Chapters/one.xhtml"], "href").first
    target, fragment = resolve(link, "OEBPS/Chapters/one.xhtml")
    assert_equal "OEBPS/Text/b.xhtml", target
    assert_equal "p", fragment
    assert_includes anchor_ids(contents[target]), "p"
  end

  test "refuses to move the container manifest away from META-INF/container.xml" do
    out = StringIO.new(+"")
    error = assert_raises(ZipKit::OCFRepackager::Conflict) do
      ZipKit::OCFRepackager.new(StringIO.new(source_epub),
        "META-INF/container.xml" => "Package/container.xml").write_to(out)
    end
    assert_empty out.string
    assert_match(/META-INF\/container\.xml/, error.message)
  end

  test "does not leave a partial book at the destination when writing fails" do
    source = StringIO.new(source_epub)
    repackager = ZipKit::OCFRepackager.new(source, "OEBPS/book.opf" => "Package/book.opf")
    # Closing the source after planning makes copying the entry data fail halfway through writing
    source.close

    Dir.mktmpdir do |dir|
      target_path = File.join(dir, "target.epub")
      assert_raises(IOError) { repackager.write_to(target_path) }

      refute File.exist?(target_path), "no destination file may be left behind"
      assert_empty Dir.children(dir).grep(/\.zipkit-repack-/)
    end
  end

  test "writes from a file and closes the source it opened" do
    Dir.mktmpdir do |dir|
      source_path = File.join(dir, "source.epub")
      target_path = File.join(dir, "target.epub")
      File.binwrite(source_path, source_epub)

      ZipKit::OCFRepackager.from_file(source_path,
        "OEBPS/book.opf" => "Package/book.opf").write_to(target_path)

      assert File.size(target_path).positive?
      assert_equal "mimetype", entries_of(File.binread(target_path)).first[0]
      refute Dir.children(dir).any? { |name| name.include?(".zipkit-repack-") }
    end
  end

  test "reports the old and new package paths and the complete member map" do
    repackager = ZipKit::OCFRepackager.new(StringIO.new(source_epub),
      "OEBPS/book.opf" => "Package/book.opf",
      "OEBPS/Text/a.xhtml" => "OEBPS/Text/b.xhtml",
      "OEBPS/Text/b.xhtml" => "OEBPS/Text/a.xhtml")

    assert_equal ["OEBPS/book.opf", "Package/book.opf"], repackager.package_paths
    assert_equal "OEBPS/Text/b.xhtml", repackager.entries["OEBPS/Text/a.xhtml"]
    assert_equal "OEBPS/Text/a.xhtml", repackager.entries["OEBPS/Text/b.xhtml"]
    assert_equal "OEBPS/Images/cover.jpg", repackager.entries["OEBPS/Images/cover.jpg"]
  end
end
