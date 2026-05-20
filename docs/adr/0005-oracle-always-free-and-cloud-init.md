# ADR 0005: A live server on Oracle Always Free, set up by cloud-init

**Status:** accepted · 2026-12-17

## Context
The public demo is a static recording and needs no server. Recording real data does:
ingest must poll VBB every 10 s around the clock, and the archive has to grow for 3 to 4
weeks before a real scorecard exists. VBB publishes no history, so every hour the recorder
is down is lost for good. The budget is €0.

## Decision
Run the existing `docker compose` stack on one Oracle Cloud Always Free Arm VM
(`VM.Standard.A1.Flex`, 1 OCPU, 6 GB, Frankfurt).
- `deploy/oci/grab_vm.sh` requests the VM until there is capacity and enforces the free limits.
- `deploy/oci/cloud-init.yaml` installs and starts everything on first boot.
- Only SSH is open. The API has no login, so it is reached through an SSH tunnel.

## Why not a PaaS
| Need | Typical free PaaS, e.g. Render (December 2026) | This VM |
| --- | --- | --- |
| Poll all day without visitors | free web services stop after 15 min without traffic | always on |
| Keep Postgres for weeks | free database expires after 30 days, 1 GB, no backups | a container on a disk we control |
| Keep Parquet files | local files are lost when the service stops | 50 GB disk |
| Five cooperating services | split into separate services and configuration | the same compose file as on a laptop |

A paid PaaS or small VPS would also work. Nothing here depends on Oracle except the script
that requests the VM: the compose file, and most of the cloud-init file, run on any Ubuntu host.

## Why cloud-init
- The setup is in git, reviewed and repeatable, instead of a list of commands typed over SSH.
- Capacity may appear at 3 a.m. The VM must finish on its own.
- Terraform and Ansible were rejected: for one VM they add a tool and a state file, and
  Terraform does not wait for capacity by itself.

## Consequences
- **Capacity:** free Arm VMs in Frankfurt are often sold out. The wait can be days.
- **Reclaim:** Oracle may take back a VM whose CPU, network and memory use all stay under 20% for
  7 days. 1 OCPU and 6 GB, half the free allowance, makes 20% easier to exceed than the full size.
- **Terms change:** Oracle halved the free Arm allowance in 2026. The limits are constants at the
  top of the script and must be checked if it starts refusing or Oracle starts charging.
- **No backup:** the archive lives on one disk. Copying it elsewhere is still to be done.
- **We are the operator:** updates to Headway, Docker and Ubuntu are our job.
- **cloud-init runs once:** changing the file does not change a running VM.
- **Contact details:** the VBB User-Agent is part of the VM's user data, so anyone with access to
  the Oracle account or the VM can read it. It is never in the repository.
