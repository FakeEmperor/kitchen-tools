import asyncio
import json
import logging
from contextlib import nullcontext
from datetime import datetime, timedelta
from typing import Sequence

import aioboto3
import attr
import numpy as np
import tqdm
from botocore.config import Config as AWSConfig

logger = logging.getLogger(__name__)


@attr.s(auto_attribs=True)
class InstancePricing:
    spot_24h: float | None
    spot_7d: float | None
    spot_24h_capacity: float | None
    spot_7d_capacity: float | None
    spot_placement_score: float | None
    ondemand: float | None
    ondemand_description: str | None = ""


def calculate_capacity_score(prices: list[float]) -> float:
    """
    Calculate a capacity score based on fluctuation amplitude and frequency.

    Parameters:
        prices (list of float): Historical price data as a list of floating-point values.
    Returns:
        float: Capacity score (0 to 1). Higher means more stable capacity.
    """
    if not prices or len(prices) < 2:
        return 0  # Not enough data to calculate a score

    # Calculate price changes
    price_changes = np.diff(prices)

    # Calculate amplitude (max fluctuation as % of average price)
    average_price = np.mean(prices)
    if average_price == 0:
        return 0  # Avoid division by zero
    amplitude = (max(prices) - min(prices)) / average_price

    # Calculate frequency (number of significant changes per unit of data)
    significant_changes = np.sum(np.abs(price_changes) > (0.05 * average_price))  # Threshold: 5% of average
    frequency = significant_changes / len(prices)

    # Combine amplitude and frequency into a score
    # Heuristic: Lower amplitude and frequency mean higher capacity stability
    stability_score = 1 - (amplitude + frequency) / 2  # Tuned weights
    capacity_score = max(0, min(stability_score, 1))  # Clamp to 0-1 range

    return float(capacity_score)


def get_reservation_price(price_list: list[dict], reservation_type: str = "OnDemand", currency: str = "USD") -> tuple[float, str]:
    """
    Get the highest price for a given reservation type.

    Args:
        price_list (list[dict]): List of price data.
        reservation_type (str, optional): Reservation type. Defaults to "OnDemand".
    Returns:
        tuple[float, str]: (price, description)
    """
    rates = []
    for price_list_item in price_list:
        price_terms = price_list_item["terms"].get(reservation_type, {})
        if not price_terms:
            continue
        sku_pricing = next(iter(price_terms.values()))
        sku_rate = next(iter(sku_pricing.values()))
        sku_rate = next(iter(sku_rate.values()))
        rates.append((float(sku_rate["pricePerUnit"][currency]), sku_rate["description"]))
    if not rates:
        return None, None
    return max(rates, key=lambda rate: rate[0])


def get_instance_types(ec2, filters: list[dict], progress: tqdm.tqdm | None = None) -> list[dict]:
    first = True
    next_token = None
    instance_response = []
    with progress if progress is not None else nullcontext() as _p:
        while first or next_token:
            first = False
            response = ec2.describe_instance_types(
                Filters=filters,
                **({"NextToken": next_token} if next_token else {}),
            )
            if _p is not None:
                _p.update(len(response["InstanceTypes"]))
            next_token = response.get("NextToken")
            instance_response.extend(response["InstanceTypes"])
    return instance_response


async def fetch_prices_for_instance_type(
    ec2, pricing, instance_type: str, region: str, get_placement_score_for: int | None = None
) -> InstancePricing:
    pricing_data = await asyncio.gather(
        pricing.get_products(
            ServiceCode="AmazonEC2",
            Filters=[
                {"Type": "TERM_MATCH", "Field": "instanceType", "Value": instance_type},
                {"Type": "TERM_MATCH", "Field": "regionCode", "Value": region},
                {"Type": "TERM_MATCH", "Field": "operatingSystem", "Value": "Linux"},
                {"Type": "TERM_MATCH", "Field": "preInstalledSw", "Value": "NA"},
                {"Type": "TERM_MATCH", "Field": "licenseModel", "Value": "No License required"},
                {"Type": "TERM_MATCH", "Field": "tenancy", "Value": "Shared"},
                {"Type": "TERM_MATCH", "Field": "operation", "Value": "RunInstances"},
                {"Type": "TERM_MATCH", "Field": "capacitystatus", "Value": "Used"},
            ],
            
        ),
        ec2.describe_spot_price_history(
            InstanceTypes=[instance_type],
            ProductDescriptions=["Linux/UNIX"],
            StartTime=(datetime.now() - timedelta(days=1)),
        ),
        ec2.describe_spot_price_history(
            InstanceTypes=[instance_type],
            ProductDescriptions=["Linux/UNIX"],
            StartTime=(datetime.now() - timedelta(days=7)),
        ),
        return_exceptions=True,
    )
    ondemand_pricing, spot_pricing_24h, spot_pricing_7d = pricing_data

    ondemand_description = None
    if isinstance(ondemand_pricing, Exception):
        logger.warning(f"Failed to fetch price for instance type {instance_type}: {ondemand_pricing}")
        ondemand_pricing = []
        ondemand_price = None
    else:
        ondemand_pricing = [json.loads(price) for price in ondemand_pricing["PriceList"]]
        ondemand_price, ondemand_description = get_reservation_price(ondemand_pricing, "OnDemand")

    spot_price_24h = None
    if isinstance(spot_pricing_24h, Exception):
        logger.warning(f"Failed to fetch spot price for instance type {instance_type}: {spot_pricing_24h}")
        spot_pricing_24h = []
    elif spot_pricing_24h["SpotPriceHistory"]:
        spot_pricing_24h = [float(price["SpotPrice"]) for price in spot_pricing_24h["SpotPriceHistory"]]
        spot_price_24h = sum(spot_pricing_24h) / len(spot_pricing_24h)

    spot_price_7d = None
    if isinstance(spot_pricing_7d, Exception):
        logger.warning(f"Failed to fetch spot price for instance type {instance_type}: {spot_pricing_7d}")
        spot_pricing_7d = []
    elif spot_pricing_7d["SpotPriceHistory"]:
        spot_pricing_7d = [float(price["SpotPrice"]) for price in spot_pricing_7d["SpotPriceHistory"]]
        spot_price_7d = sum(spot_pricing_7d) / len(spot_pricing_7d)

    placement_score = -1
    if get_placement_score_for:
        try:
            _scores = await fetch_spot_placement_scores(
                [instance_type],
                target_capacity=get_placement_score_for,
                regions=[region],
                single_availability_zone=True,
            )
            placement_score = sum(score["score"] for score in _scores) / len(_scores)
        except Exception as e:
            logger.warning(f"Failed to fetch spot placement score for instance type {instance_type}: {e}")

    return InstancePricing(
        spot_24h=spot_price_24h,
        spot_7d=spot_price_7d,
        spot_24h_capacity=calculate_capacity_score(spot_pricing_24h),
        spot_7d_capacity=calculate_capacity_score(spot_pricing_7d),
        ondemand=ondemand_price,
        ondemand_description=ondemand_description,
        spot_placement_score=placement_score,
    )


