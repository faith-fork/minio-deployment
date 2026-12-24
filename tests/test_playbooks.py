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

    def test_unexpected_and_limited(self):
        self.refused(self.check(list(self.IPS) + ['extra']), 'extra (192.0.2.9) is in the inventory but not part')
        self.refused(self.check(self.IPS, args=['--limit', 'alpha,bravo,db7']), 'leaves out zulu')

    def test_override_only_for_destroy(self):
        three = ['alpha', 'bravo', 'db7']
        self.refused(self.check(three, minio_ignore_outside_servers=True), 'zulu')
        rc, out = self.check(three, minio_ignore_outside_servers=True, destroying=True)
        self.assertEqual(rc, 0, out)
        self.refused(self.check(three + ['extra'], minio_ignore_outside_servers=True, destroying=True), 'extra')



if __name__ == '__main__':
    unittest.main()
