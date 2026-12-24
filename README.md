# MinIO community edition: distributed lab deployment

Ansible for a distributed MinIO cluster with systemd on RHEL-family 8/9 x86_64 servers or VMs.

> **Lab use.** Upstream archived `minio/minio` and no longer patches it. This deploys the last
> release, `RELEASE.2025-10-15T17-29-55Z`, built from source. The lab settings also disable
> SELinux and firewalld.

## Use

```bash
# 1. Once: build minio and mc (needs Go 1.24+ and 3 GB free). mc is always needed;
#    for MinIO itself, deploy also accepts an RPM
scripts/build-binaries.sh

# 2. List your servers, then review inventories/lab/group_vars/all.yml
cp inventories/lab-hosts.example.yml inventories/lab/hosts.yml

# 3. Read-only checks: SSH, hostnames, disk plan, erasure layout.
#    On servers that already run another MinIO it shows a preview
ansible-playbook -i inventories/lab preflight.yml

# 4. Prepare the servers: local user, system settings, node_exporter, drives.
#    Asks for "yes" before formatting, and offers a reboot at the end
ansible-playbook -i inventories/lab bootstrap-lab.yml

# 5. Install MinIO. Asks where the RPM is and for the MinIO password. Never formats a disk
ansible-playbook -i inventories/lab deploy-lab.yml
```

Steps 4 and 5 repeat the checks of step 3 and can be run again. Bootstrap keeps drives already
labelled `MINIODISK<n>`. Deploy also changes the version or settings of a running cluster; it stops if a
server is not bootstrapped, a drive is not mounted, or a reboot is still needed. After replacing a
failed disk, run bootstrap, then deploy.

## Hostnames

MinIO addresses the servers of a pool as a range, so their names should differ in one number:
`minio01`-`minio04`, or `node01CL2`-`node04CL2`. For unrelated names, such as `alpha` and `db7`,
set `minio_allow_mixed_hostnames: true`. The playbook then adds aliases such as
`<cluster>-pool1-node1` to `/etc/hosts`, in alphabetical order. Do not rename servers after deployment.

## Server pools

Servers with different drive counts, or two hostname ranges, can form one cluster as separate pools:

```yaml
all:
  children:
    minio:
      children:
        pool1:
          hosts:
            node01CL2: {ansible_host: 192.0.2.11}
            node02CL2: {ansible_host: 192.0.2.12}
        pool2:
          hosts:
            node01CL3: {ansible_host: 192.0.2.21}
            node02CL3: {ansible_host: 192.0.2.22}
```

