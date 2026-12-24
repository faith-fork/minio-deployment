"""Runs the real task files through ansible-playbook, on this machine only, with made-up servers.

python3 -m unittest discover tests   (skipped without ansible-playbook)
"""
import json
import os
import shutil
import stat
import subprocess
import tempfile
import unittest

import yaml

ROOT = os.path.realpath(os.path.join(os.path.dirname(os.path.abspath(__file__)), '..'))


@unittest.skipUnless(shutil.which('ansible-playbook'), 'needs ansible-playbook')
class PlaybookTest(unittest.TestCase):
    def setUp(self):
        self.dir = tempfile.mkdtemp()
        self.addCleanup(shutil.rmtree, self.dir)
        for name in ('tasks', 'templates', 'roles', 'library', 'filter_plugins'):
            os.symlink(os.path.join(ROOT, name), os.path.join(self.dir, name))
        shutil.copy(os.path.join(ROOT, 'ansible.cfg'), self.dir)
        os.makedirs(os.path.join(self.dir, 'inv', 'group_vars'))
        shutil.copy(os.path.join(ROOT, 'inventories/lab/group_vars/all.yml'), os.path.join(self.dir, 'inv/group_vars'))
        self.hosts({'alpha': '192.0.2.1'})

    def path(self, *parts):
        return os.path.join(self.dir, *parts)

    def hosts(self, ips):
        hosts = dict((h, {'ansible_host': ip, 'ansible_connection': 'local'}) for h, ip in ips.items())
        with open(self.path('inv/hosts.yml'), 'w') as f:
            json.dump({'all': {'children': {'minio': {'hosts': hosts}}}}, f)

    def play(self, tasks, extra=None, args=(), env=None, **play):
        """Returns (exit code, output with all white space collapsed)"""
        with open(self.path('play.yml'), 'w') as f:
            json.dump([dict({'hosts': 'minio', 'gather_facts': False, 'any_errors_fatal': True, 'tasks': tasks}, **play)], f)
        extra = dict({'minio_cluster_name': 'lab', 'ansible_become': False}, **(extra or {}))
        p = subprocess.run(['ansible-playbook', '-i', 'inv', 'play.yml', '-e', json.dumps(extra)] + list(args),
                           cwd=self.dir, env=dict(os.environ, ANSIBLE_NOCOLOR='1', **(env or {})), stdin=subprocess.DEVNULL,
                           stdout=subprocess.PIPE, stderr=subprocess.STDOUT, universal_newlines=True)
        return p.returncode, ' '.join(p.stdout.split())


class DestroyUnmanagedDisks(PlaybookTest):
    """destroy-lab.yml with minio_manage_disks: false (M-01)"""
    def tasks(self, *names):
        with open(os.path.join(ROOT, 'destroy-lab.yml')) as f:
            plays = yaml.safe_load(f)
        found = dict((t['name'], t) for p in plays for t in p.get('tasks', []))
        return [found[n] for n in names]

    def test_skipped_plan_does_not_fail_the_loops(self):
        tasks = self.tasks('Find MinIO drives (read-only)', 'Check that no drive has changed since it was confirmed',
                           'Unmount and wipe MinIO drives')
        rc, out = self.play(tasks + [{'debug': {'msg': 'drives known: {{ destroy_plan.drives is defined }}'}}],
                            {'minio_manage_disks': False, 'existing_volumes': ''})
        self.assertEqual(rc, 0, out)
        self.assertIn('drives known: False', out)
        self.assertIn('skipped=3', out)

    def test_removes_only_the_minio_folders(self):
        for name in ('d1/minio/bucket', 'd2/minio', 'd1/other', 'd3/minio'):
            os.makedirs(self.path(name))
        rc, out = self.play(self.tasks("Delete data from drives this playbook does not manage"),
                            {'minio_manage_disks': False, 'minio_mount_prefix': self.path('d'), 'minio_drives_per_node': 2})
        self.assertEqual(rc, 0, out)
        left = [n for n in ('d1/minio', 'd2/minio', 'd1/other', 'd3/minio') if os.path.exists(self.path(n))]
        self.assertEqual(left, ['d1/other', 'd3/minio'])


