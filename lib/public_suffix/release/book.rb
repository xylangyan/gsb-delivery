# frozen_string_literal: true

require "fileutils"

module PublicSuffix
  module Release

    # Renders the minimum-cost selection as ONE real PSL-format file that both
    # gateway reading mouths can reopen: the public mouth stops at the private
    # section marker, the private mouth reads both sections.
    class BookWriter

      ICANN_BEGIN = "// ===BEGIN ICANN DOMAINS==="
      ICANN_END   = "// ===END ICANN DOMAINS==="
      PRIVATE_BEGIN = "// ===BEGIN PRIVATE DOMAINS==="
      PRIVATE_END   = "// ===END PRIVATE DOMAINS==="

      def self.render(selected_rules, generated_at: Time.now.utc)
        public_rules = selected_rules.select(&:public?).sort_by { |spec| [spec.key, spec.id] }
        private_rules = selected_rules.select(&:private?).sort_by { |spec| [spec.key, spec.id] }

        lines = []
        lines << "// Public Suffix Rulebook - released by PublicSuffix::Release"
        lines << "// Generated at #{generated_at.iso8601} by the minimum-cost joint planner."
        lines << "// Approved rules only. ICANN section feeds the public gateway;"
        lines << "// the PRIVATE DOMAINS section additionally feeds the internal-hosting gateway."
        lines << ICANN_BEGIN
        public_rules.each { |spec| lines << spec.rule_text }
        lines << ICANN_END
        lines << ""
        lines << PRIVATE_BEGIN
        private_rules.each { |spec| lines << spec.rule_text }
        lines << PRIVATE_END
        lines << ""

        lines.join("\n")
      end

      def self.write(path, selected_rules, **options)
        path = File.expand_path(path)
        FileUtils.mkdir_p(File.dirname(path))
        content = render(selected_rules, **options)
        File.write(path, content, encoding: Encoding::UTF_8)
        path
      end

      # Detects same index-key collisions that the gem's hash-backed reader
      # would resolve by last-write-wins. Such pairs cannot both be read as
      # distinct rules from one file and must be reported as release conflicts.
      def self.collisions(selected_rules)
        selected_rules.group_by { |spec| [spec.section, spec.key] }.select { |_key, specs| specs.size > 1 }
      end

    end

    # In-memory finished rulebook: owns the selected rules, renders the single
    # file and reopens it through both actual reading mouths.
    class Rulebook

      attr_reader :selected, :path, :content

      def initialize(selected, content: nil, path: nil)
        @selected = selected
        @content = content
        @path = path
      end

      def self.from_plan(plan)
        new(plan.selected)
      end

      def write(path, **options)
        @path = BookWriter.write(path, @selected, **options)
        @content = File.read(@path, encoding: Encoding::UTF_8)
        @path
      end

      def render(**options)
        @content ||= BookWriter.render(@selected, **options)
      end

      def readers
        source = @path || render
        if @path
          Classifier.both_from_file(@path)
        else
          {
            PUBLIC  => Classifier.from_content(source, caliber: PUBLIC),
            PRIVATE => Classifier.from_content(source, caliber: PRIVATE)
          }
        end
      end

      def receipts(hosts, calibers: [PUBLIC, PRIVATE])
        mouths = readers
        calibers.flat_map do |caliber|
          mouth = mouths[Release.normalize_caliber(caliber)]
          hosts.map { |host| mouth.classify(host) }
        end
      end

      def reconcile(rows)
        Reconciler.new(book: self, signoff_rows: rows).run
      end

      def collisions
        BookWriter.collisions(@selected)
      end

    end

  end
end
