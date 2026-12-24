"""Erasure layout and MINIO_VOLUMES helpers.

minio_layout mirrors cmd/endpoint-ellipses.go and DefaultParityBlocks in
RELEASE.2025-10-15T17-29-55Z.
"""
import re

from ansible.errors import AnsibleFilterError


def minio_layout(nodes, drives):
    nodes, drives = int(nodes), int(drives)
    total = nodes * drives

    def symmetric(size):
        return nodes % size == 0 if nodes > size else size % nodes == 0

    sizes = [s for s in range(2, 17) if symmetric(s) and total % s == 0]
    if not sizes:
        raise AnsibleFilterError(
            'MinIO cannot form an erasure set from %d nodes x %d drives' % (nodes, drives))
    size = max(sizes)
    parity = {2: 1, 3: 1, 4: 2, 5: 2, 6: 3, 7: 3}.get(size, 4)
    data = size - parity
    per_node = max(1, size // nodes)
    write_loss = parity - 1 if data == parity else parity
    return {
        'total_drives': total, 'set_size': size, 'sets': total // size,
        'parity': parity, 'data': data, 'usable_pct': round(100.0 * data / size),
        'nodes_down_read': parity // per_node, 'nodes_down_write': write_loss // per_node,
    }


def minio_host_pattern(names):
    """['minio01', ..., 'minio04'] -> 'minio{01...04}'"""
    parts = [re.match(r'^(.*?)(\d+)(\D*)$', n) for n in names]
    if not names or not all(parts):
        raise AnsibleFilterError('hostnames must contain a number, such as minio01: %s' % names)
    if len(set((m.group(1), m.group(3)) for m in parts)) != 1:
        raise AnsibleFilterError('hostnames must differ only by their number: %s' % names)
    prefix, suffix = parts[0].group(1), parts[0].group(3)
    texts = sorted((m.group(2) for m in parts), key=int)
    first, last = texts[0], texts[-1]
    numbers = [int(t) for t in texts]
    if numbers != list(range(numbers[0], numbers[0] + len(numbers))):
        raise AnsibleFilterError('hostname numbers must be consecutive: %s' % names)
    padded = first.startswith('0') and len(first) > 1
    if any(t != (str(int(t)).zfill(len(last)) if padded else str(int(t))) for t in texts):
        raise AnsibleFilterError('hostname numbers must be padded the same way: %s' % names)
    return '%s{%s...%s}%s' % (prefix, first, last, suffix)


class FilterModule(object):
    def filters(self):
        return {'minio_layout': minio_layout, 'minio_host_pattern': minio_host_pattern}
