import os
import shutil
import tempfile
from unittest import mock

import pytest

from codecarbon.core.util import (
    _affinity_cpu_count,
    _cgroup_cpu_limit,
    backup,
    count_available_cpus,
    count_cpus,
    detect_cpu_model,
    is_mac_arm,
    resolve_path,
)


def test_detect_cpu_model_caching():
    """Test that detect_cpu_model() results are cached."""
    # Clear cache to ensure clean state
    detect_cpu_model.cache_clear()

    # First call should populate cache
    result1 = detect_cpu_model()
    cache_info1 = detect_cpu_model.cache_info()
    assert cache_info1.hits == 0
    assert cache_info1.misses == 1

    # Second call should hit cache
    result2 = detect_cpu_model()
    cache_info2 = detect_cpu_model.cache_info()
    assert cache_info2.hits == 1
    assert cache_info2.misses == 1

    # Results should be identical
    assert result1 == result2

    # Third call should also hit cache
    detect_cpu_model()
    cache_info3 = detect_cpu_model.cache_info()
    assert cache_info3.hits == 2
    assert cache_info3.misses == 1


def test_backup():
    first_file = tempfile.NamedTemporaryFile(delete=False)
    second_file = tempfile.NamedTemporaryFile(delete=False)
    try:
        first_file.close()
        second_file.close()

        backup(first_file.name)
        expected_backup_path = resolve_path(f"{first_file.name}.bak")
        assert expected_backup_path.exists()

        # re-create file and back it up again
        shutil.copyfile(second_file.name, first_file.name)
        backup(first_file.name)
        backup_of_backup_path = resolve_path(f"{first_file.name}_0.bak")
        assert backup_of_backup_path.exists()
    finally:
        for path in [
            first_file.name,
            second_file.name,
            f"{first_file.name}.bak",
            f"{first_file.name}_0.bak",
        ]:
            resolved = resolve_path(path)
            if resolved.exists():
                resolved.unlink()


@pytest.mark.parametrize(
    "cpu_model, expected",
    [
        # Apple Silicon chips that should match
        ("Apple M1", True),
        ("Apple M2", True),
        ("Apple M3", True),
        ("Apple M4", True),
        ("Apple M1 Pro", True),
        ("Apple M2 Max", True),
        ("Apple M3 Ultra", True),
        ("Apple M4 Pro", True),
        ("Apple M10", True),
        # Non-Apple ARM or unrelated chips that should NOT match
        ("Intel Core i7-9750H", False),
        ("AMD Ryzen 9 5900X", False),
        ("Qualcomm Snapdragon 8cx Gen 3", False),
        # Partial matches that should NOT match (no word boundary)
        ("SuperM2000 Processor", False),
        ("M2fast chip", False),
        # Empty string
        ("", False),
    ],
)
def test_is_mac_arm(cpu_model, expected):
    assert is_mac_arm(cpu_model) == expected


def test_count_cpus_no_slurm():
    with mock.patch("codecarbon.core.util.SLURM_JOB_ID", None):
        with mock.patch("codecarbon.core.util.psutil.cpu_count", return_value=4):
            assert count_cpus() == 4


def test_count_cpus_ignores_affinity_and_quota():
    # count_cpus() reports host threads. Process-mode power uses this
    # host-wide value when dividing the socket TDP.
    with mock.patch("codecarbon.core.util.SLURM_JOB_ID", None):
        with mock.patch("codecarbon.core.util.psutil.cpu_count", return_value=64):
            with mock.patch("codecarbon.core.util._affinity_cpu_count", return_value=2):
                with mock.patch(
                    "codecarbon.core.util._cgroup_cpu_limit", return_value=2.0
                ):
                    assert count_cpus() == 64


def _available(host, affinity, quota):
    with mock.patch("codecarbon.core.util.SLURM_JOB_ID", None):
        with mock.patch("codecarbon.core.util.psutil.cpu_count", return_value=host):
            with mock.patch(
                "codecarbon.core.util._affinity_cpu_count", return_value=affinity
            ):
                with mock.patch(
                    "codecarbon.core.util._cgroup_cpu_limit", return_value=quota
                ):
                    return count_available_cpus()


