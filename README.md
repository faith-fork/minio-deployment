# MinIO community edition: distributed lab deployment

Ansible for a distributed MinIO cluster with systemd on RHEL-family 8/9 x86_64 servers or VMs.

> **Lab use.** Upstream archived `minio/minio` and no longer patches it. This deploys the last
> release, `RELEASE.2025-10-15T17-29-55Z`, built from source. The lab settings also disable
> SELinux and firewalld.

## Use

```bash
# 1. Once: build minio and mc (needs Go 1.24+ and 3 GB free)
scripts/build-binaries.sh

# 2. List your servers, then review inventories/lab/group_vars/all.yml
cp inventories/lab-hosts.example.yml inventories/lab/hosts.yml

# 3. Read-only checks: SSH, hostnames, disk plan, erasure layout
ansible-playbook -i inventories/lab preflight.yml

# 4. Deploy. Asks for passwords, and for "yes" before formatting
ansible-playbook -i inventories/lab deploy-lab.yml
```

Running step 4 again is safe: drives already labelled `MINIODISK<n>` are kept, not formatted.

## Several clusters

Give each cluster its own inventory folder and its own `minio_cluster_name`:

```bash
cp -r inventories/lab inventories/lab-b
vi inventories/lab-b/group_vars/all.yml   # minio_cluster_name: lab-b
vi inventories/lab-b/hosts.yml            # that cluster's IPs
ansible-playbook -i inventories/lab-b preflight.yml
```

Deploy writes the cluster name and ID to `/etc/minio-cluster.json` on every server and records it
in `artifacts/clusters/<name>/`. Every playbook then stops, without changes, if a server belongs to
another cluster, if two clusters share a name, or if more than one inventory is selected.
MinIO servers without an ID, such as hand-built ones, need an extra confirmation.

## Destroy and reinstall

```bash
ansible-playbook -i inventories/lab destroy-lab.yml   # PERMANENTLY deletes all objects
ansible-playbook -i inventories/lab deploy-lab.yml
```

Destroy lists every disk it will wipe and asks you to type the cluster name. It only wipes whole disks
labelled `MINIODISK<n>`; spares and other disks are left alone. It removes MinIO, `mc`,
node_exporter and their settings. It keeps the host setup: admin user, `/etc/hosts`, sysctl, SSH
ports, SELinux and firewalld state. All nodes must be reachable.

## Disks

Set `minio_drives_per_node`; remaining disks are listed as spares and left alone. The plan never
selects a disk that is mounted, partitioned, or part of LVM/RAID. A disk holding old data is
refused unless `minio_wipe_disks: true`. Use `minio_exclude_disks` to protect specific disks.

| Nodes | Drives per node | Set size | Usable | Nodes down (read / write) |
|---|---|---|---|---|
| 4 | 16 or 20 | 16 | 75% | 1 / 1 |
| 4 | 18 | 12 | 67% | 1 / 1 |
| 4 | 22 | 8 | 50% | 2 / 1 |
| 6 | 16, 18, 20, 22 | 12 | 67% | 2 / 2 |
| 8 | 16, 18, 20, 22 | 16 | 75% | 2 / 2 |

Choose nodes and drives before the first deployment. MinIO cannot change them afterwards; it
grows by adding a server pool, which this playbook does not do.

## Notes

- Passwords are prompted for and not stored on this machine. Enter the same MinIO password on
  later runs: a different one changes it and restarts the cluster.
- Plain HTTP is the default. For HTTPS set `minio_tls_enabled: true`, or add
  `-e minio_tls_enabled=true` on every run. This creates a lab CA in `artifacts/clusters/<name>/tls` (not in git):
  back up `ca.key`, and trust `ca.crt` on clients. Switching restarts the cluster.
- Reboot once after the first run to finish disabling SELinux.
- Logs: `journalctl -u minio`.
- Tests: `python3 -m unittest discover tests`

## License

[MIT](LICENSE) for the code in this repository. MinIO and `mc`, which the build script downloads
and builds from source, are licensed separately under the GNU AGPLv3.
