# ConfigStation — 限值配置站

Publishes one approved correction (获准更正) from a limit config
station to every in-service site at once, on top of Psych YAML
volumes.

## Concepts

- **Site (站点)** — `ConfigStation::Site`.  Holds its installed
  volume (装机卷) as YAML, the frozen active configuration that real
  runs query, and every published version so old releases can be
  reopened exactly as they were.
- **Sign-off (签单)** — `ConfigStation::SignOff`.  One approved
  correction for all sites.  Lists item by item the authorized
  locations and the content each may be corrected to, and carries
  the release version (发布版号) each site publishes on confirm.
- **Station (配置站)** — `ConfigStation::Station`.  Publishes a
  sign-off to every site in one round and tracks which versions are
  in effect where.
- **Receipt (回执)** — `ConfigStation::Receipt`.  A site's
  confirmation: per-cabinet effective values, the sharing relations
  verified on the loaded configuration, and the release version.

## Rules enforced

- Volumes are plain YAML only: scalars, lists and mappings.
  Existing aliases and inherited (merge key) values are honored
  (`Psych.safe_load(yaml, aliases: true)`); anything else raises
  `ConfigStation::VolumeError`.
- Cabinets listed together in one sign-off item — north and west in
  one station — must read the correction from *one shared source*.
  The check compares the actually loaded mappings by object
  identity; independent copies with equal values count as diverged
  and are rejected.
- When both sites can accept a correction, the station picks the
  publish result touching the fewest authorized locations (each
  location counted once): correcting an already shared object in
  place touches only the anchor position, otherwise every listed
  location is rebound to one shared object.
- Cabinets the sign-off does not authorize keep their current
  values; a candidate that would change them is discarded.  If that
  leaves a site no loadable result, the site is reported as blocked
  with its old version in use — a half update is never shown as
  officially effective (`PublishResult#effective?`,
  `PublishResult#status`).
- The version currently in effect is the highest version confirmed
  by *every* site (`Station#current_version`).  Versions still
  waiting on another site stay pending and are queryable per site
  (`Station#pending_versions`, `Site#version`), so crossed
  corrections never mask a site that has not caught up.
- The active configuration is deep-frozen; shared read-only
  lower-level config stays shared and queryable in real runs
  (`Site#query`, `Site#shared?`).  Published old versions reopen
  as-is (`Site#reopen`).

## Usage

```ruby
require "config_station"

station = ConfigStation::Station.new
station.add_site(ConfigStation::Site.new("site-a", File.read("site_a.yml")))
station.add_site(ConfigStation::Site.new("site-b", File.read("site_b.yml")))

sign_off = ConfigStation::SignOff.new(
  version: 2,
  releases: { "site-a" => 101, "site-b" => 55 },
  items: [{
    locations: [%w[cabinets north limit], %w[cabinets west limit]],
    content: { "max" => 120, "min" => 12 },
  }]
)

result = station.publish(sign_off)
result.effective?        # => true only when no site was blocked
result.status            # confirmed / blocked sites, current version
station.current_version  # highest version confirmed by every site
```

## Running the tests

```sh
bundle exec ruby config_station/test/test_config_station.rb
```
