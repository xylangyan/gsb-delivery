require 'json'
require 'oai/catalog'
require 'test/unit'

class CatalogTestCase < Test::Unit::TestCase
  FIXTURES = File.expand_path('fixtures', __dir__)

  def archive
    @archive ||= JSON.parse(File.read(File.join(FIXTURES, 'archive.json')))
  end

  def ledger(exclude: [], attestations: true)
    ledger = OAI::Catalog::Ledger.new
    archive['pages'].each do |manifest|
      next if exclude.include?(manifest['id'])
      ledger.ingest_page(manifest, base_dir: FIXTURES)
    end
    archive['attestations'].each { |m| ledger.ingest_attestation(m) } if attestations
    ledger
  end

  def find_entry(ledger, identifier, format: 'oai_dc')
    ledger.entries.find do |entry|
      entry.identifier == identifier && entry.metadata_prefix == format
    end
  end

  def find_conflict(ledger, identifier)
    ledger.conflicts.find { |conflict| conflict.identifier == identifier }
  end

  def coverage(ledger, library, set, format, generation = nil, scope = nil)
    ledger.coverage.find do |fact|
      fact.library == library && fact.set_spec == set &&
        fact.metadata_prefix == format &&
        (generation.nil? || fact.generation == generation) &&
        (scope.nil? || fact.scope == scope)
    end
  end
end

class ChainCoverageTest < CatalogTestCase
  def test_branch_without_resumption_token_is_a_complete_chain
    fact = coverage(ledger, 'lib-a', 'alpha', 'oai_dc', 1, :full)
    assert_not_nil fact
    assert_true fact.complete?
    assert_equal 1, fact.chains.size
    assert_equal 'a-alpha-g1-first.xml', fact.chains.first.first.path
  end

  def test_branch_two_uses_real_tokens_to_the_terminal_page
    fact = coverage(ledger, 'lib-b', 'alpha', 'oai_dc', 1, :full)
    assert_true fact.complete?
    assert_equal 2, fact.chains.size
    fact.chains.each do |chain|
      assert_equal 3, chain.size
      assert_equal '2', chain[0].next_token
      assert_equal '2', chain[1].request_token
      assert_nil chain.last.next_token
    end
  end

  def test_same_token_number_in_two_libraries_is_scoped_separately
    beta = coverage(ledger, 'lib-a', 'beta', 'oai_dc', 1, :full)
    bravo = coverage(ledger, 'lib-b', 'alpha', 'oai_dc', 1, :full)
    assert_true beta.complete?
    assert_equal '2', beta.chains.first[0].next_token
    bravo.chains.each { |chain| assert_equal '2', chain[0].next_token }
    # A lib-a/beta page must never satisfy lib-b/alpha's token.
    refute_equal beta.chains.first[1].page_id, bravo.chains.first[1].page_id
  end

  def test_missing_continuation_is_not_complete_coverage
    fact = coverage(ledger, 'lib-a', 'gamma', 'oai_dc', 1, :full)
    assert_not_nil fact
    assert_false fact.complete?
    assert_equal 'gamma:2', fact.dangling.first[:missing_token]
  end

  def test_partial_increment_never_proves_coverage
    fact = coverage(ledger, 'lib-a', 'alpha', 'oai_dc', 3, :partial)
    assert_false fact.proves_absence?
    assert_true fact.complete?
  end

  def test_replaying_the_whole_archive_is_idempotent
    first = ledger
    baseline = first.report
    second = OAI::Catalog::Ledger.new
    archive['pages'].each do |manifest|
      second.ingest_page(manifest, base_dir: FIXTURES)
      second.ingest_page(manifest, base_dir: FIXTURES)
    end
    archive['attestations'].each do |manifest|
      second.ingest_attestation(manifest)
      second.ingest_attestation(manifest)
    end
    assert_equal baseline, second.report
    assert_equal ledger.entries.size, second.entries.size
  end
end

