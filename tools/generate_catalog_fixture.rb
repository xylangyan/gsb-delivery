#!/usr/bin/env ruby
# Builds the local acceptance archive for GSB1109-PERSONAL-60110.
#
# The archive is a union-library ledger of archived ruby-oai XML responses.
# Every page manifest is signed with library, set, metadataPrefix, publication
# generation, and full/partial scope.
#
# Acceptance story:
# * lib-a/alpha has an opening page with no resumptionToken (branch 1 has no R)
#   and therefore a complete full-harvest chain.
# * lib-b/alpha branch 2 has a token "2"; lib-a/beta also uses token "2", so
#   token values must be scoped by library/set/format/generation.
# * lib-b/alpha generation 2 has two divergent responses to token "4" (A and B),
#   each with its own terminal page. Both omit b107, which was live in
#   generation 1, so b107 is provably withdrawn. A contains b105 and B omits it,
#   so b105 stays pending with both pieces of evidence until an attestation
#   revokes A and confirms B as the valid replacement.
# * lib-a/alpha receives a generation-2 deleted header for a002 in
#   oai_dc_plus (another format). It is effective library-wide and removes a002
#   without waiting for beta's continuation. A same-generation live header in
#   oai_dc then creates a conflict. A generation-3 live header in oai_dc only
#   restores the format actually seen (oai_dc), leaving oai_dc_plus removed.
# * lib-b/alpha generation 3 is a full harvest whose first page emits a token
#   with no archived successor: coverage is not confirmed, so no absence is
#   proven, but its live header b108 is still positive evidence.

require 'fileutils'
require 'json'

ROOT = File.expand_path('..', __dir__)
ARCHIVE = File.join(ROOT, 'test', 'catalog', 'fixtures')
FileUtils.mkdir_p(ARCHIVE)

def response(path, verb:, library:, set:, prefix:, request_token: nil,
             next_token: nil, response_date:, records:)
  body = []
  records.each do |record|
    status = record[:deleted] ? ' status="deleted"' : ''
    body << '<record>'
    body << '  <header%s>' % status
    body << '    <identifier>%s</identifier>' % record[:identifier]
    body << '    <datestamp>%s</datestamp>' % record[:datestamp]
    record[:sets].each { |spec| body << '    <setSpec>%s</setSpec>' % spec }
    body << '  </header>'
    unless record[:deleted]
      body << '  <metadata>'
      body << '    <oai_dc:dc xmlns:oai_dc="http://www.openarchives.org/OAI/2.0/oai_dc/"'
      body << '               xmlns:dc="http://purl.org/dc/elements/1.1/">'
      body << '      <dc:identifier>%s</dc:identifier>' % record[:identifier]
      body << '    </oai_dc:dc>'
      body << '  </metadata>'
    end
    body << '</record>'
  end
  body << '<resumptionToken>%s</resumptionToken>' % next_token if next_token

  attrs = ['verb="%s"' % verb, 'metadataPrefix="%s"' % prefix, 'set="%s"' % set]
  attrs << 'resumptionToken="%s"' % request_token if request_token

  xml = []
  xml << '<?xml version="1.0" encoding="UTF-8"?>'
  xml << '<OAI-PMH xmlns="http://www.openarchives.org/OAI/2.0/"'
  xml << '         xmlns:xsi="http://www.w3.org/2001/XMLSchema-instance"'
  xml << '         xsi:schemaLocation="http://www.openarchives.org/OAI/2.0/'
  xml << '                             http://www.openarchives.org/OAI/2.0/OAI-PMH.xsd">'
  xml << '  <responseDate>%s</responseDate>' % response_date
  xml << '  <request %s>http://%s.example.org/oai</request>' % [attrs.join(' '), library]
  xml << '  <!-- archived by union catalogue %s for set %s, %s -->' % [library, set, prefix]
  xml << '  <ListRecords>'
  xml.concat(body.map { |line| '    ' + line })
  xml << '  </ListRecords>'
  xml << '</OAI-PMH>'
  File.write(File.join(ARCHIVE, path), xml.join("\n") + "\n")
  path
end

pages = []
attestations = []

