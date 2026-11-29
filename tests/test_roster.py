import json
import os
import struct
import zlib

from mutagen.roster import RosterMigration, RosterConflictError, \
    TEMP_ALIAS, inspect_audio, load_node, parse_names, \
    read_tpe1_groups, rewrite_roster_value, serialize_names
from tests import TestCase


def syncsafe(value):
    return bytes([
        (value >> 21) & 0x7F,
        (value >> 14) & 0x7F,
        (value >> 7) & 0x7F,
        value & 0x7F,
    ])


def make_frame(frame_id, data, flags=0):
    return (frame_id.encode("ascii") + struct.pack(">L", len(data)) +
            struct.pack(">H", flags) + data)


def make_mp3(path, roster, padding, tpe1=b"Li/An"):
    tpe1_frame = make_frame("TPE1", b"\x00" + tpe1 + b"\x00")
    roster_frame = make_frame(
        "TXXX", b"\x00ROSTER\x00" + roster.encode("latin-1") + b"\x00")
    compressed = zlib.compress(b"\x00Some Title\x00")
    compressed_frame = make_frame(
        "TIT2", struct.pack(">L", len(b"\x00Some Title\x00")) + compressed,
        0x0080)
    unknown_frame = make_frame("XABC", b"unknown\x00data")
    body = tpe1_frame + roster_frame + compressed_frame + unknown_frame + \
        b"\x00" * padding
    tag = b"ID3\x03\x00\x00" + syncsafe(len(body)) + body
    audio = b"\xff\xfb\x90\x64" + b"AUDIO" * 100
    with open(path, "wb") as handle:
        handle.write(tag + audio)
    return tag, audio


