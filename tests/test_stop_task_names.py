import pytest

from codecarbon import OfflineEmissionsTracker


@pytest.fixture
def tracker():
    tracker = OfflineEmissionsTracker(country_iso_code="FRA", output_methods=[])
    yield tracker
    tracker.stop()


def test_reused_name_stops_the_current_run(tracker):
    for _ in range(3):
        tracker.start_task("step")
        assert tracker.stop_task("step") is not None
        assert tracker._active_task is None
    assert not any(task.is_active for task in tracker._tasks.values())


def test_finished_task_name_is_ignored(tracker):
    tracker.start_task("a")
    first = tracker.stop_task("a")
    tracker.start_task("b")

    assert tracker.stop_task("a") is None
    assert tracker._active_task == "b"
    assert not tracker._scheduler_monitor_power._stopped
    assert tracker._tasks["a"].emissions_data is first
    assert tracker.stop_task("b") is not None


def test_second_stop_keeps_the_first_result(tracker):
    tracker.start_task("a")
    first = tracker.stop_task("a")

    assert tracker.stop_task("a") is None
    assert tracker._tasks["a"].emissions_data is first