def page(manifest, **fields)
  manifest.merge(fields)
end

# --- lib-a set alpha: branch 1 has no resumption token ----------------------

pages << page(
  {'id' => 'a-alpha-g1-first', 'library' => 'lib-a', 'set' => 'alpha',
   'format' => 'oai_dc', 'generation' => 1, 'scope' => 'full',
   'path' => 'a-alpha-g1-first.xml', 'receivedAt' => '2026-11-20T05:00:00Z'},
)
response('a-alpha-g1-first.xml',
         verb: 'ListRecords', library: 'lib-a', set: 'alpha', prefix: 'oai_dc',
         response_date: '2026-11-20T00:00:00Z',
         records: [
           {identifier: 'oai:lib-a:alpha:001', datestamp: '2026-11-19', sets: ['alpha']},
           {identifier: 'oai:lib-a:alpha:002', datestamp: '2026-11-19', sets: ['alpha']},
           {identifier: 'oai:lib-a:alpha:003', datestamp: '2026-11-19', sets: ['alpha']}
         ])

# --- lib-a set beta: token "2", same number as lib-b's token -----------------

pages << page(
  {'id' => 'a-beta-g1-first', 'library' => 'lib-a', 'set' => 'beta',
   'format' => 'oai_dc', 'generation' => 1, 'scope' => 'full',
   'path' => 'a-beta-g1-first.xml', 'receivedAt' => '2026-11-20T05:10:00Z'},
)
response('a-beta-g1-first.xml',
         verb: 'ListRecords', library: 'lib-a', set: 'beta', prefix: 'oai_dc',
         response_date: '2026-11-20T00:10:00Z', next_token: '2',
         records: [
           {identifier: 'oai:lib-a:beta:201', datestamp: '2026-11-19', sets: ['beta']}
         ])

pages << page(
  {'id' => 'a-beta-g1-tail', 'library' => 'lib-a', 'set' => 'beta',
   'format' => 'oai_dc', 'generation' => 1, 'scope' => 'full',
   'path' => 'a-beta-g1-tail.xml', 'receivedAt' => '2026-11-20T05:11:00Z'},
)
response('a-beta-g1-tail.xml',
         verb: 'ListRecords', library: 'lib-a', set: 'beta', prefix: 'oai_dc',
         request_token: '2', response_date: '2026-11-20T00:11:00Z',
         records: [
           {identifier: 'oai:lib-a:beta:202', datestamp: '2026-11-19', sets: ['beta']}
         ])

# --- lib-b set alpha: branch 2, generation 1 full chain ---------------------

pages << page(
  {'id' => 'b-alpha-g1-first', 'library' => 'lib-b', 'set' => 'alpha',
   'format' => 'oai_dc', 'generation' => 1, 'scope' => 'full',
   'path' => 'b-alpha-g1-first.xml', 'receivedAt' => '2026-11-20T06:00:00Z'},
)
response('b-alpha-g1-first.xml',
         verb: 'ListRecords', library: 'lib-b', set: 'alpha', prefix: 'oai_dc',
         response_date: '2026-11-20T01:00:00Z', next_token: '2',
         records: [
           {identifier: 'oai:lib-b:alpha:101', datestamp: '2026-11-19', sets: ['alpha']},
           {identifier: 'oai:lib-b:alpha:102', datestamp: '2026-11-19', sets: ['alpha']},
           {identifier: 'oai:lib-b:alpha:107', datestamp: '2026-11-19', sets: ['alpha']}
         ])

pages << page(
  {'id' => 'b-alpha-g1-divA', 'library' => 'lib-b', 'set' => 'alpha',
   'format' => 'oai_dc', 'generation' => 1, 'scope' => 'full',
   'path' => 'b-alpha-g1-divA.xml', 'receivedAt' => '2026-11-20T06:01:00Z',
   'archivedFrom' => 'token 2, archive copy A'},
)
response('b-alpha-g1-divA.xml',
         verb: 'ListRecords', library: 'lib-b', set: 'alpha', prefix: 'oai_dc',
         request_token: '2', response_date: '2026-11-20T01:01:00Z', next_token: '3a',
         records: [
           {identifier: 'oai:lib-b:alpha:103', datestamp: '2026-11-19', sets: ['alpha']},
           {identifier: 'oai:lib-b:alpha:104', datestamp: '2026-11-19', sets: ['alpha']},
           {identifier: 'oai:lib-b:alpha:105', datestamp: '2026-11-19', sets: ['alpha']}
         ])

