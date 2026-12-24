"""python3 -m unittest discover tests   (needs ansible installed, touches no disks)"""
import os
import sys
import unittest

ROOT = os.path.join(os.path.dirname(os.path.abspath(__file__)), '..')
sys.path[:0] = [os.path.join(ROOT, 'library'), os.path.join(ROOT, 'filter_plugins')]
from minio_disk_plan import make_plan, natural  # noqa: E402
from minio_layout import minio_host_pattern, minio_layout  # noqa: E402

GB = 1024 ** 3


def disk(name, size=100, **kw):
    return dict(dict(name=name, path='/dev/' + name, type='disk', size=size * GB), **kw)


OS_DISK = disk('sda', 50, pttype='gpt', children=[{'name': 'sda1'}])


def letters(n):
    return ['sd' + c for c in 'bcdefghijklmnopqrstuvwxyz'][:n]


def plan(disks, drives, **kw):
    return make_plan(disks, drives, 'MINIODISK', '/mnt/miniodisk', **kw)


class Disks(unittest.TestCase):
    def test_spares_left_alone(self):
        for present in (18, 20, 22):
            p = plan([OS_DISK] + [disk(n) for n in letters(present)], 16)
            self.assertEqual((len(p['to_format']), len(p['spares']), p['errors']), (16, present - 16, []))
            self.assertNotIn('/dev/sda', [d['path'] for d in p['drives']])

    def test_disk_with_data_refused_unless_wipe(self):
        disks = [disk('sdb'), disk('sdc', fstype='xfs')]
        p = plan(disks, 2)
        self.assertTrue(p['errors'])
        self.assertIn('existing data', p['not_used'][0]['reason'])
        self.assertEqual(plan(disks, 2, wipe=True)['errors'], [])

    def test_stale_lsblk_signature_refused(self):
        self.assertTrue(plan([disk('sdb', signature='ext4')], 1)['errors'])

    def test_wipe_never_takes_busy_disks(self):
        busy = [OS_DISK, disk('sdb', mountpoint='/data', fstype='xfs'), disk('sdc', holders=['dm-3']),
                disk('sdd', pttype='gpt'), disk('sde', ro=True), disk('sr0', type='rom')]
        self.assertEqual(plan(busy, 1, wipe=True)['drives'], [])

    def test_rerun_keeps_labels_even_if_names_move(self):
        p = plan([disk('sdc', fstype='xfs', label='MINIODISK1', mountpoint='/mnt/miniodisk1'),
                  disk('sdb', fstype='xfs', label='MINIODISK2'), disk('sdd')], 2, wipe=True)
        self.assertEqual([d['path'] for d in p['drives']], ['/dev/sdc', '/dev/sdb'])
        self.assertEqual((p['to_format'], len(p['spares'])), ([], 1))

    def test_duplicate_label_wrong_mount_and_exclude(self):
        a = disk('sdb', fstype='xfs', label='MINIODISK1')
        self.assertTrue(plan([a, disk('sdc', fstype='xfs', label='MINIODISK1')], 1)['errors'])
        self.assertTrue(plan([dict(a, mountpoint='/other')], 1)['errors'])
        self.assertTrue(plan([disk('sdb')], 1, exclude=['/dev/sdb'])['errors'])

    def test_existing_only_lists_just_labelled_disks(self):
        mine = [disk('sdb', fstype='xfs', label='MINIODISK1', mountpoint='/mnt/miniodisk1'),
                disk('sdc', 200, fstype='xfs', label='MINIODISK20')]
        others = [OS_DISK, disk('sdd'), disk('sde', fstype='xfs'), disk('sdf', fstype='xfs', label='DATA'),
                  disk('sdg', fstype='ext4', label='MINIODISK3'), disk('sdh', fstype='xfs', label='MINIODISK4', pttype='gpt')]
        p = plan(mine + others, 1, existing_only=True, wipe=True)
        self.assertEqual([d['path'] for d in p['drives']], ['/dev/sdb', '/dev/sdc'])
        self.assertEqual((p['errors'], p['to_format']), ([], []))
        self.assertTrue(plan([dict(mine[0], mountpoint='/data')], 1, existing_only=True)['errors'])

    def test_mixed_sizes(self):
        p = plan([disk('sdb', 200), disk('sdc'), disk('sdd')], 2)
        self.assertEqual([d['path'] for d in p['drives']], ['/dev/sdc', '/dev/sdd'])

    def test_order(self):
        self.assertEqual(sorted(['sdaa', 'sdz', 'sdb'], key=natural), ['sdb', 'sdz', 'sdaa'])
        self.assertEqual(sorted(['nvme10n1', 'nvme2n1'], key=natural), ['nvme2n1', 'nvme10n1'])


class Layout(unittest.TestCase):
    def test_sets(self):
        # nodes, drives -> set size, parity, nodes down (read, write)
        for (n, d), want in {
            (4, 16): (16, 4, 1, 1), (4, 18): (12, 4, 1, 1), (4, 20): (16, 4, 1, 1), (4, 22): (8, 4, 2, 1),
            (6, 16): (12, 4, 2, 2), (6, 22): (12, 4, 2, 2), (8, 16): (16, 4, 2, 2), (8, 18): (16, 4, 2, 2),
            (4, 4): (16, 4, 1, 1), (4, 1): (4, 2, 2, 1),
        }.items():
            r = minio_layout(n, d)
            self.assertEqual((r['set_size'], r['parity'], r['nodes_down_read'], r['nodes_down_write']), want, (n, d))

    def test_host_pattern(self):
        self.assertEqual(minio_host_pattern(['minio02', 'minio01', 'minio03']), 'minio{01...03}')
        self.assertEqual(minio_host_pattern(['m%d.lab' % i for i in range(1, 13)]), 'm{1...12}.lab')
        self.assertEqual(minio_host_pattern(['m%02d' % i for i in range(1, 13)]), 'm{01...12}')
        for bad in (['minio01', 'minio03'], ['a1', 'b2'], ['alpha'], ['m01', 'm2']):
            with self.assertRaises(Exception):
                minio_host_pattern(bad)


if __name__ == '__main__':
    unittest.main()
