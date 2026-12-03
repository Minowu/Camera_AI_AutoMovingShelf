import asyncio
import json
import time
from contextlib import asynccontextmanager, suppress
from math import isfinite
from pathlib import Path

from services.POS_manager import pos_manager
from services.Robot_manager import robot_service
from services.Task_manager import task_service
from shared.logger import get_logger


logger = get_logger("logic_service")
ZONE_DIR = Path(__file__).resolve().parents[1] / "config" / "zone_config"
SCAN_INTERVAL_SECONDS = 1


def is_in_zone(coordinates, zones):
    if not isinstance(coordinates, list) or len(coordinates) != 2:
        return False
    if not all(type(value) in (int, float) and isfinite(value) for value in coordinates):
        return False
    if coordinates == [-1000000, -1000000]:
        return False

    x, y = coordinates
    return any(
        min(zone["x1"], zone["x2"]) <= x <= max(zone["x1"], zone["x2"])
        and min(zone["y1"], zone["y2"]) <= y <= max(zone["y1"], zone["y2"])
        for zone in zones
    )


def select_xt(groups, waiting):
    matching_pt = []
    fallback_pt = []
    idle = []
    available = {}

    for group_id, scenario_id, scenario in groups:
        group_key = (group_id, scenario_id)
        available[group_key] = {
            source for source, (_, expired) in waiting[group_key].items() if not expired
        }
        if not available[group_key]:
            continue

        for device_code, robot in robot_service.robots_by_group.get(group_id, {}).items():
            state = robot.get("state")
            if state not in ("InTask", "Idle"):
                continue
            if not is_in_zone(robot.get("devicePostionRec"), scenario["zone_checking"]):
                continue

            fallback_order = scenario["fallback_xt_order"]
            if state == "Idle":
                idle.append((group_key, device_code, None, fallback_order))
                continue

            order_id = robot.get("orderId")
            if not isinstance(order_id, str) or not order_id.strip():
                continue

            tracked = task_service.tracking_task.get(order_id, {})
            if tracked.get("position_group") != group_id:
                continue
            target = tracked.get("target_point")
            matching_sources = scenario["xt_by_pt_destination"].get(target)
            if not matching_sources:
                continue
            matching_pt.append((group_key, device_code, target, matching_sources))
            fallback_pt.append((group_key, device_code, target, fallback_order))

    # Xét hết các xe đang cấp PT trước khi giao XT cho xe rảnh.
    selected_robots = set()
    for phase, candidates in (("PT", matching_pt), ("PT fallback", fallback_pt), ("Idle", idle)):
        for group_key, device_code, target, sources in candidates:
            if device_code in selected_robots:
                continue
            for source in sources:
                if source in available[group_key]:
                    available[group_key].remove(source)
                    selected_robots.add(device_code)
                    yield (*group_key, device_code, target, source, phase)
                    break


async def scan_xt(groups):
    waiting = {}
    sources_by_group = {}
    for group_id, scenario_id, scenario in groups:
        waiting[group_id, scenario_id] = {}
        sources = sources_by_group.setdefault(group_id, [])
        sources.extend(route["from"] for route in scenario["xt_routes"])

    previous_selection = set()
    while True:
        states_by_group = {}
        for group_id, sources in sources_by_group.items():
            if not robot_service.robots_by_group.get(group_id):
                logger.info("Khong thấy robot nào trong arrea group=%s", group_id)

            states = await pos_manager.get_state(sources, group_id)
            states_by_group[group_id] = dict(zip(sources, states))

        now = time.monotonic()
        for group_id, scenario_id, scenario in groups:
            pending = waiting[group_id, scenario_id]
            states = states_by_group[group_id]
            for route in scenario["xt_routes"]:
                source = route["from"]
                state = states[source]
                destination = route["to"]
                timeout = route["timeout"]
                if state != "hang":
                    if pending.pop(source, None) is not None:
                        logger.info("XT het trang thai hang nen bo khoi queue group=%s scenario=%s route=%s,%s state=%s",
                                    group_id, scenario_id, source, destination, state)
                    continue

                if source not in pending:
                    pending[source] = (now, False)
                    logger.info("XT xep vao hang doi group=%s scenario=%s route=%s,%s timeout=%ss",
                                group_id, scenario_id, source, destination, timeout)

                first_seen, expired = pending[source]
                if not expired and now - first_seen >= timeout:
                    pending[source] = (first_seen, True)
                    logger.info("XT den thoi gian timeout group=%s scenario=%s route=%s,%s timeout=%ss",
                                group_id, scenario_id, source, destination, timeout)
        selection = set()
        for match in select_xt(groups, waiting):
            selection.add(match)
            if match not in previous_selection:
                logger.info("XT chon thu group=%s scenario=%s amr=%s dich_pt=%s o_xt=%s luot=%s",
                            *match)
        previous_selection = selection

        await asyncio.sleep(SCAN_INTERVAL_SECONDS)


@asynccontextmanager
async def empty_inzone_worker():
    groups = []
    for path in sorted(ZONE_DIR.glob("*.json")):
        group_id = path.stem.removesuffix("_zone")
        scenarios = json.loads(path.read_text(encoding="utf-8-sig"))
        for scenario_id, scenario in scenarios.items():
            if scenario.get("xt_routes"):
                groups.append((group_id, scenario_id, scenario))

    task = asyncio.create_task(scan_xt(groups))
    try:
        yield
    finally:
        task.cancel()
        with suppress(asyncio.CancelledError):
            await task
