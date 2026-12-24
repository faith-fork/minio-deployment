#!/usr/bin/python
"""Decide which disks MinIO may use on a node, and format or wipe exactly those."""
from __future__ import absolute_import, division, print_function
__metaclass__ = type

DOCUMENTATION = r'''
module: minio_disk
short_description: Plan MinIO drives, and format or wipe planned drives after checking them again
options:
  operation:
    type: str
    default: plan
    choices: [plan, verify, format, wipe]
    description:
      - plan and verify never write to a disk.
      - verify, format and wipe look at the disk again and fail unless it is still the one in expect.
  expect: {type: dict, description: One entry of the plan's drives. Needed unless operation is plan}
  drives: {type: int, default: 1, description: Drives MinIO will use on this node}
  label_prefix: {type: str, default: MINIODISK}
  mount_prefix: {type: str, default: /mnt/miniodisk}
  wipe: {type: bool, default: false, description: 'Allow unused disks that hold an old xfs, ext2, ext3 or ext4 filesystem, and nothing else'}
  exclude: {type: list, elements: str, default: [], description: Device paths never to use}
  min_size_gb: {type: int, default: 1}
  data_paths: {type: list, elements: str, default: [], description: Paths of an existing MinIO. Used by existing_only and assume_wiped}
  allow_larger: {type: bool, default: false, description: Also use disks larger than the others}
  assume_wiped: {type: bool, default: false, description: Preview only. Treat drives of an existing MinIO as blank}
  existing_only: {type: bool, default: false, description: Only list drives that already carry a MinIO label}
'''

import fcntl
import json
import os
import re
import stat
import struct

from collections import Counter

from ansible.module_utils.basic import AnsibleModule

# The only contents that wipe may overwrite. Everything else is refused, known or not:
# RAID, LVM, LUKS, ZFS, btrfs, swap, Ceph, several signatures at once, unreadable metadata.
WIPEABLE = ('xfs', 'ext2', 'ext3', 'ext4')
BLKGETDISKSEQ = 0x80081280      # linux/fs.h
COLUMNS = 'NAME,PATH,KNAME,TYPE,SIZE,FSTYPE,LABEL,MOUNTPOINT,RO,RM,PTTYPE,SERIAL,WWN,MODEL'


def natural(name):
    """sdb < sdz < sdaa, nvme2n1 < nvme10n1"""
    return (len(re.sub(r'\d+', '', name)),
            [int(p) if p.isdigit() else p for p in re.split(r'(\d+)', name)])


def human(size):
    return '%.1f GiB' % (size / 1024.0 ** 3)


def all_mounts(devices):
    out = []
    for d in devices:
        out += [d['mountpoint']] if d.get('mountpoint') else []
        out += all_mounts(d.get('children') or [])
    return out


def contents(d):
    """Everything found on the disk, by any tool, sorted. Empty for a blank disk."""
    found = set(d.get('signatures') or [])
    found.update(x for x in (d.get('fstype'), d.get('signature')) if x)
    return sorted(found)


def disagreement(d):
    """lsblk, blkid and wipefs must all find the same, or all nothing. Returns '' or what each one found."""
    seen = d.get('seen') or {}
    if len(set(seen.values())) < 2:
        return ''
    return 'the tools disagree (%s)' % ', '.join('%s: %s' % (t, seen[t] or 'nothing') for t in sorted(seen))


def hardware_id(d):
    return d.get('wwn') or d.get('serial') or ''


def identity(d, fs_uuid=''):
    """What must stay the same between the plan and writing to the disk.

    diskseq: the kernel gives every attached disk a new number, so it changes even if a
    replacement has the same name and size. Older kernels do not have it.
    """
    return {'wwn': d.get('wwn') or '', 'serial': d.get('serial') or '', 'model': (d.get('model') or '').strip(),
            'size': int(d.get('size') or 0), 'diskseq': read_line('/sys/block/%s/diskseq' % d['kname']),
            'boot_id': read_line('/proc/sys/kernel/random/boot_id'), 'fs_uuid': fs_uuid}


def read_line(path):
    try:
        with open(path) as f:
            return f.read().strip()
    except (IOError, OSError):
        return ''


