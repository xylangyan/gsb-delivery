require_relative "test_helper"

class IdentityRulesTest < Minitest::Test
  CONFIG = "test/support/identity.yml"
  BUSINESS_TABLES = ["deliveries", "after_sales", "survey_responses"]

  def setup
    truncate_tables(BUSINESS_TABLES + ["person_identities"])

    # authoritative identity table: person_id is the only credential that
    # establishes who a row belongs to
    insert(conn1, "person_identities", [
      {"person_id" => 1, "full_name" => "Jia Real Name", "primary_email" => "jia@primary.example"},
      {"person_id" => 2, "full_name" => "Yi Real Name", "primary_email" => "yi@primary.example"}
    ])

    # 甲 (person 1) uses one old address here
    # 乙 (person 2) happens to use the exact same address, but is a different person
    # the third delivery has no identity credential and must not be guessed from email
    insert(conn1, "deliveries", [
      {"id" => 1, "person_id" => 1, "recipient_name" => "Jia Delivery Name", "recipient_email" => "shared-old@example.com"},
      {"id" => 2, "person_id" => 2, "recipient_name" => "Yi Delivery Name", "recipient_email" => "shared-old@example.com"},
      {"id" => 3, "person_id" => nil, "recipient_name" => "No Credential Name", "recipient_email" => "shared-old@example.com"}
    ])

    # 甲 (person 1) uses a different old address in after-sales; the identity
    # table proves it is the same person
    # the last row reuses 甲's address but carries no person_id
    insert(conn1, "after_sales", [
      {"id" => 1, "person_id" => 1, "contact_name" => "Jia Support Name", "contact_email" => "jia-other-old@example.com"},
      {"id" => 2, "person_id" => 2, "contact_name" => "Yi Support Name", "contact_email" => "yi-support@example.com"},
      {"id" => 3, "person_id" => nil, "contact_name" => "Mystery Name", "contact_email" => "shared-old@example.com"}
    ])

    # external questionnaire: no person_id, cannot be associated with deliveries
    insert(conn1, "survey_responses", [
      {"id" => 1, "respondent_ref" => "s1", "email" => "shared-old@example.com"},
      {"id" => 2, "respondent_ref" => "s2", "email" => "survey-a@example.com"},
      {"id" => 3, "respondent_ref" => "s3", "email" => "survey-b@example.com"}
    ])
  end

  def test_identity_consistency_and_isolation
    assert_works "deliveries,after_sales,survey_responses --config #{CONFIG}"

    deliveries = conn2.exec('SELECT * FROM deliveries ORDER BY id').to_a
    after_sales = conn2.exec('SELECT * FROM after_sales ORDER BY id').to_a
    surveys = conn2.exec('SELECT * FROM survey_responses ORDER BY id').to_a

    # 甲's two old mailboxes unify to one test contact
    assert_equal deliveries[0]["recipient_email"], after_sales[0]["contact_email"]
    assert_equal deliveries[0]["recipient_name"], after_sales[0]["contact_name"]

    # 乙 shares 甲's old address but has a different identity, so a different value
    refute_equal deliveries[0]["recipient_email"], deliveries[1]["recipient_email"]
    refute_equal after_sales[0]["contact_email"], after_sales[1]["contact_email"]

    # rows without an identity credential are not linked from the email alone
    assert_nil deliveries[2]["recipient_email"]
    assert_nil deliveries[2]["recipient_name"]
    assert_nil after_sales[2]["contact_email"]
    assert_nil after_sales[2]["contact_name"]

    # the questionnaire keeps its own value space and cannot be joined back
    refute_equal surveys[0]["email"], deliveries[0]["recipient_email"]
    refute_equal surveys[0]["email"], after_sales[0]["contact_email"]
    assert_equal "email1@example.org", surveys[0]["email"]

    # business keys are untouched
    assert_equal [1, 2, 3], deliveries.map { |r| r["id"] }
    assert_equal [1, 2, nil], deliveries.map { |r| r["person_id"] }
    assert_equal [1, 2, nil], after_sales.map { |r| r["person_id"] }

    # no original personal data reaches the test database
    original_values = %w[
      shared-old@example.com jia-other-old@example.com yi-support@example.com
      survey-a@example.com survey-b@example.com jia@primary.example yi@primary.example
    ]
    original_names = [
      "Jia Delivery Name", "Yi Delivery Name", "No Credential Name",
      "Jia Support Name", "Yi Support Name", "Mystery Name",
      "Jia Real Name", "Yi Real Name"
    ]
    (deliveries + after_sales + surveys).each do |row|
      original_values.each { |value| refute_includes row.values, value }
      original_names.each { |value| refute_includes row.values, value }
    end

    # the authoritative identity table holds only real PII and stays empty
    assert_equal 0, conn2.exec("SELECT COUNT(*) AS n FROM person_identities").first["n"]
  end

  def test_partial_sync_stays_consistent_with_earlier_identity
    assert_works "deliveries --config #{CONFIG}"
    jia_email_first = conn2.exec("SELECT recipient_email FROM deliveries WHERE id = 1").first["recipient_email"]

    # later, 甲 files a new after-sale ticket; only that table is synced
    insert(conn1, "after_sales", [{
      "id" => 4, "person_id" => 1,
      "contact_name" => "Jia New Ticket Name", "contact_email" => "jia-brand-new@example.com"
    }])
    assert_works "after_sales --config #{CONFIG}"
    jia_email_later = conn2.exec("SELECT contact_email FROM after_sales WHERE id = 4").first["contact_email"]

    assert_equal jia_email_first, jia_email_later
  end
end
