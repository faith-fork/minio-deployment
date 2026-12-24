#!/usr/bin/env python3
"""Full test on a throwaway virtual machine: one server, four virtual SCSI disks, real reboots.

    tests/vm/missing_drive.py --image Rocky-9-GenericCloud-Base.latest.x86_64.qcow2 --work /path/with/6GB

Needs docker, ansible, nc and ssh, and artifacts/bin/minio and mc. Works without KVM, then takes
about 15 minutes. Never touches this machine's disks: the VM's disks are files in --work.
"""
import argparse
import json
import os
import shutil
import socket
import subprocess
import sys
import time

ROOT = os.path.realpath(os.path.join(os.path.dirname(os.path.abspath(__file__)), '../..'))
PASSWORD = 'vm-test-password'
VARS = {'minio_cluster_name': 'vmtest', 'minio_min_nodes': 1, 'minio_drives_per_node': 4, 'node_exporter_enabled': False,
        'minio_package': 'built', 'minio_root_password': PASSWORD, 'admin_user': 'labtest', 'admin_password': 'x-vm-test',
        'minio_confirm_format': True, 'minio_reboot': True}
QEMU = """FROM rockylinux:9
RUN dnf -yq install qemu-kvm qemu-img xorriso && dnf clean all
"""


def step(text):
    print('\n[%s] %s' % (time.strftime('%H:%M:%S'), text), flush=True)


def check(ok, text):
    print('  %s %s' % ('PASS' if ok else 'FAIL', text), flush=True)
    if not ok:
        sys.exit(1)