def why_not(operation, expect, disks, label_prefix, mount_prefix, wipe=False, exclude=(), min_size=0):
    """Reasons not to write to the planned disk. disks: fresh probe_disks output. Empty list: go ahead."""
    path = expect['path']
    same_path = [d for d in disks if d.get('path') == path]
    if len(same_path) != 1:
        return ['%s is no longer there' % path]
    d = same_path[0]
    want, have = expect.get('identity') or {}, d.get('identity') or {}
    if not (want.get('wwn') or want.get('serial') or want.get('diskseq')):
        return ['the plan does not identify %s' % path]
    reasons = ['%s changed from "%s" to "%s"' % (k, want.get(k, ''), have.get(k, ''))
               for k in sorted(set(want) | set(have)) if str(want.get(k, '')) != str(have.get(k, ''))]
    if d.get('unreadable'):
        reasons.append('it cannot be read: %s' % d['unreadable'])
    if disagreement(d):
        reasons.append(disagreement(d))

    if operation == 'format':
        if expect.get('action') != 'format' or expect.get('preview'):
            reasons.append('it was not planned for formatting')
        # all the rules of the plan again, on the disk as it is now
        fresh = make_plan([d], 1, label_prefix, mount_prefix, wipe, exclude, min_size)
        if len(fresh['to_format']) != 1:
            reasons.append('; '.join(fresh['errors'][:1] + [x['reason'] for x in fresh['not_used']]) or 'it is not usable')
        elif fresh['to_format'][0]['had'] != expect.get('had', ''):
            reasons.append('it now holds "%s", the plan says "%s"' % (fresh['to_format'][0]['had'], expect.get('had', '')))
        taken = [x['path'] for x in disks if x.get('label') == expect['label']]
        if taken:
            reasons.append('the label %s is already on %s' % (expect['label'], ', '.join(taken)))
        return reasons

    if path in exclude:
        reasons.append('it is excluded by minio_exclude_disks')
    if contents(d) != ['xfs']:
        reasons.append('it holds %s instead of xfs' % (', '.join(contents(d)) or 'nothing'))
    if (d.get('label') or '') != expect['label']:
        reasons.append('its label is "%s" instead of "%s"' % (d.get('label') or '', expect['label']))
    if d.get('children') or d.get('holders') or d.get('pttype'):
        reasons.append('it is partitioned or in use')
    if d.get('mountpoint') and (operation == 'wipe' or d['mountpoint'] != expect['mount']):
        reasons.append('it is mounted at %s' % d['mountpoint'])
    return reasons


