import asyncio
import itertools
import json
import logging
import sys
from abc import abstractmethod
from datetime import datetime, timezone
from pathlib import Path
from typing import Sequence

import boto3
import botocore.exceptions
import cattr
import click
import tabulate
import tqdm
from pydantic import BaseModel, Field
from ruamel.yaml import YAML

from handyman.utils.aws.ec2 import (
    fetch_prices,
    fetch_spot_placement_scores_multi,
    get_instance_types,
)

yaml = YAML(typ="safe")

logger = logging.getLogger(__name__)

# @attr.s(auto_attribs=True)
# class InstanceInfo:
#     """Class to hold instance information and pricing details."""
#     instance_type: str

#     cpus: float
#     memory: float
#     local_disk: float

#     spot_24h: float
#     spot_7d: float
#     ondemand: float
#     ondemand_description: str
#     spot_24h_capacity: float
#     spot_7d_capacity: float

#     @property
#     def spot_24h_per_cpu(self) -> float:
#         """Returns the spot price per CPU for 24 hours."""
#         return self.spot_24h / self.cpus

#     @property
#     def spot_7d_per_cpu(self) -> float:
#         """Returns the spot price per CPU for 7 days."""
#         return self.spot_7d / self.cpus

#     @property
#     def spot_24h_per_gib(self) -> float:
#         """Returns the spot price per GiB for 24 hours."""
#         return self.spot_24h / self.memory

#     @property
#     def spot_7d_per_gib(self) -> float:
#         """Returns the spot price per GiB for 7 days."""
#         return self.spot_7d / self.memory


#     @classmethod
#     def from_instance_type(cls, instance_type: str, price_info: dict) -> "InstanceInfo":
#         """Creates an InstanceInfo object from instance type and price information."""
#         return cls(
#             instance_type=instance_type,
#             spot_24h=price_info.get("spot_24h", 0.0),
#             spot_7d=price_info.get("spot_7d", 0.0),
#             ondemand=price_info.get("ondemand", 0.0),
#             ondemand_description=price_info.get("ondemand_description", ""),
#             spot_24h_capacity=price_info.get("spot_24h_capacity", 1.0),
#             spot_7d_capacity=price_info.get("spot_7d_capacity", 1.0),
#         )


def _get_accelerator_info(instance_info: dict, accelerator_type: str) -> dict | None:
    accelerator_info = instance_info.get(accelerator_type, [])
    if not accelerator_info:
        return None
    accelerator_info = accelerator_info[0]
    return {
        "Manufacturer": accelerator_info["Manufacturer"],
        "Count": accelerator_info["Count"],
        "Name": accelerator_info["Name"],
        "TotalMemoryInMiB": instance_info[f"Total{accelerator_type.rstrip('s')}MemoryInMiB"],
        "MemoryInMiB": accelerator_info["MemoryInfo"]["SizeInMiB"],
    }


def _filter_by_accelerator(accelerator_info: dict | None, manufacturer: str | None, mem_min: int | None) -> bool:
    if accelerator_info is None:
        return manufacturer is None and mem_min is None
    if manufacturer != "*" and manufacturer is not None:
        if accelerator_info["Manufacturer"].lower() != manufacturer:
            return False
    if mem_min is not None and accelerator_info["TotalMemoryInMiB"] < 1024 * mem_min:
        return False
    return True


@click.group()
def main():
    """Entry point for the script."""


format_option = click.option(
    "--format", type=click.Choice(("json", "yaml", "names", "csv", "table", "plain"), case_sensitive=False), default="plain"
)
region_option = click.option("--region", type=str, default="eu-central-1", required=False, help="AWS region to query")


