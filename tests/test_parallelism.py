from __future__ import annotations

import unittest
from pathlib import Path
from unittest import mock

from libmpv_build.parallelism import available_cpu_count


class AvailableCpuTests(unittest.TestCase):
    def cpu_count(self, files: dict[str, str], *, affinity: int = 24) -> int:
        with (
            mock.patch(
                "libmpv_build.parallelism.os.sched_getaffinity",
                return_value=set(range(affinity)),
            ),
            mock.patch(
                "libmpv_build.parallelism._read_text",
                side_effect=lambda path: files.get(str(path), ""),
            ),
        ):
            return available_cpu_count()

    def test_uses_all_affinity_cpus_without_eight_job_cap(self) -> None:
        self.assertEqual(self.cpu_count({}), 24)
        self.assertEqual(self.cpu_count({}, affinity=4), 4)

    def test_cgroup_v2_applies_the_strictest_ancestor_quota(self) -> None:
        files = {
            "/proc/self/cgroup": "0::/build/worker\n",
            "/proc/self/mountinfo": "20 1 0:1 / /sys/fs/cgroup rw - cgroup2 cgroup rw\n",
            "/sys/fs/cgroup/build/worker/cpu.max": "max 100000\n",
            "/sys/fs/cgroup/build/cpu.max": "250000 100000\n",
            "/sys/fs/cgroup/cpu.max": "600000 100000\n",
        }
        self.assertEqual(self.cpu_count(files), 3)
        self.assertEqual(self.cpu_count(files, affinity=2), 2)

    def test_cgroup_v1_resolves_the_cpu_controller_mount_root(self) -> None:
        files = {
            "/proc/self/cgroup": "4:memory:/build/job\n5:cpu,cpuacct:/build/job\n",
            "/proc/self/mountinfo": "20 1 0:1 /build /sys/fs/cgroup/cpu rw - cgroup cgroup rw,cpu,cpuacct\n",
            "/sys/fs/cgroup/cpu/job/cpu.cfs_quota_us": "-1\n",
            "/sys/fs/cgroup/cpu/job/cpu.cfs_period_us": "100000\n",
            "/sys/fs/cgroup/cpu/cpu.cfs_quota_us": "400000\n",
            "/sys/fs/cgroup/cpu/cpu.cfs_period_us": "100000\n",
        }
        self.assertEqual(self.cpu_count(files), 4)

    def test_container_cgroup_namespace_root_and_escaped_mountpoint(self) -> None:
        files = {
            "/proc/self/cgroup": "0::/\n",
            "/proc/self/mountinfo": r"20 1 0:1 /docker/container /cpu\040group rw - cgroup2 cgroup rw" + "\n",
            "/cpu group/cpu.max": "150000 100000\n",
        }
        self.assertEqual(self.cpu_count(files), 2)

    def test_ignores_unlimited_or_invalid_quota_and_keeps_at_least_one_job(self) -> None:
        files = {
            "/proc/self/cgroup": "0::/\n",
            "/proc/self/mountinfo": "20 1 0:1 / /sys/fs/cgroup rw - cgroup2 cgroup rw\n",
        }
        for quota, expected in (
            ("max 100000", 24),
            ("invalid", 24),
            ("100000 0", 24),
            ("0 100000", 24),
            ("1000 100000", 1),
        ):
            with self.subTest(quota=quota):
                files["/sys/fs/cgroup/cpu.max"] = quota
                self.assertEqual(self.cpu_count(files), expected)

    def test_missing_affinity_and_unreadable_cgroup_use_cpu_count(self) -> None:
        for cpu_count, expected in ((16, 16), (None, 1)):
            with (
                self.subTest(cpu_count=cpu_count),
                mock.patch(
                    "libmpv_build.parallelism.os.sched_getaffinity",
                    side_effect=OSError,
                ),
                mock.patch(
                    "libmpv_build.parallelism.os.cpu_count", return_value=cpu_count
                ),
                mock.patch.object(Path, "read_text", side_effect=PermissionError),
            ):
                self.assertEqual(available_cpu_count(), expected)


if __name__ == "__main__":
    unittest.main()
