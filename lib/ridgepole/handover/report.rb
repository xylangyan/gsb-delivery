# frozen_string_literal: true

module Ridgepole
  module Handover
    # Human-readable rendering for terminal review. JSON is the canonical
    # output; this is a convenience summary that avoids nested interpolation.
    module Report
      module_function

      def human(payload)
        case payload['command']
        when 'status' then status(payload)
        when 'plan' then plan(payload)
        when 'night' then night(payload)
        when 'check' then check(payload)
        when 'ledger' then ledger(payload)
        when 'simulate' then simulate(payload)
        when 'verify' then verify(payload)
        else JSON.pretty_generate(payload)
        end
      end

      def status(payload)
        lines = []
        lines << header(payload)
        lines << 'catalog: ' + [payload.dig('catalog', 'source'), short(payload.dig('catalog', 'digest'))].join(' ')

        payload['tables'].each do |table|
          lines << ''
          lines << table_title(table)
          lines << '  index:   ' + [table.dig('index', 'state'), index_detail(table['index'])].join(' ').rstrip
          lines << '  verify:  ' + [table.dig('verify', 'state'), verify_detail(table['verify'])].join(' ').rstrip
          lines << '  retire:  ' + [table.dig('retire', 'state'), retire_detail(table['retire'])].join(' ').rstrip
        end

        lines.concat(decision_lines(payload))
        lines.join("\n")
      end

      def plan(payload)
        lines = [format('plan for %s window %s', payload['night'], payload.dig('window', 'id'))]
        payload['actions'].each do |action|
          lines << format('  [%s] %s %s (%s)', action['table'], action['kind'], action['object'], action['authorization'])
          action['sql'].each { |statement| lines << '      ' + statement }
        end
        if payload['decision'] && payload['decision']['conflict']
          lines << '  conflict: ' + payload['decision'].dig('conflict', 'message')
        end
        lines << '  (no actions)' if payload['actions'].empty?
        lines.join("\n")
      end

      def night(payload)
        entry = payload['entry']
        lines = [format('night %s: %s (%s)', entry['night'], entry['status'], entry['mode'])]
        lines << '  ' + entry['note'] if entry['note']
        entry['writes'].each do |write|
          lines << format('  %s: %s %s %s', write['bucket'], write['kind'], write['object'], write['detail'].to_s)
        end
        lines << '  (no writes)' if entry['writes'].empty?
        lines.join("\n")
      end

      def check(payload)
        lines = ['check: ' + (payload['ok'] ? 'ok' : 'FAILED')]
        payload['findings'].each { |finding| lines << format('  %s: %s', finding['level'], finding['message']) }
        lines.join("\n")
      end

      def ledger(payload)
        if payload['verified']
          format('ledger verified: %s records, head %s', payload['records'], short(payload['head']))
        else
          lines = ['ledger head ' + short(payload['head'])]
          payload['records'].each do |record|
            lines << format('  %s %s (%s)', record['night'], record['status'], record['mode'])
          end
          lines.join("\n")
        end
      end

      def simulate(payload)
        payload['nights'].map do |entry|
          format('night %s: %s %s', entry['night'], entry['status'], entry['note'])
        end.join("\n")
      end

      def verify(payload)
        lines = [format('verify: %s (%s records)', payload['verified'] ? 'ok' : 'FAILED', payload['records'])]
        payload['problems'].each { |problem| lines << '  ' + problem }
        lines.join("\n")
      end

      def header(payload)
        format('%s night %s (final %s)', payload['handover_id'], payload['night'], payload['final_night'])
      end

      def table_title(table)
        format('%s (%s)', table['table'], table['policy'])
      end

      def index_detail(index)
        return format('(%s)', index.dig('final', 'oid')) if index['final']

        staging = index['staging']
        staging ? format('(staging %s)', staging['oid']) : ''
      end

      def verify_detail(state)
        return '' unless state

        parts = []
        parts << format('fk->%s', state['foreign_key_to']) if state['foreign_key_to']
        check = state['relation_check']
        parts << format('orphans=%s', check['orphans']) if check
        parts.join(' ')
      end

      def retire_detail(state)
        return '' unless state

        clients = state['clients_writing_old_parent']
        return '' if clients.empty?

        'clients: ' + clients.map { |client| client['name'] }.join(', ')
      end

      def decision_lines(payload)
        decision = payload['decision']
        unless decision
          return ['', 'no approved window for this night']
        end

        lines = ['', format('window %s capacity %s: %s', payload.dig('window', 'id'), decision['capacity'], decision['outcome'])]
        decision['accepted'].each do |candidate|
          lines << format('  accept %s (%s)', candidate['table'], candidate['authorization'])
        end
        decision['rejected'].each do |candidate|
          lines << format('  reject %s (%s)', candidate['table'], candidate['reason'])
        end
        lines << '  conflict: ' + decision.dig('conflict', 'message') if decision['conflict']
        lines
      end

      def short(digest)
        digest ? digest[0, 12] : '-'
      end
    end
  end
end
