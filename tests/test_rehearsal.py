import unittest
from copy import copy

# Add relative pygcode to path
from testutils import add_pygcode_to_path
add_pygcode_to_path()

# Units under test
from pygcode import RehearsalMachine, WorkpieceTicket
from pygcode.exceptions import GCodeParameterError


def xy_ticket(limits=None):
    return WorkpieceTicket(limits=limits or {
        'X': (0, 4), 'Y': (-3, 1), 'Z': (-1, 1),
    })


class TicketTests(unittest.TestCase):
    def test_closed_interval_endpoints_are_legal(self):
        machine = RehearsalMachine(xy_ticket())
        record = machine.process_str('G1 X4 Y1 Z1')
        self.assertTrue(record.accepted)
        self.assertEqual(machine.rejected_records, [])

    def test_origin_shifts_effective_interval(self):
        ticket = WorkpieceTicket(
            limits={'X': (0, 4), 'Y': (-3, 1), 'Z': (-1, 1)},
            origin={'X': 1, 'Y': 0, 'Z': 0},
        )
        self.assertEqual(ticket._effective['X'], (1.0, 5.0))
        machine = RehearsalMachine(ticket)
        machine.abs_pos.update(X=1)  # work X=0 is inside the shifted interval
        self.assertTrue(machine.process_str('G1 X1').accepted)
        rejected = machine.process_str('G1 X-0.1')  # effective low bound is X=1
        self.assertTrue(rejected.rejected)

    def test_inverted_interval_rejected(self):
        with self.assertRaises(GCodeParameterError):
            WorkpieceTicket(limits={'X': (4, 0)})


class LinearMotionTests(unittest.TestCase):
    def test_absolute_violation_rolls_back(self):
        machine = RehearsalMachine(xy_ticket())
        good = machine.process_str('G1 X2')
        bad = machine.process_str('G1 X5')
        self.assertTrue(good.accepted)
        self.assertTrue(bad.rejected)
        # Block not adopted: position, envelope and history stay consistent.
        self.assertAlmostEqual(machine.pos.X, 2.0)
        self.assertAlmostEqual(machine.range_max_work.X, 2.0)
        self.assertEqual(len(machine.history), 2)
        self.assertEqual(bad.violations[0]['violations'][0]['axis'], 'X')

    def test_incremental_motion(self):
        machine = RehearsalMachine(xy_ticket())
        machine.process_str('G91')
        self.assertTrue(machine.process_str('G1 X3').accepted)
        self.assertAlmostEqual(machine.pos.X, 3.0)
        self.assertTrue(machine.process_str('G1 X2').rejected)  # 3 -> 5
        self.assertAlmostEqual(machine.pos.X, 3.0)

    def test_canned_cycle_captures_every_landing(self):
        machine = RehearsalMachine(xy_ticket())
        machine.process_str('G91')  # incremental: L repeats stack on X
        record = machine.process_str('G81 X2 L2')
        self.assertTrue(record.accepted)
        x_landings = [point.X for point in record.samples]
        self.assertIn(2.0, x_landings)
        self.assertIn(4.0, x_landings)
        self.assertAlmostEqual(machine.pos.X, 4.0)
        # A third repeat would leave the ticket and is rejected wholesale.
        overrun = machine.process_str('G81 X2 L2')  # 4 -> 6 -> 8
        self.assertTrue(overrun.rejected)
        self.assertAlmostEqual(machine.pos.X, 4.0)

    def test_work_origin_offset_is_checked_in_work_coords(self):
        machine = RehearsalMachine(xy_ticket())
        machine.state.coord_systems[1].offset.update(X=1)
        machine.abs_pos.update(X=1)  # work origin
        record = machine.process_str('G91 G1 X3')
        self.assertTrue(record.accepted)
        self.assertAlmostEqual(machine.pos.X, 3.0)
        self.assertAlmostEqual(machine.abs_pos.X, 4.0)