def test_count_available_cpus_no_limit():
    assert _available(4, 4, None) == 4


def test_count_available_cpus_respects_affinity():
    # Covers taskset, docker --cpuset-cpus, and cpuset restrictions.
    assert _available(8, 2, None) == 2


def test_count_available_cpus_respects_cgroup_quota():
    # Covers docker --cpus and Kubernetes CPU limits.
    assert _available(8, 8, 2.0) == 2


def test_count_available_cpus_rounds_fractional_quota_up():
    assert _available(8, 8, 1.5) == 2


def test_count_available_cpus_affinity_wins_over_larger_quota():
    assert _available(8, 2, 6.0) == 2


def test_count_available_cpus_affinity_unavailable_falls_back():
    assert _available(4, None, None) == 4


def test_affinity_cpu_count_uses_psutil_without_sched_getaffinity():
    # On Windows, use psutil because os.sched_getaffinity is unavailable.
    fake_process = mock.Mock()
    fake_process.cpu_affinity.return_value = [0, 1]

    with mock.patch("codecarbon.core.util.os") as fake_os:
        del fake_os.sched_getaffinity
        with mock.patch(
            "codecarbon.core.util.psutil.Process", return_value=fake_process
        ):
            assert _affinity_cpu_count() == 2


def test_count_available_cpus_caps_slurm_count():
    with mock.patch("codecarbon.core.util.count_cpus", return_value=16):
        with mock.patch("codecarbon.core.util._affinity_cpu_count", return_value=4):
            with mock.patch(
                "codecarbon.core.util._cgroup_cpu_limit", return_value=None
            ):
                assert count_available_cpus() == 4


def _write(path, text):
    os.makedirs(os.path.dirname(path), exist_ok=True)
    with open(path, "w") as f:
        f.write(text)


def test_cgroup_cpu_limit_parsing():
    # Parsing is exercised against fixture files so the test needs no root and
    # no real cgroup.
    with tempfile.TemporaryDirectory() as rootdir:
        proc = os.path.join(rootdir, "proc_cgroup")
        root = os.path.join(rootdir, "cgroup")
        # cgroup v2: "<quota> <period>" in a leaf cpu.max == 1.5 CPUs
        _write(proc, "0::/mygroup\n")
        _write(os.path.join(root, "mygroup", "cpu.max"), "150000 100000\n")
        assert _cgroup_cpu_limit(proc, root) == pytest.approx(1.5)
        # "max" means no quota -> None
        _write(os.path.join(root, "mygroup", "cpu.max"), "max 100000\n")
        assert _cgroup_cpu_limit(proc, root) is None
    with tempfile.TemporaryDirectory() as rootdir:
        # cgroup v1: cpu.cfs_quota_us / cpu.cfs_period_us == 2.0 CPUs
        proc = os.path.join(rootdir, "proc_cgroup")
        root = os.path.join(rootdir, "cgroup")
        _write(proc, "5:cpu,cpuacct:/mygroup\n")
        leaf = os.path.join(root, "cpu,cpuacct", "mygroup")
        _write(os.path.join(leaf, "cpu.cfs_quota_us"), "200000\n")
        _write(os.path.join(leaf, "cpu.cfs_period_us"), "100000\n")
        assert _cgroup_cpu_limit(proc, root) == pytest.approx(2.0)


def test_cgroup_cpu_limit_set_on_parent():
    # The container's own cgroup has no limit, but its parent does.
    with tempfile.TemporaryDirectory() as rootdir:
        proc = os.path.join(rootdir, "proc_cgroup")
        root = os.path.join(rootdir, "cgroup")
        _write(proc, "0::/kubepods/pod1/container\n")
        _write(
            os.path.join(root, "kubepods", "pod1", "cpu.max"),
            "300000 100000\n",
        )
        os.makedirs(os.path.join(root, "kubepods", "pod1", "container"))

        assert _cgroup_cpu_limit(proc, root) == pytest.approx(3.0)