def make_plan(disks, drives, label_prefix, mount_prefix, wipe=False, exclude=(), min_size=0,
              existing_only=False, data_paths=(), assume_wiped=False,
              allow_larger=False):
    """disks: lsblk dicts, plus optional 'signature' (blkid), 'signatures' (wipefs), 'unreadable' and 'holders'."""
    keep, blank, skipped, errors = {}, [], [], []
    in_use = set()  # mount points that hold an existing MinIO's data
    if existing_only or assume_wiped:
        mounts = [m for m in all_mounts(disks) if m.startswith('/')]
        for path in data_paths:
            holding = [m for m in mounts if m != '/' and (path + '/').startswith(m.rstrip('/') + '/')]
            if holding:
                in_use.add(max(holding, key=len))
    current = []
    label_re = re.compile('^%s([1-9][0-9]*)$' % re.escape(label_prefix))

    ids = Counter(hardware_id(d) for d in disks if d.get('type') == 'disk' and hardware_id(d))

    for d in sorted(disks, key=lambda x: natural(x['name'])):
        size = int(d.get('size') or 0)
        fstype = d.get('fstype') or d.get('signature')
        info = {'path': d['path'], 'size': size, 'size_h': human(size), 'serial': d.get('serial') or '',
                'label': d.get('label') or '', 'identity': d.get('identity') or {}}

        def skip(reason):
            skipped.append(dict(info, reason=reason))

        if d.get('type') != 'disk' or re.match(r'^(zram|ram|loop|fd|nbd|drbd)', d['name']):
            continue
        if d['path'] in exclude:
            skip('excluded by minio_exclude_disks')
            continue
        if d.get('children') or d.get('holders') or d.get('pttype'):
            skip('partitioned or in use (OS, LVM, RAID or multipath)')
            continue

        found = contents(d)
        if d.get('unreadable'):
            skip('cannot be read safely: %s' % d['unreadable'])
            continue

        match = label_re.match(d.get('label') or '')
        if match and fstype == 'xfs' and found != ['xfs']:
            errors.append('%s is labelled %s but also holds %s' % (d['path'], d['label'], ', '.join(x for x in found if x != 'xfs')))
            continue
        ours = match and d.get('mountpoint') == '%s%s' % (mount_prefix, match.group(1))
        if assume_wiped and d.get('mountpoint') in in_use and not ours:
            blank.append(dict(info, action='format', had='', preview=True))
            continue
        if existing_only and d.get('mountpoint') in in_use:
            if found == ['xfs']:
                current.append(dict(info, action='keep', mount=d['mountpoint']))
            else:
                errors.append('%s at %s holds MinIO data but is %s, not plain xfs'
                              % (d['path'], d['mountpoint'], ', '.join(found) or 'unknown'))
            continue

        if match and fstype == 'xfs':
            index = int(match.group(1))
            mount = '%s%d' % (mount_prefix, index)
            if index > drives and not existing_only:
                skip('labelled %s, above drives per node (%d)' % (d['label'], drives))
            elif index in keep:
                errors.append('duplicate label %s on %s and %s' % (d['label'], keep[index]['path'], d['path']))
            elif d.get('mountpoint') and d['mountpoint'] != mount:
                errors.append('%s (%s) is mounted at %s, expected %s'
                              % (d['path'], d['label'], d['mountpoint'], mount))
            else:
                keep[index] = dict(info, action='keep')
            continue

        if d.get('mountpoint'):
            skip('mounted at %s' % d['mountpoint'])
        elif d.get('ro'):
            skip('read-only')
        elif d.get('rm'):
            skip('removable')
        elif size < min_size:
            skip('smaller than minimum size')
        elif not hardware_id(d) and not (d.get('identity') or {}).get('diskseq'):
            skip('has no WWN, serial number or kernel sequence number, so a swap could not be noticed')
        elif ids[hardware_id(d)] > 1:
            skip('has the same WWN or serial number as another disk (multipath or clone?)')
        elif [x for x in found if x not in WIPEABLE]:
            skip('protected, holds %s: never formatted, even with minio_wipe_disks' % ', '.join(found))
        elif len(found) > 1:
            skip('ambiguous, holds %s: never formatted, even with minio_wipe_disks' % ', '.join(found))
        elif disagreement(d):
            skip(disagreement(d) + ': never formatted, even with minio_wipe_disks')
        elif found and not wipe:
            skip('contains existing data (%s)' % found[0])
        else:
            blank.append(dict(info, action='format', had=found[0] if found else ''))

    if existing_only:
        found = [dict(keep[i], index=i, label='%s%d' % (label_prefix, i), mount='%s%d' % (mount_prefix, i))
                 for i in sorted(keep)]
        found = sorted(current, key=lambda x: natural(x['mount'])) + found
        return {'drives': found, 'spares': [], 'not_used': skipped + blank, 'errors': errors, 'to_format': []}

    # All drives must be one size: match kept drives, else the most common size.
    sizes = Counter(x['size'] for x in keep.values()) or Counter(x['size'] for x in blank)
    irregular, size = [], 0
    if sizes:
        size = max(sizes, key=lambda s: (sizes[s], s))
        irregular = [dict(path=x['path'], size_h=x['size_h'], larger=x['size'] > size) for x in blank if x['size'] != size]
        for x in blank:
            if x['size'] != size and not (allow_larger and x['size'] > size):
                skipped.append(dict(x, reason='size differs from the selected %s drives' % human(size)))
        # Same-size disks first, so larger ones are used only when needed
        blank = [x for x in blank if x['size'] == size] + \
            [x for x in blank if allow_larger and x['size'] > size]

    usable = len(keep) + len(blank)
    with_larger = usable if allow_larger else usable + len([x for x in irregular if x['larger']])
    drives_out = []
    for index in range(1, drives + 1):
        item = keep.get(index) or (blank.pop(0) if blank else None)
        if item:
            drives_out.append(dict(item, index=index, label='%s%d' % (label_prefix, index),
                                   mount='%s%d' % (mount_prefix, index)))
    if len(drives_out) < drives:
        errors.append('need %d drives, only %d usable' % (drives, len(drives_out)))

    preview = any(x.get('preview') for x in drives_out + blank)
    return {'usable': usable, 'usable_with_larger': with_larger, 'irregular': irregular,
            'drive_size': size, 'preview': preview, 'drives': drives_out, 'spares': blank, 'not_used': skipped, 'errors': errors,
            'to_format': [x for x in drives_out if x['action'] == 'format']}