pages << page(
  {'id' => 'b-alpha-g1-divA-tail', 'library' => 'lib-b', 'set' => 'alpha',
   'format' => 'oai_dc', 'generation' => 1, 'scope' => 'full',
   'path' => 'b-alpha-g1-divA-tail.xml', 'receivedAt' => '2026-11-20T06:02:00Z'},
)
response('b-alpha-g1-divA-tail.xml',
         verb: 'ListRecords', library: 'lib-b', set: 'alpha', prefix: 'oai_dc',
         request_token: '3a', response_date: '2026-11-20T01:02:00Z',
         records: [
           {identifier: 'oai:lib-b:alpha:106', datestamp: '2026-11-19', sets: ['alpha']}
         ])

pages << page(
  {'id' => 'b-alpha-g1-divB', 'library' => 'lib-b', 'set' => 'alpha',
   'format' => 'oai_dc', 'generation' => 1, 'scope' => 'full',
   'path' => 'b-alpha-g1-divB.xml', 'receivedAt' => '2026-11-20T06:03:00Z',
   'archivedFrom' => 'token 2, archive copy B'},
)
response('b-alpha-g1-divB.xml',
         verb: 'ListRecords', library: 'lib-b', set: 'alpha', prefix: 'oai_dc',
         request_token: '2', response_date: '2026-11-20T01:03:00Z', next_token: '3b',
         records: [
           {identifier: 'oai:lib-b:alpha:103', datestamp: '2026-11-19', sets: ['alpha']},
           {identifier: 'oai:lib-b:alpha:104', datestamp: '2026-11-19', sets: ['alpha']}
         ])

pages << page(
  {'id' => 'b-alpha-g1-divB-tail', 'library' => 'lib-b', 'set' => 'alpha',
   'format' => 'oai_dc', 'generation' => 1, 'scope' => 'full',
   'path' => 'b-alpha-g1-divB-tail.xml', 'receivedAt' => '2026-11-20T06:04:00Z'},
)
response('b-alpha-g1-divB-tail.xml',
         verb: 'ListRecords', library: 'lib-b', set: 'alpha', prefix: 'oai_dc',
         request_token: '3b', response_date: '2026-11-20T01:04:00Z',
         records: [
           {identifier: 'oai:lib-b:alpha:106', datestamp: '2026-11-19', sets: ['alpha']}
         ])

# --- lib-b set alpha: generation 2 full chain, divergent token "4" ----------

pages << page(
  {'id' => 'b-alpha-g2-first', 'library' => 'lib-b', 'set' => 'alpha',
   'format' => 'oai_dc', 'generation' => 2, 'scope' => 'full',
   'path' => 'b-alpha-g2-first.xml', 'receivedAt' => '2026-11-22T06:00:00Z'},
)
response('b-alpha-g2-first.xml',
         verb: 'ListRecords', library: 'lib-b', set: 'alpha', prefix: 'oai_dc',
         response_date: '2026-11-22T01:00:00Z', next_token: '4',
         records: [
           {identifier: 'oai:lib-b:alpha:101', datestamp: '2026-11-22', sets: ['alpha']},
           {identifier: 'oai:lib-b:alpha:102', datestamp: '2026-11-22', sets: ['alpha']}
         ])

pages << page(
  {'id' => 'b-alpha-g2-divA', 'library' => 'lib-b', 'set' => 'alpha',
   'format' => 'oai_dc', 'generation' => 2, 'scope' => 'full',
   'path' => 'b-alpha-g2-divA.xml', 'receivedAt' => '2026-11-22T06:01:00Z',
   'archivedFrom' => 'token 4, archive copy A'},
)
response('b-alpha-g2-divA.xml',
         verb: 'ListRecords', library: 'lib-b', set: 'alpha', prefix: 'oai_dc',
         request_token: '4', response_date: '2026-11-22T01:01:00Z', next_token: '5a',
         records: [
           {identifier: 'oai:lib-b:alpha:103', datestamp: '2026-11-22', sets: ['alpha']},
           {identifier: 'oai:lib-b:alpha:104', datestamp: '2026-11-22', sets: ['alpha']},
           {identifier: 'oai:lib-b:alpha:105', datestamp: '2026-11-22', sets: ['alpha']}
         ])