class CheckCluster(PlaybookTest):
    """tasks/check-cluster.yml with a cluster of four, addressed by generated aliases"""
    IPS = {'alpha': '192.0.2.1', 'bravo': '192.0.2.2', 'db7': '192.0.2.3', 'zulu': '192.0.2.4'}

    def check(self, names, servers=True, volumes='', args=(), env=None, **extra):
        self.hosts(dict((h, self.IPS.get(h, '192.0.2.9')) for h in names))
        mark = {'name': 'lab', 'id': 'abc', 'drives': 4}
        if servers:
            mark['servers'] = dict((h, {'ip': ip, 'pool': 'pool1'}) for h, ip in self.IPS.items())
        with open(self.path('id.json'), 'w') as f:
            json.dump(mark, f)
        return self.play([{'import_tasks': 'tasks/check-cluster.yml'}, {'debug': {'msg': 'GUARDS PASSED'}}],
                         dict({'cluster_id_file': self.path('id.json'), 'cluster_record_file': self.path('none.json'),
                               'found_drives': [], 'minio_state': 'active', 'existing_volumes': volumes}, **extra), args, env)

    def refused(self, result, text):
        self.assertNotEqual(result[0], 0, result[1])
        self.assertIn(text, result[1])
        self.assertNotIn('GUARDS PASSED', result[1])

    def test_complete_inventory(self):
        rc, out = self.check(self.IPS)
        self.assertEqual(rc, 0, out)

    def test_three_of_four(self):
        self.refused(self.check(['alpha', 'bravo', 'db7']), 'zulu (192.0.2.4) is part of the cluster but not in the inventory')

    def test_three_of_four_known_only_by_alias(self):
        self.refused(self.check(['alpha', 'bravo', 'db7'], servers=False,
                                volumes='http://lab-pool1-node{1...4}:9000/mnt/miniodisk{1...4}/minio'), 'cannot tell')

    def test_known_only_by_alias_and_resolved(self):
        """getent is replaced, because the aliases must not be added to this machine's /etc/hosts"""
        os.makedirs(self.path('bin'))
        with open(self.path('bin/getent'), 'w') as f:
            f.write('#!/bin/sh\nn=${2#lab-pool1-node}\nfor t in STREAM DGRAM RAW; do echo "192.0.2.$n     $t $2"; done\n')
        os.chmod(self.path('bin/getent'), stat.S_IRWXU)
        env = {'PATH': self.path('bin') + os.pathsep + os.environ['PATH']}
        volumes = 'http://lab-pool1-node{1...4}:9000/mnt/miniodisk{1...4}/minio'
        rc, out = self.check(self.IPS, servers=False, volumes=volumes, env=env)
        self.assertEqual(rc, 0, out)
        self.refused(self.check(['alpha', 'bravo', 'db7'], servers=False, volumes=volumes, env=env),
                     'lab-pool1-node4 (192.0.2.4) is not in the inventory')

    def test_unresolved_alias_that_was_never_recorded(self):
        volumes = 'http://lab-pool1-node{1...%d}:9000/mnt/miniodisk{1...4}/minio'
        rc, out = self.check(self.IPS, volumes=volumes % 4)
        self.assertEqual(rc, 0, out)
        other = 'http://lab-pool1-node99:9000/mnt/miniodisk{1...4}/minio'
        for destroying in (False, True):
            self.refused(self.check(self.IPS, volumes=volumes % 3 + ' ' + other, destroying=destroying),
                         'cannot tell which servers these are: lab-pool1-node99')

    def test_unexpected_and_limited(self):
        self.refused(self.check(list(self.IPS) + ['extra']), 'extra (192.0.2.9) is in the inventory but not part')
        self.refused(self.check(self.IPS, args=['--limit', 'alpha,bravo,db7']), 'leaves out zulu')

    def test_override_only_for_destroy(self):
        three = ['alpha', 'bravo', 'db7']
        self.refused(self.check(three, minio_ignore_outside_servers=True), 'zulu')
        rc, out = self.check(three, minio_ignore_outside_servers=True, destroying=True)
        self.assertEqual(rc, 0, out)
        self.refused(self.check(three + ['extra'], minio_ignore_outside_servers=True, destroying=True), 'extra')



TOOLS = ('blkid', 'wipefs', 'mkfs.xfs', 'mkfs.ext4', 'mkswap')


