"""
Check scoped trust-store removal with disposable stores.
"""
import io
import os
import shutil
import sys
import tempfile
import unittest
from contextlib import redirect_stdout
from dataclasses import replace
from pathlib import Path
from unittest import mock

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT / 'scripts'))
import removeCompromisedJavaRoots as subject

MATCHING_ROOT = ROOT / 'tests/fixtures/java-blocklist/emsign-ecc-root-g3.pem'


class TrustStoreFixture(unittest.TestCase):
    """
    Provide a disposable JVM layout and trust store.
    """
    def setUp(self):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.root = Path(directory.name).resolve()
        self.home = self.root / 'jdk'
        self.store = self.home / 'lib/security/cacerts'
        self.store.parent.mkdir(parents=True)
        self.store.write_bytes(b'original store')
        self.match = {'vendor alias': next(iter(subject.REMOVED_ROOTS))}


class TrustStoreTests(TrustStoreFixture):
    """
    Verify that failure paths cannot replace the live trust store.
    """
    def testExternalStoreIsNotChanged(self):
        sharedStore = self.root / 'system-cacerts'
        self.store.rename(sharedStore)
        self.store.symlink_to(sharedStore)
        with mock.patch.object(subject, 'trustStoreFingerprints', return_value=self.match):
            self.assertEqual(subject.removeRoots(self.home, apply=False), 1)
            with self.assertRaisesRegex(ValueError, 'shared'):
                subject.removeRoots(self.home, apply=True)

        self.assertTrue(self.store.is_symlink())
        self.assertEqual(sharedStore.read_bytes(), b'original store')

    def testVerificationFailurePreservesLiveStore(self):
        before = {**self.match, 'private CA': 'F' * 64}
        with mock.patch.object(subject, 'trustStoreFingerprints', side_effect=[before, {}]):
            with mock.patch.object(subject, 'runKeytool'):
                with self.assertRaisesRegex(ValueError, 'Unexpected changes'):
                    subject.removeRoots(self.home, apply=True)

        self.assertEqual(self.store.read_bytes(), b'original store')

    def testIncompleteListingFails(self):
        with mock.patch.object(subject, 'runKeytool', return_value='Your keystore contains 1 entry\n'):
            with self.assertRaisesRegex(ValueError, 'Incomplete keytool listing'):
                subject.trustStoreFingerprints(self.home / 'bin/keytool', self.store)


@unittest.skipUnless(os.environ.get('TEST_JAVA_ROOTS_HOME'), 'Set TEST_JAVA_ROOTS_HOME for the keytool test.')
class KeytoolIntegrationTest(TrustStoreFixture):
    """
    Verify removal on a disposable copy of a vendor store with real keytool.
    """
    def testScopeAndIdempotenceWithKeytool(self):
        realRuntime = subject.inspectRuntime(Path(os.environ['TEST_JAVA_ROOTS_HOME']))
        keytool = realRuntime.home / 'bin/keytool'
        source = realRuntime.home / 'lib/security/cacerts'
        shutil.copyfile(source, self.store)
        self.store.chmod(0o640)
        self.home.joinpath('bin').mkdir()
        self.home.joinpath('bin/keytool').symlink_to(keytool)
        for alias in ('imported ca', 'second copy'):
            subject.runKeytool(
                keytool, self.store, '-importcert', '-noprompt', '-alias', alias, '-file', str(MATCHING_ROOT),
            )

        before = subject.trustStoreFingerprints(keytool, self.store)
        self.assertIn(before['imported ca'], subject.REMOVED_ROOTS)
        expected = {
            alias: fingerprint for alias, fingerprint in before.items() if fingerprint not in subject.REMOVED_ROOTS
        }
        self.assertTrue(expected)
        original = self.store.read_bytes()
        # Reuse the vendor keytool, but point the CLI at the disposable runtime's store.
        with mock.patch.object(subject, 'inspectRuntime', return_value=replace(realRuntime, home=self.home)):
            with redirect_stdout(io.StringIO()):
                self.assertEqual(subject.main(['--java-home', str(self.home)]), 0)
                self.assertEqual(self.store.read_bytes(), original)
                self.assertEqual(subject.main(['--java-home', str(self.home), '--apply']), 0)

        self.assertEqual(subject.trustStoreFingerprints(keytool, self.store), expected)
        self.assertEqual(self.store.stat().st_mode & 0o777, 0o640)
        patched = self.store.read_bytes()
        self.assertEqual(subject.removeRoots(self.home, apply=True), 0)
        self.assertEqual(self.store.read_bytes(), patched)