@main.command("pricing")  # type: ignore
@click.argument("instance_types", nargs=-1, type=str, required=True)
@format_option
@region_option
def fetch_pricing(instance_types: list[str], region: str, format: str):
    """Fetches pricing information for given instance types in the specified region."""
    # Flatten instance type arguments
    instance_types = [
        instance_type
        for instance_type in itertools.chain.from_iterable(
            (instance_type.lower().strip().split(",") for instance_type in instance_types or [])
        )
        if instance_type
    ]

    ec2 = boto3.client("ec2", region_name=region)

    instance_info = {
        instance_type["InstanceType"]: instance_type
        for instance_type in get_instance_types(
            ec2,
            filters=[
                {
                    "Name": "instance-type",
                    "Values": instance_types,
                }
            ],
        )
    }
    prices = asyncio.run(fetch_prices(instance_types, region))

    info = [
        {
            "InstanceType": instance_type,
            "PriceSpot24h": prices[instance_type].spot_24h,
            "PriceSpot7d": prices[instance_type].spot_7d,
            "PriceSpotPerCPU24h": prices[instance_type].spot_24h / instance_info[instance_type]["VCpuInfo"]["DefaultCores"],
            "PriceSpotPerCPU7d": prices[instance_type].spot_7d / instance_info[instance_type]["VCpuInfo"]["DefaultCores"],
            "PriceSpotPerGB24h": prices[instance_type].spot_24h
            / (instance_info[instance_type]["MemoryInfo"]["SizeInMiB"] / 1024),
            "PriceSpotPerGB7d": prices[instance_type].spot_7d / (instance_info[instance_type]["MemoryInfo"]["SizeInMiB"] / 1024),
            "PriceOnDemand": prices[instance_type].ondemand,
            "CPUCores": instance_info[instance_type]["VCpuInfo"]["DefaultCores"],
            "MemoryGiB": instance_info[instance_type]["MemoryInfo"]["SizeInMiB"] / 1024,
            "LocalDiskGiB": instance_info[instance_type].get("InstanceStorageInfo", {}).get("TotalSizeInGB", 0),
        }
        for instance_type in instance_types
    ]
    averages = {
        "InstanceType": "Average",
        "PriceSpot24h": sum(p["PriceSpot24h"] for p in info) / len(info),
        "PriceSpot7d": sum(p["PriceSpot7d"] for p in info) / len(info),
        "PriceSpotPerCPU24h": sum(p["PriceSpotPerCPU24h"] for p in info) / len(info),
        "PriceSpotPerCPU7d": sum(p["PriceSpotPerCPU7d"] for p in info) / len(info),
        "PriceSpotPerGB24h": sum(p["PriceSpotPerGB24h"] for p in info) / len(info),
        "PriceSpotPerGB7d": sum(p["PriceSpotPerGB7d"] for p in info) / len(info),
        "PriceOnDemand": sum(p["PriceOnDemand"] for p in info) / len(info),
        "CPUCores": sum(p["CPUCores"] for p in info) / len(info),
        "MemoryGiB": sum(p["MemoryGiB"] for p in info) / len(info),
        "LocalDiskGiB": sum(p["LocalDiskGiB"] for p in info) / len(info),
    }
    info.append(averages)

    if format == "json":
        print(json.dumps(info, indent=2))
    elif format == "yaml":
        yaml.dump(info, sys.stdout)
    elif format == "names":
        print("\n".join(instance_types))
    elif format == "csv":
        import csv

        # csv 2 floating point precision
        writer = csv.DictWriter(sys.stdout, fieldnames=info[0].keys())
        writer.writeheader()
        for row in info:
            writer.writerow({k: f"{v:.2f}" if isinstance(v, float) else v for k, v in row.items()})
    elif format == "plain":
        for instance in info:
            print(
                f"- InstanceType: {instance['InstanceType']}"
                f"\n  PriceSpot24h: {instance['PriceSpot24h']:.2f} ({instance['PriceSpotPerCPU24h']:.2f}/CPU, {instance['PriceSpotPerGB24h']:.2f}/GiB), "
                f"PriceSpot7d: {instance['PriceSpot7d']:.2f} ({instance['PriceSpotPerCPU24h']:.2f}/CPU, {instance['PriceSpotPerGB7d']:.2f}/GiB), "
                f"PriceOnDemand: {instance['PriceOnDemand']:.2f} ({instance['PriceOnDemand'] / instance['CPUCores']:.2f}/CPU)"
                f"\n  CPUs: {instance['CPUCores']:.2f}, Memory: {instance['MemoryGiB']:.2f}GiB, LocalDisk: {instance['LocalDiskGiB']:.2f}GiB"
            )
    else:
        raise ValueError(f"Unknown format", format)