def test_cgroup_cpu_limit_stays_inside_root():
    # A cgroup path containing parent-directory components must not let
    # the lookup escape the supplied cgroup root.
    with tempfile.TemporaryDirectory() as rootdir:
        proc = os.path.join(rootdir, "proc_cgroup")
        root = os.path.join(rootdir, "a", "cgroup")
        _write(proc, "0::/../../system.slice/foo.scope\n")

        # This limit is outside cgroup_root and must not be considered.
        _write(
            os.path.join(rootdir, "system.slice", "foo.scope", "cpu.max"),
            "100000 100000\n",
        )
        _write(os.path.join(rootdir, "a", "cpu.max"), "100000 100000\n")
        _write(os.path.join(root, "cpu.max"), "400000 100000\n")

        assert _cgroup_cpu_limit(proc, root) == pytest.approx(4.0)


def test_count_cpus_slurm():
    with mock.patch("codecarbon.core.util.SLURM_JOB_ID", "12345"):
        with mock.patch(
            "codecarbon.core.util.subprocess.check_output"
        ) as mock_subprocess_output:
            mock_subprocess_output.return_value = b"NumCPUs=8 gres/gpu=2\n"
            assert count_cpus() == 8
            # scontrol must be invoked as an argument list without a shell, so a
            # crafted SLURM_JOB_ID can never be interpreted as a shell command.
            mock_subprocess_output.assert_called_once_with(
                ["scontrol", "show", "job", "12345"]
            )
            assert mock_subprocess_output.call_args.kwargs.get("shell") is None


def test_count_cpus_slurm_job_id_is_not_shell_interpreted():
    """A SLURM_JOB_ID with shell metacharacters is passed as a single argv item,
    never expanded by a shell."""
    injection = "1; touch /tmp/pwned"
    with mock.patch("codecarbon.core.util.SLURM_JOB_ID", injection):
        with mock.patch(
            "codecarbon.core.util.subprocess.check_output"
        ) as mock_subprocess_output:
            mock_subprocess_output.return_value = b"NumCPUs=8\n"
            count_cpus()
            mock_subprocess_output.assert_called_once_with(
                ["scontrol", "show", "job", injection]
            )
            assert mock_subprocess_output.call_args.kwargs.get("shell") is None


def test_count_cpus_slurm_no_gpu():
    with mock.patch("codecarbon.core.util.SLURM_JOB_ID", "12345"):
        with mock.patch(
            "codecarbon.core.util.subprocess.check_output"
        ) as mock_subprocess_output:
            mock_subprocess_output.return_value = b"NumCPUs=16\n"
            assert count_cpus() == 16


def test_count_cpus_slurm_exception():
    import subprocess

    with mock.patch("codecarbon.core.util.SLURM_JOB_ID", "12345"):
        with mock.patch(
            "codecarbon.core.util.subprocess.check_output",
            side_effect=subprocess.CalledProcessError(1, "cmd"),
        ):
            with mock.patch("codecarbon.core.util.psutil.cpu_count", return_value=4):
                assert count_cpus() == 4


def test_count_cpus_slurm_scontrol_missing():
    """SLURM env vars can be set inside a container that lacks the scontrol binary."""
    with mock.patch("codecarbon.core.util.SLURM_JOB_ID", "12345"):
        with mock.patch(
            "codecarbon.core.util.subprocess.check_output",
            side_effect=FileNotFoundError(2, "No such file or directory", "scontrol"),
        ):
            with mock.patch("codecarbon.core.util.psutil.cpu_count", return_value=4):
                assert count_cpus() == 4


def test_count_cpus_slurm_malformed():
    with mock.patch("codecarbon.core.util.SLURM_JOB_ID", "12345"):
        with mock.patch(
            "codecarbon.core.util.subprocess.check_output",
            return_value=b"Something Else\n",
        ):
            with mock.patch("codecarbon.core.util.psutil.cpu_count", return_value=4):
                assert count_cpus() == 4


def test_count_cpus_slurm_too_many_matches():
    with mock.patch("codecarbon.core.util.SLURM_JOB_ID", "12345"):
        with mock.patch(
            "codecarbon.core.util.subprocess.check_output",
            return_value=b"NumCPUs=8 NumCPUs=16\n",
        ):
            with mock.patch("codecarbon.core.util.psutil.cpu_count", return_value=4):
                assert count_cpus() == 4