@unittest.skipUnless(all(shutil.which(t) for t in TOOLS), 'needs ' + ', '.join(TOOLS))
class DiskTest(PlaybookTest):
    """Image files stand in for disks. Only lsblk is replaced; blkid, wipefs and mkfs are the real tools."""
    def setUp(self):
        super(DiskTest, self).setUp()
        os.makedirs(self.path('bin'))
        self.disks = {}
        with open(self.path('bin/lsblk'), 'w') as f:
            f.write('#!/bin/sh\ncat "%s"\n' % self.path('lsblk.json'))
        os.chmod(self.path('bin/lsblk'), stat.S_IRWXU)
        self.env = {'PATH': self.path('bin') + os.pathsep + os.environ['PATH']}

    def disk(self, name, mb=320, make=None, write=(), **facts):
        """make: command that prepares the image. write: (offset, bytes) pairs"""
        path = self.path(name)
        with open(path, 'wb') as f:
            f.truncate(mb * 1024 ** 2)
            for offset, data in write:
                f.seek(offset)
                f.write(data)
        if make:
            subprocess.run(make + [path], check=True, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
        self.disks[name] = dict({'name': name, 'kname': 'zz-' + name, 'path': path, 'type': 'disk', 'size': mb * 1024 ** 2,
                                 'serial': 'serial-' + name}, **facts)
        self.lsblk()
        return path

    def lsblk(self):
        """Every disk shows the filesystem that the real lsblk would show, unless a test sets 'lsblk_says'"""
        out = []
        for d in self.disks.values():
            p = subprocess.run(['blkid', '-p', '-o', 'value', '-s', 'TYPE', d['path']], stdout=subprocess.PIPE,
                               stderr=subprocess.DEVNULL, universal_newlines=True)
            out.append(dict(d, fstype=d.get('lsblk_says', p.stdout.strip()) or None))
        with open(self.path('lsblk.json'), 'w') as f:
            json.dump({'blockdevices': out}, f)

    def plan(self, **args):
        args = dict({'drives': 1, 'min_size_gb': 0}, **args)
        rc, out = self.play([{'minio_disk': args, 'register': 'p'},
                             {'copy': {'content': '{{ p | to_json }}', 'dest': self.path('plan.json')}}], env=self.env)
        self.assertEqual(rc, 0, out)
        with open(self.path('plan.json')) as f:
            return json.load(f)


# Superblocks written by hand, so that the tests need neither mdadm nor lvm nor cryptsetup
LVM = [(512, b'LABELONE' + b'\1'.ljust(8, b'\0') + b'\0' * 4 + b'\x20\0\0\0' + b'LVM2 001' + b'A' * 32)]
# version 1.2: magic, major version, name and layout fields, then super_offset (8 sectors) at byte 144
MDRAID = [(4096, (b'\xfc\x4e\x2b\xa9\1\0\0\0'.ljust(16, b'\0') + b'R' * 16).ljust(144, b'\0') + b'\x08'.ljust(8, b'\0'))]
LUKS = [(0, b'LUKS\xba\xbe\0\1')]


class DiskContents(DiskTest):
    def test_real_signatures(self):
        self.disk('blank')
        self.disk('xfs', make=['mkfs.xfs', '-q'])
        self.disk('ext4', make=['mkfs.ext4', '-q', '-F'])
        self.disk('swap', make=['mkswap'])
        self.disk('lvm', write=LVM)
        self.disk('luks', write=LUKS)
        self.disk('mdraid', write=MDRAID)
        self.disk('gone')
        os.remove(self.path('gone'))
        with open(self.disk('mixed', make=['mkfs.xfs', '-q']), 'r+b') as f:     # xfs, and an LVM label behind it
            f.seek(LVM[0][0])
            f.write(LVM[0][1])
        for wipe, usable in ((False, ['blank']), (True, ['blank', 'ext4', 'xfs'])):
            p = self.plan(drives=len(usable), wipe=wipe)
            self.assertEqual(sorted(os.path.basename(d['path']) for d in p['to_format']), usable)
            self.assertEqual((p['spares'], p['errors']), ([], []))
            why = dict((os.path.basename(d['path']), d['reason']) for d in p['not_used'])
            for name, text in (('swap', 'swap'), ('lvm', 'LVM2_member'), ('luks', 'crypto_LUKS'), ('mdraid', 'linux_raid_member'),
                               ('gone', 'cannot be read'), ('mixed', 'LVM2_member, xfs')):
                self.assertIn(text, why[name])

    def test_failing_tools_make_a_disk_unusable(self):
        self.disk('blank')
        for tool, body in (('blkid', 'exit 4'), ('blkid', 'exit 0'), ('wipefs', 'exit 1'), ('wipefs', 'echo garbage'),
                           ('wipefs', 'echo 0x0,,,')):
            with open(self.path('bin', tool), 'w') as f:
                f.write('#!/bin/sh\n%s\n' % body)
            os.chmod(self.path('bin', tool), stat.S_IRWXU)
            p = self.plan(wipe=True)
            os.remove(self.path('bin', tool))
            self.assertEqual(p['to_format'], [], (tool, body))
            self.assertIn('cannot be read', p['not_used'][0]['reason'])

    def test_tools_that_disagree(self):
        """One tool sees an old filesystem that the others do not, or misses one that they see: refused, also with wipe"""
        for make in (['mkfs.xfs', '-q'], ['mkfs.ext4', '-q', '-F']):
            kind = make[0].split('.')[1]
            for tool, says, real in (('blkid', 'exit 2', True), ('wipefs', 'exit 0', True), ('lsblk', '', True),
                                     ('blkid', 'echo TYPE=' + kind, False), ('wipefs', 'echo 0x0,,,' + kind, False),
                                     ('lsblk', kind, False)):
                with self.subTest(kind=kind, tool=tool, real=real):
                    self.disks = {}
                    self.disk('sdb', make=make if real else None, **({'lsblk_says': says} if tool == 'lsblk' else {}))
                    if tool != 'lsblk':
                        with open(self.path('bin', tool), 'w') as f:
                            f.write('#!/bin/sh\n%s\n' % says)
                        os.chmod(self.path('bin', tool), stat.S_IRWXU)
                    plans = [self.plan(wipe=wipe) for wipe in (False, True)]
                    if tool != 'lsblk':
                        os.remove(self.path('bin', tool))
                    for p in plans:
                        self.assertEqual((p['to_format'], p['usable']), ([], 0))
                        self.assertIn('the tools disagree', p['not_used'][0]['reason'])
        self.disks = {}
        self.disk('sdb', make=['mkfs.xfs', '-q'])       # all three agree
        self.assertEqual(len(self.plan(wipe=True)['to_format']), 1)

    def test_bad_lsblk_output_stops(self):
        self.disk('blank')
        for text in ('', 'garbage', '{}', '{"blockdevices": [{"name": "x"'):
            with open(self.path('lsblk.json'), 'w') as f:
                f.write(text)
            rc, out = self.play([{'minio_disk': {'drives': 1}}], env=self.env)
            self.assertNotEqual(rc, 0, out)
            self.assertIn('Cannot list the disks', out)



class DiskChangesAfterConfirmation(DiskTest):
    """Plan, then change a disk, then run the real format and wipe tasks on the old plan"""
    MB = 1100

    def head(self, name):
        with open(self.path(name), 'rb') as f:
            return f.read(4 * 1024 ** 2)

    def run_after(self, change, tasks, **plan):
        """Two drives are planned; change runs between the plan and the tasks"""
        p = self.plan(drives=2, min_size_gb=1, mount_prefix=self.path('mnt'), **plan)
        self.assertEqual((len(p['drives']), p['errors']), (2, []))
        change()
        self.lsblk()
        return p, self.play(tasks, dict({'disk_plan': p, 'destroy_plan': p, 'minio_mount_prefix': self.path('mnt')},
                                        minio_wipe_disks=plan.get('wipe', False)), env=self.env)

    FORMAT = [{'include_role': {'name': 'storage', 'tasks_from': 'format.yml'}}]
    WIPE = [{'include_tasks': 'tasks/destroy-disk.yml', 'loop': '{{ destroy_plan.drives }}', 'loop_control': {'loop_var': 'drive'}}]

    def test_unchanged_disks_are_formatted_then_wiped(self):
        self.disk('sdb', self.MB)
        self.disk('sdc', self.MB, make=['mkfs.ext4', '-q', '-F'])
        p, (rc, out) = self.run_after(lambda: None, self.FORMAT, wipe=True)
        self.assertEqual(rc, 0, out)
        for d in p['drives']:
            label = subprocess.check_output(['blkid', '-p', '-o', 'value', '-s', 'LABEL', d['path']], universal_newlines=True)
            self.assertEqual(label.strip(), d['label'])
        p, (rc, out) = self.run_after(lambda: None, self.WIPE, existing_only=True)
        self.assertEqual(rc, 0, out)
        self.assertEqual([subprocess.call(['blkid', '-p', d['path']]) for d in p['drives']], [2, 2])

    def test_format_stops_and_writes_to_no_disk(self):
        def lvm():
            with open(self.path('sdc'), 'r+b') as f:
                f.seek(LVM[0][0])
                f.write(LVM[0][1])
        changes = {
            'replaced': lambda: self.disks['sdc'].update(serial='another'),
            'names swapped': lambda: (self.disks['sdb'].update(serial='serial-sdc'), self.disks['sdc'].update(serial='serial-sdb')),
            'resized': lambda: self.disks['sdc'].update(size=2 * 1024 ** 3),
            'removed': lambda: self.disks.pop('sdc'),
            'mounted': lambda: self.disks['sdc'].update(mountpoint='/data'),
            'partitioned': lambda: self.disks['sdc'].update(pttype='gpt'),
            'got a filesystem': lambda: subprocess.run(['mkfs.ext4', '-q', '-F', self.path('sdc')], check=True),
            'got LVM': lvm,
        }
        for name, change in changes.items():
            for wipe in (False, True):
                with self.subTest(change=name, wipe=wipe):
                    self.disks = {}
                    self.disk('sdb', self.MB)
                    self.disk('sdc', self.MB)
                    seen = {}
                    p, (rc, out) = self.run_after(lambda: (change(), seen.update(sdb=self.head('sdb'), sdc=self.head('sdc'))),
                                                  self.FORMAT, wipe=wipe)
                    self.assertNotEqual(rc, 0, out)
                    self.assertIn('Refusing to format', out)
                    self.assertEqual((self.head('sdb'), self.head('sdc')), (seen['sdb'], seen['sdc']))

    def test_wipe_stops_before_the_changed_disk(self):
        def another_filesystem():       # same name, size, serial number and label
            subprocess.run(['mkfs.xfs', '-q', '-f', '-L', 'MINIODISK1', self.path('sdb')], check=True)
        for name, change in {'replaced': lambda: self.disks['sdb'].update(serial='another'),
                             'tools disagree': lambda: self.disks['sdb'].update(lsblk_says=''),
                             'new filesystem': another_filesystem}.items():
            with self.subTest(change=name):
                self.disks = {}
                self.disk('sdb', self.MB, make=['mkfs.xfs', '-q', '-L', 'MINIODISK1'])
                self.disk('sdc', self.MB, make=['mkfs.xfs', '-q', '-L', 'MINIODISK2'])
                seen = {}
                p, (rc, out) = self.run_after(lambda: (change(), seen.update(sdb=self.head('sdb'))), self.WIPE, existing_only=True)
                self.assertNotEqual(rc, 0, out)
                self.assertIn('Refusing to verify', out)
                self.assertEqual(self.head('sdb'), seen['sdb'])

    def test_replaced_between_the_last_check_and_the_write(self):
        """mkfs.xfs and wipefs -a are wrapped: another disk takes over the path right before the real tool starts"""
        for tool, tasks, options in (('mkfs.xfs', self.FORMAT, {}), ('wipefs', self.WIPE, {'existing_only': True})):
            with self.subTest(tool=tool):
                self.disks = {}
                make = ['mkfs.xfs', '-q', '-L']
                for i, name in enumerate(('sdb', 'sdc'), 1):
                    self.disk(name, self.MB, make=make + ['MINIODISK%d' % i] if tool == 'wipefs' else None)
                other, moved, old = self.path('other'), self.path('moved'), self.path('sdb')
                with open(other, 'wb') as f:
                    f.truncate(self.MB * 1024 ** 2)
                subprocess.run(make + ['PRECIOUS', other], check=True, stdout=subprocess.DEVNULL)
                before = self.head('other')
                with open(self.path('bin', tool), 'w') as f:
                    f.write('#!/bin/sh\ncase " $* " in *" -a "*|*" -L "*) [ -e "%s" ] || { mv "%s" "%s"; mv "%s" "%s"; };; esac\n'
                            'exec %s "$@"\n' % (moved, old, moved, other, old, shutil.which(tool)))
                os.chmod(self.path('bin', tool), stat.S_IRWXU)
                self.run_after(lambda: None, tasks, **options)
                os.remove(self.path('bin', tool))
                self.assertTrue(os.path.exists(moved), 'the disk was not replaced')
                self.assertEqual(self.head('sdb'), before, 'the other disk was written to')
                # the confirmed disk is the one that was written
                rc = subprocess.call(['blkid', '-p', moved], stdout=subprocess.DEVNULL)
                self.assertEqual(rc, 0 if tool == 'mkfs.xfs' else 2)
                os.remove(moved)


if __name__ == '__main__':
    unittest.main()
