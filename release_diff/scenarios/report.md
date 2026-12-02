# Pre-release HOCON replay report

## Static equivalence
- non_override_text_identical: true
- override_lines_same_set: true
- override_order_swapped: true
- parsed_config_identical_without_selection: true

## Repo `alpha`
- variables: 5, raw combinations: 432, filtered non-compliant: 189, legal scenarios: 243, replayed: 81
- divergence-relevant variables: APP_ALPHA_PRIMARY_APPROVED, APP_ALPHA_SECONDARY_APPROVED, APP_ALPHA_PRIMARY_SOURCE, APP_ALPHA_SECONDARY_SOURCE
- equivalence-only variables: APP_ALPHA_EXTRA_PATH

### Native file probes (content type vs native parse)
- `repos/alpha/catalog.json` [JSON] -> parsed (ok={"name" => "alpha", "kind" => 7, "endpoints" => ["/alpha/metrics", "/alpha/events"], "owner" => "observability"})
- `repos/alpha/metrics.conf` [HOCON] -> parsed (ok={"alpha" => {"dialect" => "hocon", "interval-seconds" => 30, "streams" => ["cpu", "memory", "disk"], "tls" => {"enabled" => true, "verify-hostname" => true}}})
- `repos/alpha/manifests/rollout.json` [JSON] -> parsed (ok={"entries" => []})
- `repos/alpha/manifests/raw-list.json` [JSON] -> native-parse-error (Hocon::ConfigError::ConfigWrongTypeError: /Users/guo/Documents/GSB/1109/batches/personal-next6-20261202/control/questions/GSB1109-PERSONAL-43890/workspace/release_diff/repos/alpha/manifests/raw-list.json: 1:  has type LIST rather than object at file root)
- `repos/alpha/manifests/broken.json` [JSON] -> native-parse-error (Hocon::ConfigError::ConfigParseError: /Users/guo/Documents/GSB/1109/batches/personal-next6-20261202/control/questions/GSB1109-PERSONAL-43890/workspace/release_diff/repos/alpha/manifests/broken.json: 1: Token not allowed in valid JSON: 'not')
- `repos/alpha/manifests/notes.txt` [unknown] -> native-parse-error (Hocon::ConfigError::ConfigParseError: Unrecognized file extension '.txt' and no value provided for :syntax option)

### Equivalence-only coverage (scoped to affected field)
- APP_ALPHA_EXTRA_PATH=nil [baseline, field=paths] old==new: true
- APP_ALPHA_EXTRA_PATH="" [baseline, field=paths] old==new: true
- APP_ALPHA_EXTRA_PATH="/var/log/alpha/ticket-extra" [baseline, field=paths] old==new: true
- APP_ALPHA_EXTRA_PATH=nil [minimal-divergent-env, field=paths] old==new: true
- APP_ALPHA_EXTRA_PATH="" [minimal-divergent-env, field=paths] old==new: true
- APP_ALPHA_EXTRA_PATH="/var/log/alpha/ticket-extra" [minimal-divergent-env, field=paths] old==new: true

