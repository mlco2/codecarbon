"""API router for handling telemetry data in the CarbonServer API."""

import threading
import time
from collections import OrderedDict, deque
from uuid import UUID

from dependency_injector.wiring import Provide, inject
from fastapi import APIRouter, Depends, HTTPException, Request
from starlette import status

from carbonserver.api.schemas_telemetry import TelemetryCreate
from carbonserver.api.services.telemetry_service import TelemetryService
from carbonserver.container import ServerContainer

TELEMETRY_ROUTER_TAGS = ["Telemetry"]

#: Accepted requests per client IP per window. The SDK sends once per process.
RATE_LIMIT = 60
RATE_WINDOW_SECONDS = 60.0
#: Most IPs tracked at once, so memory stays bounded. Past it, the IP that has
#: been quiet the longest is forgotten.
MAX_TRACKED_IPS = 10_000

# ponytail: in-memory, per-process limit. With more than one API instance or
# worker, each keeps its own counts; move to a proxy or Redis limit then.
# Accepted request times per IP, ordered from the least to the most recently
# seen IP, so the IPs to forget first are always at the front.
_recent_requests: "OrderedDict[str, deque]" = OrderedDict()
# FastAPI runs sync path operations in a threadpool, so concurrent requests
# can call _rate_limited at once; without this lock two requests can race
# past the len(hits) >= RATE_LIMIT check and both be admitted.
_recent_requests_lock = threading.Lock()

router = APIRouter()


def _make_room(now: float) -> None:
    """Forget IPs with no request left in the window, then, if still full, the
    least recently seen one. Never wipes every count at once: that let anyone
    reset the limit, their own included, by sending from MAX_TRACKED_IPS
    addresses. Call with the lock held."""
    while _recent_requests:
        oldest_hits = next(iter(_recent_requests.values()))
        if oldest_hits and now - oldest_hits[-1] <= RATE_WINDOW_SECONDS:
            break
        _recent_requests.popitem(last=False)
    if len(_recent_requests) >= MAX_TRACKED_IPS:
        _recent_requests.popitem(last=False)


def _rate_limited(host: str) -> bool:
    now = time.monotonic()
    with _recent_requests_lock:
        hits = _recent_requests.get(host)
        if hits is None:
            _make_room(now)
            hits = _recent_requests[host] = deque()
        else:
            _recent_requests.move_to_end(host)
        while hits and now - hits[0] > RATE_WINDOW_SECONDS:
            hits.popleft()
        if len(hits) >= RATE_LIMIT:
            return True
        hits.append(now)
        return False


@router.post(
    "/telemetry",
    tags=TELEMETRY_ROUTER_TAGS,
    status_code=status.HTTP_201_CREATED,
    response_model=UUID,
)
@inject
def add_telemetry(
    telemetry: TelemetryCreate,
    request: Request,
    telemetry_service: TelemetryService = Depends(
        Provide[ServerContainer.telemetry_service]
    ),
) -> UUID:
    host = request.client.host if request.client else "unknown"
    if _rate_limited(host):
        raise HTTPException(
            status_code=status.HTTP_429_TOO_MANY_REQUESTS,
            detail="Too many telemetry requests",
        )
    return telemetry_service.add_telemetry(telemetry)
