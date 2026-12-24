"""Server pool, erasure layout and MINIO_VOLUMES helpers.

minio_layout mirrors cmd/endpoint-ellipses.go and DefaultParityBlocks in
RELEASE.2025-10-15T17-29-55Z.
"""
import re

from ansible.errors import AnsibleFilterError


def minio_layout(nodes, drives, parity=None):
    """parity: set by the first pool; None for the first pool itself"""
    nodes, drives = int(nodes), int(drives)
    total = nodes * drives

    def symmetric(size):
        return nodes % size == 0 if nodes > size else size % nodes == 0

    sizes = [s for s in range(2, 17) if symmetric(s) and total % s == 0]
    if not sizes:
        raise AnsibleFilterError(
            'MinIO cannot form an erasure set from %d nodes x %d drives' % (nodes, drives))
    size = max(sizes)
    if parity is None:
        parity = {2: 1, 3: 1, 4: 2, 5: 2, 6: 3, 7: 3}.get(size, 4)
    elif parity > size // 2:
        raise AnsibleFilterError(
            '%d nodes x %d drives gives sets of %d drives, too small for the EC:%d of the first pool'
            % (nodes, drives, size, parity))
    data = size - parity
    per_node = max(1, size // nodes)
    write_loss = parity - 1 if data == parity else parity
    return {
        'total_drives': total, 'set_size': size, 'sets': total // size,
        'parity': parity, 'data': data, 'usable_pct': round(100.0 * data / size),
        'nodes_down_read': parity // per_node, 'nodes_down_write': write_loss // per_node,
    }


def _group(names):
    """Group names that differ in one number: {('node', 'CL2'): ['01', '02']}"""
    split = [re.split(r'(\d+)', n) for n in names]
    best = None
    for pos in range(1, max(len(p) for p in split), 2):
        groups = {}
        for p in split:
            key = (''.join(p[:pos]), ''.join(p[pos + 1:])) if pos < len(p) else (''.join(p), None)
            groups.setdefault(key, []).append(p[pos] if pos < len(p) else '')
        if best is None or len(groups) < len(best):
            best = groups
    return best or dict(((n, None), ['']) for n in names)


def _pattern(key, texts):
    """Ellipsis pattern for one group, or None if the numbers do not form a range"""
    if key[1] is None:
        return None
    texts = sorted(texts, key=int)
    first, last = texts[0], texts[-1]
    padded = first.startswith('0') and len(first) > 1
    want = range(int(first), int(first) + len(texts))
    if texts != [str(i).zfill(len(last)) if padded else str(i) for i in want]:
        return None
    return '%s{%s...%s}%s' % (key[0], first, last, key[1])


def _single_pattern(names):
    groups = _group(names)
    return _pattern(*list(groups.items())[0]) if len(groups) == 1 else None


def hostname_problem(names):
    """Empty string if MinIO can address all names with one {N...M} range"""
    if _single_pattern(names):
        return ''
    groups = _group(names)
    if len(groups) > 1 and all(len(t) > 1 and k[1] is not None for k, t in groups.items()):
        found = ['%s (%d servers)' % (_pattern(k, t) or '%s*%s' % k, len(t)) for k, t in sorted(groups.items())]
        return ('The hostnames follow %d different patterns: %s. If these are separate clusters, give each its own '
                'inventory folder and minio_cluster_name.' % (len(groups), ', '.join(found)))
    return 'The hostnames are not one consecutive, equally padded range: %s.' % ', '.join(names)


def _members(groups):
    """([(pool name, hosts)], problems)"""
    names = sorted((g for g in groups if re.match(r'^pool[1-9]\d*$', g)), key=lambda g: int(g[4:]))
    if not names:
        return [('pool1', list(groups['minio']))], []
    problems = []
    if names != ['pool%d' % i for i in range(1, len(names) + 1)]:
        problems.append('Pool groups must be pool1, pool2, ... without gaps: %s.' % ', '.join(names))
    if sorted(h for g in names for h in groups[g]) != sorted(groups['minio']):
        problems.append('Every server must be in exactly one pool group.')
    return [(g, list(groups[g])) for g in names], problems


def _aliases(cluster, pool, hosts):
    """Generated names for one pool: {hostname: alias}"""
    return dict((h, '%s-%s-node%d' % (cluster, pool, i)) for i, h in enumerate(sorted(hosts), 1))


def best_drives(nodes, available, parity=None):
    """Drives per node giving the most usable capacity; on a tie, fewer drives and more spares"""
    best = None
    for drives in range(1, available + 1):
        try:
            r = minio_layout(nodes, drives, parity)
        except AnsibleFilterError:
            continue
        usable = r['sets'] * r['data']
        if best is None or usable > best[0]:
            best = (usable, drives)
    return best[1] if best else 0


def minio_resolve_drives(groups, hostvars, larger=False):
    """{host: {'drives': n, 'source': text}, ...}, plus 'problems'.

    A number is used as given. 'auto' uses, in this order: the count recorded at
    deployment, the highest existing MinIO drive label, the best count for the
    server with the fewest usable drives. larger: count disks larger than the others too.
    """
    key = 'usable_with_larger' if larger else 'usable'
    members, problems = _members(groups)
    result, parity = {}, None
    if problems:
        return {'hosts': {}, 'problems': problems}
    for name, hosts in members:
        recorded = set(int(hostvars[h]['cluster_mark']['drives']) for h in hosts
                       if (hostvars[h].get('cluster_mark') or {}).get('drives'))
        if len(recorded) > 1:
            problems.append('%s: servers were deployed with different drive counts: %s.' % (name, sorted(recorded)))
            continue
        fixed = recorded.pop() if recorded else None
        for h in hosts:
            value = str(hostvars[h]['minio_drives_per_node'])
            if value.isdigit() and int(value) > 0:
                if fixed and int(value) != fixed:
                    problems.append('%s: %s is set to %s drives but was deployed with %d. This cannot change after '
                                    'deployment; destroy the cluster first.' % (name, h, value, fixed))
                result[h] = {'drives': int(value), 'source': 'set in inventory'}
            elif value != 'auto':
                problems.append('%s: minio_drives_per_node must be auto or a number, not "%s".' % (h, value))
        auto = [h for h in hosts if str(hostvars[h]['minio_drives_per_node']) == 'auto']
        if auto:
            probes = [hostvars[h].get('disk_probe') or {} for h in hosts]
            labels = [d['index'] for p in probes for d in p.get('drives', []) if d['action'] == 'keep']
            if fixed:
                choice = {'drives': fixed, 'source': 'recorded at deployment'}
            elif not all(key in p for p in probes):
                problems.append('%s: auto needs minio_manage_disks: true. Set a number instead.' % name)
                continue
            elif labels:
                choice = {'drives': max(labels), 'source': 'auto, from existing MinIO drive labels'}
            else:
                lowest = min(p[key] for p in probes)
                choice = {'drives': best_drives(len(hosts), lowest, parity),
                          'source': 'auto, every server has at least %d usable' % lowest}
                if not choice['drives']:
                    empty = [h for h, p in zip(hosts, probes) if p[key] == lowest]
                    problems.append('%s: no usable layout, only %d usable drives on %s.'
                                    % (name, lowest, ', '.join(empty)))
                    continue
            result.update((h, choice) for h in auto)
        counts = [result[h]['drives'] for h in hosts if h in result]
        if parity is None and counts:
            try:
                parity = minio_layout(len(hosts), counts[0])['parity']
            except AnsibleFilterError:
                pass  # reported by minio_pools
    return {'hosts': result, 'problems': problems}


def minio_larger_choice(groups, hostvars):
    """Compare the layout with and without disks that are larger than the others.

    offer is true when using them gives more space and nothing is deployed yet.
    """
    def layout(larger):
        chosen = minio_resolve_drives(groups, hostvars, larger)
        if chosen['problems']:
            return 0, ['no usable layout']
        parity, total, lines = None, 0, []
        for name, hosts in _members(groups)[0]:
            drives = chosen['hosts'][hosts[0]]['drives']
            key = 'usable_with_larger' if larger else 'usable'
            if min(hostvars[h]['disk_probe'].get(key, 0) for h in hosts) < drives:
                return 0, ['%s: not enough usable drives for %d per server' % (name, drives)]
            try:
                r = minio_layout(len(hosts), drives, parity)
            except AnsibleFilterError as e:
                return 0, [str(e)]
            parity = r['parity']
            size = min(hostvars[h]['disk_probe']['drive_size'] for h in hosts)
            space = r['sets'] * r['data'] * size
            total += space
            lines.append('%s: %d drives per server, sets of %d, EC:%d, %d%% usable, about %d GiB'
                         % (name, drives, r['set_size'], r['parity'], r['usable_pct'], space // 1024 ** 3))
        return total, lines

    if _members(groups)[1] or not all('usable' in (hostvars[h].get('disk_probe') or {}) for h in groups['minio']):
        return {'offer': False, 'needed': False, 'without': [], 'with': []}
    without, with_larger = layout(False), layout(True)
    deployed = any((hostvars[h].get('cluster_mark') or {}).get('drives') for h in groups['minio'])
    # A saved drive count that is only reachable with the larger disks: they were chosen before
    needed = deployed and with_larger[0] > 0 and without[0] == 0
    return {'offer': with_larger[0] > without[0] and not deployed, 'needed': needed, 'without': without[1], 'with': with_larger[1]}


def minio_pools(groups, hostvars, cluster, allow_mixed=False):
    """Describe the server pools. Needs numeric drive counts, see minio_resolve_drives.

    Groups pool1, pool2, ... are the pools; without them all servers form one.
    Returns pools, aliases ({hostname: alias}) and problems (list of messages).
    """
    allow_mixed = str(allow_mixed).lower() in ('true', 'yes', '1')
    members, problems = _members(groups)
    pools, aliases, parity = [], {}, None
    if problems:
        return {'pools': [], 'aliases': {}, 'problems': problems}

    for name, hosts in members:
        where = '%s: ' % name
        if not hosts:
            problems.append('%shas no servers.' % where)
            continue
        counts = dict((h, int(hostvars[h]['minio_drives_per_node'])) for h in hosts)
        if len(set(counts.values())) > 1:
            problems.append('%sservers in one pool must use the same number of drives (%s). Use the lowest number, or '
                            'separate pools.' % (where, ', '.join('%s=%d' % c for c in sorted(counts.items()))))
            continue
        pattern = _single_pattern(hosts)
        if not pattern and allow_mixed:
            pattern = '%s-%s-node{1...%d}' % (cluster, name, len(hosts))
            aliases.update(_aliases(cluster, name, hosts))
        elif not pattern:
            problems.append(where + hostname_problem(hosts))
            continue
        drives = counts[hosts[0]]
        try:
            layout = minio_layout(len(hosts), drives, parity)
        except AnsibleFilterError as e:
            problems.append('%s%s.' % (where, e))
            continue
        parity = layout['parity']
        pools.append({'name': name, 'hosts': hosts, 'drives': drives, 'pattern': pattern, 'layout': layout})
    return {'pools': pools, 'aliases': aliases, 'problems': problems}


def _expand(text):
    m = re.match(r'^(.*?)\{(\d+)\.\.\.(\d+)\}(.*)$', text)
    if not m:
        return [text]
    head, first, last, tail = m.groups()
    width = len(last) if first.startswith('0') and len(first) > 1 else 0
    return [head + str(i).zfill(width) + t for i in range(int(first), int(last) + 1) for t in _expand(tail)]


def minio_volume_info(volumes):
    """MINIO_VOLUMES value -> {'hosts': [...], 'paths': [...]}"""
    hosts, paths = set(), set()
    for arg in volumes.split():
        m = re.match(r'^https?://([^/:]+)(?::[^/]*)?(/.*)$', arg)
        if m:
            hosts.update(_expand(m.group(1)))
        paths.update(_expand(m.group(2) if m else arg))
    return {'hosts': sorted(hosts), 'paths': sorted(p for p in paths if p.startswith('/'))}


def minio_servers(groups, hostvars):
    """Identity of every server in the inventory: {name: {'ip': ..., 'pool': ...}}"""
    pools = dict((h, name) for name, hosts in _members(groups)[0] for h in hosts)
    return dict((h, {'ip': str(hostvars[h].get('ansible_host', h)), 'pool': pools.get(h, '')})
                for h in groups['minio'])


def _compare(source, expected, inventory):
    """Compare recorded servers with the inventory. Returns (missing, problems)."""
    missing, problems = [], []
    by_ip = dict((v['ip'], h) for h, v in inventory.items())
    for name, want in sorted(expected.items()):
        have = inventory.get(name)
        if have and have['ip'] != want['ip']:
            problems.append('%s: %s has IP %s, the inventory says %s.' % (source, name, want['ip'], have['ip']))
        elif have and want.get('pool') and have['pool'] != want['pool']:
            problems.append('%s: %s belongs to %s, the inventory puts it in %s.'
                            % (source, name, want['pool'], have['pool']))
        elif not have and want['ip'] in by_ip:
            problems.append('%s: the server at %s is %s, the inventory calls it %s.'
                            % (source, want['ip'], name, by_ip[want['ip']]))
        elif not have:
            missing.append('%s: %s (%s) is part of the cluster but not in the inventory.' % (source, name, want['ip']))
    known = set(v['ip'] for v in expected.values())
    for name, have in sorted(inventory.items()):
        if name not in expected and have['ip'] not in known:
            problems.append('%s: %s (%s) is in the inventory but not part of the cluster.' % (source, name, have['ip']))
    return missing, problems


def minio_lookup_ips(results):
    """Loop results of 'getent ahostsv4 <name>' -> {name: [IPs]}"""
    return dict((r['item'], sorted(set(line.split()[0] for line in r.get('stdout', '').splitlines() if line.strip())))
                for r in results)


def minio_membership(groups, hostvars, record, selected, cluster):
    """Check that the inventory holds exactly the servers of the existing cluster.

    record: this machine's cluster.json, or {}. selected: the hosts in this run, fewer with --limit.
    Uses each server's cluster_mark, existing_volumes and volume_ips (volume host -> IPs, as that
    server resolves them). Returns two lists of messages: missing (members that the inventory
    lacks, or that cannot be matched to it) and problems (everything else).
    """
    inventory = minio_servers(groups, hostvars)
    missing, problems, proven = [], [], False

    left_out = sorted(set(groups['minio']) - set(selected))
    if left_out:
        problems.append('This run leaves out %s. Run it for the whole cluster, without --limit.' % ', '.join(left_out))
    for what, key in (('IP address', lambda h: inventory[h]['ip']), ('name', lambda h: h.lower())):
        seen = {}
        for h in sorted(inventory):
            seen.setdefault(key(h), []).append(h)
        problems += ['The inventory lists the same %s twice: %s.' % (what, ', '.join(v))
                     for v in seen.values() if len(v) > 1]

    sources = [('Record on this machine', record)]
    sources += [('Record on ' + h, hostvars[h].get('cluster_mark') or {}) for h in sorted(selected)]
    for source, data in sources:
        if data.get('servers'):
            result = _compare(source, data['servers'], inventory)
        elif data.get('nodes'):       # written before names were recorded: IPs only
            ips = dict((v['ip'], h) for h, v in inventory.items())
            result = _compare(source, dict((ips.get(ip, 'the server at ' + ip), {'ip': ip}) for ip in data['nodes']),
                              inventory)
        else:
            continue
        missing += result[0]
        problems += result[1]
        # Aliases follow from names and pools, so a record with IPs only does not prove them
        if data.get('servers') and all(v.get('pool') for v in data['servers'].values()) and not (result[0] or result[1]):
            proven = True

    names = dict((h.lower(), h) for h in inventory)
    by_ip = dict((v['ip'], h) for h, v in inventory.items())
    alias = re.compile('^%s-pool[0-9]+-node[0-9]+$' % re.escape(cluster))
    # A generated alias proves nothing by itself. If it no longer resolves, it is accepted only as the
    # exact alias of a recorded server, and only if a record matches the whole inventory.
    recorded = {}
    if proven and not (missing or problems):
        for pool, hosts in _members(groups)[0]:
            recorded.update((a, h) for h, a in _aliases(cluster, pool, hosts).items())
    any_volumes = False
    for h in sorted(selected):
        volume_hosts = minio_volume_info(hostvars[h].get('existing_volumes') or '')['hosts']
        ips = hostvars[h].get('volume_ips') or {}
        any_volumes = any_volumes or bool(volume_hosts)
        matched, unresolved = {}, []
        for v in volume_hosts:
            found = [ip for ip in ips.get(v) or [] if not ip.startswith('127.')]
            server = names.get(v.lower()) or names.get(v.lower().split('.')[0]) or by_ip.get(v)
            if server and found and inventory[server]['ip'] not in found:
                missing.append('MINIO_VOLUMES on %s: %s is %s there, but the inventory says %s.'
                               % (h, v, ', '.join(found), inventory[server]['ip']))
                continue
            server = server or next((by_ip[ip] for ip in found if ip in by_ip), None)
            if not server and not found:
                server = recorded.get(v)
            if server:
                matched.setdefault(server, []).append(v)
            elif not found and alias.match(v):
                unresolved.append(v)
            else:
                missing.append('MINIO_VOLUMES on %s: %s%s is not in the inventory.'
                               % (h, v, ' (%s)' % ', '.join(found) if found else ''))
        problems += ['MINIO_VOLUMES on %s: %s are the same server, %s.' % (h, ' and '.join(v), server)
                     for server, v in sorted(matched.items()) if len(v) > 1]
        if unresolved:
            missing.append('MINIO_VOLUMES on %s: cannot tell which servers these are: %s.' % (h, ', '.join(unresolved)))
        elif volume_hosts and (hostvars[h].get('cluster_mark') or recorded):
            extra = sorted(set(inventory) - set(matched))
            if extra and not missing:
                problems.append('MINIO_VOLUMES on %s does not include %s from the inventory.' % (h, ', '.join(extra)))

    marked = [h for h in sorted(selected) if hostvars[h].get('cluster_mark')]
    if marked and not (any_volumes or record or any(hostvars[h]['cluster_mark'].get('servers') for h in marked)):
        missing.append('%s belong to cluster %s, but nothing records which other servers do.' % (', '.join(marked), cluster))
    return {'missing': missing, 'problems': problems}


class FilterModule(object):
    def filters(self):
        return {'minio_pools': minio_pools, 'minio_resolve_drives': minio_resolve_drives, 'minio_larger_choice': minio_larger_choice,
                'minio_volume_info': minio_volume_info, 'minio_servers': minio_servers,
                'minio_lookup_ips': minio_lookup_ips, 'minio_membership': minio_membership}