pages << page(
  {'id' => 'b-alpha-g2-divA-tail', 'library' => 'lib-b', 'set' => 'alpha',
   'format' => 'oai_dc', 'generation' => 2, 'scope' => 'full',
   'path' => 'b-alpha-g2-divA-tail.xml', 'receivedAt' => '2026-11-22T06:02:00Z'},
)
response('b-alpha-g2-divA-tail.xml',
         verb: 'ListRecords', library: 'lib-b', set: 'alpha', prefix: 'oai_dc',
         request_token: '5a', response_date: '2026-11-22T01:02:00Z',
         records: [
           {identifier: 'oai:lib-b:alpha:106', datestamp: '2026-11-22', sets: ['alpha']}
         ])

pages << page(
  {'id' => 'b-alpha-g2-divB', 'library' => 'lib-b', 'set' => 'alpha',
   'format' => 'oai_dc', 'generation' => 2, 'scope' => 'full',
   'path' => 'b-alpha-g2-divB.xml', 'receivedAt' => '2026-11-22T06:03:00Z',
   'archivedFrom' => 'token 4, archive copy B'},
)
response('b-alpha-g2-divB.xml',
         verb: 'ListRecords', library: 'lib-b', set: 'alpha', prefix: 'oai_dc',
         request_token: '4', response_date: '2026-11-22T01:03:00Z', next_token: '5b',
         records: [
           {identifier: 'oai:lib-b:alpha:103', datestamp: '2026-11-22', sets: ['alpha']},
           {identifier: 'oai:lib-b:alpha:104', datestamp: '2026-11-22', sets: ['alpha']}
         ])

pages << page(
  {'id' => 'b-alpha-g2-divB-tail', 'library' => 'lib-b', 'set' => 'alpha',
   'format' => 'oai_dc', 'generation' => 2, 'scope' => 'full',
   'path' => 'b-alpha-g2-divB-tail.xml', 'receivedAt' => '2026-11-22T06:04:00Z'},
)
response('b-alpha-g2-divB-tail.xml',
         verb: 'ListRecords', library: 'lib-b', set: 'alpha', prefix: 'oai_dc',
         request_token: '5b', response_date: '2026-11-22T01:04:00Z',
         records: [
           {identifier: 'oai:lib-b:alpha:106', datestamp: '2026-11-22', sets: ['alpha']}
         ])

# --- lib-b set alpha: dangling generation 3 full first page -----------------

pages << page(
  {'id' => 'b-alpha-g3-dangling', 'library' => 'lib-b', 'set' => 'alpha',
   'format' => 'oai_dc', 'generation' => 3, 'scope' => 'full',
   'path' => 'b-alpha-g3-dangling.xml', 'receivedAt' => '2026-11-24T06:00:00Z'},
)
response('b-alpha-g3-dangling.xml',
         verb: 'ListRecords', library: 'lib-b', set: 'alpha', prefix: 'oai_dc',
         response_date: '2026-11-24T01:00:00Z', next_token: 'orphan:9',
         records: [
           {identifier: 'oai:lib-b:alpha:108', datestamp: '2026-11-24', sets: ['alpha']}
         ])

# --- lib-a set alpha: higher-generation deleted, same-generation live -------

pages << page(
  {'id' => 'a-alpha-g2-plus-deleted', 'library' => 'lib-a', 'set' => 'alpha',
   'format' => 'oai_dc_plus', 'generation' => 2, 'scope' => 'partial',
   'path' => 'a-alpha-g2-plus-deleted.xml',
   'receivedAt' => '2026-11-21T05:00:00Z'},
)
response('a-alpha-g2-plus-deleted.xml',
         verb: 'ListRecords', library: 'lib-a', set: 'alpha', prefix: 'oai_dc_plus',
         response_date: '2026-11-21T00:00:00Z',
         records: [
           {identifier: 'oai:lib-a:alpha:002', datestamp: '2026-11-21T12:00:00Z',
            sets: ['alpha'], deleted: true}
         ])

