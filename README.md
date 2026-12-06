# Open3

Open3 gives you access to stdin, stdout, and stderr when running other
programs.

## Installation

Add this line to your application's Gemfile:

```ruby
gem 'open3'
```

And then execute:

    $ bundle

Or install it yourself as:

    $ gem install open3

## Usage

Open3 grants you access to stdin, stdout, stderr and a thread to wait for the child process when running another program.
You can specify various attributes, redirections, current directory, etc., of the program in the same way as for Process.spawn.

- Open3.popen3 : pipes for stdin, stdout, stderr
- Open3.popen2 : pipes for stdin, stdout
- Open3.popen2e : pipes for stdin, merged stdout and stderr
- Open3.capture3 : give a string for stdin; get strings for stdout, stderr
- Open3.capture2 : give a string for stdin; get a string for stdout
- Open3.capture2e : give a string for stdin; get a string for merged stdout and stderr
- Open3.pipeline_rw : pipes for first stdin and last stdout of a pipeline
- Open3.pipeline_r : pipe for last stdout of a pipeline
- Open3.pipeline_w : pipe for first stdin of a pipeline
- Open3.pipeline_start : run a pipeline without waiting
- Open3.pipeline : run a pipeline and wait for its completion

## Release Preflight (本机发布预检)

`lib/open3/preflight.rb` adds an on-call local pre-check for a fixed three-stage
pipeline (`取料 fetch` → `整列 align` → `封包 pack`). Only the third stage's
stdout is the finished product; each stage's stderr must reach its own receiver.

Run the built-in acceptance scenario (fixed synthetic subcommands emit distinct
marker bytes on every port, and the candidate catalog covers every failure the
check must distinguish):

```bash
ruby bin/preflight                 # Chinese text report, exit 0 when a config signs off
ruby bin/preflight --json          # machine-readable JSON report on stdout
ruby bin/preflight --report report.json --workdir tmp/preflight
ruby bin/open3-preflight --help
```

Exit status: `0` = the cheapest candidate that passes a real `Process.spawn`
/Open3 run was selected and signed; `1` = no candidate passes; `2` = usage or
scenario load error.

The search evaluates global and per-stage Ruby redirect choices, each with an
additive change cost, and selects the lowest-cost passing configuration. Every
candidate is executed for real with a watchdog and Open3-style pipe fd
discipline. The checks distinguish:

- `err_follows_own_out` / `diagnostic_leak` — a stage's `err` follows its own
  actual stdout port (e.g. `err: [:child, :out]`), so diagnostic bytes enter the
  downstream body and the final product. `[:child, :port]` references resolve to
  the child's real redirected port, including the pipeline-fixed middle ports.
- `receiver_shared_position` — two pre-opened receiver handles are related by
  `IO#dup` and share one open file description / write offset (different fd
  numbers, co-moving positions): the two receiver names collapse into one sink.
- `receiver_same_inode_independent` — two independently opened handles point at
  the same `dev:inode` with independent offsets; writes overwrite and lose
  bytes, so two names are not two receivers. Identity is observed from live
  handles (fd / stat / non-destructive seek probe), never inferred from paths.
- `redirect_cycle` — a same-stage `:out`/`:err` cross-reference cycle such as
  `out: [:child, :err], err: [:child, :out]`; the report carries the native
  `ArgumentError: cyclic child fd redirection from N` and the static graph path.
- `eof_starvation` — the parent keeps an extra pipe write end (the hop feeding
  the last stage's stdin) open; the last stage cannot see EOF until that end is
  closed, so the candidate cannot be signed.

All trial writes go to sandbox receiver replicas under `--workdir`; the given
formal receiver handles are only inspected read-only and formal paths are never
opened for writing or truncated, including when every candidate fails. The report
records the actual handles, shared write-position groups, per-stage exit statuses
after the parent ends are closed, and the raw product/diagnostic bytes (with hex
dumps); JSON includes the same evidence.

A custom scenario can be supplied as a Ruby DSL file (`.rb`) or declarative
JSON/YAML (`.json`/`.yml`):

```bash
ruby bin/preflight path/to/scenario.rb --json
```

The Ruby DSL is `Open3::Preflight::ScenarioDSL.build { stage ...; receiver ...;
candidate ... }`; the JSON schema is exercised by `test/test_preflight.rb`, which
also encodes the full 甲/乙/cycle/EOF acceptance narrative and runs the winning
plan through the shipped `Open3.pipeline_rw`.

## Development

After checking out the repo, run `bin/setup` to install dependencies. Then, run `rake test` to run the tests. You can also run `bin/console` for an interactive prompt that will allow you to experiment.

To install this gem onto your local machine, run `bundle exec rake install`. To release a new version, update the version number in `version.rb`, and then run `bundle exec rake release`, which will create a git tag for the version, push git commits and tags, and push the `.gem` file to [rubygems.org](https://rubygems.org).

## Contributing

Bug reports and pull requests are welcome on GitHub at https://github.com/ruby/open3.