class VM:
    tools = 'minio-vm-test'     # container image with QEMU

    def __init__(self, work, image, port):
        self.name = '%s-%d' % (self.tools, port)
        self.work, self.port, self.key = work, port, os.path.join(work, 'key')
        os.makedirs(work)
        subprocess.run(['ssh-keygen', '-q', '-t', 'ed25519', '-N', '', '-f', self.key], check=True)
        with open(self.key + '.pub') as f:
            pub = f.read().strip()
        self.write('user-data', '#cloud-config\nhostname: vm1\ndisable_root: false\nusers: [{name: root, ssh_authorized_keys: ["%s"]}]\n' % pub)
        self.write('meta-data', 'instance-id: vm1\nlocal-hostname: vm1\n')
        self.write('Dockerfile', QEMU)
        subprocess.run(['docker', 'build', '-q', '-t', self.tools, work], check=True, stdout=subprocess.DEVNULL)
        shutil.copy(image, os.path.join(work, 'os.qcow2'))
        self.tool('xorriso -as mkisofs -quiet -V cidata -J -r -o /w/seed.iso /w/user-data /w/meta-data 2>/dev/null')
        os.makedirs(os.path.join(work, 'inv'))
        # Every VM has the address 10.0.2.15, so without its own ControlPath, Ansible could reuse another VM's connection
        proxy = ("-i %s -o ProxyCommand='nc 127.0.0.1 %d' -o StrictHostKeyChecking=no -o UserKnownHostsFile=/dev/null -o LogLevel=ERROR "
                 "-o ControlPath=%s/ssh") % (self.key, port, work)
        self.write('inv/hosts.yml', json.dumps({'all': {'children': {'minio': {'hosts': {'vm1': {
            'ansible_host': '10.0.2.15', 'ansible_ssh_extra_args': proxy}}}}}}))
        os.makedirs(os.path.join(work, 'inv/group_vars'))
        shutil.copy(os.path.join(ROOT, 'inventories/lab/group_vars/all.yml'), os.path.join(work, 'inv/group_vars'))

    def write(self, name, text):
        with open(os.path.join(self.work, name), 'w') as f:
            f.write(text)

    def tool(self, command):
        subprocess.run(['docker', 'run', '--rm', '-v', self.work + ':/w', self.tools, 'sh', '-c', command], check=True)

    def new_disk(self, serial):
        with open(os.path.join(self.work, serial + '.img'), 'wb') as f:
            f.truncate(2 * 1024 ** 3)

    def start(self, serials):
        """serials: {slot: serial}"""
        accel = ['-accel', 'kvm', '-cpu', 'host'] if os.path.exists('/dev/kvm') else ['-accel', 'tcg,thread=multi', '-cpu', 'max']
        cmd = ['docker', 'run', '-d', '--rm', '--name', self.name, '-v', self.work + ':/w', '-p', '127.0.0.1:%d:2222' % self.port]
        cmd += ['--device', '/dev/kvm'] if os.path.exists('/dev/kvm') else []
        cmd += [self.tools, '/usr/libexec/qemu-kvm', '-machine', 'q35'] + accel + ['-smp', '8', '-m', '1536', '-display', 'none',
                '-serial', 'file:/w/console.log', '-qmp', 'unix:/w/qmp,server=on,wait=off',
                '-netdev', 'user,id=n,hostfwd=tcp:0.0.0.0:2222-:22', '-device', 'virtio-net-pci,netdev=n',
                '-drive', 'file=/w/os.qcow2,if=none,id=os', '-device', 'virtio-blk-pci,drive=os,bootindex=1',
                '-drive', 'file=/w/seed.iso,media=cdrom', '-device', 'virtio-scsi-pci,id=s']
        for slot, serial in serials.items():
            cmd += ['-blockdev', 'driver=file,node-name=f%s,filename=/w/%s.img' % (serial, serial),
                    '-device', 'scsi-hd,bus=s.0,scsi-id=%d,drive=f%s,serial=%s,id=d%d' % (slot, serial, serial, slot)]
        subprocess.run(cmd, check=True, stdout=subprocess.DEVNULL)

    def qmp(self, *commands):
        with socket.socket(socket.AF_UNIX) as s:
            s.connect(os.path.join(self.work, 'qmp'))
            f = s.makefile('rw')
            f.readline()
            for name, args in (('qmp_capabilities', {}),) + commands:
                f.write(json.dumps({'execute': name, 'arguments': args}) + '\n')
                f.flush()
                while True:
                    answer = json.loads(f.readline())
                    if 'return' in answer or 'error' in answer:
                        break
                if 'error' in answer:
                    raise RuntimeError('%s: %s' % (name, answer))

    def pull(self, slot):
        self.qmp(('device_del', {'id': 'd%d' % slot}))

    def plug(self, slot, serial):
        self.qmp(('blockdev-add', {'driver': 'file', 'node-name': 'f' + serial, 'filename': '/w/%s.img' % serial}),
                 ('device_add', {'driver': 'scsi-hd', 'bus': 's.0', 'scsi-id': slot, 'drive': 'f' + serial,
                                 'serial': serial, 'id': 'd%d' % slot}))

    def ssh(self, command, ok=True):
        p = subprocess.run(['ssh', '-i', self.key, '-p', str(self.port), '-o', 'StrictHostKeyChecking=no', '-o', 'BatchMode=yes',
                            '-o', 'UserKnownHostsFile=/dev/null', '-o', 'LogLevel=ERROR', '-o', 'ConnectTimeout=10',
                            'root@127.0.0.1', command], stdout=subprocess.PIPE, stderr=subprocess.STDOUT, universal_newlines=True,
                           stdin=subprocess.DEVNULL)
        if ok and p.returncode:
            raise RuntimeError('%s\n%s' % (command, p.stdout))
        return p.stdout.strip()

    def wait(self, command, seconds):
        end = time.time() + seconds
        while time.time() < end:
            if self.ssh(command + ' >/dev/null 2>&1 && echo yes', ok=False) == 'yes':
                return True
            time.sleep(3)
        return False

    def play(self, name, during=None, extra=None, folder=ROOT):
        """during: (text, function): call the function once when the text appears"""
        log = os.path.join(self.work, 'log-%s-%d.txt' % (name, time.time()))
        p = subprocess.Popen(['ansible-playbook', '-i', os.path.join(self.work, 'inv'), os.path.join(folder, name + '.yml'), '-e',
                              json.dumps(dict(VARS, cluster_artifacts_dir=os.path.join(self.work, 'cluster'), **(extra or {})))], cwd=ROOT,
                             env=dict(os.environ, ANSIBLE_NOCOLOR='1', PYTHONUNBUFFERED='1'), stdin=subprocess.DEVNULL,
                             stdout=subprocess.PIPE, stderr=subprocess.STDOUT, universal_newlines=True)
        out = ''
        with open(log, 'w') as f:
            for line in p.stdout:
                out += line
                f.write(line)
                f.flush()
                if during and during[0] in line:
                    during[1]()
                    during = None
        print('  %s.yml: rc=%d, log %s' % (name, p.wait(), os.path.basename(log)), flush=True)
        return p.returncode, ' '.join(out.split())


