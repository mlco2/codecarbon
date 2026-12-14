from enum import Enum


class TrackingMode(str, Enum):
    """Scope of the power measurement, set with the ``tracking_mode`` parameter."""

    MACHINE = "machine"
    PROCESS = "process"
    # Beta: measures like MACHINE, except that RAM power is sized from the
    # container's memory limit when it is lower than the host's memory.
    CONTAINER = "container"