class ArcMotionTests(unittest.TestCase):
    def test_upper_arc_is_rejected_with_witness(self):
        machine = RehearsalMachine(xy_ticket(), arc_segments=128)
        # G2 clockwise, left -> right endpoint, takes the upper half (Y=+2).
        record = machine.process_str('G2 X4 Y0 I2 J0')
        self.assertTrue(record.rejected)
        y_values = [point.Y for point in record.samples]
        self.assertAlmostEqual(max(y_values), 2.0, places=6)
        witness = record.violations[0]
        self.assertGreater(witness['violations'][0]['value'], 1.0)
        # Nothing adopted from the rejected block.
        self.assertAlmostEqual(machine.pos.X, 0.0)
        self.assertAlmostEqual(machine.pos.Y, 0.0)
        self.assertAlmostEqual(machine.range_max_work.Y, 0.0)

    def test_lower_arc_is_accepted_and_reaches_minus_two(self):
        machine = RehearsalMachine(xy_ticket(), arc_segments=128)
        record = machine.process_str('G3 X4 Y0 I2 J0')
        self.assertTrue(record.accepted)
        y_values = [point.Y for point in record.samples]
        self.assertAlmostEqual(min(y_values), -2.0, places=6)
        self.assertAlmostEqual(machine.pos.X, 4.0)
        self.assertAlmostEqual(machine.range_min_work.Y, -2.0)

    def test_branch_keeps_its_own_state_after_rejection(self):
        upper = RehearsalMachine(xy_ticket(), arc_segments=128)
        lower = upper.branch()
        self.assertTrue(upper.process_str('G2 X4 Y0 I2 J0').rejected)
        self.assertTrue(lower.process_str('G3 X4 Y0 I2 J0').accepted)
        # The two branches diverge; the rejected one stays put.
        self.assertAlmostEqual(upper.pos.X, 0.0)
        self.assertAlmostEqual(lower.pos.X, 4.0)
        follow = lower.process_str('G1 X4 Y1')
        self.assertTrue(follow.accepted)
        self.assertAlmostEqual(lower.pos.Y, 1.0)

    def test_helical_normal_axis_violation_rejects_whole_block(self):
        machine = RehearsalMachine(xy_ticket(), arc_segments=128)
        record = machine.process_str('G3 X4 Y0 I2 J0 Z1.5')
        self.assertTrue(record.rejected)
        witness_axes = {
            violation['axis']
            for violation in record.violations[0]['violations']
        }
        self.assertEqual(witness_axes, {'Z'})
        self.assertAlmostEqual(machine.pos.Z, 0.0)

    def test_zx_plane_arc(self):
        ticket = WorkpieceTicket(limits={
            'X': (-3, 1), 'Y': (-3, 1), 'Z': (0, 4),
        })
        machine = RehearsalMachine(ticket, arc_segments=128)
        machine.process_str('G18')
        record = machine.process_str('G3 Z4 X0 K2')
        self.assertTrue(record.accepted)
        self.assertAlmostEqual(min(p.X for p in record.samples), -2.0, places=6)
        self.assertEqual(record.plane, 'G18')

    def test_yz_plane_arc(self):
        ticket = WorkpieceTicket(limits={
            'X': (-1, 1), 'Y': (0, 4), 'Z': (-3, 1),
        })
        machine = RehearsalMachine(ticket, arc_segments=128)
        machine.process_str('G19')
        # G2 bulges to Z=+2 (outside Z<=1); G3 the other way to Z=-2 (legal).
        rejected = machine.process_str('G2 Y4 Z0 J2')
        self.assertTrue(rejected.rejected)
        self.assertEqual(
            rejected.violations[0]['violations'][0]['axis'], 'Z'
        )
        accepted = machine.process_str('G3 Y4 Z0 J2')
        self.assertTrue(accepted.accepted)
        self.assertAlmostEqual(min(p.Z for p in accepted.samples), -2.0, places=6)
        self.assertAlmostEqual(machine.pos.Y, 4.0)
        self.assertEqual(accepted.plane, 'G19')

    def test_full_circle_sweep(self):
        ticket = WorkpieceTicket(limits={
            'X': (-1, 5), 'Y': (-3, 3), 'Z': (-1, 1),
        })
        machine = RehearsalMachine(ticket, arc_segments=128)
        record = machine.process_str('G2 X0 Y0 I2 J0')
        self.assertTrue(record.accepted)
        self.assertAlmostEqual(max(p.X for p in record.samples), 4.0, places=6)
        self.assertAlmostEqual(min(p.Y for p in record.samples), -2.0, places=6)

    def test_plane_switch_in_arc_block_applies_to_motion(self):
        ticket = WorkpieceTicket(limits={
            'X': (-3, 1), 'Y': (-3, 1), 'Z': (0, 4),
        })
        machine = RehearsalMachine(ticket, arc_segments=128)
        record = machine.process_str('G18 G3 Z4 X0 K2')
        self.assertTrue(record.accepted)
        self.assertEqual(record.plane, 'G18')
        self.assertEqual(machine.state.cur_coord_sys, 1)
        self.assertAlmostEqual(min(p.X for p in record.samples), -2.0, places=6)

    def test_arc_block_applies_companion_modes_and_rolls_them_back(self):
        machine = RehearsalMachine(xy_ticket(), arc_segments=128)
        record = machine.process_str('G2 X4 Y0 I2 J0 F500')
        self.assertTrue(record.rejected)
        # The feed-rate mode set in the rejected block is rolled back too.
        self.assertEqual(str(machine.mode.feed_rate), 'F0')
        # An accepted arc keeps the companion feed rate.
        accepted = machine.process_str('G3 X4 Y0 I2 J0 F500')
        self.assertTrue(accepted.accepted)
        self.assertEqual(str(machine.mode.feed_rate), 'F500')

    def test_absolute_arc_ijk_mode(self):
        machine = RehearsalMachine(xy_ticket(), arc_segments=128)
        machine.process_str('G90.1')  # IJK names the absolute center
        record = machine.process_str('G3 X4 Y0 I2 J0')
        self.assertTrue(record.accepted)
        self.assertAlmostEqual(min(p.Y for p in record.samples), -2.0, places=6)

    def test_radius_mismatch_raises_and_rolls_back(self):
        machine = RehearsalMachine(xy_ticket())
        before = copy(machine.abs_pos)
        with self.assertRaises(GCodeParameterError):
            machine.process_str('G3 X4 Y0 I3 J0')  # start/end radii differ
        self.assertEqual(machine.abs_pos, before)
        self.assertEqual(machine.history, [])

    def test_r_form_arc_is_not_supported(self):
        machine = RehearsalMachine(xy_ticket())
        with self.assertRaises(GCodeParameterError):
            machine.process_str('G3 X4 Y0 R2')


