# frozen_string_literal: true

require "test_helper"
require "tmpdir"

class ReleaseReaderTest < Minitest::Test

  BOOK_CONTENT = <<~TXT
    // test book
    // ===BEGIN ICANN DOMAINS===
    com
    co.uk
    *.ck
    !www.ck
    region.example
    *.app.region.example
    // ===END ICANN DOMAINS===

    // ===BEGIN PRIVATE DOMAINS===
    *.blogspot.com
    // ===END PRIVATE DOMAINS===
  TXT

  def setup
    @public = PublicSuffix::Release::Classifier.from_content(BOOK_CONTENT, caliber: :public)
    @private = PublicSuffix::Release::Classifier.from_content(BOOK_CONTENT, caliber: :private)
  end

  def test_normal_rule_receipt
    receipt = @public.classify("example.com")
    assert_equal "com", receipt.suffix
    assert_equal "example.com", receipt.domain
    assert receipt.registrable?
    assert_equal "com", receipt.rule_text
    assert_equal "normal", receipt.rule_kind
  end

  def test_two_level_normal_rule
    receipt = @public.classify("verybritish.co.uk")
    assert_equal "co.uk", receipt.suffix
    assert_equal "verybritish.co.uk", receipt.domain
    assert receipt.registrable?
  end

  def test_wildcard_boundary_is_rejection_but_keeps_suffix
    receipt = @public.classify("test.ck")
    assert_equal "test.ck", receipt.suffix
    assert_nil receipt.domain
    refute receipt.registrable?
    assert_equal "not_registrable", receipt.status
    assert_equal "*.ck", receipt.rule_text
  end

  def test_wildcard_deep_host
    receipt = @public.classify("b.test.ck")
    assert_equal "test.ck", receipt.suffix
    assert_equal "b.test.ck", receipt.domain
    assert receipt.registrable?
  end

  def test_exception_restores_registrable_host
    receipt = @public.classify("www.ck")
    assert_equal "ck", receipt.suffix
    assert_equal "www.ck", receipt.domain
    assert receipt.registrable?
    assert_equal "!www.ck", receipt.rule_text
    assert_equal "exception", receipt.rule_kind
  end

  def test_invalid_input_returns_rejection_receipt
    receipt = @public.classify(".com")
    refute receipt.registrable?
    assert_equal "invalid", receipt.status
    assert_nil receipt.suffix
  end

  def test_same_file_two_calibers_differ_on_private_rules
    public_receipt = @public.classify("sub.blogspot.com")
    private_receipt = @private.classify("sub.blogspot.com")

    # Public mouth reads the ICANN `com` rule (private section is skipped):
    # suffix is `com` and the registrable domain is `blogspot.com`.
    assert_equal "com", public_receipt.suffix
    assert_equal "blogspot.com", public_receipt.domain
    assert public_receipt.registrable?
    assert_equal "com", public_receipt.rule_text

    # Private mouth reads the hosting wildcard: the one-label boundary name is
    # itself a public suffix and therefore a rejected registrable input.
    assert_equal "sub.blogspot.com", private_receipt.suffix
    assert_nil private_receipt.domain
    refute private_receipt.registrable?
    assert_equal "*.blogspot.com", private_receipt.rule_text

    deep = @private.classify("www.sub.blogspot.com")
    assert_equal "sub.blogspot.com", deep.suffix
    assert_equal "www.sub.blogspot.com", deep.domain
    assert deep.registrable?
  end

  def test_both_readers_reopen_the_same_file
    Dir.mktmpdir do |dir|
      path = File.join(dir, "rulebook.txt")
      File.write(path, BOOK_CONTENT)
      readers = PublicSuffix::Release::Classifier.both_from_file(path)
      assert_equal :public, readers[:public].caliber
      assert_equal :private, readers[:private].caliber
      assert_equal "ck", readers[:public].classify("www.ck").suffix
      assert_equal "sub.blogspot.com", readers[:private].classify("sub.blogspot.com").suffix
    end
  end

  def test_precedence_ranks_deeper_wildcard_above_shorter_normal
    specs = [
      PublicSuffix::Release::RuleSpec.new(id: "w1", pattern: "region.example"),
      PublicSuffix::Release::RuleSpec.new(id: "w2", pattern: "*.app.region.example")
    ]
    index = PublicSuffix::Release::RuleIndex.new(specs)
    matches = index.matches("app.region.example")
    winner = PublicSuffix::Release::Precedence.winner(matches)
    assert_equal "w2", winner.id
  end

  def test_planner_model_matches_gem_on_real_psl_corpus
    content = File.read(PublicSuffix::List::DEFAULT_LIST_PATH, encoding: Encoding::UTF_8)
    gem_list = PublicSuffix::List.parse(content, private_domains: true)

    section = PublicSuffix::Release::PUBLIC
    specs = []
    content.each_line do |raw|
      line = raw.strip
      if line.include?(PublicSuffix::Release::BookWriter::PRIVATE_BEGIN)
        section = PublicSuffix::Release::PRIVATE
        next
      end
      next if line.empty? || line.start_with?("//")
      specs << PublicSuffix::Release::RuleSpec.new(pattern: line, section: section)
    end

    index = PublicSuffix::Release::RuleIndex.new(specs)
    hosts = ["com", "example.com", "test.ck", "www.ck", "c.mm", "b.c.mm",
             "parliament.uk", "blogspot.com", "subdomain.blogspot.com",
             "city.kobe.jp", "www.city.kobe.jp", "ide.kyoto.jp"]

    hosts.each do |host|
      what = PublicSuffix.normalize(host)
      gem_rule = gem_list.find(what)
      gem_result = PublicSuffix::Release::ReceiptCalculator.compute(what, gem_rule)

      winner = PublicSuffix::Release::Precedence.winner(index.matches(what))
      plan_result = winner ? PublicSuffix::Release::ReceiptCalculator.for_spec(what, winner) \
                           : PublicSuffix::Release::ReceiptCalculator.default_result(what)

      assert_equal gem_result[:suffix], plan_result[:suffix], "suffix mismatch for #{host}"
      assert_equal gem_result[:registrable], plan_result[:registrable], "registrable mismatch for #{host}"
      if gem_result[:domain].nil?
        assert_nil plan_result[:domain], "domain mismatch for #{host}"
      else
        assert_equal gem_result[:domain], plan_result[:domain], "domain mismatch for #{host}"
      end
    end
  end

end
