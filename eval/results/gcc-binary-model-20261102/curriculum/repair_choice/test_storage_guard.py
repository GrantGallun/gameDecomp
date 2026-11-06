import unittest
from types import SimpleNamespace

from storage_guard import check_space


class StorageGuardTests(unittest.TestCase):
    def test_large_virtual_disk_does_not_hide_full_host_disk(self):
        free = {'/': 481 * 2**30, '/mnt/c': 0}
        with self.assertRaisesRegex(RuntimeError, '/mnt/c'):
            check_space(tuple(free), 4 * 2**30,
                        lambda path: SimpleNamespace(free=free[path]))

    def test_both_volumes_are_required_and_boundary_is_admitted(self):
        seen = []
        def usage(path):
            seen.append(path)
            return SimpleNamespace(free=4096)
        self.assertEqual(check_space(('/', '/mnt/c'), 4096, usage),
                         {'/': 4096, '/mnt/c': 4096})
        self.assertEqual(seen, ['/', '/mnt/c'])

    def test_unreadable_volume_fails_closed(self):
        def usage(path):
            raise OSError('offline volume')
        with self.assertRaisesRegex(OSError, 'offline volume'):
            check_space(('/mnt/c',), 4096, usage)


if __name__ == '__main__':
    unittest.main()
