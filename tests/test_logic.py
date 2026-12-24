"""python3 -m unittest discover tests   (needs ansible installed, touches no disks)"""
import os
import sys
import unittest

ROOT = os.path.join(os.path.dirname(os.path.abspath(__file__)), '..')
sys.path[:0] = [os.path.join(ROOT, 'library'), os.path.join(ROOT, 'filter_plugins')]
from minio_disk import make_plan, natural, why_not  # noqa: E402
from minio_layout import best_drives, hostname_problem, minio_larger_choice, minio_layout, minio_membership, minio_pools, minio_resolve_drives, \
    minio_servers, minio_volume_info  # noqa: E402

GB = 1024 ** 3


def disk(name, size=100, **kw):
    return dict(dict(name=name, path='/dev/' + name, type='disk', size=size * GB, serial='serial-' + name), **kw)


OS_DISK = disk('sda', 50, pttype='gpt', children=[{'name': 'sda1'}])


def letters(n):
    return ['sd' + c for c in 'bcdefghijklmnopqrstuvwxyz'][:n]


def plan(disks, drives, **kw):
    return make_plan(disks, drives, 'MINIODISK', '/mnt/miniodisk', **kw)



class DiskIdentity(unittest.TestCase):
    ID = {'wwn': '0x5000', 'serial': 'A', 'model': 'M', 'size': 100 * GB, 'diskseq': '7', 'boot_id': 'b', 'fs_uuid': ''}

    def fresh(self, identity=None, **kw):
        return disk('sdb', serial='A', wwn='0x5000', identity=dict(self.ID, **(identity or {})), **kw)

    def why(self, now, operation='format', plan_wipe=False, others=(), **expect):
        want = plan([self.fresh()], 1)['drives'][0]
        return ' '.join(why_not(operation, dict(want, **expect), [now] + list(others), 'MINIODISK', '/mnt/miniodisk', plan_wipe))

    def test_unchanged_disk(self):
        self.assertEqual(self.why(self.fresh()), '')

    def test_every_part_of_the_identity_counts(self):
        for key in self.ID:
            self.assertIn(key + ' changed', self.why(self.fresh({key: 'other'})), key)
            self.assertIn(key + ' changed', self.why(self.fresh({key: ''}, **{})) if self.ID[key] else key + ' changed')

    def test_state_changes(self):
        for change in ({'fstype': 'xfs'}, {'signatures': ['LVM2_member']}, {'pttype': 'gpt'}, {'mountpoint': '/x'}, {'ro': True},
                       {'holders': ['dm-0']}, {'unreadable': 'I/O error'}, {'type': 'part'}):
            for wipe in (False, True):
                self.assertNotEqual(self.why(self.fresh(**change), plan_wipe=wipe), '', (change, wipe))

    def test_gone_unplanned_or_unidentified(self):
        self.assertIn('no longer there', self.why(disk('sdc')))
        self.assertIn('not planned', self.why(self.fresh(), action='keep'))
        self.assertIn('not planned', self.why(self.fresh(), preview=True))
        self.assertIn('does not identify', self.why(self.fresh(), identity={}))
        self.assertIn('already on /dev/sdc', self.why(self.fresh(), others=[disk('sdc', label='MINIODISK1')]))

    def test_wipe(self):
        def now(**kw):
            return self.fresh({'fs_uuid': 'u'}, **dict(dict(fstype='xfs', label='MINIODISK1'), **kw))
        want = plan([now(mountpoint='/mnt/miniodisk1')], 1, existing_only=True)['drives'][0]

        def why(operation, d):
            return ' '.join(why_not(operation, want, [d], 'MINIODISK', '/mnt/miniodisk'))
        self.assertEqual((why('verify', now(mountpoint='/mnt/miniodisk1')), why('wipe', now())), ('', ''))
        self.assertIn('mounted', why('wipe', now(mountpoint='/mnt/miniodisk1')))
        self.assertIn('mounted', why('verify', now(mountpoint='/other')))
        for change in ({'label': 'MINIODISK2'}, {'label': None}, {'fstype': 'ext4'}, {'signatures': ['xfs', 'LVM2_member']}):
            self.assertNotEqual(why('wipe', now(**change)), '', change)
        self.assertIn('fs_uuid', ' '.join(why_not('wipe', want, [self.fresh({'fs_uuid': 'v'}, fstype='xfs', label='MINIODISK1')],
                                                  'MINIODISK', '/mnt/miniodisk')))

    def test_disks_that_cannot_be_told_apart_are_not_used(self):
        self.assertIn('no WWN', plan([disk('sdb', serial='')], 1)['not_used'][0]['reason'])
        self.assertEqual(plan([disk('sdb', serial='', identity={'diskseq': '9'})], 1)['usable'], 1)
        self.assertEqual(plan([disk('sdb', serial='S'), disk('sdc', serial='S')], 1)['usable'], 0)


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

    def test_protected_contents_refused_with_and_without_wipe(self):
        kinds = ['LVM2_member', 'linux_raid_member', 'isw_raid_member', 'ddf_raid_member', 'crypto_LUKS', 'zfs_member',
                 'btrfs', 'swap', 'ceph_bluestore', 'drbd', 'gpt', 'xfs_external_log', 'conflicting signatures', 'never heard of']
        for kind in kinds:
            for key in ('fstype', 'signature', 'signatures'):   # whichever tool finds it
                d = disk('sdb', **{key: [kind] if key == 'signatures' else kind})
                for wipe in (False, True):
                    p = plan([d], 1, wipe=wipe)
                    self.assertEqual((p['to_format'], p['usable']), ([], 0), (kind, key, wipe))
                    self.assertIn('protected', p['not_used'][0]['reason'])

    def test_ambiguous_and_unreadable_refused_with_and_without_wipe(self):
        for d in (disk('sdb', fstype='xfs', signature='ext4'), disk('sdb', fstype='xfs', signatures=['ext4', 'xfs']),
                  disk('sdb', fstype='xfs', signatures=['linux_raid_member', 'xfs']), disk('sdb', unreadable='I/O error'),
                  disk('sdb', fstype='xfs', unreadable='blkid rc=4')):
            for wipe in (False, True):
                self.assertEqual(plan([d], 1, wipe=wipe)['to_format'], [], (d, wipe))

    def test_wipe_accepts_only_old_plain_filesystems(self):
        for kind in ('xfs', 'ext2', 'ext3', 'ext4'):
            d = disk('sdb', fstype=kind, signature=kind, signatures=[kind])
            self.assertEqual(plan([d], 1)['to_format'], [])
            self.assertEqual([x['had'] for x in plan([d], 1, wipe=True)['to_format']], [kind])

    def test_tools_that_disagree_are_refused_with_and_without_wipe(self):
        def seen(lsblk, blkid, wipefs):
            return disk('sdb', fstype=blkid or lsblk or None, signature=blkid or None, signatures=[wipefs] if wipefs else [],
                        seen={'lsblk': lsblk, 'blkid': blkid, 'wipefs': wipefs})
        for kind in ('xfs', 'ext2', 'ext3', 'ext4'):
            for tools in ((kind, '', ''), ('', kind, ''), ('', '', kind), (kind, kind, ''), (kind, '', kind), ('', kind, kind)):
                for wipe in (False, True):
                    p = plan([seen(*tools)], 1, wipe=wipe)
                    self.assertEqual((p['to_format'], p['usable']), ([], 0), (tools, wipe))
                    self.assertIn('the tools disagree', p['not_used'][0]['reason'])
            self.assertEqual(plan([seen(kind, kind, kind)], 1, wipe=True)['usable'], 1)
        self.assertEqual(plan([seen('', '', '')], 1)['usable'], 1)

    def test_labelled_drive_with_a_second_signature_is_an_error(self):
        d = disk('sdb', fstype='xfs', label='MINIODISK1', signatures=['linux_raid_member', 'xfs'])
        self.assertIn('also holds linux_raid_member', plan([d], 1)['errors'][0])
        p = plan([d], 1, existing_only=True)
        self.assertTrue(p['errors'] and not p['drives'])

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
    def test_volume_info(self):
        self.assertEqual(minio_volume_info('https://n{01...10}.lab:9000/d')['hosts'][-1], 'n10.lab')