def read_error(path, size):
    """blkid reports a disk it cannot read as blank, so read both ends ourselves"""
    try:
        with open(path, 'rb') as f:
            for offset in (0, max(0, int(size or 0) - 65536)):
                f.seek(offset)
                if not f.read(65536):
                    return 'no data at offset %d' % offset
    except (IOError, OSError) as e:
        return str(e)
    return ''


def probe_disks(run):
    """lsblk output, plus what blkid and wipefs find on the disk itself: lsblk's data can be stale.

    A tool that fails, or prints something unexpected, makes the disk 'unreadable'.
    'seen' keeps what each tool found, to compare them.
    """
    rc, out, err = run(['lsblk', '-J', '-b', '-o', COLUMNS])
    if rc != 0:
        raise RuntimeError('lsblk failed: %s' % err.strip())
    disks = json.loads(out)['blockdevices']
    for d in disks:
        if d.get('type') != 'disk':
            continue
        holders = '/sys/block/%s/holders' % d['kname']
        d['holders'] = os.listdir(holders) if os.path.isdir(holders) else []
        d['identity'] = identity(d)
        d['unreadable'] = read_error(d['path'], d.get('size'))
        if d['unreadable']:
            continue
        d['seen'] = {'lsblk': d.get('fstype') or ''}
        rc, out, err = run(['blkid', '-p', '-o', 'export', d['path']])
        tags = dict(line.split('=', 1) for line in out.splitlines() if '=' in line)
        if rc == 8:
            d['signature'] = 'conflicting signatures'
        elif rc == 0 and (tags.get('TYPE') or tags.get('PTTYPE')):
            d['signature'] = tags.get('TYPE')
            d['pttype'] = d.get('pttype') or tags.get('PTTYPE')
            d['label'] = tags.get('LABEL') or d.get('label')
            d['fstype'] = tags.get('TYPE') or d.get('fstype')
            d['identity']['fs_uuid'] = tags.get('UUID') or ''
        elif rc != 2:
            d['unreadable'] = 'blkid rc=%d %s' % (rc, (err or out).strip())
        d['seen']['blkid'] = d.get('signature') or ''
        # Lists every signature, also those that blkid leaves out
        rc, out, err = run(['wipefs', '--no-act', '--parsable', d['path']])
        lines = [x.split(',') for x in out.splitlines() if x.strip() and not x.startswith('#')]
        if rc != 0 or [x for x in lines if len(x) < 4 or not x[-1].strip()]:
            d['unreadable'] = d['unreadable'] or 'wipefs rc=%d %s' % (rc, (err or out).strip())
        else:
            d['signatures'] = sorted(set(x[-1].strip() for x in lines))
            d['seen']['wipefs'] = ', '.join(d['signatures'])
    return disks


def not_the_checked_disk(held, d):
    """Reasons why the open file is not the disk d from probe_disks. Empty list: it is."""
    mine, now = os.fstat(held.fileno()), os.stat(d['path'])
    if (mine.st_dev, mine.st_ino, mine.st_rdev) != (now.st_dev, now.st_ino, now.st_rdev):
        return ['%s now leads to another device' % d['path']]
    if not stat.S_ISBLK(mine.st_mode):
        return []
    if read_line('/sys/block/%s/dev' % d['kname']) != '%d:%d' % (os.major(mine.st_rdev), os.minor(mine.st_rdev)):
        return ['%s is not the device that was opened' % d['path']]
    seq = d['identity']['diskseq']
    if seq and struct.unpack('=Q', fcntl.ioctl(held, BLKGETDISKSEQ, b'\0' * 8))[0] != int(seq):
        return ['%s was replaced after it was opened' % d['path']]
    return []


