# frozen_string_literal: true

require "test/unit"
require "config_reviewer"

class TestConfigReviewer < Test::Unit::TestCase
  include ConfigReviewer

  SAMPLE = File.read(File.expand_path("../sample/config.yml", __dir__))
  SAMPLE_DIR = File.expand_path("../sample", __dir__)

  def resolvers(yaml)
    { default: Resolver.new(yaml), strict: Resolver.new(yaml, strict_integer: true) }
  end

  def signoff_path(name)
    File.join(SAMPLE_DIR, name)
  end

  def test_resolver_matches_safe_load_both_modes
    resolvers(SAMPLE).each do |mode, res|
      real = Psych.safe_load(SAMPLE, aliases: true, strict_integer: mode == :strict)
      assert_equal real, res.effective_document, "#{mode} 口与 safe_load 不一致"
    end
  end

  def test_local_and_merge_provenance
    scope = Resolver.new(SAMPLE).scopes["consumer_one"]
    timeout = scope.entries["timeout"]
    assert_equal 30, timeout.value
    assert_predicate timeout.winner, :merge?
    assert_equal 18, timeout.winner.via.merge_line
    assert_equal "base", timeout.winner.via.anchor
    assert_equal 6, timeout.winner.via.anchor_line
    assert_equal 8, timeout.winner.origin.line # 多层锚中采用的原声明
    assert_equal 1, timeout.shadowed.size
    assert_equal "derived", timeout.shadowed.first.via.anchor
    assert_equal 14, timeout.shadowed.first.origin.line
  end

  def test_multi_layer_anchor_origin_chain
    scope = Resolver.new(SAMPLE).scopes["consumer_two"]
    retries = scope.entries["retries"]
    # consumer_two ← *derived ← *base ← line 7 本地声明
    assert_equal "derived", retries.winner.via.anchor
    origin = retries.winner.origin
    assert_predicate origin, :merge?
    assert_equal 13, origin.via.merge_line
    assert_equal "base", origin.via.anchor
    assert_equal 7, origin.origin.line
    assert_predicate origin.origin, :local?
  end

  def test_shadowed_keys_carry_source_lines
    entry = Resolver.new(SAMPLE).scopes["consumer_one"].entries[1000]
    assert_equal "grouped-literal", entry.value
    assert_equal 21, entry.winner.line
    assert_equal "1,000", entry.winner.literal
    assert_equal 1, entry.shadowed.size
    assert_equal 20, entry.shadowed.first.line
    assert_equal "1000", entry.shadowed.first.literal
  end

  def test_thousand_keys_diverge_between_modes
    r = resolvers(SAMPLE)
    default_scope = r[:default].scopes["consumer_one"]
    strict_scope = r[:strict].scopes["consumer_one"]
    assert_equal "grouped-literal", default_scope.entries[1000].value
    assert_nil default_scope.entries["1,000"]
    assert_equal "bare-literal", strict_scope.entries[1000].value
    assert_equal "grouped-literal", strict_scope.entries["1,000"].value

    report = Reporter.divergence_report(r[:default], r[:strict])
    assert_include report, "`1000`(line 20)"
    assert_include report, "`1,000`(line 21)"
    assert_include report, "同键 1000"
    assert_include report, "各自独立"
  end

  def test_str_tagged_double_less_is_not_a_merge_key
    yaml = <<~YML
      base: &b
        a: 1
      c:
        <<: *b
        !!str <<: literal
    YML
    scope = Resolver.new(yaml).scopes["c"]
    assert_equal 1, scope.entries["a"].value          # 真合并键生效
    assert_equal "literal", scope.entries["<<"].value # !!str "<<" 是普通字符串键
    assert_predicate scope.entries["<<"].winner, :local?
    assert_equal({ "a" => 1, "<<" => "literal" }, Psych.safe_load(yaml, aliases: true)["c"])

    report = Reporter.source_report(Resolver.new(yaml))
    assert_include report, "语法辨析"
    assert_include report, "显示相同,语法不同义"
  end

  def test_quoted_double_less_still_merges_like_psych
    yaml = <<~YML
      c:
        '<<': {a: 1}
        a: 9
    YML
    assert_equal({ "a" => 9 }, Resolver.new(yaml).effective_document["c"])
    assert_equal({ "a" => 9 }, Psych.safe_load(yaml, aliases: true)["c"])
  end

  def test_psych_merge_overwrites_earlier_local_key_quirk
    yaml = <<~YML
      base: &b
        t: 1
        u: 2
      c:
        t: 5
        <<: *b
    YML
    # 与 Psych 实际行为一致:合并键在本地键之后时会覆盖它
    assert_equal({ "t" => 1, "u" => 2 }, Resolver.new(yaml).effective_document["c"])
    assert_equal({ "t" => 1, "u" => 2 }, Psych.safe_load(yaml, aliases: true)["c"])
  end

  def test_cycle_detection
    yaml = "a: &x\n  b: *x\n"
    assert_raise(CycleError) { Resolver.new(yaml).effective_document }
  end

  def test_signoff_timeout_jointly_satisfiable
    report = Verifier.new(SAMPLE, signoff_path("signoff_timeout.yml")).run
    assert_true report.joint
    assert_true report.comments_preserved
    assert_equal [true, true], [report.parity[:default], report.parity[:strict]]
    assert_include report.corrected_yaml, "  timeout: 45\n"
    # 原锚、注释与邻接消费范围保留
    assert_include report.corrected_yaml, "base_table: &base"
    assert_include report.corrected_yaml, "# 消费映射二:合并顺序相反(derived 优先)"
    assert_include report.corrected_yaml, "<<: [*derived, *base]"
    # 出件用真实 Psych 两口对拍
    corrected = report.corrected_yaml
    assert_equal 45, Psych.safe_load(corrected, aliases: true)["consumer_one"]["timeout"]
    assert_equal 45, Psych.safe_load(corrected, aliases: true, strict_integer: true)["consumer_one"]["timeout"]
    assert_equal 60, Psych.safe_load(corrected, aliases: true)["consumer_two"]["timeout"]
    assert_equal 30, Psych.safe_load(corrected, aliases: true)["base_table"]["timeout"]
  end

  def test_signoff_thousand_not_jointly_satisfiable
    report = Verifier.new(SAMPLE, signoff_path("signoff_thousand.yml")).run
    assert_false report.joint
    assert_true report.modes[:strict].ok?
    assert_false report.modes[:default].ok?
    expect_default = report.modes[:default].expect_results.first
    assert_equal 1000, expect_default[:key]
    assert_equal "grouped-literal", expect_default[:got]

    assert_equal 1, report.conflicts.size
    conflict = report.conflicts.first
    assert_equal :default, conflict[:mode]
    assert_equal 21, conflict[:chain].winner.line # 遮蔽链:line 21 `1,000` 遮蔽 line 20 `1000`
    assert_equal 20, conflict[:chain].shadowed.first.line
    # 强行在默认口达成会额外改变 strict_integer 口的未签键 "1,000"
    assert_equal 1, conflict[:hypo_other_unsigned].size
    unsigned = conflict[:hypo_other_unsigned].first
    assert_equal "1,000", unsigned[:key]
    assert_equal "grouped-literal", unsigned[:old]
    assert_equal 999, unsigned[:new]

    text = Reporter.verify_report(report)
    assert_include text, "不可联合满足"
    assert_include text, "遮蔽链"
    assert_include text, "line 21 `1,000` ⊃ 被遮蔽 line 20 `1000`"
  end

  def test_signoff_alias_rewrite
    report = Verifier.new(SAMPLE, signoff_path("signoff_alias.yml")).run
    assert_true report.joint
    assert_include report.corrected_yaml, "<<: [*base, *base]"
    # 原锚与邻接消费范围保留
    assert_include report.corrected_yaml, "derived_table: &derived"
    assert_include report.corrected_yaml, "<<: [*base, *derived]"
    assert_equal 30, Psych.safe_load(report.corrected_yaml, aliases: true)["consumer_two"]["timeout"]
    assert_equal 60, Psych.safe_load(report.corrected_yaml, aliases: true)["derived_table"]["timeout"]
  end

  def test_scope_violation_rejected
    yaml = <<~YML
      signoff: 越权测试
      target: nowhere
      changes:
        - op: set
          key: "a"
          value: 1
    YML
    path = File.join(SAMPLE_DIR, "..", "tmp_signoff.yml")
    File.write(path, yaml)
    assert_raise(ScopeError) { Verifier.new(SAMPLE, path).run }
  ensure
    File.delete(path) if path && File.exist?(path)
  end

  def test_artifact_matches_real_psych_both_modes
    report = Verifier.new(SAMPLE, signoff_path("signoff_timeout.yml")).run
    resolvers(report.corrected_yaml).each do |mode, res|
      real = Psych.safe_load(report.corrected_yaml, aliases: true, strict_integer: mode == :strict)
      assert_equal real, res.effective_document, "出件在 #{mode} 口与 safe_load 不一致"
    end
  end
end
