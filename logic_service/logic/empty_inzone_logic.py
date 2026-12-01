import asyncio
import json
import time
from contextlib import asynccontextmanager, suppress
from pathlib import Path

from services.POS_manager import pos_manager
from shared.logger import get_logger


logger = get_logger("logic_service")
ZONE_DIR = Path(__file__).resolve().parents[1] / "config" / "zone_config"
SCAN_INTERVAL_SECONDS = 1


async def scan_xt(groups):
    waiting = {}
    sources_by_group = {}
    for group_id, scenario_id, routes in groups:
        waiting[group_id, scenario_id] = {}
        sources = sources_by_group.setdefault(group_id, [])
        sources.extend(route["from"] for route in routes)

    while True:
        states_by_group = {}
        for group_id, sources in sources_by_group.items():
            states = await pos_manager.get_state(sources, group_id)
            states_by_group[group_id] = dict(zip(sources, states))

        now = time.monotonic()
        for group_id, scenario_id, routes in groups:
            pending = waiting[group_id, scenario_id]
            states = states_by_group[group_id]
            for route in routes:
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
                    # Có thể viết thêm gửi lệnh để mà gửi lệnh timout cho RCS ở đây hoặc gọi 1 cái gì để gửi lệnh timeout cho RCS, nhưng hiện tại chưa có yêu cầu cụ thể nên tạm thời chỉ log ra thông tin.

        await asyncio.sleep(SCAN_INTERVAL_SECONDS)


@asynccontextmanager
async def empty_inzone_worker():
    groups = []
    for path in sorted(ZONE_DIR.glob("*.json")):
        group_id = path.stem.removesuffix("_zone")
        scenarios = json.loads(path.read_text(encoding="utf-8-sig"))
        for scenario_id, scenario in scenarios.items():
            routes = scenario.get("xt_routes", [])
            if routes:
                groups.append((group_id, scenario_id, routes))

    task = asyncio.create_task(scan_xt(groups))
    try:
        yield
    finally:
        task.cancel()
        with suppress(asyncio.CancelledError):
            await task
