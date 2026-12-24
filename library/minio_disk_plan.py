#!/usr/bin/python
"""Decide which disks MinIO may use on a node. Read-only: never writes to a disk."""
from __future__ import absolute_import, division, print_function
__metaclass__ = type

DOCUMENTATION = r'''
module: minio_disk_plan
short_description: Plan MinIO drive assignment without changing anything
options:
  drives: {type: int, required: true, description: Drives MinIO will use on this node}
  label_prefix: {type: str, default: MINIODISK}
  mount_prefix: {type: str, default: /mnt/miniodisk}
  wipe: {type: bool, default: false, description: Allow unmounted, unpartitioned disks with old data}
  exclude: {type: list, elements: str, default: [], description: Device paths never to use}
  min_size_gb: {type: int, default: 1}
  data_paths: {type: list, elements: str, default: [], description: Paths of an existing MinIO. Used by existing_only and assume_wiped}
  allow_larger: {type: bool, default: false, description: Also use disks larger than the others}
  assume_wiped: {type: bool, default: false, description: Preview only. Treat drives of an existing MinIO as blank}
  existing_only: {type: bool, default: false, description: Only list drives that already carry a MinIO label}
'''

import json
import os
import re

from collections import Counter

from ansible.module_utils.basic import AnsibleModule

COLUMNS = 'NAME,PATH,KNAME,TYPE,SIZE,FSTYPE,LABEL,MOUNTPOINT,RO,RM,PTTYPE,SERIAL'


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


def make_plan(disks, drives, label_prefix, mount_prefix, wipe=False, exclude=(), min_size=0,
              existing_only=False, data_paths=(), assume_wiped=False,
              allow_larger=False):
    """disks: lsblk dicts, plus optional 'signature' (blkid) and 'holders'."""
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

    for d in sorted(disks, key=lambda x: natural(x['name'])):
        size = int(d.get('size') or 0)
        fstype = d.get('fstype') or d.get('signature')
        info = {'path': d['path'], 'size': size, 'size_h': human(size), 'serial': d.get('serial') or '',
                'label': d.get('label') or ''}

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

        match = label_re.match(d.get('label') or '')
        ours = match and d.get('mountpoint') == '%s%s' % (mount_prefix, match.group(1))
        if assume_wiped and d.get('mountpoint') in in_use and not ours:
            blank.append(dict(info, action='format', had='', preview=True))
            continue
        if existing_only and d.get('mountpoint') in in_use:
            if fstype == 'xfs':
                current.append(dict(info, action='keep', mount=d['mountpoint']))
            else:
                errors.append('%s at %s holds MinIO data but is %s, not xfs' % (d['path'], d['mountpoint'], fstype))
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
        elif fstype and not wipe:
            skip('contains existing data (%s)' % fstype)
        else:
            blank.append(dict(info, action='format', had=fstype or ''))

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


def main():
    module = AnsibleModule(argument_spec=dict(
        drives=dict(type='int', required=True),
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

    out = module.run_command(['lsblk', '-J', '-b', '-o', COLUMNS], check_rc=True)[1]
    disks = json.loads(out)['blockdevices']
    for d in disks:
        if d.get('type') != 'disk':
            continue
        holders = '/sys/block/%s/holders' % d['kname']
        d['holders'] = os.listdir(holders) if os.path.isdir(holders) else []
        # Probe the disk itself: the udev data behind lsblk can be stale.
        rc, probe, err = module.run_command(['blkid', '-p', '-o', 'export', d['path']])
        if rc == 8:
            d['signature'] = 'conflicting signatures'
        elif rc == 0:
            tags = dict(line.split('=', 1) for line in probe.splitlines() if '=' in line)
            d['signature'] = tags.get('TYPE') or tags.get('PTTYPE')
            d['pttype'] = d.get('pttype') or tags.get('PTTYPE')
            d['label'] = tags.get('LABEL') or d.get('label')
            d['fstype'] = tags.get('TYPE') or d.get('fstype')
        elif rc != 2:
            d['signature'] = 'unreadable: blkid rc=%d' % rc

    exclude = set(p['exclude']) | set(os.path.realpath(x) for x in p['exclude'])
    module.exit_json(changed=False, **make_plan(
        disks, p['drives'], p['label_prefix'], p['mount_prefix'],
        p['wipe'], exclude, p['min_size_gb'] * 1024 ** 3, p['existing_only'], p['data_paths'],
        p['assume_wiped'], p['allow_larger']))


if __name__ == '__main__':
    main()