class RemovalAndConflictTest < CatalogTestCase
  def test_absence_is_proven_when_every_complete_chain_omits_the_member
    entry = find_entry(ledger, 'oai:lib-b:alpha:107')
    assert_equal :deleted, entry.status
    assert_match(/terminal page/, entry.note)
  end

  def test_member_in_one_chain_but_not_the_other_stays_pending
    without_attestation = ledger(attestations: false)
    conflict = find_conflict(without_attestation, 'oai:lib-b:alpha:105')
    assert_not_nil conflict
    assert_equal :branch, conflict.kind
    assert_true conflict.evidence.any? { |item| item.is_a?(OAI::Catalog::Observation) }
    assert_true conflict.evidence.any? { |item| item.is_a?(Hash) && item[:kind] == :omission }
    entry = find_entry(without_attestation, 'oai:lib-b:alpha:105')
    assert_equal :conflict, entry.status
  end

  def test_split_member_is_removed_once_attestation_names_the_valid_chain
    signed = ledger
    conflict = find_conflict(signed, 'oai:lib-b:alpha:105')
    assert_nil conflict
    entry = find_entry(signed, 'oai:lib-b:alpha:105')
    assert_equal :deleted, entry.status
    assert_match(/terminal page/, entry.note)
  end

  def test_revoked_response_does_not_contribute_evidence
    signed = ledger
    revoked = signed.all_pages.find { |page| page.page_id == 'b-alpha-g2-divA' }
    assert_false signed.eligible?(revoked)
    assert_true signed.report.include?('revoked b-alpha-g2-divA')
  end

  def test_a_completed_independent_range_is_not_disturbed_by_a_corrected_chain
    signed = ledger
    beta = coverage(signed, 'lib-a', 'beta', 'oai_dc', 1, :full)
    assert_true beta.complete?
    %w[oai:lib-a:beta:201 oai:lib-a:beta:202].each do |id|
      entry = find_entry(signed, id)
      assert_equal :present, entry.status
    end
  end
end

class GenerationAndDeletionTest < CatalogTestCase
  def test_effective_deleted_header_applies_library_wide
    entry = find_entry(ledger, 'oai:lib-a:alpha:002', format: 'oai_dc_plus')
    assert_equal :deleted, entry.status
    assert_match(/applies throughout the library/, entry.note)
    event = entry.evidence
    observation = event.evidence.first
    assert_equal 'a-alpha-g2-plus-deleted.xml:11:7',
                 "#{observation.path}:#{observation.line}:#{observation.column}"
  end

  def test_deletion_is_kept_before_same_generation_live_header_arrives
    without_g3 = ledger(exclude: ['a-alpha-g3-live'])
    entry = find_entry(without_g3, 'oai:lib-a:alpha:002', format: 'oai_dc_plus')
    assert_equal :deleted, entry.status

    conflict = find_conflict(without_g3, 'oai:lib-a:alpha:002')
    assert_not_nil conflict
    assert_equal :generation_tie, conflict.kind
    assert_equal 2, conflict.generation
  end

  def test_same_generation_live_header_is_reported_as_conflict
    without_g3 = ledger(exclude: ['a-alpha-g3-live'])
    entry = find_entry(without_g3, 'oai:lib-a:alpha:002', format: 'oai_dc')
    assert_equal :conflict, entry.status
    report = without_g3.report
    assert_match(/same generation conflict/i, report)
    assert_match(/a-alpha-g2-live\.xml:11:7/, report)
    assert_match(/a-alpha-g2-plus-deleted\.xml:11:7/, report)
  end

  def test_late_lower_generation_live_header_cannot_revive
    signed = ledger
    late = signed.all_pages.find { |page| page.page_id == 'a-alpha-late-g1-live' }
    assert_true signed.eligible_pages.include?(late)
    report = signed.report
    assert_match(/late live header generation 1/, report)
    assert_match(/cannot undo deletion at generation 2/, report)
    assert_match(/a-alpha-late-g1-live\.xml:11:7/, report)
    # The generation-3 live header governs oai_dc after the late generation-1 one.
    entry = find_entry(signed, 'oai:lib-a:alpha:002')
    assert_equal :present, entry.status
    assert_equal 3, entry.generation
  end

  def test_next_generation_live_page_restores_only_the_seen_format
    signed = ledger
    assert_equal :present, find_entry(signed, 'oai:lib-a:alpha:002', format: 'oai_dc').status
    assert_equal :deleted, find_entry(signed, 'oai:lib-a:alpha:002', format: 'oai_dc_plus').status
    assert_true signed.report.include?('effective deleted header applies throughout the library')
  end

  def test_dangling_newer_live_header_is_positive_but_proves_no_absence
    entry = find_entry(ledger, 'oai:lib-b:alpha:108')
    assert_equal :present, entry.status
    assert_equal 3, entry.generation
    fact = coverage(ledger, 'lib-b', 'alpha', 'oai_dc', 3, :full)
    assert_false fact.complete?
    absent = find_entry(ledger, 'oai:lib-b:alpha:107')
    assert_equal 2, absent.generation
  end
end