class Membership(unittest.TestCase):
    """The inventory must hold exactly the servers of the existing cluster"""
    IPS = {'alpha': '192.0.2.1', 'bravo': '192.0.2.2', 'db7': '192.0.2.3', 'zulu': '192.0.2.4'}
    ALIASES = {'lab-pool1-node%d' % i: [ip] for i, ip in enumerate(sorted(IPS.values()), 1)}
    VOLUMES = 'http://lab-pool1-node{1...4}:9000/mnt/miniodisk{1...4}/minio'

    def setUp(self):
        self.full = minio_servers(*self.inventory(self.IPS))

    @staticmethod
    def inventory(ips, **facts):
        return {'minio': list(ips)}, dict((h, dict(facts, ansible_host=ip)) for h, ip in ips.items())

    def check(self, ips, record=None, selected=None, **facts):
        groups, hostvars = self.inventory(ips, **facts)
        r = minio_membership(groups, hostvars, record or {}, selected or list(ips), 'lab')
        return ' '.join(r['missing']), ' '.join(r['problems'])

    def only(self, *names):
        return dict((h, self.IPS[h]) for h in names)

    def test_new_and_complete_clusters_pass(self):
        self.assertEqual(self.check(self.IPS), ('', ''))
        mark = {'drives': 4, 'servers': self.full}
        for record in ({}, {'nodes': list(self.IPS.values())}, {'servers': self.full}):
            self.assertEqual(self.check(self.IPS, record, cluster_mark=mark, existing_volumes=self.VOLUMES,
                                        volume_ips=self.ALIASES), ('', ''))

    def test_partial_inventory_with_generated_aliases(self):
        three = self.only('alpha', 'bravo', 'db7')
        # each source of truth is enough on its own
        for case in ({'record': {'servers': self.full}}, {'record': {'nodes': list(self.IPS.values())}},
                     {'cluster_mark': {'drives': 4, 'servers': self.full}},
                     {'existing_volumes': self.VOLUMES, 'volume_ips': self.ALIASES}):
            missing, problems = self.check(three, **case)
            self.assertIn('192.0.2.4', missing, case)
            self.assertEqual(problems, '')

    def test_alias_is_never_trusted_by_its_name(self):
        # does not resolve and no record: unknown
        self.assertIn('cannot tell', self.check(self.IPS, existing_volumes=self.VOLUMES)[0])
        # /etc/hosts lost, but a record matches the whole inventory
        self.assertEqual(self.check(self.IPS, {'servers': self.full}, existing_volumes=self.VOLUMES), ('', ''))
        # a record matches, but the volumes name one more server
        self.assertIn('cannot tell', self.check(self.IPS, {'servers': self.full},
                                                existing_volumes=self.VOLUMES.replace('4}:', '5}:'))[0])
        # the alias points at a server that is not in the inventory
        moved = dict(self.ALIASES, **{'lab-pool1-node4': ['192.0.2.99']})
        self.assertIn('192.0.2.99', self.check(self.IPS, existing_volumes=self.VOLUMES, volume_ips=moved)[0])

    def test_unresolved_aliases_must_be_the_recorded_ones(self):
        """The number of aliases is right each time, and none of them resolves"""
        record = {'servers': self.full}

        def why(nodes, record=record, ips=self.IPS, **facts):
            volumes = ' '.join('http://%s:9000/mnt/miniodisk{1...4}/minio' % n for n in nodes)
            return self.check(ips, record, existing_volumes=volumes, **facts)
        right = ['lab-pool1-node%d' % i for i in (1, 2, 3, 4)]
        self.assertEqual(why(right), ('', ''))
        self.assertEqual(why(right, {}, cluster_mark=dict(record, drives=4)), ('', ''))
        for wrong in ('lab-pool1-node99', 'lab-pool1-node5', 'lab-pool1-node0', 'lab-pool1-node04', 'lab-pool2-node4'):
            for i in range(4):
                nodes = right[:i] + [wrong] + right[i + 1:]
                self.assertIn('cannot tell which servers these are: %s.' % wrong, why(nodes)[0], nodes)
        # the other three resolve
        some = dict((n, self.ALIASES[n]) for n in right[:3])
        self.assertEqual(why(right, volume_ips=some), ('', ''))
        self.assertIn('node99', why(right[:3] + ['lab-pool1-node99'], volume_ips=some)[0])
        # node4 resolves to the server that node1 stands for, so zulu is not in the volumes
        self.assertIn('are the same server, alpha', why(right, volume_ips={'lab-pool1-node4': ['192.0.2.1']})[1])
        # fewer than recorded, also when only this machine has the record
        self.assertIn('does not include zulu', why(right[:3])[1])
        # an old record holds only IPs, which does not prove who node1 is
        self.assertIn('cannot tell', why(right, {'nodes': list(self.IPS.values())})[0])
        # a record that does not match the inventory proves nothing
        self.assertIn('cannot tell', why(right, {'servers': dict(self.full, other={'ip': '192.0.2.9', 'pool': 'pool1'})})[0])

    def test_unresolved_aliases_in_two_pools(self):
        groups, hostvars = self.inventory(self.IPS)
        groups.update(pool1=['zulu', 'bravo'], pool2=['alpha', 'db7'])
        record = {'servers': minio_servers(groups, hostvars)}
        for volumes, ok in (('http://lab-pool{1...2}-node{1...2}:9000/d', True), ('http://lab-pool1-node{1...4}:9000/d', False),
                            ('http://lab-pool{2...3}-node{1...2}:9000/d', False)):
            for h in hostvars:
                hostvars[h]['existing_volumes'] = volumes
            r = minio_membership(groups, hostvars, record, list(self.IPS), 'lab')
            self.assertEqual((r['missing'], r['problems']) == ([], []), ok, volumes)

    def test_same_count_different_server(self):
        swapped = dict(self.only('alpha', 'bravo', 'db7'), other='192.0.2.9')
        missing, problems = self.check(swapped, {'servers': self.full})
        self.assertIn('zulu (192.0.2.4)', missing)
        self.assertIn('other (192.0.2.9) is in the inventory but not part', problems)

    def test_unexpected_server(self):
        five = dict(self.IPS, extra='192.0.2.5')
        for case in ({'record': {'servers': self.full}}, {'record': {'nodes': list(self.IPS.values())}},
                     {'cluster_mark': {'drives': 4, 'servers': self.full}},
                     {'cluster_mark': {'drives': 4}, 'existing_volumes': self.VOLUMES, 'volume_ips': self.ALIASES}):
            self.assertIn('extra', self.check(five, **case)[1], case)

    def test_name_ip_and_pool_must_agree(self):
        self.assertIn('has IP 192.0.2.4', self.check(dict(self.IPS, zulu='192.0.2.40'), {'servers': self.full})[1])
        renamed = dict(self.only('alpha', 'bravo', 'db7'), yankee='192.0.2.4')
        self.assertIn('calls it yankee', self.check(renamed, {'servers': self.full})[1])
        groups, hostvars = self.inventory(self.IPS)
        groups.update(pool1=['alpha', 'bravo'], pool2=['db7', 'zulu'])
        record = {'servers': minio_servers(groups, hostvars)}
        self.assertEqual(minio_membership(groups, hostvars, record, list(self.IPS), 'lab')['problems'], [])
        groups.update(pool1=['alpha', 'db7'], pool2=['bravo', 'zulu'])
        self.assertIn('belongs to pool', ' '.join(minio_membership(groups, hostvars, record, list(self.IPS), 'lab')['problems']))

    def test_duplicate_identities(self):
        self.assertIn('same IP address twice: bravo, zulu', self.check(dict(self.IPS, zulu='192.0.2.2'))[1])
        self.assertIn('same name twice', self.check(dict(self.IPS, ZULU='192.0.2.8'))[1])
        twice = dict(self.ALIASES, **{'lab-pool1-node4': ['192.0.2.3']})
        self.assertIn('are the same server, db7', self.check(self.IPS, existing_volumes=self.VOLUMES, volume_ips=twice)[1])

    def test_limit_is_refused(self):
        self.assertIn('leaves out zulu', self.check(self.IPS, selected=['alpha', 'bravo', 'db7'])[1])

    def test_real_names(self):
        ips = {'n1': '192.0.2.1', 'n2': '192.0.2.2'}
        volumes = 'http://n{1...2}.lab.local:9000/d'
        self.assertEqual(self.check(ips, existing_volumes=volumes), ('', ''))
        self.assertIn('n3', self.check(ips, existing_volumes='http://n{1...3}:9000/d')[0])
        self.assertEqual(self.check(ips, existing_volumes='http://192.0.2.{1...2}:9000/d'), ('', ''))
        self.assertEqual(self.check(ips, existing_volumes='/mnt/d{1...4}'), ('', ''))
        # same name, but there it means another machine
        self.assertIn('n2 is 192.0.2.77', self.check(ips, existing_volumes='http://n{1...2}:9000/d',
                                                     volume_ips={'n2': ['192.0.2.77']})[0])

    def test_unknown_membership(self):
        self.assertIn('nothing records', self.check(self.IPS, cluster_mark={'drives': 4})[0])



if __name__ == '__main__':
    unittest.main()
