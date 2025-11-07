import os
from typing import Sequence

import click
import hcl2


def find_tf_files(directory: os.PathLike | str, skip_dirs: Sequence[os.PathLike[str] | str] | None = None) -> list[os.PathLike]:
    tf_files = []
    if skip_dirs is None:
        skip_dirs = []

    for root, dirs, files in os.walk(directory):
        dirs[:] = [d for d in dirs if d not in skip_dirs]
        for file in files:
            if file.endswith(".tf"):
                tf_files.append(os.path.join(root, file))
    return tf_files


def parse_tf_file(file_path: os.PathLike) -> dict[str, list[dict]]:
    with open(file_path, "r") as f:
        return hcl2.load(f)  # type: ignore


def check_resource_tags(parsed: dict[str, list[dict]], file_path: os.PathLike):
    missing = []
    # Look for resource blocks
    if not "resource" in parsed:
        return missing
    for resource_types in parsed["resource"]:
        for resource_type, resources in resource_types.items():
            for resource_name, resource_configs in resources.items():
                # Terraform resource blocks may be a list of maps, so iterate if needed.
                for resource_config in resource_configs if isinstance(resource_configs, list) else [resource_configs]:
                    tags = resource_config.get("tags", {})
                    # Check if the 'tags' block exists and if 'Name' is present in it.
                    if "Name" not in tags and "name" not in tags:
                        missing.append(
                            {
                                "resource_type": resource_type,
                                "resource_name": resource_name,
                                "file": str(file_path),
                            }
                        )
    return missing


def group_missing(missing: list[dict], fields: list[str]) -> list[dict] | dict[str, list[dict | list]]:
    if not fields:
        return missing
    grouped = {}
    field = fields[0]
    for item in missing:
        key = item.get(field, "Undefined")
        grouped.setdefault(key, []).append(item)
    if len(fields) > 1:
        for key, items in grouped.items():
            grouped[key] = group_missing(items, fields[1:])
    return grouped


def print_grouped(grouped: list[dict] | dict[str, list], indent: int = 0, **secho_styling):
    if isinstance(grouped, list):
        for item in grouped:
            click.secho(
                " " * indent + f"- {item['resource_type']}.{item['resource_name']} (defined in {item['file']})", **secho_styling
            )
    elif isinstance(grouped, dict):
        for key, sub in sorted(grouped.items()):
            click.secho(" " * indent + f"{key}:", **secho_styling)
            print_grouped(sub, indent + 2, **secho_styling)


@click.command()
@click.argument("directory", type=click.Path(exists=True))
@click.option(
    "--group-by", default="", help="Comma-separated fields to group results by. Options: file, resource_name, resource_type."
)
@click.option(
    "--skip-dirs",
    default=".terraform, .git, modules",
    help="Comma-separated list of directories to skip. Default: .git, .terraform, modules.",
)
def main(directory: str, group_by: str, skip_dirs: str):  # pyright: ignore[reportRedeclaration]
    """Scan a Terraform configuration directory and list resources missing a 'Name' tag."""
    group_fields = [field.strip() for field in group_by.split(",") if field.strip()] if group_by else []
    skip_dirs: list[str] = [field.strip() for field in skip_dirs.split(",") if field.strip()] if skip_dirs else []

    tf_files = find_tf_files(directory, skip_dirs=skip_dirs)
    missing_tags = []
    for tf_file in tf_files:
        try:
            parsed = parse_tf_file(tf_file)
        except Exception:
            click.secho(f"Failed to parse {tf_file}. Skipping.", fg="red", err=True)
            raise
        missing_tags.extend(check_resource_tags(parsed, tf_file))

    if not missing_tags:
        click.secho("All resources have a 'Name' tag.", fg="green")
        return

    if group_fields:
        grouped = group_missing(missing_tags, group_fields)
        click.echo("Resources missing a 'Name' tag (grouped by " + ", ".join(group_fields) + "):")
        print_grouped(grouped, fg="yellow")
    else:
        click.echo("Resources missing a 'Name' tag:")
        print_grouped(missing_tags, fg="yellow")


if __name__ == "__main__":
    main()