Drive counts are chosen automatically for each pool, see [Disks](#disks). To set them yourself:

```bash
echo 'minio_drives_per_node: 16' > inventories/lab/group_vars/pool1.yml
echo 'minio_drives_per_node: 20' > inventories/lab/group_vars/pool2.yml
```

All servers in one pool use the same number of drives; any extra ones stay spare. Each pool must
keep its own quorum: if one pool is down, the cluster is down. The first pool sets the parity.

## Several clusters

Give each cluster its own inventory folder and its own `minio_cluster_name`:

```bash
cp -r inventories/lab inventories/lab-b
vi inventories/lab-b/group_vars/all.yml   # minio_cluster_name: lab-b
vi inventories/lab-b/hosts.yml            # that cluster's IPs
ansible-playbook -i inventories/lab-b preflight.yml
```

Bootstrap writes the cluster name, ID and member servers to `/etc/minio-cluster.json` on every server and records it
in `artifacts/clusters/<name>/`. Every playbook then stops, without changes, if a server belongs to
another cluster, if two clusters share a name, or if more than one inventory is selected.
They also stop unless the inventory holds exactly the recorded servers (names, IPs and pools) and those in
the existing `MINIO_VOLUMES`, or if `--limit` leaves servers out. MinIO servers without an ID, such as hand-built ones, need an extra confirmation.

## Destroy and reinstall

```bash
ansible-playbook -i inventories/lab destroy-lab.yml   # PERMANENTLY deletes all objects
ansible-playbook -i inventories/lab bootstrap-lab.yml
ansible-playbook -i inventories/lab deploy-lab.yml
```

Destroy lists every disk it will wipe and asks you to type the cluster name. It only wipes whole disks
labelled `MINIODISK<n>`, or holding the paths in the server's current `MINIO_VOLUMES`; other disks are
left alone. It stops if the cluster has servers that are not in the inventory; if those are gone for
good, add `-e minio_ignore_outside_servers=true`. It removes MinIO, `mc`,
node_exporter and their settings. It keeps the host setup: admin user, `/etc/hosts`, sysctl, SSH
ports, SELinux and firewalld state. All nodes must be reachable.

## Disks

By default (`minio_drives_per_node: auto`) each pool uses the drive count that gives the most usable
space on its smallest server; on a tie it uses fewer drives. For example, 4 servers with 18 drives
use 16 and keep 2 spare. The count is saved on the servers by bootstrap and never recalculated. The plan never
selects a disk that is mounted, partitioned, or part of LVM/RAID. A disk holding old data is
refused unless `minio_wipe_disks: true`, which allows only an old xfs, ext2, ext3 or ext4 filesystem. Disks
with RAID, LVM, LUKS, ZFS or any other content, several signatures, or unreadable metadata are always
refused, and so are disks on which `lsblk`, `blkid` and `wipefs` do not all find the same; to use one, clear it yourself first. Raw data without any signature cannot be recognised.
Right before formatting or wiping, each disk is checked again and must still have the same WWN, serial number,
size and contents as in the plan. A disk without a WWN, serial number or kernel sequence number is not used; on
VMware, set `disk.EnableUUID`. Use `minio_exclude_disks` to protect specific disks.

| Nodes | Drives per node | Set size | Usable | Nodes down (read / write) |
|---|---|---|---|---|
| 4 | 16 or 20 | 16 | 75% | 1 / 1 |
| 4 | 18 | 12 | 67% | 1 / 1 |
| 4 | 22 | 8 | 50% | 2 / 1 |
| 6 | 16, 18, 20, 22 | 12 | 67% | 2 / 2 |
| 8 | 16, 18, 20, 22 | 16 | 75% | 2 / 2 |

Choose nodes and drives before the first deployment. MinIO cannot change them afterwards; it
grows by adding a server pool, which this playbook does not do.

Disks of a different size are listed first. If larger ones would give the cluster more space, the
playbook shows both layouts and asks whether to use them. MinIO fills them only to about the size of
the other drives. To answer in advance, set `minio_allow_larger_disks` to `true` or `false`.

## Notes

- Deploy asks whether the MinIO RPM is already on the Ansible machine (give its path) or must be
  downloaded (give a link), then installs it on every server. The build from step 1 can be used instead.
  To answer in advance: `-e minio_package=/path/minio.rpm`, a link, or `built`. MinIO no longer offers
  community RPMs for download, and AIStor RPMs are refused. The RPM's signature is not checked, so use a
  source you trust.
- If a broken package repo stops an install, the playbook asks which repos to ignore and tries again.
  To answer in advance: `-e minio_ignore_repos=name1,name2`. The servers' repo files are not changed.
- Passwords are prompted for and not stored on this machine. Enter the same MinIO password on
  later runs: a different one changes it and restarts the cluster.
- Plain HTTP is the default. For HTTPS set `minio_tls_enabled: true`, or add
  `-e minio_tls_enabled=true` on every run. This creates a lab CA in `artifacts/clusters/<name>/tls` (not in git):
  back up `ca.key`, and trust `ca.crt` on clients. Switching restarts the cluster.
- Bootstrap offers to reboot all servers together, unless MinIO is running. Reboot the servers of a running
  cluster one at a time.
- Logs: `journalctl -u minio`.
- Tests: `python3 -m unittest discover tests` (about 2 minutes; image files stand in for disks).
  `tests/vm/missing_drive.py` runs everything on a throwaway virtual machine: a disk swapped after the
  confirmation, a missing drive after an unmount and after a reboot, disk replacement, and destroy.
  `tests/vm/swap_during_write.py` swaps a disk between the last check and the write.
- One dead drive does not stop MinIO: the server boots, and the erasure sets cover for it.

## License

[MIT](LICENSE) for the code in this repository. MinIO and `mc`, which the build script downloads
and builds from source, are licensed separately under the GNU AGPLv3.