class ReportTraceabilityTest < CatalogTestCase
  def test_report_cites_original_response_locations
    report = ledger.report
    assert_match(/a-alpha-g1-first\.xml:11:7/, report)
    assert_match(/b-alpha-g2-divB-tail\.xml:11:7/, report)
    assert_match(/a-alpha-g2-plus-deleted\.xml:11:7/, report)
  end

  def test_report_names_coverage_for_each_seen_set_and_format
    report = ledger.report
    assert_match(/lib-a\/alpha\/oai_dc generation 1 full harvest: coverage confirmed/, report)
    assert_match(/lib-a\/beta\/oai_dc generation 1 full harvest: coverage confirmed/, report)
    assert_match(/lib-a\/gamma\/oai_dc generation 1 full harvest: coverage NOT confirmed/, report)
    assert_match(/no coverage proof: partial increment/, report)
  end

  def test_report_says_which_evidence_depends_on_an_attestation
    report = ledger.report
    assert_match(/Conclusions that depend on a page tag/, report)
    assert_match(/the archived chains disagreed on oai:lib-b:alpha:105/, report)
  end

  def test_header_line_numbers_match_the_source_bytes
    page = ledger.all_pages.find { |p| p.page_id == 'b-alpha-g2-first' }
    header = page.headers.first
    source_line = File.readlines(File.join(FIXTURES, page.path))[header[:line] - 1]
    assert_match(/<header/, source_line)
    assert_equal header[:column], source_line.index('<header') + 1
  end
end

class AttestationValidationTest < CatalogTestCase
  def test_revocation_naming_an_unknown_page_is_reported_not_applied
    bad = OAI::Catalog::Attestation.from_manifest(
      'id' => 'bad-tag', 'page' => 'no-such-page', 'revoked' => true,
      'replacement' => 'b-alpha-g2-divB'
    )
    signed = ledger
    signed.add_attestation(bad)
    assert_match(/unresolved: attestation bad-tag names unknown page/, signed.report)
    # The existing valid revocation is unchanged.
    assert_false signed.eligible_pages.include?(
      signed.all_pages.find { |page| page.page_id == 'b-alpha-g2-divA' }
    )
  end

  def test_ambiguous_token_tag_is_refused
    ambiguous = OAI::Catalog::Attestation.from_manifest(
      'id' => 'token-tag', 'token' => '4', 'revoked' => true,
      'replacement' => 'b-alpha-g2-divB'
    )
    signed = ledger
    signed.add_attestation(ambiguous)
    assert_match(/token 4 matches 2 divergent responses/, signed.report)
  end
end

class PageParsingTest < CatalogTestCase
  def test_manifest_with_wrong_request_token_is_rejected
    manifest = {
      'id' => 'wrong-token', 'library' => 'lib-b', 'set' => 'alpha',
      'format' => 'oai_dc', 'generation' => 1, 'scope' => 'full',
      'requestToken' => 'not-the-token', 'path' => 'b-alpha-g2-divB.xml'
    }
    error = assert_raise(OAI::Catalog::PageError) do
      OAI::Catalog::Page.from_manifest(manifest, base_dir: FIXTURES)
    end
    assert_match(/request token mismatch/, error.message)
  end

  def test_first_page_with_signed_token_is_rejected
    manifest = {
      'id' => 'fake-first', 'library' => 'lib-b', 'set' => 'alpha',
      'format' => 'oai_dc', 'generation' => 1, 'scope' => 'full',
      'requestToken' => nil, 'path' => 'b-alpha-g2-divB.xml'
    }
    error = assert_raise(OAI::Catalog::PageError) do
      OAI::Catalog::Page.from_manifest(manifest, base_dir: FIXTURES)
    end
    assert_match(/declares a first page/, error.message)
  end

  def test_unknown_scope_is_rejected
    error = assert_raise(OAI::Catalog::PageError) do
      OAI::Catalog::Page.parse_scope('mixed')
    end
    assert_match(/unknown harvest scope/, error.message)
  end
end

class DeletionIndependenceTest < CatalogTestCase
  def test_effective_deletion_does_not_wait_for_another_set_continuation
    signed = ledger
    gamma = coverage(signed, 'lib-a', 'gamma', 'oai_dc', 1, :full)
    assert_false gamma.complete?
    entry = find_entry(signed, 'oai:lib-a:alpha:002', format: 'oai_dc_plus')
    assert_equal :deleted, entry.status
  end

  def test_both_divergent_chains_omitting_the_same_member_prove_removal_without_a_tag
    unsigned = ledger(attestations: false)
    entry = find_entry(unsigned, 'oai:lib-b:alpha:107')
    assert_equal :deleted, entry.status
    conflict = find_conflict(unsigned, 'oai:lib-b:alpha:105')
    assert_not_nil conflict
    assert_equal :branch, conflict.kind
  end
end