def write_disk(module, p):
    """verify, format or wipe one planned disk. Fails without writing if anything differs from the plan.

    The disk is opened once, before the check, and stays open until the write is finished. mkfs.xfs and
    wipefs get that open file, not the path, so a path that leads elsewhere by then does not matter.
    They open it again by its device number, which the kernel gives to no other disk while the first
    one is open: after a swap they fail instead of finding the new disk. tests/vm/swap_during_write.py
    checks that on real kernel devices.
    """
    op, expect = p['operation'], p['expect'] or {}
    if not expect.get('path') or 'label' not in expect or 'mount' not in expect:
        module.fail_json(msg='expect must be one entry of the plan')
    path = expect['path']
    refused = 'Refusing to %s %s: %%s. Nothing was written to it.' % (op, path)
    try:
        held = open(path, 'rb')
    except (IOError, OSError) as e:
        module.fail_json(msg=refused % e)
    try:
        disks = probe_disks(module.run_command)
    except (RuntimeError, ValueError, KeyError) as e:
        module.fail_json(msg=refused % ('cannot list the disks: %s' % e))
    exclude = set(p['exclude']) | set(os.path.realpath(x) for x in p['exclude'])
    reasons = why_not(op, expect, disks, p['label_prefix'], p['mount_prefix'], p['wipe'], exclude, p['min_size_gb'] * 1024 ** 3)
    try:
        reasons = reasons or not_the_checked_disk(held, [d for d in disks if d['path'] == path][0])
    except (IOError, OSError) as e:
        reasons = [str(e)]
    if reasons:
        module.fail_json(msg=refused % '; '.join(reasons))
    if op == 'verify' or module.check_mode:
        module.exit_json(changed=op != 'verify')

    if op == 'format':
        # Without -f, mkfs.xfs itself also refuses a disk that already holds data
        cmd = ['mkfs.xfs'] + (['-f'] if expect.get('had') else []) + ['-L', expect['label']]
    else:
        cmd = ['wipefs', '-a']      # also refuses by itself if the disk is still in use
    rc, out, err = module.run_command(cmd + ['/proc/self/fd/%d' % held.fileno()], pass_fds=[held.fileno()])
    held.close()
    cmd.append(path)
    if rc != 0:
        module.fail_json(msg='%s failed: %s' % (' '.join(cmd), (err or out).strip()), cmd=cmd, rc=rc)
    module.exit_json(changed=True, cmd=cmd)


def main():
    module = AnsibleModule(argument_spec=dict(
        operation=dict(type='str', default='plan', choices=['plan', 'verify', 'format', 'wipe']),
        expect=dict(type='dict'),
        drives=dict(type='int', default=1),
        label_prefix=dict(type='str', default='MINIODISK'),
        mount_prefix=dict(type='str', default='/mnt/miniodisk'),
        wipe=dict(type='bool', default=False),
        exclude=dict(type='list', elements='str', default=[]),
        min_size_gb=dict(type='int', default=1),
        existing_only=dict(type='bool', default=False),
        allow_larger=dict(type='bool', default=False),
        assume_wiped=dict(type='bool', default=False),
        data_paths=dict(type='list', elements='str', default=[]),
    ), supports_check_mode=True)
    p = module.params
    if p['operation'] != 'plan':
        write_disk(module, p)

    try:
        disks = probe_disks(module.run_command)
    except (RuntimeError, ValueError, KeyError) as e:
        module.fail_json(msg='Cannot list the disks: %s' % e)
    exclude = set(p['exclude']) | set(os.path.realpath(x) for x in p['exclude'])
    module.exit_json(changed=False, **make_plan(
        disks, p['drives'], p['label_prefix'], p['mount_prefix'],
        p['wipe'], exclude, p['min_size_gb'] * 1024 ** 3, p['existing_only'], p['data_paths'],
        p['assume_wiped'], p['allow_larger']))


if __name__ == '__main__':
    main()
