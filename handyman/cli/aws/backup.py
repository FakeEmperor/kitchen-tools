#!/usr/bin/env python3
import json
from datetime import datetime, timezone
from pathlib import Path

import boto3
import click


def _root_volume(instance) -> tuple[str, str]:
    """Return (volume-id, device-name) for instance’s root EBS volume."""
    root_dev = instance.root_device_name
    for bd in instance.block_device_mappings:
        if bd["DeviceName"] == root_dev:
            return bd["Ebs"]["VolumeId"], root_dev
    raise RuntimeError(f"Root volume not found for {instance.id}")


@click.group()
def main():
    """Tiny EC2 root-volume snapshot/restore toolkit."""
    pass


@main.command()
@click.argument("instances", required=True, nargs=-1)
@click.option(
    "-o",
    "--output-file",
    "out_file",
    type=click.Path(writable=True),
    default="snapshots.json",
    show_default=True,
    help="Manifest file.",
)
def snapshot(instances: list[str], out_file: Path) -> None:
    """
    Make snapshots of the *root* volumes for the given instance(s).
    """
    session = boto3.Session()
    ec2 = session.resource("ec2")
    ec2c = session.client("ec2")

    manifest = []
    snap_ids = []

    for iid in instances:
        inst = ec2.Instance(iid)
        vol_id, _ = _root_volume(inst)

        ts = datetime.now(tz=timezone.utc).isoformat(timespec="seconds")
        desc = f"Root backup of {iid} @ {ts}"
        snap = ec2c.create_snapshot(
            VolumeId=vol_id,
            Description=desc,
            TagSpecifications=[
                {
                    "ResourceType": "snapshot",
                    "Tags": [
                        {"Key": "SourceInstance", "Value": iid},
                        {"Key": "Created", "Value": ts},
                    ],
                }
            ],
        )
        snap_id = snap["SnapshotId"]
        snap_ids.append(snap_id)

        click.echo(f"[{iid}] snapshot → {snap_id}")
        manifest.append({"instance_id": iid, "snapshot_id": snap_id, "timestamp": ts})

    click.echo("Waiting for AWS to finish snapshotting...")
    waiter = ec2c.get_waiter("snapshot_completed")
    waiter.wait(SnapshotIds=list(ids))

    Path(out_file).write_text(json.dumps(manifest, indent=2), encoding="utf-8")
    click.echo(f"📄  Manifest written to {out_file}")


@main.command()
@click.option(
    "-f",
    "--manifest-file",
    "manifest_path",
    type=click.Path(exists=True),
    default="snapshots.json",
    show_default=True,
    help="JSON file produced by the snapshot command.",
)
@click.option(
    "-i", "--instance", "instances", required=False, multiple=True, help="Filter instances to restore from the manifest."
)
@click.option("--stop/--no-stop", default=True, show_default=True, help="Stop instances before swapping the root volume.")
@click.option(
    "--detach/--no-detach",
    default=True,
    show_default=True,
    help="Detach current root volume before attaching the restored volume.",
)
def restore(manifest_path: str, instances: list[str] | None, stop: bool, detach: bool) -> None:
    """
    Replace instances’ root volumes with volumes from stored snapshots.
    """
    session = boto3.Session()
    ec2 = session.resource("ec2")
    ec2c = session.client("ec2")

    manifest_spec = json.loads(Path(manifest_path).read_text(encoding="utf-8"))
    manifest = {m["instance_id"]: m for m in manifest_spec}

    if instances:
        missing = [iid for iid in instances if iid not in manifest]
        if missing:
            raise click.UsageError(f"Instance(s) not found in manifest: {', '.join(missing)}")
    else:
        instances = list(manifest.keys())

    if not instances:
        raise click.UsageError("No instances specified in the manifest.")

    for iid in instances:
        rec = manifest[iid]
        inst = ec2.Instance(iid)
        snap_id = rec["snapshot_id"]
        vol_id, dev = _root_volume(inst)

        click.echo(f"[{iid}] Restoring {iid} from {snap_id}")

        if stop and inst.state["Name"] != "stopped":
            click.echo(f"[{iid}] Stopping instance...")
            inst.stop()
            inst.wait_until_stopped()

        if detach:
            click.echo(f"[{iid}] Detaching current root volume {vol_id} ({dev})...")
            ec2c.detach_volume(VolumeId=vol_id, InstanceId=iid, Device=dev)
            ec2c.get_waiter("volume_available").wait(VolumeIds=[vol_id])

        click.echo(f"[{iid}] Creating new volume from snapshot...")
        new_vol = ec2c.create_volume(
            SnapshotId=snap_id,
            AvailabilityZone=inst.placement["AvailabilityZone"],
            TagSpecifications=[
                {
                    "ResourceType": "volume",
                    "Tags": [
                        {"Key": "RestoredFromSnapshot", "Value": snap_id},
                        {"Key": "OriginalInstance", "Value": iid},
                    ],
                }
            ],
        )
        new_vid = new_vol["VolumeId"]
        waiter = ec2c.get_waiter("volume_available")
        waiter.wait(VolumeIds=[new_vid])

        click.echo(f"[{iid}] Attaching new volume {new_vid} to {dev}...")
        ec2c.attach_volume(VolumeId=new_vid, InstanceId=iid, Device=dev)

        if stop:
            click.echo(f"[{iid}] Starting instance...")
            inst.start()

        click.secho(f"[{iid}] restore complete", fg="green", bold=True)

    click.echo("Finished restoring instances.")


if __name__ == "__main__":
    main()
