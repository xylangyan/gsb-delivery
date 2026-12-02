# frozen-string-literal: true

module Sequel
  module SQLite
    # Raised by Database#swap_tables when a dependent view, trigger, or
    # foreign key cannot be preserved without changing its meaning.  The
    # +references+ attribute lists the affected dependents.  The swap is
    # rolled back before this error is raised, so the original schema is
    # still readable.
    class SwapError < Sequel::Error
      # Array of hashes describing the affected dependents.  Each hash has at
      # least :type (:view, :trigger, or :foreign_key) and :name.
      attr_reader :references
      alias affected_references references
      alias unrebuildable_references references

      # The manifest derived from the schema and options.
      attr_reader :manifest

      def initialize(references, manifest = nil, cause = nil)
        @references = references
        @manifest = manifest
        detail = references.map do |reference|
          if reference.is_a?(Hash)
            [reference[:type], reference[:name]].compact.join(' ')
          else
            reference.to_s
          end
        end.join(', ')
        super("cannot swap table names, affected references: #{detail}")
        self.wrapped_exception = cause if cause
      end
    end

    # Support for exchanging the public names of two SQLite tables, while
    # controlling which dependent references keep following the original
    # physical table and which follow the public name.
    #
    # SQLite's ALTER TABLE RENAME repoints foreign key constraints at the
    # renamed table object and moves triggers to the renamed object, but with
    # legacy_alter_table enabled it leaves view definitions and trigger bodies
    # untouched.  This module captures dependent definitions before the rename,
    # performs a three-step rename inside a transaction, and recreates the
    # views and triggers that need their definitions changed.
    #
    # Orientation of a dependent:
    #
    # :physical :: The dependent keeps referring to the same table objects it
    #              referred to before the swap.  Table names in its definition
    #              are exchanged with each other.
    # :public :: The dependent keeps referring to the same names it referred to
    #              before the swap.  Its definition is left textually unchanged
    #              (apart from any explicit transformations such as
    #              natural-join normalization), so it resolves to whatever
    #              object now owns that name.
    module TableSwap
      # A conservative SQL tokenizer and rewriter.  It never rewrites string
      # literals, comments, column names, table aliases, or names shadowed by
      # a common table expression.
      class Rewriter
        Token = Struct.new(:type, :value, :raw)

        CLAUSE_TERMINATORS = %w[
          where group order having limit offset union except intersect
          window returning on using set values when then else end begin
          for
        ].freeze
        private_constant :CLAUSE_TERMINATORS

        NON_ALIAS_WORDS = %w[
          as on using where group order having limit offset union except
          intersect join inner left right full outer cross natural window
          select from into values set returning begin end when then else
          for each row statement insert update delete references
        ].freeze
        private_constant :NON_ALIAS_WORDS

        JOIN_MODIFIERS = %w[natural left right full outer inner cross].freeze
        private_constant :JOIN_MODIFIERS

        def initialize(mapping = {}, natural_join_columns = nil)
          @mapping = {}
          mapping.each{|key, value| @mapping[key.to_s.downcase] = value.to_s}
          @natural_join_columns = natural_join_columns && Array(natural_join_columns).map(&:to_s)
        end

        # Rewrite the given SQL.
        def rewrite(sql)
          prepare(sql)
          out = walk(0, @token_count, [], [])
          out = rewrite_natural_joins(out, @natural_join_columns) if @natural_join_columns && !@natural_join_columns.empty?
          out
        end

        # Return the table names referenced by the given SQL, honoring table
        # aliases and CTE shadowing.
        def table_references(sql)
          prepare(sql)
          walk(0, @token_count, [], [], true)
          @references.uniq
        end

        # Whether the SQL contains a NATURAL join.
        def natural_join?(sql)
          tokens = tokenize(sql)
          tokens.each_index.any?{|i| natural_join_start?(tokens, i, tokens.length)}
        end

        # Return the names of all common table expressions defined by the
        # first WITH clause in the given SQL.
        def cte_names(sql)
          prepare(sql)
          i = find_word(0, @token_count, 'with')
          return [] unless i
          j = skip_trivia(i + 1, @token_count)
          j = skip_trivia(j + 1, @token_count) if word_at?(j, 'recursive')
          collect_cte_names(j, @token_count)
        end

        private

        def prepare(sql)
          @tokens = tokenize(sql)
          @token_count = @tokens.length
          @mode = sql =~ /^\s*CREATE\s+(?:TEMP(?:ORARY)?\s+)?TRIGGER/i ? :trigger : :view
          @trigger_begin = @mode == :trigger ? find_word(0, @token_count, 'begin') : nil
          @references = []
        end

        def tokenize(sql)
          tokens = []
          i = 0
          n = sql.length
          while i < n
            c = sql[i]
            if space?(c)
              j = i + 1
              j += 1 while j < n && space?(sql[j])
              tokens << Token.new(:space, nil, sql[i...j])
              i = j
            elsif c == '-' && sql[i + 1] == '-'
              j = i + 2
              j += 1 while j < n && sql[j] != "\n"
              tokens << Token.new(:comment, nil, sql[i...j])
              i = j
            elsif c == '/' && sql[i + 1] == '*'
              j = sql.index('*/', i + 2)
              j = j ? j + 2 : n
              tokens << Token.new(:comment, nil, sql[i...j])
              i = j
            elsif c == "'"
              j = i + 1
              while j < n
                if sql[j] == "'"
                  if sql[j + 1] == "'"
                    j += 2
                  else
                    j += 1
                    break
                  end
                else
                  j += 1
                end
              end
              tokens << Token.new(:string, nil, sql[i...j])
              i = j
            elsif c == '"'
              j = i + 1
              while j < n
                if sql[j] == '"'
                  if sql[j + 1] == '"'
                    j += 2
                  else
                    j += 1
                    break
                  end
                else
                  j += 1
                end
              end
              raw = sql[i...j]
              tokens << Token.new(:ident, raw[1...-1].gsub('""', '"'), raw)
              i = j
            elsif c == '`'
              j = sql.index('`', i + 1)
              j = j ? j + 1 : n
              raw = sql[i...j]
              tokens << Token.new(:ident, raw[1...-1].gsub('``', '`'), raw)
              i = j
            elsif c == '['
              j = sql.index(']', i + 1)
              j = j ? j + 1 : n
              raw = sql[i...j]
              tokens << Token.new(:ident, raw[1...-1], raw)
              i = j
            elsif c =~ /[A-Za-z_]|[^\x00-\x7F]/
              j = i + 1
              j += 1 while j < n && sql[j] =~ /[A-Za-z0-9_$]|[^\x00-\x7F]/
              raw = sql[i...j]
              tokens << Token.new(:word, raw, raw)
              i = j
            elsif c =~ /[0-9]/
              j = i + 1
              while j < n
                if sql[j] =~ /[0-9.eE]/
                  j += 1
                elsif sql[j] == '-' && sql[j - 1] =~ /[eE]/
                  j += 1
                else
                  break
                end
              end
              tokens << Token.new(:number, nil, sql[i...j])
              i = j
            else
              tokens << Token.new(:punct, c, c)
              i += 1
            end
          end
          tokens
        end

        def space?(c)
          c == ' ' || c == "\t" || c == "\n" || c == "\r"
        end

        def skip_trivia(i, to)
          i += 1 while i < to && (@tokens[i].type == :space || @tokens[i].type == :comment)
          i
        end

        def next_nontrivia(i, to)
          skip_trivia(i + 1, to)
        end

        def word_at?(i, word, to = @token_count)
          i < to && @tokens[i].type == :word && @tokens[i].raw.downcase == word
        end

        def identifier_at?(i, to = @token_count)
          i < to && (@tokens[i].type == :word || @tokens[i].type == :ident)
        end

        def name_at(i)
          token = @tokens[i]
          token.type == :ident ? token.value : token.raw
        end

        def matching_paren(i, to)
          depth = 0
          j = i
          while j < to
            token = @tokens[j]
            if token.type == :punct && token.value == '('
              depth += 1
            elsif token.type == :punct && token.value == ')'
              depth -= 1
              return j if depth == 0
            end
            j += 1
          end
          nil
        end

        def find_word(from, to, word)
          i = from
          while i < to
            return i if word_at?(i, word, to)
            i += 1
          end
          nil
        end

        def reference(name)
          return if @references.nil?
          return if name.to_s.downcase == 'new' || name.to_s.downcase == 'old'
          @references << name
        end

        def collect_aliases(from, to)
          aliases = []
          i = from
          while i < to
            token = @tokens[i]
            if token.type == :word
              word = token.raw.downcase
              if word == 'from' || word == 'join'
                j = skip_trivia(i + 1, to)
                if word == 'join'
                  while j < to && @tokens[j].type == :word && JOIN_MODIFIERS.include?(@tokens[j].raw.downcase)
                    j = skip_trivia(j + 1, to)
                  end
                end
                position = table_source_alias_position(j, to)
                aliases << position if position
              end
            end
            i += 1
          end
          aliases
        end

        def table_source_alias_position(i, to)
          return nil unless i < to
          if identifier_at?(i, to)
            j = next_nontrivia(i, to)
            if j < to && @tokens[j].type == :punct && @tokens[j].value == '.'
              j = skip_trivia(j + 1, to)
              return nil unless identifier_at?(j, to)
              i = j + 1
            else
              i += 1
            end
          elsif @tokens[i].type == :punct && @tokens[i].value == '('
            close = matching_paren(i, to)
            return nil unless close
            i = close + 1
          else
            return nil
          end
          j = skip_trivia(i, to)
          if j < to && word_at?(j, 'as', to)
            k = skip_trivia(j + 1, to)
            return name_at(k).downcase if identifier_at?(k, to)
          elsif j < to && @tokens[j].type == :word && !NON_ALIAS_WORDS.include?(@tokens[j].raw.downcase)
            return @tokens[j].raw.downcase
          end
          nil
        end

        # Walk a token range, returning the rewritten text.  Whitespace and
        # comments are preserved exactly.
        def walk(from, to, shadowed_names, protected_names, references_only = false)
          protected_names = protected_names | collect_aliases(from, to)
          out = String.new
          i = from
          in_from = false
          while i < to
            token = @tokens[i]
            downcased_word = token.type == :word ? token.raw.downcase : nil

            if token.type == :space || token.type == :comment
              out << token.raw
              i += 1
              next
            end

            if downcased_word == 'with'
              text, i, shadowed_names, protected_names = handle_with(i, to, shadowed_names, protected_names, references_only)
              out << text
              next
            end

            if token.type == :punct && token.value == '('
              close = matching_paren(i, to)
              if close
                out << '('
                out << walk(i + 1, close, shadowed_names, protected_names, references_only)
                out << ')'
                i = close + 1
                next
              end
            end

            if token.type == :word
              if downcased_word == 'from' || downcased_word == 'join'
                in_from = true
                out << token.raw
                i += 1
                j = skip_trivia(i, to)
                out << @tokens[i...j].map(&:raw).join
                i = j
                text, i, shadowed_names, protected_names = handle_table_source(i, to, shadowed_names, protected_names, references_only)
                out << text
                next
              elsif @mode == :trigger && @trigger_begin && i >= @trigger_begin && downcased_word == 'insert'
                out << token.raw
                i += 1
                j = skip_trivia(i, to)
                out << @tokens[i...j].map(&:raw).join
                i = j
                if word_at?(i, 'into', to)
                  out << @tokens[i].raw
                  i += 1
                  j = skip_trivia(i, to)
                  out << @tokens[i...j].map(&:raw).join
                  i = j
                end
                text, i, shadowed_names, protected_names = handle_table_source(i, to, shadowed_names, protected_names, references_only)
                out << text
                next
              elsif @mode == :trigger && @trigger_begin && i >= @trigger_begin && downcased_word == 'update'
                out << token.raw
                i += 1
                j = skip_trivia(i, to)
                out << @tokens[i...j].map(&:raw).join
                i = j
                if word_at?(i, 'or', to)
                  out << @tokens[i].raw
                  i += 1
                  j = skip_trivia(i, to)
                  out << @tokens[i...j].map(&:raw).join
                  i = j
                  out << @tokens[i].raw
                  i += 1
                  j = skip_trivia(i, to)
                  out << @tokens[i...j].map(&:raw).join
                  i = j
                end
                text, i, shadowed_names, protected_names = handle_table_source(i, to, shadowed_names, protected_names, references_only)
                out << text
                next
              elsif @mode == :trigger && @trigger_begin && i < @trigger_begin && downcased_word == 'on'
                out << token.raw
                i += 1
                j = skip_trivia(i, to)
                out << @tokens[i...j].map(&:raw).join
                i = j
                text, i, shadowed_names, protected_names = handle_table_source(i, to, shadowed_names, protected_names, references_only)
                out << text
                next
              elsif CLAUSE_TERMINATORS.include?(downcased_word)
                in_from = false if %w[where group order having limit offset union except intersect window].include?(downcased_word)
              end
            end

            if token.type == :punct && token.value == ',' && in_from
              out << token.raw
              i += 1
              j = skip_trivia(i, to)
              out << @tokens[i...j].map(&:raw).join
              i = j
              text, i, shadowed_names, protected_names = handle_table_source(i, to, shadowed_names, protected_names, references_only)
              out << text
              next
            end

            if identifier_at?(i, to)
              out << handle_identifier(i, to, shadowed_names, protected_names, references_only)
              i += 1
              next
            end

            out << token.raw
            i += 1
          end
          out
        end

        # Handle a table source starting at i (name, schema-qualified name,
        # subselect, or table-valued function), including an optional alias.
        # Returns the rewritten text, the next token index, and the updated
        # shadowing/protection sets.
        def handle_table_source(i, to, shadowed_names, protected_names, references_only)
          i = skip_trivia(i, to)
          out = String.new
          if identifier_at?(i, to)
            after = next_nontrivia(i, to)
            if after < to && @tokens[after].type == :punct && @tokens[after].value == '.'
              # Schema-qualified name: keep the schema, rewrite the table.
              table_index = skip_trivia(after + 1, to)
              out << @tokens[i].raw << @tokens[after].raw
              if identifier_at?(table_index, to)
                reference(name_at(table_index).downcase)
                out << handle_table_name(table_index, shadowed_names, protected_names, references_only, true)
                i = table_index + 1
              else
                out << (@tokens[table_index].raw if table_index < to)
                i = table_index + 1
              end
            elsif after < to && @tokens[after].type == :punct && @tokens[after].value == '('
              # Table-valued function; leave the function name alone.
              out << @tokens[i].raw
              i += 1
            else
              out << handle_table_name(i, shadowed_names, protected_names, references_only)
              i += 1
            end
          elsif i < to && @tokens[i].type == :punct && @tokens[i].value == '('
            close = matching_paren(i, to)
            return [(@tokens[i].raw if i < to), i + 1, shadowed_names, protected_names] unless close
            out << '('
            out << walk(i + 1, close, shadowed_names, protected_names, references_only)
            out << ')'
            i = close + 1
          else
            return [(@tokens[i].raw if i < to), i + 1, shadowed_names, protected_names]
          end

          # Preserve whitespace/comments before an optional alias.
          j = skip_trivia(i, to)
          alias_start = i
          alias_end = nil
          alias_name = nil
          if j < to && word_at?(j, 'as', to)
            k = skip_trivia(j + 1, to)
            if identifier_at?(k, to)
              alias_name = name_at(k).downcase
              alias_end = k + 1
            end
          elsif j < to && @tokens[j].type == :word && !NON_ALIAS_WORDS.include?(@tokens[j].raw.downcase)
            alias_name = @tokens[j].raw.downcase
            alias_end = j + 1
          end
          if alias_end
            out << @tokens[alias_start...alias_end].map(&:raw).join
            i = alias_end
            protected_names = protected_names | [alias_name]
            shadowed_names = shadowed_names | [alias_name]
          end

          [out, i, shadowed_names, protected_names]
        end

        def handle_table_name(i, shadowed_names, protected_names, references_only, already_referenced = false)
          token = @tokens[i]
          name = name_at(i)
          downcased = name.downcase
          return token.raw if protected_names.include?(downcased)
          reference(downcased) unless already_referenced
          replacement = @mapping[downcased]
          return token.raw unless replacement
          if shadowed_names.include?(replacement.downcase)
            "main.#{quote_identifier(replacement)}"
          else
            rewrite_token(token, replacement)
          end
        end

        def handle_identifier(i, to, shadowed_names, protected_names, references_only)
          token = @tokens[i]
          name = name_at(i)
          downcased = name.downcase
          return token.raw if protected_names.include?(downcased)

          after = next_nontrivia(i, to)
          if after < to && @tokens[after].type == :punct && @tokens[after].value == '.'
            reference(downcased)
            replacement = @mapping[downcased]
            return token.raw unless replacement
            if shadowed_names.include?(replacement.downcase)
              "main.#{quote_identifier(replacement)}"
            else
              rewrite_token(token, replacement)
            end
          else
            token.raw
          end
        end

        def handle_with(i, to, shadowed_names, protected_names, references_only)
          out = String.new
          out << @tokens[i].raw
          i += 1
          j = skip_trivia(i, to)
          if word_at?(j, 'recursive', to)
            out << @tokens[i...j].map(&:raw).join
            out << @tokens[j].raw
            i = j + 1
          end

          cte_names = collect_cte_names(skip_trivia(i, to), to)
          cte_shadow = shadowed_names | cte_names
          cte_protected = protected_names | cte_names

          loop do
            j = skip_trivia(i, to)
            break unless identifier_at?(j, to)
            out << @tokens[i...j].map(&:raw).join

            # CTE name is a local name and is not rewritten.
            name_token = @tokens[j]
            out << name_token.raw
            i = j + 1

            # Optional column list: not table references.
            j = skip_trivia(i, to)
            if j < to && @tokens[j].type == :punct && @tokens[j].value == '('
              close = matching_paren(j, to)
              if close
                out << @tokens[i...j].map(&:raw).join
                out << '('
                out << @tokens[j + 1...close].map(&:raw).join
                out << ')'
                i = close + 1
              end
            end

            # AS keyword.
            j = skip_trivia(i, to)
            if word_at?(j, 'as', to)
              out << @tokens[i...j].map(&:raw).join
              out << @tokens[j].raw
              i = j + 1
            end

            # Body.
            j = skip_trivia(i, to)
            if j < to && @tokens[j].type == :punct && @tokens[j].value == '('
              close = matching_paren(j, to)
              break unless close
              out << @tokens[i...j].map(&:raw).join
              out << '('
              out << walk(j + 1, close, cte_shadow, cte_protected, references_only)
              out << ')'
              i = close + 1
            else
              break
            end

            # Comma between CTE definitions.
            j = skip_trivia(i, to)
            if j < to && @tokens[j].type == :punct && @tokens[j].value == ','
              out << @tokens[i...j].map(&:raw).join
              out << ','
              i = j + 1
            else
              break
            end
          end

          out << walk(i, to, cte_shadow, cte_protected, references_only)
          [out, to, cte_shadow, cte_protected]
        end

        def collect_cte_names(i, to)
          names = []
          j = skip_trivia(i, to)
          loop do
            break unless identifier_at?(j, to)
            names << name_at(j).downcase
            j = next_nontrivia(j, to)
            if j < to && @tokens[j].type == :punct && @tokens[j].value == '('
              close = matching_paren(j, to)
              break unless close
              j = skip_trivia(close + 1, to)
            end
            if word_at?(j, 'as', to)
              j = skip_trivia(j + 1, to)
            end
            break unless j < to && @tokens[j].type == :punct && @tokens[j].value == '('
            close = matching_paren(j, to)
            break unless close
            j = skip_trivia(close + 1, to)
            break unless j < to && @tokens[j].type == :punct && @tokens[j].value == ','
            j = skip_trivia(j + 1, to)
          end
          names
        end

        def rewrite_token(token, replacement)
          if token.type == :ident
            quote = token.raw[0]
            if quote == '['
              "[#{replacement}]"
            else
              "#{quote}#{replacement.gsub(quote, quote * 2)}#{quote}"
            end
          else
            quote_identifier(replacement)
          end
        end

        def quote_identifier(name)
          name = name.to_s
          if name =~ /\A[A-Za-z_][A-Za-z0-9_$]*\z/
            name
          else
            "\"#{name.gsub('"', '""')}\""
          end
        end

        # Replace NATURAL JOIN with an explicit join on the original common
        # columns, supplied by the caller.  Operates on name-rewritten SQL.
        # Qualifiers are taken from the rewritten FROM/JOIN sources, so CTE
        # shadowing and aliases are handled correctly.
        def rewrite_natural_joins(sql, columns)
          tokens = tokenize(sql)
          out = String.new
          i = 0
          to = tokens.length
          while i < to
            if natural_join_start?(tokens, i, to)
              replacement, i = natural_join_replacement(tokens, i, to, columns)
              out << replacement
            else
              out << tokens[i].raw
              i += 1
            end
          end
          out
        end

        def skip_trivia_tokens(tokens, i, to)
          i += 1 while i < to && (tokens[i].type == :space || tokens[i].type == :comment)
          i
        end

        def matching_paren_tokens(tokens, i, to)
          depth = 0
          j = i
          while j < to
            token = tokens[j]
            if token.type == :punct && token.value == '('
              depth += 1
            elsif token.type == :punct && token.value == ')'
              depth -= 1
              return j if depth == 0
            end
            j += 1
          end
          nil
        end

        def natural_join_start?(tokens, i, to)
          return false unless tokens[i].type == :word && tokens[i].raw.downcase == 'natural'
          j = skip_trivia_tokens(tokens, i + 1, to)
          if j < to && tokens[j].type == :word && %w[left right full].include?(tokens[j].raw.downcase)
            j = skip_trivia_tokens(tokens, j + 1, to)
            if j < to && tokens[j].type == :word && tokens[j].raw.downcase == 'outer'
              j = skip_trivia_tokens(tokens, j + 1, to)
            end
          end
          j < to && tokens[j].type == :word && tokens[j].raw.downcase == 'join'
        end

        def identifier_token?(tokens, i)
          i < tokens.length && (tokens[i].type == :word || tokens[i].type == :ident)
        end

        def token_name(token)
          token.type == :ident ? token.value : token.raw
        end

        def natural_join_replacement(tokens, i, to, columns)
          j = skip_trivia_tokens(tokens, i + 1, to)
          join_type = 'JOIN'
          if tokens[j].type == :word && %w[left right full].include?(tokens[j].raw.downcase)
            join_type = "#{tokens[j].raw.upcase} JOIN"
            j = skip_trivia_tokens(tokens, j + 1, to)
            if tokens[j].type == :word && tokens[j].raw.downcase == 'outer'
              j = skip_trivia_tokens(tokens, j + 1, to)
            end
          end
          j = skip_trivia_tokens(tokens, j + 1, to)

          source_start = j
          if identifier_token?(tokens, j)
            j += 1
            after = skip_trivia_tokens(tokens, j, to)
            if after < to && tokens[after].type == :punct && tokens[after].value == '.'
              after = skip_trivia_tokens(tokens, after + 1, to)
              j = after + 1 if identifier_token?(tokens, after)
            end
          elsif tokens[j].type == :punct && tokens[j].value == '('
            close = matching_paren_tokens(tokens, j, to)
            j = close ? close + 1 : j + 1
          else
            return [tokens[i].raw, i + 1]
          end
          source_end = j

          k = skip_trivia_tokens(tokens, j, to)
          alias_name = nil
          if k < to && tokens[k].type == :word && tokens[k].raw.downcase == 'as'
            k = skip_trivia_tokens(tokens, k + 1, to)
            if identifier_token?(tokens, k)
              alias_name = token_name(tokens[k])
              k += 1
            end
          elsif k < to && tokens[k].type == :word && !NON_ALIAS_WORDS.include?(tokens[k].raw.downcase)
            alias_name = token_name(tokens[k])
            k += 1
          end
          source_end = k if alias_name

          left_qualifier = find_left_qualifier(tokens, i, to)
          right_qualifier = alias_name || (identifier_token?(tokens, source_start) ? token_name(tokens[source_start]) : nil)
          unless left_qualifier && right_qualifier
            return [tokens[i].raw, i + 1]
          end

          conditions = columns.map do |column|
            "#{left_qualifier}.#{quote_identifier(column)} = #{right_qualifier}.#{quote_identifier(column)}"
          end
          source_sql = String.new
          (source_start...source_end).each{|idx| source_sql << tokens[idx].raw}
          ["#{join_type} #{source_sql.strip} ON #{conditions.join(' AND ')}", source_end]
        end

        def find_left_qualifier(tokens, natural_index, to)
          depth = 0
          i = natural_index - 1
          while i >= 0
            token = tokens[i]
            if token.type == :punct && token.value == ')'
              depth += 1
            elsif token.type == :punct && token.value == '('
              return nil if depth == 0
              depth -= 1
            elsif depth == 0 && token.type == :word
              word = token.raw.downcase
              if word == 'from' || word == 'join'
                return source_qualifier_tokens(tokens, skip_trivia_tokens(tokens, i + 1, to), to)
              end
            end
            i -= 1
          end
          nil
        end

        def source_qualifier_tokens(tokens, i, to)
          return nil unless identifier_token?(tokens, i)
          table = token_name(tokens[i])
          j = i + 1
          after = skip_trivia_tokens(tokens, j, to)
          if after < to && tokens[after].type == :punct && tokens[after].value == '.'
            after = skip_trivia_tokens(tokens, after + 1, to)
            return nil unless identifier_token?(tokens, after)
            table = token_name(tokens[after])
            j = after + 1
          end
          k = skip_trivia_tokens(tokens, j, to)
          if k < to && tokens[k].type == :word && tokens[k].raw.downcase == 'as'
            k = skip_trivia_tokens(tokens, k + 1, to)
            return token_name(tokens[k]) if identifier_token?(tokens, k)
            return table
          end
          if k < to && tokens[k].type == :word && !NON_ALIAS_WORDS.include?(tokens[k].raw.downcase)
            return token_name(tokens[k])
          end
          table
        end

      end

      # Return a manifest describing the current dependents of the two tables
      # and how the options classify them.  This does not modify the database.
      def swap_table_manifest(table1, table2, opts = OPTS)
        table1 = table1.to_s
        table2 = table2.to_s
        masters = _swap_master_rows
        dependents = _swap_dependents(table1, table2)
        manifest = _swap_build_manifest(table1, table2, opts, masters, dependents)
        required = _swap_required_rebuilds(manifest, masters, dependents)
        manifest[:affected] = required
        manifest[:unrebuildable] = _swap_unrebuildable(manifest, required)
        manifest
      end

      # Exchange the public names of the two given tables and rebuild the
      # dependent views and triggers described by the manifest.
      #
      # +table1+ is the public name.  Its original rows end up under +table2+'s
      # name, and +table2+'s rows end up under +table1+'s name.
      #
      # Options:
      #
      # :references :: Hash mapping a view or trigger name to :physical (keep
      #                following the original table object) or :public (keep
      #                following the name).  Unlisted dependents default to
      #                :physical.
      # :views, :triggers :: Per-type versions of :references.
      # :physical, :public :: Arrays of dependent names using the respective
      #                       orientation.
      # :rebuild :: Hash with :views and :triggers arrays naming the
      #             dependents whose definitions may be dropped and recreated.
      #             Dependents that SQLite's native rename would break must be
      #             listed here.
      # :rebuild_views, :rebuild_triggers :: Array forms of :rebuild.
      # :natural_join_columns :: Hash mapping a view name to the array of
      #                          columns that were common before the swap.
      #                          NATURAL joins in that view are rebuilt as
      #                          explicit joins on those columns, so added
      #                          same-named columns cannot change the match.
      # :foreign_keys :: Hash mapping a referencing table name to :physical.
      #                  Foreign keys always follow the original table object;
      #                  requesting :public raises SwapError.
      # :enforce_foreign_keys :: Turn on SQLite foreign key enforcement for
      #                          the duration of the swap.  This may make
      #                          existing orphan rows fail the swap.  It is
      #                          off by default.
      #
      # Returns a hash with :table1, :table2, :manifest, and :dependents.
      # Raises Sequel::SQLite::SwapError if a dependent needs rebuilding but
      # is not registered, or if rebuilding fails.  The swap is rolled back
      # first, so the original schema stays readable.
      def swap_tables(table1, table2, opts = OPTS)
        table1 = table1.to_s
        table2 = table2.to_s
        if table1.downcase == table2.downcase
          raise Sequel::Error, "cannot swap the public name of #{table1.inspect} with itself"
        end
        raise Sequel::Error, "table #{table1.inspect} does not exist" unless table_exists?(table1)
        raise Sequel::Error, "table #{table2.inspect} does not exist" unless table_exists?(table2)

        masters = _swap_master_rows
        dependents = _swap_dependents(table1, table2)
        manifest = _swap_build_manifest(table1, table2, opts, masters, dependents)
        required = _swap_required_rebuilds(manifest, masters, dependents)
        unrebuildable = _swap_unrebuildable(manifest, required)
        raise SwapError.new(unrebuildable, manifest) if unrebuildable.any?

        old_legacy = _swap_pragma_value('legacy_alter_table')
        old_foreign_keys = _swap_pragma_value('foreign_keys')
        enforce_foreign_keys = !!opts[:enforce_foreign_keys]

        result = {:table1 => table1, :table2 => table2, :manifest => manifest, :dependents => dependents}
        synchronize do
          begin
            run "PRAGMA legacy_alter_table = 0"
            run "PRAGMA foreign_keys = 1" if enforce_foreign_keys
            begin
              transaction do
                remove_cached_schema(table1)
                remove_cached_schema(table2)
                _swap_drop_dependents(required)
                _swap_rename_tables(table1, table2)
                _swap_create_dependents(manifest, required)
              end
            rescue Sequel::DatabaseError => e
              raise SwapError.new(_swap_affected_references(manifest, required), manifest, e)
            end
          ensure
            run "PRAGMA legacy_alter_table = #{old_legacy}" unless old_legacy == 0
            run "PRAGMA foreign_keys = #{old_foreign_keys}" if enforce_foreign_keys
          end
        end
        result
      end
      alias swap_table_names swap_tables
      alias swap_table swap_tables
      alias exchange_tables swap_tables
      alias exchange_table_names swap_tables

      private

      def _swap_master_rows
        metadata_dataset.from(:sqlite_master).
          where(:type => %w'view trigger').
          select(:rowid, :type, :name, :tbl_name, :sql).
          order(:rowid).
          all.
          map do |row|
            {
              :rowid => row[:rowid],
              :type => row[:type].to_sym,
              :name => row[:name].to_s,
              :table => row[:tbl_name].to_s,
              :sql => row[:sql].to_s
            }
          end
      end

      def _swap_dependents(table1, table2)
        names = [table1.downcase, table2.downcase]
        dependents = []

        (tables - [:sqlite_sequence]).each do |table|
          foreign_key_list(table).each do |foreign_key|
            next unless names.include?(foreign_key[:table].to_s.downcase)
            dependents << {
              :type => :foreign_key,
              :name => "#{table}.#{Array(foreign_key[:columns]).join('_')}",
              :table => table.to_s,
              :columns => Array(foreign_key[:columns]).map(&:to_s),
              :referenced_table => foreign_key[:table].to_s,
              :sql => nil
            }
          end
        end

        _swap_master_rows.each do |row|
          # Triggers attached to either table always change their attachment
          # name during the rename, even if their body does not mention the
          # table.  Views only matter when they reference a table.
          mentions = _swap_references_table?(row[:sql], names)
          attached_to_table = row[:type] == :trigger && names.include?(row[:table].downcase)
          next unless mentions || attached_to_table
          dependents << {
            :type => row[:type],
            :name => row[:name],
            :table => row[:table],
            :rowid => row[:rowid],
            :sql => row[:sql]
          }
        end

        dependents
      end

      def _swap_references_table?(sql, table_names)
        references = Rewriter.new.table_references(sql)
        references.any?{|reference| table_names.include?(reference)}
      end

      def _swap_normalize_orientation(value)
        case value
        when :physical, :original, :object, :source, :old, :old_name,
             'physical', 'original', 'object', 'source', 'old', 'old_name'
          :physical
        when :public, :name, :new, :new_name, :renamed, :current,
             'public', 'name', 'new', 'new_name', 'renamed', 'current'
          :public
        else
          :physical
        end
      end

      def _swap_build_manifest(table1, table2, opts, masters, dependents)
        # Accept a nested :manifest hash as well as top-level options, so the
        # same manifest can be written either way in a migration.
        opts = (opts[:manifest] || {}).merge(opts) if opts[:manifest].is_a?(Hash)

        manifest = {
          :table1 => table1,
          :table2 => table2,
          :views => {},
          :triggers => {},
          :foreign_keys => {},
          :natural_join_columns => {},
          :rebuild_views => [],
          :rebuild_triggers => []
        }

        if references = opts[:references]
          references.each do |name, value|
            key = name.to_s
            if masters.any?{|row| row[:type] == :view && row[:name].downcase == key.downcase}
              manifest[:views][key] = _swap_normalize_orientation(value)
            end
            if masters.any?{|row| row[:type] == :trigger && row[:name].downcase == key.downcase}
              manifest[:triggers][key] = _swap_normalize_orientation(value)
            end
          end
        end
        (Array(opts[:physical]) + Array(opts[:follow_physical]) + Array(opts[:keep_physical]) + Array(opts[:follow_original]) + Array(opts[:keep_original])).each do |name|
          key = name.to_s
          manifest[:views][key] = :physical if masters.any?{|row| row[:type] == :view && row[:name].downcase == key.downcase}
          manifest[:triggers][key] = :physical if masters.any?{|row| row[:type] == :trigger && row[:name].downcase == key.downcase}
        end
        (Array(opts[:public]) + Array(opts[:follow_public]) + Array(opts[:keep_public]) + Array(opts[:follow_name]) + Array(opts[:keep_name])).each do |name|
          key = name.to_s
          manifest[:views][key] = :public if masters.any?{|row| row[:type] == :view && row[:name].downcase == key.downcase}
          manifest[:triggers][key] = :public if masters.any?{|row| row[:type] == :trigger && row[:name].downcase == key.downcase}
        end
        (opts[:views] || {}).each do |name, value|
          manifest[:views][name.to_s] = _swap_normalize_orientation(value)
        end
        (opts[:triggers] || {}).each do |name, value|
          manifest[:triggers][name.to_s] = _swap_normalize_orientation(value)
        end
        (opts[:foreign_keys] || {}).each do |name, value|
          manifest[:foreign_keys][name.to_s] = _swap_normalize_orientation(value)
        end

        (opts[:natural_join_columns] || opts[:natural_joins] || opts[:natural_join] || {}).each do |name, columns|
          manifest[:natural_join_columns][name.to_s] = Array(columns).map(&:to_s)
        end

        rebuild = opts[:rebuild] || opts[:recreate] || opts[:allowed_rebuild] || {}
        manifest[:rebuild_views].concat(Array(rebuild[:views]).map(&:to_s))
        manifest[:rebuild_triggers].concat(Array(rebuild[:triggers]).map(&:to_s))
        manifest[:rebuild_views].concat(Array(opts[:rebuild_views]).map(&:to_s))
        manifest[:rebuild_triggers].concat(Array(opts[:rebuild_triggers]).map(&:to_s))
        manifest[:rebuild_views].concat(Array(opts[:recreate_views]).map(&:to_s))
        manifest[:rebuild_triggers].concat(Array(opts[:recreate_triggers]).map(&:to_s))

        masters.each do |row|
          if row[:type] == :view
            manifest[:views][row[:name]] ||= :physical
          else
            manifest[:triggers][row[:name]] ||= :physical
          end
        end
        dependents.each do |dependent|
          case dependent[:type]
          when :view
            manifest[:views][dependent[:name]] ||= :physical
          when :trigger
            manifest[:triggers][dependent[:name]] ||= :physical
          when :foreign_key
            manifest[:foreign_keys][dependent[:name]] ||= :physical
          end
        end

        manifest
      end

      def _swap_required_rebuilds(manifest, masters, dependents)
        table_names = [manifest[:table1].downcase, manifest[:table2].downcase]
        required = []

        rewriter = Rewriter.new({})
        dependents.each do |dependent|
          next if dependent[:type] == :foreign_key

          orientation = dependent[:type] == :view ? manifest[:views][dependent[:name]] : manifest[:triggers][dependent[:name]]
          orientation ||= :physical

          if dependent[:type] == :view
            natural = manifest[:natural_join_columns].any?{|name, _| name.to_s.downcase == dependent[:name].downcase}
            refs = rewriter.table_references(dependent[:sql])
            if orientation == :public || natural
              required << dependent
              next
            end

            # A physical view that references only one of the two tables is
            # updated correctly by SQLite's native rename.  A view that
            # references both, or whose CTE shadows either name, may be
            # partially rewritten, so rebuild it from the captured text.
            ctes = rewriter.cte_names(dependent[:sql]) & table_names
            both = (refs & table_names).length > 1
            required << dependent if both || !ctes.empty? || rewriter.natural_join?(dependent[:sql])
          else
            # A public trigger must be reattached to the public name.  A
            # physical trigger stays attached to its original object, and
            # SQLite updates the ON clause, but its body is not rewritten, so
            # a body reference to either table needs a manual rebuild.
            if orientation == :public
              required << dependent
            else
              body = trigger_body_sql(dependent[:sql])
              refs = body ? rewriter.table_references(body) : []
              required << dependent unless (refs & table_names).empty?
            end
          end
        end

        # Triggers attached to a view are dropped along with that view and
        # must be recreated too, even if their body does not name a table.
        rebuilt_views = required.select{|dependent| dependent[:type] == :view}.map{|dependent| dependent[:name].downcase}
        masters.each do |row|
          next unless row[:type] == :trigger
          next unless rebuilt_views.include?(row[:table].downcase)
          next if required.any?{|dependent| dependent[:type] == :trigger && dependent[:name].downcase == row[:name].downcase}
          required << {
            :type => :trigger,
            :name => row[:name],
            :table => row[:table],
            :rowid => row[:rowid],
            :sql => row[:sql]
          }
        end

        required
      end

      # Return the SQL of a trigger body (after BEGIN), or nil if there is no
      # body.
      def trigger_body_sql(sql)
        tokens = Rewriter.new({}).send(:tokenize, sql)
        begin_index = nil
        tokens.each_with_index do |token, i|
          if token.type == :word && token.raw.downcase == 'begin'
            begin_index = i
            break
          end
        end
        return nil unless begin_index
        body_tokens = tokens[(begin_index + 1)..-1] || []
        body_tokens.map(&:raw).join
      end

      def _swap_unrebuildable(manifest, required)
        unrebuildable = []
        required.each do |dependent|
          case dependent[:type]
          when :view
            unless _swap_allowed?(manifest[:rebuild_views], dependent[:name])
              unrebuildable << dependent.merge(:reason => :view_rebuild_not_registered)
            end
          when :trigger
            unless _swap_allowed?(manifest[:rebuild_triggers], dependent[:name])
              unrebuildable << dependent.merge(:reason => :trigger_rebuild_not_registered)
            end
          end
        end
        manifest[:foreign_keys].each do |name, orientation|
          next unless orientation == :public
          unrebuildable << {:type => :foreign_key, :name => name, :reason => :public_foreign_key_unsupported}
        end
        unrebuildable
      end

      def _swap_allowed?(allowed, name)
        downcased = name.to_s.downcase
        allowed.any?{|value| value.to_s.downcase == downcased || value.to_s.downcase == 'all'}
      end

      def _swap_pragma_value(name)
        fetch("PRAGMA #{name}").single_value
      end

      def _swap_temporary_table_name(table1, table2)
        base = "__sequel_swap_#{table1}_#{table2}_tmp".gsub(/[^A-Za-z0-9_]/, '_')[0, 60]
        name = base
        i = 0
        while _swap_object_exists?(name)
          i += 1
          name = "#{base}_#{i}"
        end
        name
      end

      def _swap_object_exists?(name)
        downcased = name.to_s.downcase
        !metadata_dataset.from(:sqlite_master).where(Sequel.function(:lower, :name) => downcased).empty?
      end

      def _swap_rename_tables(table1, table2)
        remove_cached_schema(table1)
        remove_cached_schema(table2)
        temporary = _swap_temporary_table_name(table1, table2)
        execute_ddl("ALTER TABLE #{quote_schema_table(table1)} RENAME TO #{quote_identifier(temporary)}")
        execute_ddl("ALTER TABLE #{quote_schema_table(table2)} RENAME TO #{quote_schema_table(table1)}")
        execute_ddl("ALTER TABLE #{quote_identifier(temporary)} RENAME TO #{quote_schema_table(table2)}")
        remove_cached_schema(temporary)
      end

      def _swap_drop_dependents(required)
        triggers = required.select{|dependent| dependent[:type] == :trigger}
        views = required.select{|dependent| dependent[:type] == :view}

        triggers.sort_by{|dependent| dependent[:rowid] || 0}.reverse_each do |dependent|
          execute_ddl("DROP TRIGGER IF EXISTS #{quote_schema_table(dependent[:name])}")
        end
        views.sort_by{|dependent| dependent[:rowid] || 0}.reverse_each do |dependent|
          execute_ddl("DROP VIEW IF EXISTS #{quote_schema_table(dependent[:name])}")
        end
      end

      def _swap_create_dependents(manifest, required)
        views = required.select{|dependent| dependent[:type] == :view}
        triggers = required.select{|dependent| dependent[:type] == :trigger}

        views.sort_by{|dependent| dependent[:rowid] || 0}.each do |dependent|
          @swap_current_reference = dependent
          execute_ddl(_swap_rewritten_sql(dependent, manifest))
        end
        triggers.sort_by{|dependent| dependent[:rowid] || 0}.each do |dependent|
          @swap_current_reference = dependent
          execute_ddl(_swap_rewritten_sql(dependent, manifest))
        end
      ensure
        @swap_current_reference = nil
      end

      def _swap_rewritten_sql(dependent, manifest)
        orientation = dependent[:type] == :view ? manifest[:views][dependent[:name]] : manifest[:triggers][dependent[:name]]
        mapping = _swap_mapping(manifest, orientation || :physical)
        natural = manifest[:natural_join_columns].find{|name, _| name.to_s.downcase == dependent[:name].downcase}
        Rewriter.new(mapping, natural && natural.last).rewrite(dependent[:sql])
      end

      def _swap_mapping(manifest, orientation)
        table1 = manifest[:table1]
        table2 = manifest[:table2]
        if orientation == :public
          # Resolve both old names through the public name.
          {table1.downcase => table1, table2.downcase => table1}
        else
          # Preserve the physical object identities across the swap.
          {table1.downcase => table2, table2.downcase => table1}
        end
      end

      def _swap_affected_references(manifest, required)
        affected = required.dup
        if current = @swap_current_reference
          affected << current unless affected.any?{|dependent| dependent[:name] == current[:name] && dependent[:type] == current[:type]}
        end
        manifest[:foreign_keys].each do |name, orientation|
          next unless orientation == :public
          affected << {:type => :foreign_key, :name => name, :reason => :public_foreign_key_unsupported}
        end
        affected
      end
    end
  end
end
