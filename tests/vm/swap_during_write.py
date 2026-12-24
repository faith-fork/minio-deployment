#!/usr/bin/env python3
"""Swap a disk between the last identity check and the write, on real kernel devices in a throwaway VM.

    tests/vm/swap_during_write.py --image Rocky-9-GenericCloud-Base.latest.x86_64.qcow2 --work /path/with/3GB

In the VM, mkfs.xfs and wipefs -a are wrapped: they stop right before the real tool starts, wait until the
disk was pulled and another one plugged in, and then go on. Needs the same tools as missing_drive.py, and
mkfs.xfs. Takes about 5 minutes without KVM.
"""
import json
import os
import subprocess
import threading

from missing_drive import ROOT, VM, arguments, check, step

WRAPPER = """#!/bin/sh
case "{tool} $* " in mkfs.xfs*|*" -a "*) echo "$*" > /run/writing; while [ ! -e /run/go ]; do sleep 0.2; done;; esac
exec /usr/sbin/{tool} "$@"
"""


def where(vm, serial):
    return vm.ssh("lsblk -dnpo PATH,SERIAL | awk '$2 == \"%s\" {print $1}'" % serial)


def swap_during(vm, slot, old, new, write):
    """Start write() in the background and swap the disks while the tool waits. Returns (path before, path after, result)"""
    vm.ssh('rm -f /run/writing /run/go')
    before, result = where(vm, old), []
    t = threading.Thread(target=lambda: result.append(write()))
    t.start()
    check(vm.wait('[ -s /run/writing ]', 180), 'the last check is over, and the tool is about to start on %s' % before)
    print('  its arguments: ' + vm.ssh('cat /run/writing'))
    vm.pull(slot)
    check(vm.wait('! lsblk -dno SERIAL | grep -qx %s' % old, 60), '%s is pulled' % old)
    vm.plug(slot, new)
    check(vm.wait('lsblk -dno SERIAL | grep -qx %s' % new, 60), '%s is plugged in' % new)
    vm.ssh('udevadm settle')
    after = where(vm, new)
    print('  %s was %s, %s is %s' % (old, before, new, after))
    vm.ssh('touch /run/go')
    t.join()
    vm.ssh('udevadm settle')
    return before, after, result[0]


def main():
    a = arguments(__doc__)
    vm = VM(os.path.realpath(a.work), a.image, a.port)
    for serial in ('OLD1', 'OLD2', 'OLD3', 'NEW1', 'NEW2', 'NEW3'):
        vm.new_disk(serial)
    subprocess.run(['mkfs.xfs', '-q', '-L', 'PRECIOUS', os.path.join(vm.work, 'NEW3.img')], check=True)

    def play(name, plan, tasks, exclude):
        """Plan and write, with the real task files"""
        excluded = [where(vm, x) for x in exclude]
        vm.write(name + '.yml', json.dumps([{'hosts': 'minio', 'gather_facts': False, 'tasks': [
            {'minio_disk': dict(plan, drives=1, exclude=excluded), 'register': 'plan'},
            {'set_fact': {'disk_plan': '{{ plan }}'}}] + tasks}]))
        return vm.play(name, extra={'minio_exclude_disks': excluded}, folder=vm.work)

    def label(serial):
        return vm.ssh('blkid -p -o value -s LABEL ' + where(vm, serial), ok=False)
    try:
        step('Start the VM')
        vm.start({1: 'OLD1', 2: 'OLD2', 3: 'OLD3'})
        check(vm.wait('cloud-init status --wait', 600), 'the VM is up: ' + vm.ssh('uname -r'))
        for tool in ('mkfs.xfs', 'wipefs'):
            vm.ssh("cat > /usr/local/bin/%s <<'EOF'\n%sEOF\nchmod +x /usr/local/bin/%s" % (tool, WRAPPER.format(tool=tool), tool))

        step('Control: a write by path, with nothing holding the disk')
        path = where(vm, 'OLD1')
        before, after, result = swap_during(vm, 1, 'OLD1', 'NEW1', lambda: vm.ssh('PATH=/usr/local/bin:$PATH mkfs.xfs -q -L WRONG ' + path))
        check(before == after, 'the new disk gets the same name')
        check(label('NEW1') == 'WRONG', 'the new disk is formatted by mistake: this test can see the problem')

        step('Format')
        before, after, (rc, out) = swap_during(vm, 2, 'OLD2', 'NEW2', lambda: play(
            'format', {}, [{'include_role': {'name': 'storage', 'tasks_from': 'format.yml'}}], ['NEW1', 'OLD3']))
        check(rc != 0 and 'mkfs.xfs -L MINIODISK1 %s failed' % before in out, 'the playbook stops: mkfs.xfs fails')
        check(after != before, 'the new disk could not take the name while the old one was open')
        check(vm.ssh('cmp -n 2147483648 %s /dev/zero && echo zeros' % after) == 'zeros', 'every byte of the new disk is still zero')

        step('Wipe')
        vm.ssh('/usr/sbin/mkfs.xfs -q -L MINIODISK1 %s && udevadm settle' % where(vm, 'OLD3'))
        before, after, (rc, out) = swap_during(vm, 3, 'OLD3', 'NEW3', lambda: play(
            'wipe', {'existing_only': True}, [{'include_tasks': os.path.join(ROOT, 'tasks/destroy-disk.yml'), 'vars': {'drive': '{{ plan.drives[0] }}'}}],
            ['NEW1', 'NEW2']))
        check(rc != 0 and 'wipefs -a %s failed' % before in out, 'the playbook stops: wipefs fails')
        check(after != before, 'the new disk could not take the name while the old one was open')
        check(label('NEW3') == 'PRECIOUS', 'the new disk still has its filesystem')
        step('ALL PASSED')
    finally:
        subprocess.run(['docker', 'stop', '-t', '5', vm.name], stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)


if __name__ == '__main__':
    main()
