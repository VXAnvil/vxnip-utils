#!/usr/bin/env python3
"""The worker command printed by the manager must fetch the checksummed installer."""
import hashlib
import os
from pathlib import Path
import re
import subprocess
import unittest

ROOT = Path(__file__).resolve().parents[1]


class NodeInstallerPinTests(unittest.TestCase):
    def test_pinned_commit_serves_the_checksummed_installer(self):
        source = (ROOT / 'scripts/manager-install.py').read_text()
        url = re.search(r"^NODE_INSTALLER = '([^']+)'$", source, re.MULTILINE).group(1)
        commit = re.fullmatch(r'https://raw\.githubusercontent\.com/VXAnvil/vxnip-utils/([0-9a-f]{40})/install-node\.sh', url).group(1)
        blob = subprocess.run(['git', '-C', str(ROOT), 'cat-file', 'blob', commit + ':install-node.sh'], capture_output=True)
        if blob.returncode:
            # CI fetches full history, so a missing commit there means the pin is unreachable.
            if os.environ.get('CI'):
                self.fail(f'Pinned commit {commit} is not in this repository; re-pin NODE_INSTALLER')
            self.skipTest('pinned commit is not in this clone')
        expected = (ROOT / 'install-node.sh.sha256').read_text().split()[0]
        self.assertEqual(hashlib.sha256(blob.stdout).hexdigest(), expected,
                         'Update NODE_INSTALLER to a commit holding the current install-node.sh')


if __name__ == '__main__':
    unittest.main()
