# frozen_string_literal: true

require "strscan"

# Repackages an existing EPUB (OCF) container while changing where some of its members
# live inside the archive.
#
# The repackager reads an existing container with {ZipKit::FileReader}, applies the approved
# member renames, rewrites the links which point at the renamed members, checks that the
# resulting layout is a valid OCF layout, and then writes a new container with
# {ZipKit::Streamer} - so `mimetype` ends up as the first stored entry.
#
# Members are identified by their *old* path in the source archive. A relative link is
# resolved against the old location of the document which contains it, translated through
# the rename map, and then expressed relative to the new location of that document. Because
# of that, a link keeps pointing at the same resource even when both ends of it get moved.
#
# Only local references get rewritten, and only in these places:
#
# * the `full-path` of the `rootfile` in `META-INF/container.xml` - the OPF becomes the package
# * `href` attributes of `item` elements inside the OPF manifest
# * `href` and `src` attributes of XHTML documents (including `xlink:href`)
#
# Percent-escapes are decoded before the target is looked up, and are re-encoded where
# necessary when the reference is written back. The fragment (`#...`) and query (`?...`) parts
# are carried over verbatim. References with a URI scheme (such as `https:` or `mailto:`) are
# left alone.
#
#     renames = {
#       "OEBPS/Text/a.xhtml" => "OEBPS/Text/b.xhtml",
#       "OEBPS/Text/b.xhtml" => "OEBPS/Text/a.xhtml",
#       "OEBPS/Images/cover.jpg" => "OEBPS/Media/扉页 图.jpg",
#       "OEBPS/book.opf" => "Package/book.opf"
#     }
#     ZipKit::OCFRepackager.from_file("book.epub", renames).write_to("repackaged.epub")
#
# All names are checked before anything gets written, so a layout which would not be a valid
# OCF container - for example one where two directory prefixes only differ by case - raises
# {Conflict} and leaves the destination untouched.
class ZipKit::OCFRepackager
  MIMETYPE = "application/epub+zip".freeze

  # The source container is not an EPUB, or does not have the parts an EPUB must have.
  InvalidSource = Class.new(StandardError)

  # An entry was approved for a member path which does not exist in the source container.
  UnknownPath = Class.new(StandardError)

  # The approved layout cannot be an OCF container: two approved paths would collide, only
  # differ by case or Unicode normalization, or are not allowed as OCF file names at all.
  class Conflict < ZipKit::Streamer::OCFViolation
    # @return [Array<String>] the approved paths which are in conflict
    attr_reader :paths

    def initialize(message, paths: [])
      super(message)
      @paths = paths
    end

    # Alias for callers which read more naturally with the longer name
    # @return [Array<String>]
    def conflicting_paths
      @paths
    end
  end

  # A resolved member path, plus the parts of the original reference which follow it.
  Reference = Struct.new(:path, :base_dir, :query, :fragment)

  # The attributes of one XML start tag, with the byte offsets of their values in the tag text.
  TagAttribute = Struct.new(:name, :value, :inner_start, :inner_end, :quote)

  # What is going to be written where. `role` is one of :opf, :xhtml, :binary or :directory.
  # `content` is the (possibly rewritten) XML text for the :opf, :xhtml and :container roles.
  EntryPlan = Struct.new(:entry, :old_path, :new_path, :role, :content)

  # Reads the source container and computes the complete repackaging plan. Nothing gets written
  # to the destination until {#write_to} is called.
  #
  # @param source[#read, #seek] an IO-ish object with the source ZIP
  # @param renames[Hash<String => String>] approved moves, keyed by the *old* member path.
  #   A key may be a file path, or a directory path (with a trailing "/") to move a subtree.
  # @param media_type[String] the media type to write into the `mimetype` entry. When omitted,
  #   the media type of the source container is kept (an EPUB is `application/epub+zip`).
  # @raise [InvalidSource] if the source is not an EPUB container
  # @raise [UnknownPath] if a key of `renames` is not a member of the source container
  # @raise [Conflict] if the approved layout would not be a valid OCF container
  def initialize(source, renames = nil, media_type: nil, **renamed_members)
    @source = source
    @renames = (renames || {}).merge(renamed_members)
    @media_type = media_type
    @owns_source = false
    @written = false
    @plans = []
    @plan_by_old = {}

    read_source
    build_plans
    rewrite_links
    preflight!
  end

  # Same as {#initialize}, but the repackager opens (and owns) the file itself. The file stays
  # open until {#write_to} finishes or {#close} is called.
  #
  # @param path[String] the path to the source container
  # @param renames[Hash<String => String>] see {#initialize}
  # @return [ZipKit::OCFRepackager]
  def self.from_file(path, renames = nil, **options)
    file = File.open(path, "rb")
    begin
      repackager = new(file, renames, **options)
    rescue Exception
      file.close
      raise
    end
    repackager.instance_variable_set(:@owns_source, true)
    repackager
  end

  # Convenience for reading one container and writing the repackaged one in one go.
  #
  # @param source[#read, #seek] the source IO
  # @param destination[#<<] where to write the new container
  # @param renames[Hash<String => String>] see {#initialize}
  # @return [ZipKit::OCFRepackager] the repackager, for inspection
  def self.rewrite(source, destination, renames = nil, **options)
    repackager = new(source, renames, **options)
    repackager.write_to(destination)
    repackager
  end

  # Closes the source file, if this instance opened it via {.from_file}
  # @return [void]
  def close
    @source.close if @owns_source && !@source.closed?
  end

  # Every member move which is going to be applied, as `old_path => new_path` pairs - including
  # the members which stay where they are.
  # @return [Hash<String => String>]
  def entries
    @plans.each_with_object({}) { |plan, memo| memo[plan.old_path] = plan.new_path }
  end

  # The old and the new path of the OPF package document.
  # @return [Array<String>]
  def package_paths
    [@package_old, @package_new]
  end

  # Writes the repackaged container into the given destination.
  #
  # When `destination` is a path, the archive is first written to a temporary file next to it
  # and only renamed into place once it is complete - a conflict or an error cannot leave a
  # partially written book behind. When it is an IO, the preflight in {#initialize} has already
  # ruled out layout conflicts, and the bytes get written directly.
  #
  # @param destination[#<<, String] a File, an IO or a path to write to
  # @raise [Conflict] if the layout turns out invalid (see {#initialize})
  # @return [void]
  def write_to(destination)
    raise ArgumentError, "This repackager has already written its output" if @written
    @written = true

    if destination.is_a?(String)
      write_to_path(destination)
    else
      write_to_io(destination)
    end
    nil
  end

  private

  def write_to_path(path)
    require "tmpdir"
    dir = File.dirname(path)
    temp_path = File.join(dir, ".zipkit-repack-#{Process.pid}-#{rand(1 << 32)}.tmp")
    begin
      File.open(temp_path, "wb") { |file| write_to_io(file) }
      File.rename(temp_path, path)
    ensure
      close
      File.unlink(temp_path) if File.exist?(temp_path)
    end
  end

  def write_to_io(io)
    begin
      ZipKit::Streamer.open(io, ocf: true) do |zip|
        zip.write_mimetype_file(@media_type, modification_time: source_mtime)
        @plans.each do |plan|
          plan.role == :directory ? write_directory(zip, plan) : write_file(zip, plan)
        end
      end
    ensure
      close
    end
  end

  def read_source
    @source_entries = ZipKit::FileReader.read_zip_structure(io: @source, read_local_headers: true)

    @mimetype_entry = @source_entries.find { |e| e.filename == "mimetype" && !directory?(e) }
    if @mimetype_entry && @mimetype_entry.storage_mode != 0
      raise InvalidSource, "The \"mimetype\" entry of the source container is compressed"
    end

    @media_type ||= source_media_type || MIMETYPE

    @container_entry = @source_entries.find { |e| e.filename == "META-INF/container.xml" }
    raise InvalidSource, "The source container does not have META-INF/container.xml" unless @container_entry

    @container_xml = extract_text(@container_entry)
    @package_old = extract_package_path(@container_xml)
    raise InvalidSource, "META-INF/container.xml does not declare a package document" unless @package_old
  end

  def source_media_type
    return nil unless @mimetype_entry

    media_type = extract_text(@mimetype_entry)
    return nil unless media_type.ascii_only? && media_type.match?(/\A[[:graph:]]+\z/)
    media_type
  end

  # Creates a plan for every source entry, with the new path already applied. The `mimetype`
  # entry is handled separately, since it always has to be written first and stored.
  def build_plans
    @source_entries.each do |entry|
      next if entry.equal?(@mimetype_entry)

      old_path = utf8(entry.filename)
      new_path = utf8(mapped_path(old_path))
      role = directory?(entry) ? :directory : text_role(old_path)
      plan = EntryPlan.new(entry, old_path, new_path, role, nil)
      @plans << plan
      @plan_by_old[old_path] = plan
    end

    verify_rename_keys!

    @container_plan = @plan_by_old.fetch(@container_entry.filename)
    @container_plan.content = @container_xml

    @package_plan = @plan_by_old[@package_old]
    unless @package_plan
      raise InvalidSource, "The package document #{@package_old.inspect} declared in container.xml is not in the container"
    end

    @package_plan.role = :opf
    @package_new = @package_plan.new_path
  end

  def verify_rename_keys!
    @renames.each_key do |old_path|
      next if @plan_by_old.key?(old_path)
      next if directory_rename_key?(old_path) && @plans.any? { |plan| plan.old_path.start_with?(old_path) }

      raise UnknownPath, "Cannot move #{old_path.inspect}: it is not a member of the source container"
    end
  end

  # Archive filenames come back from the reader as binary strings; all the repackaging logic
  # works on UTF-8 member paths.
  def utf8(path)
    string = path.b.force_encoding(Encoding::UTF_8)
    raise InvalidSource, "The member path #{path.inspect} is not valid UTF-8" unless string.valid_encoding?
    string
  end

  # The new path for a member, given the approved renames. A file rename matches exactly, a
  # directory rename (its key ends with "/") applies to the whole subtree, longest prefix wins.
  def mapped_path(old_path)
    if @renames.key?(old_path)
      @renames[old_path]
    else
      matches = @renames.keys.select { |key| directory_rename_key?(key) && old_path.start_with?(key) }
      key = matches.max_by(&:length)
      return old_path unless key

      target = @renames[key]
      target = "#{target.chomp("/")}/" unless target.end_with?("/")
      target + old_path[key.length..]
    end
  end

  def directory_rename_key?(path)
    path.end_with?("/")
  end

  def directory?(entry)
    entry.filename.b.end_with?("/".b)
  end

  def text_role(path)
    case File.extname(path).downcase
    when ".xhtml", ".html", ".htm" then :xhtml
    else :binary
    end
  end

  def rewrite_links
    rewrite_container
    rewrite_package
    @plans.each do |plan|
      plan.content = rewrite_xhtml(plan) if plan.role == :xhtml
    end
  end

  # The `full-path` of the rootfile in container.xml becomes the new package location.
  def rewrite_container
    return if @package_new == @package_old

    xml = @container_plan.content
    replacements = []

    each_xml_tag(xml) do |kind, name, tag_text, offset|
      next unless kind == :start && local_name(name) == "rootfile"
      full_path_attr = scan_attributes(tag_text).find { |attr| local_name(attr.name) == "full-path" }
      next unless full_path_attr
      next unless member_path(full_path_attr.value) == @package_old

      replacements << [offset + full_path_attr.inner_start, offset + full_path_attr.inner_end,
        escape_attribute(@package_new)]
    end

    @container_plan.content = apply_replacements(xml, replacements)
  end

  # Rewrites the manifest `href`s of the package document, and marks the XHTML documents it
  # declares - so the XHTML gets rewritten even if its extension does not say it is one.
  def rewrite_package
    xml = extract_text(@package_plan.entry)
    base_dir = dirname(@package_old)
    replacements = []
    in_manifest = false

    each_xml_tag(xml) do |kind, name, tag_text, offset|
      local = local_name(name)
      if kind == :end && local == "manifest"
        in_manifest = false
        next
      end
      next unless kind == :start

      if local == "manifest"
        in_manifest = !tag_text.strip.end_with?("/>")
      elsif in_manifest && local == "item"
        attrs = scan_attributes(tag_text)
        href_attr = attrs.find { |attr| local_name(attr.name) == "href" }
        next unless href_attr

        reference = resolve_reference(href_attr.value, base_dir)
        plan = reference && reference.path && @plan_by_old[reference.path]
        next unless plan

        media_type = attrs.find { |attr| local_name(attr.name) == "media-type" }
        plan.role = :xhtml if media_type && media_type.value =~ /xhtml\+xml/i

        # If neither the document nor its target moved, leave the reference exactly as it is -
        # that keeps the original percent escapes and any redundant "./" or "../" segments.
        next unless reference_needs_rewrite?(@package_plan, plan)

        new_href = relative_reference(plan.new_path, @package_new, reference)
        replacements << [offset + href_attr.inner_start, offset + href_attr.inner_end,
          escape_attribute(new_href)]
      end
    end

    @package_plan.content = apply_replacements(xml, replacements)
  end

  def rewrite_xhtml(plan)
    xml = extract_text(plan.entry)
    old_dir = dirname(plan.old_path)
    replacements = []

    each_xml_tag(xml) do |kind, name, tag_text, offset|
      next unless kind == :start

      scan_attributes(tag_text).each do |attr|
        local = local_name(attr.name)
        next unless local == "href" || local == "src"

        reference = resolve_reference(attr.value, old_dir)
        target = reference && reference.path && @plan_by_old[reference.path]
        next unless target

        next unless reference_needs_rewrite?(plan, target)

        new_href = relative_reference(target.new_path, plan.new_path, reference)
        replacements << [offset + attr.inner_start, offset + attr.inner_end,
          escape_attribute(new_href)]
      end
    end

    apply_replacements(xml, replacements)
  end

  # Whether a reference between `from_plan` and `target_plan` has to be recomputed. When both
  # stay where they are, the old text already points at the same member.
  def reference_needs_rewrite?(from_plan, target_plan)
    from_plan.new_path != from_plan.old_path || target_plan.new_path != target_plan.old_path
  end

  # Resolves a relative reference found in a document living in `base_dir` into the member
  # path it points at. Returns nil for external references. The query and fragment are carried
  # along so that they can be put back when the reference gets rewritten.
  def resolve_reference(value, base_dir)
    return nil if value.nil?

    reference = split_reference(value)
    return nil if external_reference?(reference.path)

    decoded = decode_path(reference.path)
    resolved = if decoded.start_with?("/")
      normalize_member(decoded[1..])
    else
      normalize_member(join_path(base_dir, decoded))
    end
    Reference.new(resolved, base_dir, reference.query, reference.fragment)
  end

  def external_reference?(path)
    path.empty? || path.match?(/\A\p{Alpha}[\p{Alnum}+\-.]*:/)
  end

  def split_reference(value)
    value = value.to_s
    fragment = nil
    if (hash_at = value.index("#"))
      fragment = value[(hash_at + 1)..]
      value = value[0...hash_at]
    end
    query = nil
    if (question_at = value.index("?"))
      query = value[(question_at + 1)..]
      value = value[0...question_at]
    end
    Reference.new(value, nil, query, fragment)
  end

  # Builds the reference which points at `target_path` from the document at `from_path`.
  def relative_reference(target_path, from_path, reference)
    relative_path = relativize(target_path, dirname(from_path))
    encoded = encode_path(relative_path)
    encoded = "./#{encoded}" if encoded.empty?
    encoded = "#{encoded}?#{reference.query}" if reference.query
    encoded = "#{encoded}##{reference.fragment}" if reference.fragment
    encoded
  end

  def relativize(target_path, from_dir)
    return target_path if from_dir.empty?

    target_segments = target_path.chomp("/").split("/")
    from_segments = from_dir.split("/")
    common = 0
    while common < target_segments.length && common < from_segments.length &&
        target_segments[common] == from_segments[common]
      common += 1
    end

    up = [".."] * (from_segments.length - common)
    down = target_segments[common..] || []
    relative = (up + down).join("/")
    relative.empty? ? File.basename(target_path) : relative
  end

  def join_path(base_dir, path)
    base_dir.empty? ? path : "#{base_dir}/#{path}"
  end

  def dirname(path)
    segments = path.chomp("/").split("/")
    segments.length > 1 ? segments[0...-1].join("/") : ""
  end

  # A member path referenced by a package document or the container, normalized and decoded.
  def member_path(value)
    decoded = decode_path(value)
    normalize_member(decoded.start_with?("/") ? decoded[1..] : decoded)
  end

  # Normalizes "." and ".." segments of an already decoded member path.
  def normalize_member(path)
    segments = []
    path.split("/", -1).each do |segment|
      if segment.empty? || segment == "."
        next
      elsif segment == ".."
        segments.pop
      else
        segments << segment
      end
    end
    segments.join("/")
  end

  def decode_path(path)
    decoded = path.b.gsub(/%([0-9A-Fa-f]{2})/) { Regexp.last_match(1).hex.chr }
    decoded = decoded.force_encoding(Encoding::UTF_8)
    raise InvalidSource, "The reference #{path.inspect} does not decode to valid UTF-8" unless decoded.valid_encoding?
    decoded
  end

  # Bytes which do not need escaping in a URI path segment, from RFC 3986.
  URI_SAFE_BYTES = begin
    safe = "ABCDEFGHIJKLMNOPQRSTUVWXYZabcdefghijklmnopqrstuvwxyz0123456789-._~!$&'()*+,;=:@"
    safe.bytes.freeze
  end
  private_constant :URI_SAFE_BYTES

  # Percent-encodes a path for use in a relative reference. The "/" separators are kept as-is.
  def encode_path(path)
    path.split("/", -1).map { |segment| encode_path_segment(segment) }.join("/")
  end

  def encode_path_segment(segment)
    out = +""
    segment.each_char do |char|
      bytes = char.bytes
      if bytes.length == 1 && URI_SAFE_BYTES.include?(bytes[0])
        out << char
      else
        bytes.each { |byte| out << format("%%%02X", byte) }
      end
    end
    out
  end

  def escape_attribute(value)
    value.gsub("&", "&amp;").gsub("<", "&lt;").gsub(">", "&gt;").gsub("\"", "&quot;")
  end

  def local_name(name)
    name ? name.split(":").last : name
  end

  # Applies byte-offset replacements to a UTF-8 XML document, without re-encoding it.
  def apply_replacements(xml, replacements)
    return xml if replacements.empty?

    binary = xml.b
    output = +"".b
    cursor = 0
    replacements.sort_by { |start, _finish, _value| start }.each do |start, finish, value|
      output << binary.byteslice(cursor...start)
      output << value.b
      cursor = finish
    end
    output << binary.byteslice(cursor..)
    output.force_encoding(Encoding::UTF_8)
  end

  # Yields every start and end tag found in the XML document as
  # `[kind, name, tag_text, offset]`. `offset` is the byte offset of the opening "<" in `xml`.
  # Comments, CDATA sections, processing instructions and declarations are skipped.
  def each_xml_tag(xml)
    scanner = StringScanner.new(xml)
    while scanner.scan_until(/</)
      tag_offset = scanner.pos - 1

      if scanner.match?(/!--/)
        scanner.scan(/--/)
        scanner.scan_until(/-->/) || break
        next
      elsif scanner.match?(/\[\s*CDATA\[/)
        scanner.scan(/\[\s*CDATA\[/)
        scanner.scan_until(/\]\]>/) || break
        next
      elsif scanner.match?(/\?/)
        scanner.scan(/\?/)
        scanner.scan_until(/[?]>/) || break
        next
      elsif scanner.match?(/!/)
        read_declaration(scanner)
        next
      elsif scanner.match?(/\//)
        scanner.scan(/\//)
        name = scanner.scan(/[^\s>]+/)
        scanner.scan_until(/>/) || break
        yield(:end, name, "", tag_offset)
        next
      end

      tag_text = read_start_tag(scanner)
      yield(:start, tag_text[/<([^\s\/>]+)/, 1], tag_text, tag_offset)
    end
  end

  def read_declaration(scanner)
    scanner.scan(/!/)
    depth = 0
    quote = nil
    until scanner.eos?
      char = scanner.getch
      if quote
        quote = nil if char == quote
      elsif char == "\"" || char == "'"
        quote = char
      elsif char == "["
        depth += 1
      elsif char == "]"
        depth -= 1 if depth > 0
      elsif char == ">" && depth.zero?
        break
      end
    end
  end

  def read_start_tag(scanner)
    # The "<" has already been consumed by the scan loop, so it is not part of `scanner`.
    body = +"<"
    quote = nil
    until scanner.eos?
      char = scanner.getch
      body << char
      if quote
        quote = nil if char == quote
      elsif char == "\"" || char == "'"
        quote = char
      elsif char == ">"
        break
      end
    end
    body
  end

  # Parses the attributes of a start tag. The offsets are byte offsets inside the given `tag_text`.
  def scan_attributes(tag_text)
    scanner = StringScanner.new(tag_text)
    attributes = []
    scanner.scan(/<\s*/)
    scanner.scan(/[^\s\/>]*/)

    loop do
      scanner.scan(/\s+/)
      break if scanner.eos? || scanner.match?(/\/?>/)

      name = scanner.scan(/[^\s=\/>]+/)
      break unless name

      scanner.scan(/\s*/)
      unless scanner.scan(/=/)
        attributes << TagAttribute.new(name, nil, nil, nil, nil)
        next
      end
      scanner.scan(/\s*/)

      quote = scanner.scan(/["']/)
      if quote
        value_start = scanner.pos
        body = scanner.scan_until(/#{Regexp.escape(quote)}/)
        if body.nil?
          value_end = tag_text.bytesize
          scanner.terminate
        else
          value_end = scanner.pos - 1
        end
        attributes << TagAttribute.new(name, tag_text.byteslice(value_start...value_end),
          value_start, value_end, quote)
      else
        value_start = scanner.pos
        scanner.scan(/[^\s>]*/)
        value_end = scanner.pos
        attributes << TagAttribute.new(name, tag_text.byteslice(value_start...value_end),
          value_start, value_end, nil)
      end
    end

    attributes
  end

  # The `full-path` of the EPUB rootfile in container.xml.
  def extract_package_path(xml)
    each_xml_tag(xml) do |kind, name, tag_text, _offset|
      next unless kind == :start && local_name(name) == "rootfile"
      full_path = scan_attributes(tag_text).find { |attr| local_name(attr.name) == "full-path" }
      return member_path(full_path.value) if full_path && full_path.value
    end
    nil
  end

  def extract_text(entry)
    text = +"".b
    reader = entry.extractor_from(@source)
    until reader.eof?
      chunk = reader.extract(65_536)
      break if chunk.nil?
      text << chunk
    end
    text.force_encoding(Encoding::UTF_8)
    raise InvalidSource, "The XML in #{utf8(entry.filename).inspect} is not valid UTF-8" unless text.valid_encoding?
    text
  end

  # Checks the complete output layout before anything gets written. Every collision OCF
  # forbids raises {Conflict}, and `Conflict#paths` names the approved paths which collide.
  def preflight!
    file_paths = @plans.reject { |plan| plan.role == :directory }.map(&:new_path)
    directory_paths = @plans.select { |plan| plan.role == :directory }.map { |plan| plan.new_path.chomp("/") }

    verify_paths_are_ocf(file_paths + directory_paths)
    verify_no_duplicate_members(file_paths)
    verify_no_file_directory_clashes(file_paths, directory_paths)
    verify_no_case_or_normalization_clashes(file_paths + directory_paths)

    # OCF puts the container manifest at this exact location; moving it would produce something
    # which no longer is an EPUB container.
    unless @container_plan.new_path == "META-INF/container.xml"
      raise Conflict.new(
        "The container manifest has to stay at \"META-INF/container.xml\", but the approved layout moves it to " \
          "#{@container_plan.new_path.inspect}",
        paths: [@container_plan.old_path, @container_plan.new_path]
      )
    end

    if file_paths.any? { |path| path == "mimetype" }
      raise Conflict.new("The approved layout would rename a member to \"mimetype\", which is reserved for the container media type",
        paths: @plans.select { |plan| plan.new_path == "mimetype" }.map(&:old_path))
    end
  end

  def verify_paths_are_ocf(paths)
    paths.each do |path|
      unless path.dup.force_encoding(Encoding::UTF_8).valid_encoding?
        raise Conflict.new("The approved path #{path.inspect} is not valid UTF-8", paths: [path])
      end

      path.split("/").each do |segment|
        problem = ZipKit::Streamer.ocf_filename_segment_problem(segment)
        next unless problem
        raise Conflict.new("The approved path #{path.inspect} is not allowed in an OCF container: it #{problem}",
          paths: [path])
      end
    end
  end

  def verify_no_duplicate_members(file_paths)
    by_path = @plans.each_with_object({}) do |plan, memo|
      next if plan.role == :directory
      (memo[plan.new_path] ||= []) << plan.old_path
    end
    by_path.each do |new_path, old_paths|
      next unless old_paths.length > 1
      raise Conflict.new(
        "Two members would both be written as #{new_path.inspect}, so one would overwrite the other: " \
          "#{old_paths.join(", ")}",
        paths: old_paths
      )
    end
  end

  def verify_no_file_directory_clashes(file_paths, directory_paths)
    overlapping = file_paths & directory_paths
    return if overlapping.empty?

    path = overlapping.first
    raise Conflict.new("The approved path #{path.inspect} would have to be both a file and a directory", paths: [path])
  end

  # OCF forbids two paths in the same container which only differ by case or Unicode
  # normalization. This walk checks every directory and file prefix. When prefixes clash,
  # `paths` names the member which brought the new prefix in first, and the member it clashes
  # with - preferring the member which was approved to move, so the report points at the
  # offending rename.
  def verify_no_case_or_normalization_clashes(paths)
    registry = {}
    paths.each do |path|
      segments = path.split("/")
      segments.each_index do |i|
        prefix = segments[0..i].join("/")
        key = prefix.unicode_normalize(:nfc).downcase(:fold)
        if registry.key?(key) && registry[key][0] != prefix
          other_prefix, other_path = registry[key]
          raise Conflict.new(
            "The approved layout has two prefixes which only differ by case or Unicode normalization: " \
              "#{prefix.inspect} and #{other_prefix.inspect}. An OCF container cannot contain both, " \
              "so #{path.inspect} and #{other_path.inspect} cannot be in the same book.",
            paths: prefer_moved_paths(path, other_path)
          )
        end
        registry[key] ||= [prefix, path]
      end
    end
  end

  def prefer_moved_paths(first_path, second_path)
    return [first_path, second_path] unless first_path.is_a?(String) && second_path.is_a?(String)

    first_moved = @plan_by_old[first_path]&.new_path != first_path
    second_moved = @plan_by_old[second_path]&.new_path != second_path
    return [first_path, second_path] if first_moved && !second_moved
    return [second_path, first_path] if second_moved && !first_moved
    [first_path, second_path]
  end

  def write_directory(zip, plan)
    zip.add_empty_directory(dirname: plan.new_path.chomp("/"),
      modification_time: modification_time(plan.entry),
      unix_permissions: permissions_for(plan.entry))
  end

  def write_file(zip, plan)
    plan.content ? write_rewritten_file(zip, plan) : write_source_file(zip, plan)
  end

  def write_rewritten_file(zip, plan)
    bytes = plan.content.b
    mtime = modification_time(plan.entry)
    crc32 = Zlib.crc32(bytes)

    if plan.entry.storage_mode == 8
      compressed = deflate(bytes)
      zip.add_deflated_entry(filename: plan.new_path, modification_time: mtime,
        compressed_size: compressed.bytesize, uncompressed_size: bytes.bytesize,
        crc32: crc32, unix_permissions: permissions_for(plan.entry))
      zip << compressed
    elsif plan.entry.storage_mode == 0
      zip.add_stored_entry(filename: plan.new_path, modification_time: mtime,
        size: bytes.bytesize, crc32: crc32, unix_permissions: permissions_for(plan.entry))
      zip << bytes
    else
      raise InvalidSource, "The entry #{plan.old_path.inspect} uses the unsupported storage mode #{plan.entry.storage_mode}"
    end
  end

  # Copies the stored or deflated bytes of the source entry verbatim, changing only the name
  # and the metadata which the writer reconstructs.
  def write_source_file(zip, plan)
    entry = plan.entry
    mtime = modification_time(entry)

    if entry.storage_mode == 8
      zip.add_deflated_entry(filename: plan.new_path, modification_time: mtime,
        compressed_size: entry.compressed_size, uncompressed_size: entry.uncompressed_size,
        crc32: entry.crc32, unix_permissions: permissions_for(entry))
    elsif entry.storage_mode == 0
      zip.add_stored_entry(filename: plan.new_path, modification_time: mtime,
        size: entry.uncompressed_size, crc32: entry.crc32, unix_permissions: permissions_for(entry))
    else
      raise InvalidSource, "The entry #{plan.old_path.inspect} uses the unsupported storage mode #{entry.storage_mode}"
    end

    copy_compressed_data(@source, zip, entry)
  end

  def copy_compressed_data(io, zip, entry)
    remaining = entry.compressed_size
    io.seek(entry.compressed_data_offset, IO::SEEK_SET)
    while remaining > 0
      chunk = io.read([remaining, 65_536].min)
      if chunk.nil?
        raise InvalidSource, "The source container ended before #{utf8(entry.filename).inspect} could be read"
      end
      zip << chunk
      remaining -= chunk.bytesize
    end
  end

  def deflate(bytes)
    deflater = Zlib::Deflate.new(Zlib::DEFAULT_COMPRESSION, -Zlib::MAX_WBITS)
    compressed = deflater.deflate(bytes, Zlib::FINISH)
    deflater.close
    compressed
  end

  # UNIX permission bits, or nil when the source did not record any
  def permissions_for(entry)
    permissions = entry.respond_to?(:unix_permissions) ? entry.unix_permissions : nil
    permissions.nil? || permissions == 0 ? nil : permissions
  end

  def source_mtime
    @mimetype_entry ? modification_time(@mimetype_entry) : Time.now.utc
  end

  def modification_time(entry)
    dos_date_to_time(entry.dos_date, entry.dos_time)
  end

  def dos_date_to_time(dos_date, dos_time)
    year = 1980 + ((dos_date >> 9) & 0x7F)
    month = (dos_date >> 5) & 0x0F
    day = dos_date & 0x1F
    hour = (dos_time >> 11) & 0x1F
    minute = (dos_time >> 5) & 0x3F
    second = (dos_time & 0x1F) * 2
    Time.local(year, month, day, hour, minute, second)
  rescue ArgumentError
    Time.now.utc
  end
end
