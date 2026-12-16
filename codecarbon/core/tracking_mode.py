from enum import Enum


class TrackingMode(str, Enum):
    """Scope of the power measurement, set with the ``tracking_mode`` parameter."""

    MACHINE = "machine"
    PROCESS = "process"
    # Beta: measures like MACHINE until container-specific measurements land.
    CONTAINER = "container"
