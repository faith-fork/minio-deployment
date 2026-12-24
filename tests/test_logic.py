"""python3 -m unittest discover tests   (needs ansible installed, touches no disks)"""
import os
import sys
import unittest

ROOT = os.path.join(os.path.dirname(os.path.abspath(__file__)), '..')
sys.path[:0] = [os.path.join(ROOT, 'library'), os.path.join(ROOT, 'filter_plugins')]
from minio_disk_plan import make_plan, natural  # noqa: E402
from minio_layout import best_drives, hostname_problem, minio_larger_choice, minio_layout, minio_outside_hosts, minio_pools, minio_resolve_drives, \
    minio_volume_info  # noqa: E402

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

    def test_existing_only_finds_drives_by_minio_paths(self):
        paths = minio_volume_info('http://n0{1...4}:9000/mnt/datadisk0{1...2}/minio')['paths']
        disks = [OS_DISK, disk('sdb', fstype='xfs', label='datadisk01', mountpoint='/mnt/datadisk01'),
                 disk('sdc', fstype='xfs', label='MINIODISK2', mountpoint='/mnt/datadisk02'),
                 disk('sdd', fstype='xfs', mountpoint='/mnt/datadisk03'), disk('sde')]
        p = plan(disks, 1, existing_only=True, data_paths=paths)
        self.assertEqual([(d['path'], d['label'], d['mount']) for d in p['drives']],
                         [('/dev/sdb', 'datadisk01', '/mnt/datadisk01'), ('/dev/sdc', 'MINIODISK2', '/mnt/datadisk02')])
        self.assertEqual(p['errors'], [])
        # data on the root filesystem must never select a disk
        root = [disk('sda', fstype='xfs', mountpoint='/')]
        self.assertEqual(plan(root, 1, existing_only=True, data_paths=['/data/minio'])['drives'], [])

    def test_preview_of_a_hand_built_cluster(self):
        paths = minio_volume_info('http://n{1...4}:9000/mnt/datadisk{1...4}/minio')['paths']
        disks = [OS_DISK] + [disk('sd' + c, 20 if i == 3 else 10, fstype='xfs', label='MINIODISK%d' % i,
                                  mountpoint='/mnt/datadisk%d' % i) for i, c in enumerate('bcde', 1)]
        p = plan(disks + [disk('sdf', fstype='xfs', mountpoint='/srv')], 3, data_paths=paths, assume_wiped=True)
        self.assertEqual((p['usable'], p['preview'], p['errors'], len(p['to_format'])), (3, True, [], 3))
        self.assertEqual([d['path'] for d in p['not_used']], ['/dev/sda', '/dev/sdf', '/dev/sdd'])
        # the real plan must not offer any of them
        real = plan(disks, 3, data_paths=paths)
        self.assertEqual((real['to_format'], real['preview'], bool(real['errors'])), ([], False, True))
        # drives already laid out by this playbook are kept, not previewed as blank
        own = [disk('sdb', fstype='xfs', label='MINIODISK1', mountpoint='/mnt/miniodisk1')]
        p = plan(own, 1, data_paths=['/mnt/miniodisk1/minio'], assume_wiped=True)
        self.assertEqual((p['drives'][0]['action'], p['preview']), ('keep', False))

    def test_mixed_sizes(self):
        p = plan([disk('sdb', 200), disk('sdc'), disk('sdd')], 2)
        self.assertEqual([d['path'] for d in p['drives']], ['/dev/sdc', '/dev/sdd'])

    def test_allow_larger(self):
        disks = [disk('sdb', 20), disk('sdc', 10), disk('sdd', 10), disk('sde', 5)]
        p = plan(disks, 3, allow_larger=True)
        self.assertEqual([d['path'] for d in p['drives']], ['/dev/sdc', '/dev/sdd', '/dev/sdb'])
        self.assertEqual((p['usable'], p['errors'], p['not_used'][0]['path']), (3, [], '/dev/sde'))
        self.assertEqual(plan(disks, 2, allow_larger=True)['spares'][0]['path'], '/dev/sdb')
        # a second run accepts the mixed sizes it chose
        done = [disk('sd' + c, s, fstype='xfs', label='MINIODISK%d' % i, mountpoint='/mnt/miniodisk%d' % i)
                for i, (c, s) in enumerate(zip('cdb', (10, 10, 20)), 1)]
        p = plan(done, 3, allow_larger=True)
        self.assertEqual((p['errors'], p['to_format']), ([], []))

    def test_four_servers_with_24_mixed_disks(self):
        names = ['sd' + c for c in 'bcdefghijklmnopqrstuvwxy']
        for odd in ({}, {'sdy': 20}, {'sdf': 19}):
            p = plan([OS_DISK] + [disk(n, odd.get(n, 10)) for n in names], 24, allow_larger=True)
            self.assertEqual((p['usable'], len(p['to_format']), p['errors']), (24, 24, []))
        self.assertEqual(best_drives(4, 24), 24)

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

    @staticmethod
    def pools(mixed=False, **groups):
        """pool1={'a1': 4} -> minio_pools(...); minio={...} alone means no pool groups"""
        drives = dict((h, {'minio_drives_per_node': d}) for g in groups.values() for h, d in g.items())
        g = dict((k, list(v)) for k, v in groups.items())
        g.setdefault('minio', list(drives))
        return minio_pools(g, drives, 'lab', mixed)

    def test_host_pattern(self):
        for names, want in (
            (['minio02', 'minio01', 'minio03'], 'minio{01...03}'),
            (['m%d.lab' % i for i in range(1, 13)], 'm{1...12}.lab'),
            (['m%02d' % i for i in range(1, 13)], 'm{01...12}'),
            (['node0%dCL2' % i for i in range(1, 5)], 'node{01...04}CL2'),
            (['dc1-r2-n%d' % i for i in range(3, 7)], 'dc1-r2-n{3...6}'),
        ):
            r = self.pools(minio=dict.fromkeys(names, 4))
            self.assertEqual((r['pools'][0]['pattern'], r['aliases'], r['problems']), (want, {}, []))
        for bad in (['minio01', 'minio03'], ['a1', 'b2'], ['alpha'], ['m01', 'm2'], ['m1', 'm01'], ['alpha', 'db7']):
            self.assertTrue(self.pools(minio=dict.fromkeys(bad, 4))['problems'], bad)

    def test_two_name_patterns(self):
        names = ['node0%dCL2' % i for i in range(1, 5)] + ['node0%dCL3' % i for i in range(1, 6)]
        self.assertIn('2 different patterns: node{01...04}CL2 (4 servers), node{01...05}CL3 (5 servers)',
                      hostname_problem(names))

    def test_mixed_names_opt_in(self):
        r = self.pools(mixed=True, minio={'db7': 4, 'alpha': 4})
        self.assertEqual(r['pools'][0]['pattern'], 'lab-pool1-node{1...2}')
        self.assertEqual(r['aliases'], {'alpha': 'lab-pool1-node1', 'db7': 'lab-pool1-node2'})

    def test_pools(self):
        one = dict.fromkeys(['node0%dCL2' % i for i in range(1, 5)], 16)
        two = dict.fromkeys(['node0%dCL3' % i for i in range(1, 6)], 18)
        r = self.pools(pool1=one, pool2=two)
        self.assertEqual([(p['pattern'], p['drives'], p['layout']['set_size']) for p in r['pools']],
                         [('node{01...04}CL2', 16, 16), ('node{01...05}CL3', 18, 15)])
        self.assertEqual(r['problems'], [])
        # parity comes from the first pool: 2 x 2 gives EC:2, also for the larger second pool
        r = self.pools(pool1={'a1': 2, 'a2': 2}, pool2={'b1': 8, 'b2': 8})
        self.assertEqual([p['layout']['parity'] for p in r['pools']], [2, 2])

    def test_pool_problems(self):
        a, b = {'a1': 8, 'a2': 8}, {'b1': 1, 'b2': 1}
        for groups in (dict(pool1=a, pool2=b),                      # second pool too small for EC:4
                       dict(pool1={'a1': 4, 'a2': 6}),              # uneven drives in one pool
                       dict(pool1=a, pool3=b),                      # gap
                       dict(pool1=a, minio={'a1': 8, 'a2': 8, 'x1': 8})):  # server without a pool
            self.assertTrue(self.pools(**groups)['problems'], groups)