MC = "/usr/local/bin/mc --config-dir /root/mc-test --quiet"
# MinIO's own files anywhere on the filesystem that holds the operating system
ON_OS_DISK = r"find / -xdev \( -name .minio.sys -o -name xl.meta -o -name 'part.[0-9]*' \) -not -path '/proc/*'"


def drives_online(vm):
    info = json.loads(vm.ssh(MC + ' --json admin info t'))['info']
    return sum(1 for s in info['servers'] for d in s['drives'] if d.get('state') == 'ok')


def works_without_drive_3(vm, name):
    """The two properties: MinIO stays in service, and nothing lands on the OS disk under the empty mount point"""
    check(vm.ssh('mountpoint -q /mnt/miniodisk3 && echo mounted || echo empty') == 'empty', 'drive 3 is not mounted')
    check(vm.wait('curl -sf http://vm1:9000/minio/health/cluster', 180), 'MinIO is in service with one drive missing')
    check(vm.wait("[ $(%s --json admin info t | grep -o '\"state\":\"ok\"' | wc -l) = 3 ]" % MC, 60) or drives_online(vm) == 3,
          'three drives are online')
    vm.ssh('head -c 20000000 /dev/urandom > /root/%s && %s cp /root/%s t/bucket1/%s' % (name, MC, name, name))
    check(vm.ssh('%s cat t/bucket1/%s | cmp - /root/%s && echo same' % (MC, name, name)) == 'same', 'a new object can be written and read')
    check(vm.ssh('%s cat t/bucket1/before | cmp - /root/before && echo same' % MC) == 'same', 'an old object can be read')
    time.sleep(20)      # time for MinIO's own retries and background jobs
    check(vm.ssh(ON_OS_DISK) == '', 'no MinIO data anywhere on the OS filesystem')
    check(vm.ssh('find /mnt/miniodisk3 -mindepth 1') == '', 'the unmounted directory is empty')


def arguments(description):
    a = argparse.ArgumentParser(description=description, formatter_class=argparse.RawDescriptionHelpFormatter)
    a.add_argument('--image', required=True)
    a.add_argument('--work', required=True, help='new folder, kept afterwards for inspection')
    a.add_argument('--port', type=int, default=22422)
    return a.parse_args()