class CheckpointTests(unittest.TestCase):
    def test_restore_reopens_version_but_keeps_history(self):
        machine = RehearsalMachine(xy_ticket())
        machine.process_str('G1 X2')
        machine.checkpoint('v1')
        rejected = machine.process_str('G1 X9')  # rejected, history retained
        self.assertTrue(rejected.rejected)
        machine.process_str('G1 X3')
        machine.restore('v1')
        self.assertAlmostEqual(machine.pos.X, 2.0)
        self.assertAlmostEqual(machine.range_max_work.X, 2.0)
        self.assertEqual(len(machine.history), 3)
        self.assertTrue(machine.history[1].rejected)
        # Sequence numbers keep increasing after a restore (no collisions).
        reopened = machine.process_str('G1 X1')
        self.assertEqual(reopened.sequence, 4)

    def test_branch_residency_is_independent(self):
        machine = RehearsalMachine(xy_ticket())
        machine.process_str('G1 X1')
        machine.checkpoint('root')
        branch = machine.branch(name='leaf', from_checkpoint='root')
        machine.process_str('G1 X2')
        branch.process_str('G1 X3')
        self.assertAlmostEqual(machine.pos.X, 2.0)
        self.assertAlmostEqual(branch.pos.X, 3.0)
        # Checkpoint storage is not shared between the two machines.
        self.assertNotIn('leaf', machine.checkpoints)
        self.assertIn('leaf', branch.checkpoints)
        self.assertEqual(branch.checkpoints['leaf'].parent, 'root')


class RecordTests(unittest.TestCase):
    def test_as_dict_is_reviewable(self):
        machine = RehearsalMachine(xy_ticket())
        record = machine.process_str('G2 X4 Y0 I2 J0')
        payload = record.as_dict()
        self.assertFalse(payload['accepted'])
        self.assertEqual(payload['motion'], 'G02')
        self.assertEqual(payload['distance_mode'], 'G90')
        self.assertEqual(payload['coord_sys'], 1)
        self.assertIsNone(payload['end'])
        self.assertTrue(payload['samples'])
        self.assertTrue(payload['violations'])


if __name__ == '__main__':
    unittest.main()