class CacheEntry(BaseModel):
    last_updated: datetime = Field(default_factory=lambda: datetime.now(tz=timezone.utc))

    @abstractmethod
    def update(self, value):
        self.last_updated = datetime.now(tz=timezone.utc)


class PricingDataCache(CacheEntry):
    price: float


class PlacementScoreCache(CacheEntry):
    azs: dict[str, float]


class RegionCache(CacheEntry):
    placement_score_cache: dict[str, PlacementScoreCache]
    ondemand_pricing_data: dict[str, PricingDataCache]
    spot_pricing_data: dict[str, PricingDataCache]


class CacheData(BaseModel):
    regions: dict[str, RegionCache]


def populate_cache(cache: RegionCache, region: str, instance_types: list[str], client):
    pass


@main.command("find")  # type: ignore
@format_option
@region_option
@click.option("--cpus-min", type=int, default=0, help="Minimum number of vCPUs")
@click.option("--cpus-max", type=int, default=None, help="Maximum number of vCPUs")
@click.option("--memory-min", type=int, default=0, help="Minimum memory in GiB")
@click.option("--memory-max", type=int, default=None, help="Maximum memory in GiB")
@click.option("--memory-core-min", type=int, default=None, help="Minimum memory per core in GiB")
@click.option("--memory-core-max", type=int, default=None, help="Maximum memory per core in GiB")
@click.option("--local-disk-core-min", type=int, default=None, help="Minimum local disk per core in GiB")
@click.option("--local-disk-min", type=int, default=0, help="Minimum local disk size in GiB")
@click.option("--instance-types", type=str, default=None, multiple=True, help="Filter by instance type")
@click.option(
    "--price-core-hour-max",
    type=float,
    default=None,
    help="Maximum price per core-hour",
)
@click.option(
    "--sort-by",
    type=str,
    # type=click.Choice(
    #     [
    #         sort_by_arg + suffix
    #         for suffix in ("", "+")
    #         for sort_by_arg in ("price-spot", "price-ondemand", "price-avg", "cpu", "mem", "placement-spot", "stability-spot")
    #     ],
    #     case_sensitive=False,
    # ),
    multiple=True,
)
@click.option(
    "--architectures",
    type=str,
    multiple=True,
    default=("x86_64",),
    help="Filter by architecture",
)
@click.option(
    "--fpga-manufacturer",
    type=str,
    default=None,
    help="Filter by FPGA manufacturer. '*' stands for any manufacturer",
)
@click.option(
    "--fpga-mem-min",
    type=int,
    default=None,
    help="Minimum FPGA memory in GiB",
)
@click.option(
    "--gpu-manufacturer",
    type=str,
    default=None,
    help="Filter by GPU manufacturer. '*' stands for any manufacturer",
)
@click.option(
    "--gpu-mem-min",
    type=int,
    default=None,
    help="Minimum GPU memory in GiB",
)
@click.option(
    "--placement-score-instances",
    type=int,
    default=0,
    help="Number of instances to use for placement score calculation. 0 or less to skip calculation.",
)
@click.option(
    "--cache-ttl-hours",
    type=int,
    default=0,
    help="Cache TTL hours. Set 0 to disable cache entirelys.",
)
def find_matching_instances(
    cpus_min: int,
    cpus_max: int,
    memory_min: int,
    memory_max: int,
    memory_core_min: int,
    memory_core_max: int,
    local_disk_min: int,
    local_disk_core_min: int,
    price_core_hour_max: float,
    region: str,
    format: str,
    sort_by: list[str],
    architectures: Sequence[str] = ("x86_64",),
    fpga_manufacturer: str | None = None,
    gpu_manufacturer: str | None = None,
    fpga_mem_min: int | None = None,
    gpu_mem_min: int | None = None,
    instance_types: Sequence[str] | None = None,
    placement_score_instances: int | None = 0,
    cache_ttl_hours: int = 0,
):
    """Finds all matching instance types based on given criteria."""
    # Load cache
    cache_enabled = cache_ttl_hours > 0
    cache = CacheData(regions={})
    if cache_enabled:
        cache = CacheData.model_validate(
            json.loads(Path(".handyman_pricing_cache.json").read_text()) if Path(".handyman_pricing_cache.json").exists() else {}
        )
        if cache.regions.get(region) is None:
            logger.debug("Empty cache data, creating new cache...")
            cache.regions[region] = RegionCache()

    sort_by = list(
        itertools.chain((sort_by_term.strip() for sort_by_arg in sort_by for sort_by_term in sort_by_arg.split(",")))
    )  # Supports comma-separated values
    if placement_score_instances is not None and placement_score_instances <= 0:
        placement_score_instances = None
    # Convert memory from GiB to MiB (AWS reports in MiB)
    memory_min_mib = memory_min * 1024 if memory_min and memory_min >= 0 else None
    memory_max_mib = memory_max * 1024 if memory_max and memory_max >= 0 else None
    # Flatten instance type arguments
    instance_types = [
        instance_type
        for instance_type in itertools.chain.from_iterable(
            (instance_type.lower().strip().split(",") for instance_type in instance_types or [])
        )
        if instance_type
    ]

    ec2 = boto3.client("ec2", region_name=region)

    architectures = [architecture.lower() for architecture in architectures if architecture]
    # Describe all instance types
    with tqdm.tqdm(desc="Getting instance types") as _p:
        instance_response = get_instance_types(
            ec2,
            filters=[
                {
                    "Name": "processor-info.supported-architecture",
                    "Values": architectures,
                },
            ]
            + (
                [
                    {
                        "Name": "instance-type",
                        "Values": instance_types,
                    }
                ]
                if instance_types
                else []
            )
            + (
                [
                    {
                        "Name": "instance-storage-info.disk.type",
                        "Values": ["ssd"],
                    }
                ]
                if local_disk_core_min or local_disk_min
                else []
            )
            + (
                [{"Name": "vcpu-info.valid-cores", "Values": [str(cpus_min)]}]
                if cpus_max is not None and cpus_min is not None and cpus_max == cpus_min
                else []
            ),
            progress=_p,
        )

    matching_instances = []
    fpga_manufacturer = fpga_manufacturer.lower() if fpga_manufacturer else None
    gpu_manufacturer = gpu_manufacturer.lower() if gpu_manufacturer else None

    for instance_type in instance_response:
        cpus = instance_type["VCpuInfo"]["DefaultCores"]
        memory_gib = instance_type["MemoryInfo"]["SizeInMiB"] / 1024
        local_disk = instance_type.get("InstanceStorageInfo", {}).get("TotalSizeInGB", 0)
        gpu_info = _get_accelerator_info(instance_type.get("GpuInfo", {}), "Gpus")
        fpga_info = _get_accelerator_info(instance_type.get("FpgaInfo", {}), "Fpgas")
        # Filter FPGA 
        if not _filter_by_accelerator(fpga_info, manufacturer=fpga_manufacturer, mem_min=fpga_mem_min):
            logger.warning(f"Skipping {instance_type['InstanceType']} due to FPGA support and manufacturer: {fpga_manufacturer}")
            continue
        # Filter GPU
        if not _filter_by_accelerator(gpu_info, manufacturer=gpu_manufacturer, mem_min=gpu_mem_min):
            logger.warning(f"Skipping {instance_type['InstanceType']} due to GPU support and manufacturer: {gpu_manufacturer}")
            continue

        if "AcceleratorInfo" in instance_type:
            logger.warning(f"Skipping {instance_type['InstanceType']} due to accelerator support")
            continue

        # Apply filters
        if cpus < cpus_min:
            continue
        if cpus_max and cpus > cpus_max:
            continue
        if memory_min_mib and memory_gib < memory_min_mib:
            continue
        if memory_max_mib and memory_gib > memory_max_mib:
            continue
        if memory_core_min and memory_gib < (memory_core_min * cpus):
            continue
        if memory_core_max and memory_gib > (memory_core_max * cpus):
            continue
        if local_disk_core_min and local_disk < (local_disk_core_min * cpus):
            continue
        if local_disk < local_disk_min:
            continue

        matching_instances.append(
            {
                "InstanceType": instance_type["InstanceType"],
                "SupportedArchitectures": instance_type["ProcessorInfo"]["SupportedArchitectures"],
                "CPUs": cpus,
                "MemoryGiB": memory_gib,
                "LocalDiskGiB": local_disk,
                "GPU": gpu_info,
                "FPGA": fpga_info,
            }
        )
    logger.warning(f"Found {len(matching_instances)} matching instance types in region {region}")

    # Split by batches of 20
    prices = asyncio.run(
        fetch_prices(
            [instance["InstanceType"] for instance in matching_instances],
            region,
            get_placement_scores_for=placement_score_instances,
            progress=tqdm.tqdm(desc="Fetching pricing data"),
        )
    )
    # Optionally filter by price per core-hour using pricing API
    if price_core_hour_max:
        price_matching_instances = []
        for instance in matching_instances:
            instance_type = instance["InstanceType"]
            instance_price = prices[instance_type]
            if not instance_price:
                logger.warning(f"Skipping {instance_type} due to missing pricing data")
                continue
            allowed_price = price_core_hour_max * instance["CPUs"]
            if any(
                (
                    (getattr(instance_price, option) <= allowed_price if getattr(instance_price, option) else False)
                    for option in ("spot_24h", "spot_7d", "ondemand")
                )
            ):
                price_matching_instances.append(instance)
        matching_instances = price_matching_instances

    # Output matching instances
    prices = cattr.unstructure(prices)
    matching_instances = [{**(instance or {}), **(prices[instance["InstanceType"]] or {})} for instance in matching_instances]
    for instance in matching_instances:
        instance["spot_24h_per_cpu"] = (instance["spot_24h"] or 0) / (instance["CPUs"] or 1)
        instance["spot_7d_per_cpu"] = (instance["spot_7d"] or 0) / (instance["CPUs"] or 1)

    def _sort_key(_instance):
        prices = {key: _instance[key] for key in ("spot_24h", "spot_7d", "ondemand") if _instance[key]}
        sort_vals = []
        for sort_by_arg in sort_by:
            sort_reverse = -1 if sort_by_arg.endswith("+") else 1
            sort_by_arg = sort_by_arg.rstrip("+")

            if sort_by_arg == "price-spot":
                prices = {k: v for k, v in prices.items() if "spot" in k}
                sort_vals.append(sort_reverse * sum(prices.values()) / len(prices) if prices else 0)
            elif sort_by_arg == "price-spot-per-cpu":
                prices = {k: v for k, v in prices.items() if "spot" in k}
                sort_vals.append(sort_reverse * sum(prices.values()) / _instance["CPUs"] / len(prices) if prices else 0)
            elif sort_by_arg == "price-ondemand-per-cpu":
                prices = {k: v for k, v in prices.items() if "ondemand" in k}
                sort_vals.append(sort_reverse * sum(prices.values()) / _instance["CPUs"] / len(prices) if prices else 0)
            elif sort_by_arg == "price-ondemand":
                prices = {k: v for k, v in prices.items() if "ondemand" in k}
                sort_vals.append(sort_reverse * sum(prices.values()) / len(prices) if prices else 0)
            elif sort_by_arg == "cpu":
                sort_vals.append(int(_instance["CPUs"]))
            elif sort_by_arg == "price-avg":
                sort_vals.append(sort_reverse * sum(prices.values()) / len(prices) if prices else 0)
            elif sort_by_arg == "mem":
                sort_vals.append(sort_reverse * int(_instance["MemoryGiB"]))
            elif sort_by_arg == "stability-spot":
                sort_vals.append(sort_reverse * _instance["spot_24h_capacity"] + _instance["spot_7d_capacity"])
            elif sort_by_arg == "placement-spot":
                sort_vals.append(sort_reverse * _instance["spot_placement_score"])
            else:
                raise ValueError(f"Unknown sort-by option", sort_by_arg)
        return sort_vals

    logger.warning(f"Found {len(matching_instances)} price-matched instance types in region {region}")

    matching_instances = sorted(matching_instances, key=_sort_key)

    _placement_score = asyncio.run(
        fetch_spot_placement_scores_multi(
            [instance["InstanceType"] for instance in matching_instances],
            [3, 5, 10, 50],
            [region],
        )
    )
    placement_score = {}
    for target_capacity, scores in _placement_score.items():
        if isinstance(scores, botocore.exceptions.ClientError):
            logger.error(f"* Placement score failed for {target_capacity}: {scores.response["Error"]["Code"]}")  # type: ignore
        elif isinstance(scores, BaseException):
            logger.error(f"Unknown error during placement score fetch for {target_capacity}", exc_info=scores)
        else:
            placement_score[target_capacity] = sum(score["score"] for score in scores) / len(scores)
            logger.info(f"* Placement score for {target_capacity} instances: {placement_score[target_capacity]:.2f}")
    placement_score_plain_repr = (
        ", ".join([f"{k} inst = {v:.2f}" for k, v in placement_score.items()]) if placement_score else "N/A"
    )
    data = {
        "instances": matching_instances,
        "grouped_placement_score": placement_score,
    }
    if format == "json":
        print(json.dumps(data, indent=2))
    elif format == "yaml":
        yaml.dump(data, sys.stdout)
    elif format == "names":
        print("\n".join(instance["InstanceType"] for instance in matching_instances))
    elif format == "table":
        print(tabulate.tabulate(matching_instances, floatfmt=".3f", headers="keys"))
        print("Aggregated placement score: ", placement_score_plain_repr)
    elif format == "plain":
        for instance in matching_instances:
            print(
                f"- InstanceType: {instance['InstanceType']} ({instance['SupportedArchitectures']}):"
                f"\n  CPUs={instance['CPUs']}, Memory={instance['MemoryGiB']}GiB, LocalDisk={instance['LocalDiskGiB']}GiB"
                f"\n  Spot($/h): 24h={instance['spot_24h'] or 0:.2f}[{instance['spot_24h_capacity'] * 100 :.1f}%cap], "
                f"7d={instance['spot_7d'] or 0:.2f}[{instance['spot_7d_capacity'] * 100 :.1f}%cap, "
                f"score={instance['spot_placement_score']:.2f}]"
                f"\n  Spot($/h/CPU): 24h={(instance['spot_24h'] or 0) / (instance['CPUs'] or 1):.3f}, "
                f"7d={(instance['spot_7d'] or 0) / (instance['CPUs'] or 1):.3f}"
                f"\n  OnDemand($/h): {instance['ondemand'] or 0:.2f} ({instance['ondemand_description']})"
            )
            if gpu := instance.get("GPU"):
                print(f"  GPU: {gpu['Manufacturer']} {gpu["Name"]} - {gpu['Count']} x {gpu['MemoryInMiB'] / 1024:.2f}GiB")
            if fpga := instance.get("FPGA"):
                print(f"  FPGA: {fpga['Manufacturer']} {fpga["Name"]} - {fpga['Count']} x {fpga['MemoryInMiB'] / 1024:.2f}GiB")

        print("Aggregated placement score: ", placement_score_plain_repr)
    else:
        raise ValueError(f"Unknown format", format)


if __name__ == "__main__":
    main()