def main():
    a = arguments(__doc__)
    vm = VM(os.path.realpath(a.work), a.image, a.port)
    for serial in ('A1', 'A2', 'A3', 'A4', 'SWAPPED', 'NEW3'):
        vm.new_disk(serial)
    try:
        step('Start the VM')
        vm.start({1: 'A1', 2: 'A2', 3: 'A3', 4: 'A4'})
        check(vm.wait('cloud-init status --wait', 600), 'the VM is up: ' + vm.ssh('uname -r; getenforce').replace('\n', ', '))

        step('Bootstrap, and replace disk 4 after the plan was confirmed')
        before = vm.ssh('lsblk -dno PATH,SERIAL | grep A4')

        def swap():
            vm.pull(4)
            check(vm.wait('! lsblk -dno SERIAL | grep -q A4', 60), 'disk A4 is pulled')
            vm.plug(4, 'SWAPPED')
            check(vm.wait('lsblk -dno SERIAL | grep -q SWAPPED', 60), 'another disk of the same size is in its place')
        rc, out = vm.play('bootstrap-lab', during=('TASK [base : Create local admin user', swap))
        print('  confirmed: %s; now: %s' % (before, vm.ssh('lsblk -dno PATH,SERIAL | grep SWAPPED')))
        check(rc != 0 and 'Refusing to format' in out, 'bootstrap refuses')
        check(vm.ssh("blkid -p $(lsblk -dnpo PATH,SERIAL | awk '/A[1-4]|SWAPPED/ {print $1}')", ok=False) == '', 'no disk was written')

        step('Bootstrap again: a new plan with the disks as they are now, then a reboot')
        rc, out = vm.play('bootstrap-lab')
        check(rc == 0, 'bootstrap succeeds, drives mount after the reboot')
        check(vm.ssh('getenforce; findmnt -rn -o TARGET | grep -c /mnt/miniodisk') == 'Disabled\n4', 'SELinux is off, four drives are mounted')

        step('Deploy')
        rc, out = vm.play('deploy-lab')
        check(rc == 0 and 'read back and matched' in out, 'deploy succeeds')
        vm.ssh('%s alias set t http://vm1:9000 minio %s && %s mb t/bucket1' % (MC, PASSWORD, MC))
        vm.ssh('head -c 20000000 /dev/urandom > /root/before && %s cp /root/before t/bucket1/before' % MC)
        check(drives_online(vm) == 4, 'four drives are online')
        check(vm.ssh(ON_OS_DISK) == '', 'no MinIO data on the OS filesystem')

        step('H-01, part 1: unmount drive 3 and restart MinIO')
        vm.ssh('systemctl stop minio && umount /mnt/miniodisk3 && systemctl start --no-block minio')
        works_without_drive_3(vm, 'after-unmount')
        vm.ssh('systemctl stop minio && mount /mnt/miniodisk3 && systemctl start --no-block minio')
        check(vm.wait('curl -sf http://vm1:9000/minio/health/cluster', 180), 'drive 3 is back')

        step('H-01, part 2: pull disk 3 and reboot without it')
        boot = vm.ssh('cat /proc/sys/kernel/random/boot_id')
        device = vm.ssh('findmnt -no SOURCE /mnt/miniodisk3')
        slot = int(vm.ssh("lsblk -dno HCTL %s" % device).split(':')[2])
        vm.pull(slot)
        check(vm.wait('! lsblk -dnpo PATH | grep -qx %s' % device, 60), 'disk %s is gone' % device)
        vm.ssh('systemctl reboot', ok=False)
        check(vm.wait('[ $(cat /proc/sys/kernel/random/boot_id) != %s ]' % boot, 900), 'the server rebooted by itself, without drive 3')
        check(vm.wait('systemctl is-active minio', 300), 'systemd started MinIO without help')
        works_without_drive_3(vm, 'after-reboot')

        step('The playbooks notice the missing drive')
        rc, out = vm.play('preflight')
        check(rc != 0 and 'need 4 drives, only 3 usable' in out, 'preflight stops: 4 drives needed, 3 usable')
        rc, out = vm.play('deploy-lab')
        check(rc != 0 and '/mnt/miniodisk3 is not mounted' in out, 'deploy refuses')

        step('Replace the disk: bootstrap formats only the new one, then deploy')
        uuids = vm.ssh("blkid -s UUID -o value -L MINIODISK1; blkid -o value -s UUID $(blkid -L MINIODISK1) $(blkid -L MINIODISK2) $(blkid -L MINIODISK4)")
        vm.plug(slot, 'NEW3')
        check(vm.wait('lsblk -dno SERIAL | grep -q NEW3', 60), 'the new disk is there')
        rc, out = vm.play('bootstrap-lab')
        check(rc == 0, 'bootstrap succeeds')
        check(vm.ssh("blkid -s UUID -o value -L MINIODISK1; blkid -o value -s UUID $(blkid -L MINIODISK1) $(blkid -L MINIODISK2) $(blkid -L MINIODISK4)") == uuids,
              'the other three drives kept their filesystems')
        rc, out = vm.play('deploy-lab')
        check(rc == 0 and drives_online(vm) == 4, 'deploy succeeds, four drives are online')

        step('Destroy')
        rc, out = vm.play('destroy-lab', extra={'minio_confirm_destroy': 'vmtest'})
        check(rc == 0, 'destroy succeeds')
        check(vm.ssh("blkid -p $(lsblk -dnpo PATH,SERIAL | awk '/A[1-4]|SWAPPED|NEW3/ {print $1}')", ok=False) == '', 'all drives are blank')
        step('ALL PASSED')
    finally:
        subprocess.run(['docker', 'stop', '-t', '5', vm.name], stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)


if __name__ == '__main__':
    main()