async def fetch_prices(
    instance_types: list[str],
    region: str,
    get_placement_scores_for: int | None = None,
    progress: tqdm.tqdm | None = None,
) -> dict[str, InstancePricing]:
    """
    Fetch prices for a list of instance types.

    Args:
        instance_types (list[str]):
            List of instance types
        region (str):
            AWS region
        get_placement_scores_for (int):
            Number of instances to fetch spot placement scores for individual instance types.
            None to disable (returns -1)
    Returns:
        dict[str, InstancePricing]: Dictionary of instance types and their prices.
    """
    session = aioboto3.Session()
    instance_prices = {}

    config = AWSConfig(
        retries=dict(
            total_max_attempts=30,
            mode="adaptive",
        ),
        connect_timeout=5,
        read_timeout=120,
        max_pool_connections=3,
    )
    async with (
        session.client("pricing", region_name="us-east-1", config=config) as pricing,  # type: ignore
        session.client("ec2", region_name=region, config=config) as ec2,  # type: ignore
    ):
        BATCH_SIZE = 5
        left_instance_types = set()
        unfinished_futures = {
            asyncio.ensure_future(
                fetch_prices_for_instance_type(
                    ec2, pricing, instance_type, region, get_placement_score_for=get_placement_scores_for
                )
            ): instance_type
            for instance_type in instance_types
        }
        if progress is not None:
            progress.total = len(unfinished_futures)
        while unfinished_futures:
            done, _ = await asyncio.wait(unfinished_futures.keys(), return_when=asyncio.FIRST_COMPLETED)
            for future in done:
                instance_type = unfinished_futures.pop(future)
                try:
                    price_data = future.result()
                    instance_prices[instance_type] = price_data
                    if progress is not None:
                        progress.update(1)
                except Exception as e:
                    logger.error(f"Error fetching price for instance {instance_type}", exc_info=e)
                    instance_prices[instance_type] = None
    return instance_prices


async def fetch_spot_placement_scores(
    instance_types: list[str],
    target_capacity: int,
    regions: list[str],
    single_availability_zone: bool = True,
) -> Sequence[dict]:
    """
    Fetches Spot placement scores for the given instance types in a specific AZ.

    Parameters:
    - instance_types: List of EC2 instance type strings.
    - target_capacity: Desired number of instances for the score calculation.
    - availability_zone: AZ (e.g. "us-west-2a"). If None, fetched from instance metadata.

    Returns:
    - A list of dicts, each with keys 'InstanceType', 'Score', and 'TargetCapacityUnitType'.
    """
    session = aioboto3.Session()

    async with session.client("ec2") as ec2:
        scores = await ec2.get_spot_placement_scores(
            InstanceTypes=instance_types,
            TargetCapacity=target_capacity,
            TargetCapacityUnitType="units",
            SingleAvailabilityZone=single_availability_zone,
            RegionNames=regions,
        )
    return [
        # TODO: score[Region] may fail, need to inspect when it does
        {"region": score["Region"], "score": score.get("Score"), "az": score.get("AvailabilityZoneId")}  # type: ignore
        for score in scores["SpotPlacementScores"]
    ]


async def fetch_spot_placement_scores_multi(
    instance_types: list[str],
    target_capacity: list[int],
    regions: list[str],
) -> dict[int, Sequence[dict] | BaseException]:
    """
    Fetches Spot placement scores for the given instance types in a specific AZ.

    Parameters:
    - instance_types: List of EC2 instance type strings.
    - target_capacity: Desired number of instances for the score calculation.
    - availability_zone: AZ (e.g. "us-west-2a"). If None, fetched from instance metadata.

    Returns:
    - A list of dicts, each with keys 'InstanceType', 'Score', and 'TargetCapacityUnitType'.
    """
    spot_scores = await asyncio.gather(
        *[
            fetch_spot_placement_scores(instance_types, target_capacity, regions, single_availability_zone=True)
            for target_capacity in target_capacity
        ],
        return_exceptions=True,
    )
    return dict(zip(target_capacity, spot_scores))