pages << page(
  {'id' => 'a-alpha-g2-live', 'library' => 'lib-a', 'set' => 'alpha',
   'format' => 'oai_dc', 'generation' => 2, 'scope' => 'partial',
   'path' => 'a-alpha-g2-live.xml', 'receivedAt' => '2026-11-21T06:00:00Z'},
)
response('a-alpha-g2-live.xml',
         verb: 'ListRecords', library: 'lib-a', set: 'alpha', prefix: 'oai_dc',
         response_date: '2026-11-21T01:00:00Z',
         records: [
           {identifier: 'oai:lib-a:alpha:002', datestamp: '2026-11-21', sets: ['alpha']}
         ])

pages << page(
  {'id' => 'a-alpha-g3-live', 'library' => 'lib-a', 'set' => 'alpha',
   'format' => 'oai_dc', 'generation' => 3, 'scope' => 'partial',
   'path' => 'a-alpha-g3-live.xml', 'receivedAt' => '2026-11-23T05:00:00Z'},
)
response('a-alpha-g3-live.xml',
         verb: 'ListRecords', library: 'lib-a', set: 'alpha', prefix: 'oai_dc',
         response_date: '2026-11-23T00:00:00Z',
         records: [
           {identifier: 'oai:lib-a:alpha:002', datestamp: '2026-11-23', sets: ['alpha']}
         ])

# Deliberately late: generation 1 evidence archived well after the
# generation-2 deletion, with the same protocol datestamp day.
pages << page(
  {'id' => 'a-alpha-late-g1-live', 'library' => 'lib-a', 'set' => 'alpha',
   'format' => 'oai_dc', 'generation' => 1, 'scope' => 'partial',
   'path' => 'a-alpha-late-g1-live.xml', 'receivedAt' => '2026-11-21T07:00:00Z'},
)
response('a-alpha-late-g1-live.xml',
         verb: 'ListRecords', library: 'lib-a', set: 'alpha', prefix: 'oai_dc',
         response_date: '2026-11-21T02:00:00Z',
         records: [
           {identifier: 'oai:lib-a:alpha:002', datestamp: '2026-11-21', sets: ['alpha']}
         ])

# --- lib-a set gamma: a chain whose continuation was never archived ---------

pages << page(
  {'id' => 'a-gamma-g1-first', 'library' => 'lib-a', 'set' => 'gamma',
   'format' => 'oai_dc', 'generation' => 1, 'scope' => 'full',
   'path' => 'a-gamma-g1-first.xml', 'receivedAt' => '2026-11-21T08:00:00Z'},
)
response('a-gamma-g1-first.xml',
         verb: 'ListRecords', library: 'lib-a', set: 'gamma', prefix: 'oai_dc',
         response_date: '2026-11-21T03:00:00Z', next_token: 'gamma:2',
         records: [
           {identifier: 'oai:lib-a:gamma:301', datestamp: '2026-11-21', sets: ['gamma']}
         ])

# --- attestations -----------------------------------------------------------

attestations << {
  'id' => 'tag-revoke-g2-divA', 'page' => 'b-alpha-g2-divA', 'revoked' => true,
  'replacement' => 'b-alpha-g2-divB', 'signedBy' => 'lib-b registry',
  'receivedAt' => '2026-11-23T00:00:00Z',
  'note' => 'archive copy A of token 4 is withdrawn; copy B is the valid response'
}
attestations << {
  'id' => 'tag-confirm-g2-divB', 'page' => 'b-alpha-g2-divB', 'valid' => true,
  'signedBy' => 'lib-b registry', 'receivedAt' => '2026-11-23T00:00:01Z'
}

manifests = {'pages' => pages, 'attestations' => attestations}
File.write(File.join(ARCHIVE, 'archive.json'), JSON.pretty_generate(manifests))
puts "wrote #{pages.size} pages, #{attestations.size} attestations to #{ARCHIVE}"