class RosterMigrationTest(TestCase):

    def setUp(self):
        self.root = self.mkdtemp()
        self.nodes = [os.path.join(self.root, "node1.json"),
                      os.path.join(self.root, "node2.json")]
        self.old = {"@a": ["Li/An"], "@b": ["Li", "An"]}
        self.new = {"@a": ["Li", "An"], "@b": ["Li/An"]}
        for index, path in enumerate(self.nodes):
            self.write_json(path, {
                "name": "node%d" % (index + 1),
                "generation": 0,
                "dictionary": self.old,
                "temporary": {},
            })
        self.pending = os.path.join(self.root, "pending.json")
        self.write_json(self.pending, {"requests": []})
        self.manifest = os.path.join(self.root, "manifest.json")
        self.write_json(self.manifest, {
            "editions": {
                "old": {"edition": "e1", "dictionary": self.old},
                "new": {"edition": "e2", "dictionary": self.new},
            },
            "items": [
                {
                    "id": "jia",
                    "file": "jia.mp3",
                    "names": ["Li/An"],
                    "old_alias": "@a",
                    "new_alias": "@b",
                    "staging": "@dock",
                },
                {
                    "id": "yi",
                    "file": "yi.mp3",
                    "names": ["Li/An"],
                    "old_alias": "@a",
                    "new_alias": "@b",
                },
                {
                    "id": "bing",
                    "file": "bing.mp3",
                    "names": ["Li", "An"],
                    "old_alias": "@b",
                    "new_alias": "@a",
                },
            ],
        })

    def tearDown(self):
        self.rmtree(self.root)

    def mkdtemp(self):
        import tempfile
        return tempfile.mkdtemp()

    def rmtree(self, path):
        import shutil
        shutil.rmtree(path)

    def write_json(self, path, value):
        with open(path, "w", encoding="utf-8") as handle:
            json.dump(value, handle)

    def read_json(self, path):
        with open(path, "r", encoding="utf-8") as handle:
            return json.load(handle)

    def create_items(self, pads=(3, 7, 9), bing_pad=None):
        make_mp3(os.path.join(self.root, "jia.mp3"), "@a", pads[0])
        make_mp3(os.path.join(self.root, "yi.mp3"), "@a", pads[1])
        make_mp3(os.path.join(self.root, "bing.mp3"), "@b",
                 pads[2] if bing_pad is None else bing_pad)

    def migration(self):
        return RosterMigration(self.manifest, self.nodes, self.pending)

    def test_legacy_tpe1_grouping(self):
        self.create_items()
        for name in ("jia.mp3", "yi.mp3", "bing.mp3"):
            groups = read_tpe1_groups(os.path.join(self.root, name))
            self.assertEqual(groups, ["Li", "An"])

    def test_serialize_names_is_compact(self):
        self.assertEqual(serialize_names(["Li/An"]), '["Li/An"]')
        self.assertEqual(serialize_names(["Li", "An"]), '["Li","An"]')
        self.assertEqual(parse_names('["Li","An"]'), ["Li", "An"])

    def test_padding_budget(self):
        self.create_items()
        jia = inspect_audio(os.path.join(self.root, "jia.mp3"))
        bing = inspect_audio(os.path.join(self.root, "bing.mp3"))
        self.assertEqual(jia.padding, 3)
        self.assertEqual(bing.padding, 9)

    def test_full_scenario_with_pending_request(self):
        self.create_items()
        migration = self.migration()
        migration.register_request("q1", "@a", ["Li/An"])

        result = migration.preflight()
        self.assertEqual(result.kind, "waiting")
        self.assertEqual(result.waiting_requests, ("q1",))

        # The staging pass registers the temporary alias and writes every
        # file's cross-edition value.
        for _ in range(5):
            self.assertIsNotNone(migration.step())
        for name in ("jia.mp3", "yi.mp3", "bing.mp3"):
            info = inspect_audio(os.path.join(self.root, name))
            self.assertEqual(info.padding, 0)
        self.assertEqual(
            inspect_audio(os.path.join(self.root, "jia.mp3")).roster_text,
            "@dock")
        self.assertEqual(
            inspect_audio(os.path.join(self.root, "yi.mp3")).roster_text,
            '["Li/An"]')
        self.assertEqual(
            inspect_audio(os.path.join(self.root, "bing.mp3")).roster_text,
            '["Li","An"]')

        # q1 is still open: neither node may swap its formal dictionary.
        actions = migration.next_actions()
        self.assertEqual(actions[0].kind, "blocked")
        self.assertIn("q1", actions[0].reason)

        migration.complete_request("q1")
        migration.step()
        node1 = load_node(self.nodes[0])
        node2 = load_node(self.nodes[1])
        self.assertEqual(node1.dictionary, self.new)
        self.assertEqual(node2.dictionary, self.old)

        # Second query takes @dock from node1 and the publisher exits.
        self.assertEqual(node1.lookup("@dock"), ["Li/An"])
        migration.register_request("q2", "@dock", ["Li/An"])

        restarted = self.migration()
        self.assertEqual(restarted.preflight().kind, "waiting")
        executed = restarted.run()
        self.assertIn("install edition 'e2' on node 'node2'", executed)
        self.assertEqual(
            inspect_audio(os.path.join(self.root, "jia.mp3")).roster_text,
            "@b")
        self.assertEqual(
            inspect_audio(os.path.join(self.root, "yi.mp3")).roster_text,
            "@b")
        self.assertEqual(
            inspect_audio(os.path.join(self.root, "bing.mp3")).roster_text,
            "@a")
        for path in self.nodes:
            self.assertIn(TEMP_ALIAS, load_node(path).temporary)
        self.assertFalse(restarted.is_complete())

        # q2 resolves through either node and only then completes.
        for path in self.nodes:
            self.assertEqual(load_node(path).lookup("@dock"), ["Li/An"])
        restarted.complete_request("q2")
        restarted.run()
        for path in self.nodes:
            self.assertNotIn(TEMP_ALIAS, load_node(path).temporary)
        self.assertTrue(restarted.is_complete())

    def test_preflight_conflict_with_eight_byte_padding(self):
        self.create_items(bing_pad=8)
        migration = self.migration()
        result = migration.preflight()
        self.assertEqual(result.kind, "conflict")
        self.assertIn("jia", result.reason)
        self.assertIn("bing", result.reason)
        self.assertEqual(set(result.involved), {"jia", "bing"})
        self.assertIn("jia", result.missing)
        self.assertIn("bing", result.missing)
        # The conflict is reported before anything is modified.
        self.assertEqual(
            inspect_audio(os.path.join(self.root, "jia.mp3")).roster_text,
            "@a")
        self.assertEqual(load_node(self.nodes[0]).dictionary, self.old)

    def test_preflight_waiting_request_is_not_a_conflict(self):
        self.create_items()
        migration = self.migration()
        migration.register_request("q7", "@b", ["Li", "An"])
        result = migration.preflight()
        self.assertEqual(result.kind, "waiting")
        self.assertEqual(result.waiting_requests, ("q7",))
        self.assertEqual(
            inspect_audio(os.path.join(self.root, "jia.mp3")).roster_text,
            "@a")

    def test_byte_preservation(self):
        self.create_items()
        path = os.path.join(self.root, "jia.mp3")
        with open(path, "rb") as handle:
            before = handle.read()
        info = inspect_audio(path)
        roster_raw = info.roster_frame.raw
        others = [(frame.frame_id, frame.raw)
                  for frame in info.frames if frame is not info.roster_frame]
        audio_before = before[info.audio_offset:]

        rewrite_roster_value(path, "@dock")
        with open(path, "rb") as handle:
            after = handle.read()
        info2 = inspect_audio(path)
        self.assertEqual(info2.audio_offset, info.audio_offset)
        self.assertEqual(after[info2.audio_offset:], audio_before)
        self.assertEqual(len(after), len(before))
        others2 = [(frame.frame_id, frame.raw)
                   for frame in info2.frames if frame is not info2.roster_frame]
        self.assertEqual(others2, others)
        self.assertNotEqual(info2.roster_frame.raw, roster_raw)
        self.assertLess(info2.padding, info.padding)

    def test_rewrite_without_padding_raises(self):
        self.create_items()
        path = os.path.join(self.root, "jia.mp3")
        rewrite_roster_value(path, "@dock")
        self.assertRaises(RosterConflictError, rewrite_roster_value,
                          path, '["Li","An"]')

    def test_plain_dictionary_swap_keeps_temporary(self):
        self.create_items()
        migration = self.migration()
        migration.run(max_steps=5)
        node = load_node(self.nodes[0])
        self.assertEqual(node.dictionary, self.old)
        self.assertEqual(node.temporary, {"@dock": ["Li/An"]})
        migration.step()
        node = load_node(self.nodes[0])
        self.assertEqual(node.dictionary, self.new)
        self.assertEqual(node.temporary, {"@dock": ["Li/An"]})

    def test_partial_dock_registration_resumes(self):
        self.create_items()
        migration = self.migration()
        # Register @dock on one node only, as if the publisher stopped
        # between the two node updates.
        first = migration.step()
        self.assertEqual(first.kind, "register-temporary")
        self.assertIn("@dock", load_node(self.nodes[0]).temporary)
        self.assertNotIn("@dock", load_node(self.nodes[1]).temporary)

        restarted = self.migration()
        actions = restarted.next_actions()
        self.assertEqual(
            [a.kind for a in actions[:1]], ["register-temporary"])
        self.assertEqual(actions[0].node_name, load_node(self.nodes[1]).name)

        restarted.run(max_steps=1)
        for path in self.nodes:
            self.assertEqual(
                load_node(path).temporary, {"@dock": ["Li/An"]})

    def test_queries_resolve_through_both_nodes(self):
        self.create_items()
        migration = self.migration()
        # Before any change every node answers @a.
        for path in self.nodes:
            self.assertEqual(load_node(path).lookup("@a"), ["Li/An"])
            self.assertEqual(load_node(path).lookup("@b"), ["Li", "An"])
        # After the staging pass @dock means the same on both nodes.
        migration.run(max_steps=5)
        for path in self.nodes:
            self.assertEqual(load_node(path).lookup("@dock"), ["Li/An"])
        # During the split (one node changed) both @dock and the direct
        # value still resolve to the original names everywhere.
        migration.step()
        for path in self.nodes:
            self.assertEqual(load_node(path).lookup("@dock"), ["Li/An"])
        for query in ('@dock', '["Li/An"]'):
            self.assertEqual(migration.resolve(query), ["Li/An"])

    def test_request_completion_requires_correct_answer(self):
        self.create_items()
        migration = self.migration()
        migration.register_request("q1", "@a", ["Li", "An"])
        # @a currently means ["Li/An"], so this request cannot be recorded
        # as complete yet.
        from mutagen.roster import MigrationError
        self.assertRaises(MigrationError, migration.complete_request,
                          "q1")

    def test_tpe1_groups_before_and_after(self):
        self.create_items()
        migration = self.migration()
        migration.run(max_steps=5)
        for name in ("jia.mp3", "yi.mp3", "bing.mp3"):
            self.assertEqual(
                read_tpe1_groups(os.path.join(self.root, name)),
                ["Li", "An"])
        # Advancing to the target aliases does not touch TPE1 either.
        for _ in range(3):
            migration.step()
        for name in ("jia.mp3", "yi.mp3", "bing.mp3"):
            self.assertEqual(
                read_tpe1_groups(os.path.join(self.root, name)),
                ["Li", "An"])

    def test_missing_roster_is_created_from_padding(self):
        path = os.path.join(self.root, "jia.mp3")
        # Build a tag with TPE1 only and enough padding for a ROSTER frame.
        tpe1_frame = make_frame("TPE1", b"\x00Li/An\x00")
        body = tpe1_frame + b"\x00" * 60
        with open(path, "wb") as handle:
            handle.write(b"ID3\x03\x00\x00" + syncsafe(len(body)) + body +
                         b"\xff\xfb\x90\x64" + b"A" * 32)
        info = inspect_audio(path)
        self.assertIsNone(info.roster_frame)
        after = rewrite_roster_value(path, '["Li/An"]')
        self.assertEqual(after.roster_text, '["Li/An"]')
        self.assertEqual(after.audio_offset, info.audio_offset)

    def test_target_alias_must_fit_after_staging(self):
        # @b needs one more byte than @a; with zero padding the target
        # cannot be written after staging.
        make_mp3(os.path.join(self.root, "jia.mp3"), "@a", 0)
        make_mp3(os.path.join(self.root, "yi.mp3"), "@a", 7)
        make_mp3(os.path.join(self.root, "bing.mp3"), "@b", 9)
        result = self.migration().preflight()
        self.assertEqual(result.kind, "conflict")
        self.assertIn("jia", result.missing)
        self.assertEqual(
            inspect_audio(os.path.join(self.root, "jia.mp3")).roster_text,
            "@a")

    def test_cli_preflight_and_step(self):
        from mutagen._tools.mutagen_roster import main
        self.create_items()
        args = ["mutagen-roster", "--manifest", self.manifest,
                "--node", self.nodes[0], "--node", self.nodes[1],
                "--pending", self.pending]
        old_stdout = __import__("sys").stdout
        from io import StringIO
        out = StringIO()
        try:
            __import__("sys").stdout = out
            self.assertEqual(main(args + ["preflight"]), 0)
        finally:
            __import__("sys").stdout = old_stdout
        self.assertIn('"ready": true', out.getvalue())