### Divergences (9)
first difference in replay order (scenario #13, cost 3):
```json
{
  "scenario_index": 13,
  "assignment": {
    "APP_ALPHA_PRIMARY_APPROVED": null,
    "APP_ALPHA_SECONDARY_APPROVED": "true",
    "APP_ALPHA_PRIMARY_SOURCE": "",
    "APP_ALPHA_SECONDARY_SOURCE": "secondary",
    "APP_ALPHA_EXTRA_PATH": null
  },
  "deviation_cost": 3,
  "first_difference": [
    {
      "path": "repo.alpha.selection",
      "old": "secondary",
      "new": ""
    },
    {
      "path": "repo.alpha.source_file.outcome.error",
      "old": {
        "class": "Hocon::ConfigError::ConfigWrongTypeError",
        "message": "/Users/guo/Documents/GSB/1109/batches/personal-next6-20261202/control/questions/GSB1109-PERSONAL-43890/workspace/release_diff/repos/alpha/sources/secondary.json: 1:  has type LIST rather than object at file root"
      },
      "new": null
    },
    {
      "path": "repo.alpha.source_file.outcome.ok",
      "old": null,
      "new": {}
    },
    {
      "path": "repo.alpha.source_file.path",
      "old": "repos/alpha/sources/secondary.json",
      "new": "repos/alpha/sources/.json"
    }
  ]
}
```

minimum-deviation trigger overall (cost 3):
```json
{
  "scenario_index": 41,
  "assignment": {
    "APP_ALPHA_PRIMARY_APPROVED": "true",
    "APP_ALPHA_SECONDARY_APPROVED": null,
    "APP_ALPHA_PRIMARY_SOURCE": "primary",
    "APP_ALPHA_SECONDARY_SOURCE": "",
    "APP_ALPHA_EXTRA_PATH": null
  },
  "deviation_cost": 3,
  "first_difference": [
    {
      "path": "repo.alpha.selection",
      "old": "",
      "new": "primary"
    },
    {
      "path": "repo.alpha.source_file.outcome.ok.items",
      "old": null,
      "new": []
    },
    {
      "path": "repo.alpha.source_file.outcome.ok.source",
      "old": null,
      "new": "primary"
    },
    {
      "path": "repo.alpha.source_file.path",
      "old": "repos/alpha/sources/.json",
      "new": "repos/alpha/sources/primary.json"
    }
  ]
}
```

minimum both-approved different-source trigger (cost 4):
```json
{
  "scenario_index": 56,
  "assignment": {
    "APP_ALPHA_PRIMARY_APPROVED": "true",
    "APP_ALPHA_SECONDARY_APPROVED": "true",
    "APP_ALPHA_PRIMARY_SOURCE": "primary",
    "APP_ALPHA_SECONDARY_SOURCE": "secondary",
    "APP_ALPHA_EXTRA_PATH": null
  },
  "deviation_cost": 4,
  "first_difference": [
    {
      "path": "repo.alpha.selection",
      "old": "secondary",
      "new": "primary"
    },
    {
      "path": "repo.alpha.source_file.outcome.error",
      "old": {
        "class": "Hocon::ConfigError::ConfigWrongTypeError",
        "message": "/Users/guo/Documents/GSB/1109/batches/personal-next6-20261202/control/questions/GSB1109-PERSONAL-43890/workspace/release_diff/repos/alpha/sources/secondary.json: 1:  has type LIST rather than object at file root"
      },
      "new": null
    },
    {
      "path": "repo.alpha.source_file.outcome.ok",
      "old": null,
      "new": {
        "source": "primary",
        "items": []
      }
    },
    {
      "path": "repo.alpha.source_file.path",
      "old": "repos/alpha/sources/secondary.json",
      "new": "repos/alpha/sources/primary.json"
    }
  ]
}
```

## Repo `bravo`
- variables: 5, raw combinations: 432, filtered non-compliant: 189, legal scenarios: 243, replayed: 81
- divergence-relevant variables: APP_BRAVO_PRIMARY_APPROVED, APP_BRAVO_SECONDARY_APPROVED, APP_BRAVO_PRIMARY_SOURCE, APP_BRAVO_SECONDARY_SOURCE
- equivalence-only variables: APP_BRAVO_EXTRA_PATH

### Native file probes (content type vs native parse)
- `repos/bravo/catalog.json` [JSON] -> parsed (ok={"name" => "bravo", "kind" => 12, "endpoints" => ["/bravo/traces", "/bravo/spans"], "owner" => "tracing"})
- `repos/bravo/metrics.conf` [HOCON] -> parsed (ok={"bravo" => {"dialect" => "hocon", "interval-seconds" => 45, "streams" => ["trace", "span", "baggage"], "tls" => {"enabled" => true, "verify-hostname" => false}}})
- `repos/bravo/manifests/rollout.json` [JSON] -> parsed (ok={"entries" => []})
- `repos/bravo/manifests/raw-list.json` [JSON] -> native-parse-error (Hocon::ConfigError::ConfigWrongTypeError: /Users/guo/Documents/GSB/1109/batches/personal-next6-20261202/control/questions/GSB1109-PERSONAL-43890/workspace/release_diff/repos/bravo/manifests/raw-list.json: 1:  has type LIST rather than object at file root)
- `repos/bravo/manifests/broken.json` [JSON] -> native-parse-error (Hocon::ConfigError::ConfigParseError: /Users/guo/Documents/GSB/1109/batches/personal-next6-20261202/control/questions/GSB1109-PERSONAL-43890/workspace/release_diff/repos/bravo/manifests/broken.json: 1: Token not allowed in valid JSON: 'not')
- `repos/bravo/manifests/notes.txt` [unknown] -> native-parse-error (Hocon::ConfigError::ConfigParseError: Unrecognized file extension '.txt' and no value provided for :syntax option)

### Equivalence-only coverage (scoped to affected field)
- APP_BRAVO_EXTRA_PATH=nil [baseline, field=paths] old==new: true
- APP_BRAVO_EXTRA_PATH="" [baseline, field=paths] old==new: true
- APP_BRAVO_EXTRA_PATH="/var/log/bravo/ticket-extra" [baseline, field=paths] old==new: true
- APP_BRAVO_EXTRA_PATH=nil [minimal-divergent-env, field=paths] old==new: true
- APP_BRAVO_EXTRA_PATH="" [minimal-divergent-env, field=paths] old==new: true
- APP_BRAVO_EXTRA_PATH="/var/log/bravo/ticket-extra" [minimal-divergent-env, field=paths] old==new: true

### Divergences (9)
first difference in replay order (scenario #13, cost 3):
```json
{
  "scenario_index": 13,
  "assignment": {
    "APP_BRAVO_PRIMARY_APPROVED": null,
    "APP_BRAVO_SECONDARY_APPROVED": "true",
    "APP_BRAVO_PRIMARY_SOURCE": "",
    "APP_BRAVO_SECONDARY_SOURCE": "secondary",
    "APP_BRAVO_EXTRA_PATH": null
  },
  "deviation_cost": 3,
  "first_difference": [
    {
      "path": "repo.bravo.selection",
      "old": "secondary",
      "new": ""
    },
    {
      "path": "repo.bravo.source_file.outcome.ok.items",
      "old": [
        "bravo-secondary-checkpoint"
      ],
      "new": null
    },
    {
      "path": "repo.bravo.source_file.outcome.ok.source",
      "old": "secondary",
      "new": null
    },
    {
      "path": "repo.bravo.source_file.path",
      "old": "repos/bravo/sources/secondary.json",
      "new": "repos/bravo/sources/.json"
    }
  ]
}
```

minimum-deviation trigger overall (cost 3):
```json
{
  "scenario_index": 41,
  "assignment": {
    "APP_BRAVO_PRIMARY_APPROVED": "true",
    "APP_BRAVO_SECONDARY_APPROVED": null,
    "APP_BRAVO_PRIMARY_SOURCE": "primary",
    "APP_BRAVO_SECONDARY_SOURCE": "",
    "APP_BRAVO_EXTRA_PATH": null
  },
  "deviation_cost": 3,
  "first_difference": [
    {
      "path": "repo.bravo.selection",
      "old": "",
      "new": "primary"
    },
    {
      "path": "repo.bravo.source_file.outcome.ok.items",
      "old": null,
      "new": [
        "bravo-primary-checkpoint"
      ]
    },
    {
      "path": "repo.bravo.source_file.outcome.ok.source",
      "old": null,
      "new": "primary"
    },
    {
      "path": "repo.bravo.source_file.path",
      "old": "repos/bravo/sources/.json",
      "new": "repos/bravo/sources/primary.json"
    }
  ]
}
```

minimum both-approved different-source trigger (cost 4):
```json
{
  "scenario_index": 56,
  "assignment": {
    "APP_BRAVO_PRIMARY_APPROVED": "true",
    "APP_BRAVO_SECONDARY_APPROVED": "true",
    "APP_BRAVO_PRIMARY_SOURCE": "primary",
    "APP_BRAVO_SECONDARY_SOURCE": "secondary",
    "APP_BRAVO_EXTRA_PATH": null
  },
  "deviation_cost": 4,
  "first_difference": [
    {
      "path": "repo.bravo.selection",
      "old": "secondary",
      "new": "primary"
    },
    {
      "path": "repo.bravo.source_file.outcome.ok.items",
      "old": [
        "bravo-secondary-checkpoint"
      ],
      "new": [
        "bravo-primary-checkpoint"
      ]
    },
    {
      "path": "repo.bravo.source_file.outcome.ok.source",
      "old": "secondary",
      "new": "primary"
    },
    {
      "path": "repo.bravo.source_file.path",
      "old": "repos/bravo/sources/secondary.json",
      "new": "repos/bravo/sources/primary.json"
    }
  ]
}
```

## Summary
- replayed scenarios: 162
- divergent scenarios: 18