class AutoDrives(unittest.TestCase):
    @staticmethod
    def resolve(usable, setting='auto', marks=None, labels=None, **groups):
        hv = dict((h, {'minio_drives_per_node': setting, 'cluster_mark': (marks or {}).get(h, {}),
                       'disk_probe': {'usable': n, 'drives': [{'index': i, 'action': 'keep'}
                                                              for i in (labels or {}).get(h, [])]}})
                  for h, n in usable.items())
        groups.setdefault('minio', list(usable))
        r = minio_resolve_drives(groups, hv)
        return dict((h, v['drives']) for h, v in r['hosts'].items()), r['problems']

    def test_best(self):
        for (nodes, available), want in {(4, 16): 16, (4, 18): 16, (4, 20): 20, (4, 22): 20, (4, 4): 4,
                                         (5, 22): 21, (5, 18): 18, (5, 4): 4, (6, 18): 18, (8, 22): 22}.items():
            self.assertEqual(best_drives(nodes, available), want, (nodes, available))

    def test_each_pool_uses_its_smallest_server(self):
        usable = {'a1': 20, 'a2': 18, 'a3': 22, 'a4': 19, 'b1': 5, 'b2': 4, 'b3': 6, 'b4': 4, 'b5': 9}
        got, problems = self.resolve(usable, pool1=['a1', 'a2', 'a3', 'a4'], pool2=['b1', 'b2', 'b3', 'b4', 'b5'])
        self.assertEqual((got['a3'], got['b5'], problems), (16, 4, []))

    def test_recorded_count_survives_a_dead_disk(self):
        usable = dict.fromkeys(['a1', 'a2', 'a3', 'a4'], 20)
        usable['a2'] = 3
        marks = {'a1': {'drives': 16}, 'a3': {'drives': 16}}
        self.assertEqual(self.resolve(usable, marks=marks)[0], dict.fromkeys(usable, 16))

    def test_existing_labels_win_over_spares(self):
        usable = dict.fromkeys(['a1', 'a2', 'a3', 'a4'], 6)
        self.assertEqual(self.resolve(usable, labels={'a1': [1, 2, 3, 4]})[0], dict.fromkeys(usable, 4))

    def test_problems(self):
        usable = dict.fromkeys(['a1', 'a2', 'a3', 'a4'], 8)
        self.assertTrue(self.resolve(usable, setting=6, marks={'a1': {'drives': 4}})[1])
        self.assertTrue(self.resolve(usable, setting='lots')[1])
        self.assertIn('a2', self.resolve(dict(usable, a2=0))[1][0])
        self.assertEqual(self.resolve(usable, setting=6), (dict.fromkeys(usable, 6), []))


