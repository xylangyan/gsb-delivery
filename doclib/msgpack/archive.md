# Archive consolidation

This extends the gem with a small, self-contained tool for handing over old
MessagePack archive volumes to a new terminal. It is independent of the core
packer/unpacker read path.

Run it with:

```sh
ruby -Ilib -rmsgpack/archive/cli -e 'MessagePack::Archive::CLI.run(ARGV)' -- plan signed-manifest.json
```

or through `MessagePack::Archive::CLI.run(ARGV)` in a Ruby process.

## What it guarantees

- A volume is read as complete frames using the signed frame boundaries in the
  manifest. Nothing is released if the bytes, frame digests, frame boundaries or
  the manifest sign-off do not match. Each frame is also parsed independently
  and must consume exactly its signed length.
- All old per-volume registrations are mapped to one global registry. A target
  extension type belongs to exactly one material, and a material uses exactly
  one target payload format.
- A retained material with unknown provenance keeps its original extension
  type and original payload bytes. The release records the old label, original
  type, payload sha256 and a sidecar file with the original payload. A
  retained type is reserved: no formal material may claim that same type.
- Every output frame is checked against the signed volume capacity and any
  signed per-frame byte limit. A strict `field_range` check rejects values that
  do not fit the chosen target format.
- Frames or paths marked as forbidden to change are never rewritten. If a
  freeze or capacity/range/sign-off rule cannot be met, the planner writes a
  machine-readable conflict report with the source volume, frame, offset and
  path, and leaves an existing release untouched.
- Among valid candidates, the planner chooses the one with the fewest frames
  whose bytes actually change, then the smallest changed byte count.

## Manifest

The manifest is JSON signed over all fields except `signoff` (SHA-256 over a
canonical JSON representation). `manifest.signed.json` in each release is the
unsigned document.

```jsonc
{
  "capacity_bytes": 2000,
  "max_frame_bytes": 400,
  "direction": "preserve-canonical-order",
  "formats": {
    "count16le": { "kind": "uint", "width": 2, "endian": "little" }
  },
  "materials": {
    "widget": {
      "allowed_types": [33, 36],
      "allowed_formats": ["count16be", "count32be"],
      "description": "counted widget"
    },
    "vendor": { "retention": true }
  },
  "volumes": [
    {
      "id": "A",
      "path": "A.msgpack",
      "bytes": 42,
      "sha256": "...",
      "capacity_bytes": 2000,
      "max_frame_bytes": 400,
      "frames": [
        {
          "ordinal": 0,
          "offset": 0,
          "length": 17,
          "sha256": "...",
          "frozen": false,
          "frozen_paths": [[3]]
        }
      ],
      "registrations": {
        "5": { "material": "widget", "format": "count16be" },
        "6": { "material": "vendor", "label": "acme-old-tag" }
      }
    }
  ],
  "signoff": { "algorithm": "sha256", "scope": "manifest-without-signoff", "sha256": "..." }
}
```

`frames` must tile the whole volume exactly in order. A frame’s `length` is the
actual number of bytes a reader must consume for that MessagePack value.
`frozen_paths` are child indexes from the frame root (for example `[3]` for the
fourth map value, or `[]` for the entire frame). `frozen: true` freezes the
whole frame.

`allowed_formats` defaults to `count8be`, `count16be`, `count32be`. Custom
formats use `uint`, `width` and `endian` (`big` or `little`).

## Commands

```sh
# Compute the signed digest for a manifest being prepared.
... sign MANIFEST [--write PATH]

# Plan and optionally publish a release.
... plan MANIFEST [--direction ORDER] [--out DIR] \
      [--assignment MATERIAL:TYPE:FORMAT]...

# Reopen every frame of a published release through the formal registry alone.
... read RELEASE-DIR MANIFEST

# Print frame boundaries and extension occurrences found in a volume.
... inspect VOLUME [--offset N] [--length N]
```

`plan` exits `0` for a deliverable and `1` for a conflict. With `--out`, a
conflict is stored under `reports/` and no release directory is created.

The planner evaluates all signed type/format combinations for formal materials
unless `--assignment` narrows one. Explicit assignments must still fall inside
the manifest allowances.

## Release layout

```
release-.../
  A.msgpack
  B.msgpack
  registry.json
  manifest.signed.json
  retained/
    A-frame2-path3.bin     # original payload for a retained source
latest.json                # at the output root
```

`registry.json` contains the single formal material registration, a frame-by-
frame inventory (`original_ordinal`, source digest, output offset/length and
changed flag), and retained-source records. `ReleaseReader` uses this inventory
to detect any post-signing frame mutation.

## Library

```ruby
require "msgpack/archive"

manifest = MessagePack::Archive::Manifest.load("signed-manifest.json")
deliverable = MessagePack::Archive::Consolidator.new(manifest).choose
MessagePack::Archive::Publisher.new(manifest, deliverable).publish("release-root")

# Reopen a published release with only the formal registration in its
# registry.json. Retained original types come back as ExtensionValue.
reader = MessagePack::Archive::ReleaseReader.new("release-root/<release>", manifest)
reader.read_volumes.each { |frame| p [frame.volume, frame.ordinal, frame.value] }
```

`ManifestBuilder` creates signed manifests around real volume files, primarily
for examples and tests.