class LargerDisks(unittest.TestCase):
    @staticmethod
    def choice(probes, marks=None, setting='auto'):
        hv = dict((h, {'minio_drives_per_node': setting, 'cluster_mark': (marks or {}).get(h, {}), 'disk_probe': p})
                  for h, p in probes.items())
        return minio_larger_choice({'minio': list(probes)}, hv)

    @staticmethod
    def probe(sizes):
        return plan([disk('sd' + c, s) for c, s in zip('bcdefghijklmnopqrstuvwxyz', sizes)], 999)

    def test_offer(self):
        ten = [10] * 24
        probes = {'n1': self.probe(ten), 'n2': self.probe(ten[1:] + [20]), 'n3': self.probe(ten + [20]),
                  'n4': self.probe(ten[1:] + [19])}
        r = self.choice(probes)
        self.assertTrue(r['offer'])
        self.assertIn('20 drives per server, sets of 16, EC:4, 75% usable, about 600 GiB', r['without'][0])
        self.assertIn('24 drives per server, sets of 16, EC:4, 75% usable, about 720 GiB', r['with'][0])
        self.assertFalse(self.choice(probes, marks={'n1': {'drives': 24}})['offer'])
        # interrupted after 'use': the saved count brings the larger disks back without asking
        self.assertTrue(self.choice(probes, marks={'n1': {'drives': 24}})['needed'])
        self.assertFalse(self.choice(probes, marks={'n1': {'drives': 20}})['needed'])
        self.assertTrue(self.choice(probes, setting=24)['offer'])

    def test_no_offer_when_it_does_not_help(self):
        same = self.probe([10] * 16)
        self.assertFalse(self.choice({'n1': same, 'n2': same, 'n3': same, 'n4': self.probe([10] * 16 + [20])})['offer'])
        small = self.probe([10] * 16 + [5])
        self.assertEqual([x['larger'] for x in small['irregular']], [False])
        self.assertFalse(self.choice(dict.fromkeys(['n1', 'n2', 'n3', 'n4'], small))['offer'])


class ExistingCluster(unittest.TestCase):
    def test_outside_hosts(self):
        volumes = 'http://node0{1...2}:9000/mnt/d{1...4}/minio http://node0{1...2}CL3:9000/mnt/d{1...6}/minio'
        inv = {'node01CL3': {'ansible_host': '192.0.2.1'}, 'node02CL3': {'ansible_host': '192.0.2.2'}}
        self.assertEqual(minio_outside_hosts(volumes, {'minio': list(inv)}, inv), ['node01', 'node02'])
        self.assertEqual(minio_outside_hosts('http://192.0.2.{1...2}/d', {'minio': list(inv)}, inv), [])
        self.assertEqual(minio_outside_hosts('/mnt/d{1...4}', {'minio': list(inv)}, inv), [])
        self.assertEqual(minio_volume_info('https://n{01...10}.lab:9000/d')['hosts'][-1], 'n10.lab')


if __name__ == '__main__':
    unittest.main()
