#!/usr/bin/env python3
"""
Inspect or remove the four roots OpenJDK distrusted after the eMudhra compromise.
"""
from __future__ import annotations

import argparse
import base64
import hashlib
import os
import re
import shutil
import stat
import subprocess
import sys
import tempfile
from pathlib import Path

from blockCompromisedJavaCertificates import inspectRuntime

# SHA-256 of the four root certificates removed by OpenJDK:
# https://github.com/openjdk/jdk/commit/8e492bf50b8ef7b61090178c905c70ddaae8328f
# Vendors and local administrators can give the same certificate different aliases.
REMOVED_ROOTS = {
    'D7A7A0FB5D7E2731D771E9484EBCDEF71D5F0C3E0A2948782BC83EE0EA699EF4',  # AAA Certificate Services
    '86A1ECBA089C4A8D3BBE2734C612BA341D813E043CF9E8A862CD5C57A36BBE6B',  # emSign ECC Root CA - G3
    '40F6AF0346A99AA1CD1D555A4E9CCE62C7F9634603EE406615833DC8C8D00367',  # emSign Root CA - G1
    '1AA0C2709E831BD6E3B5129A00BA41F7EEEF020872F1E6504BF0F6C3F24F3AF3',  # emSign Root CA - G2
}


def runKeytool(keytool: Path, store: Path, *arguments: str) -> str:
    """
    Use the selected JVM's keytool with the vendor default cacerts password.
    """
    result = subprocess.run(
        args=[
            str(keytool), '-J-Duser.language=en', '-J-Duser.country=US', '-J-Dfile.encoding=UTF-8',
            '-keystore', str(store), '-storepass', 'changeit', *arguments,
        ],
        stdin=subprocess.DEVNULL,
        capture_output=True,
        timeout=60,
    )
    if result.returncode:
        # JVM diagnostics can include JAVA_TOOL_OPTIONS, which may contain secrets.
        raise ValueError(
            f'keytool {arguments[0]} failed for {store}. Check the store format, password, and permissions.'
        )

    return result.stdout.decode('utf-8')


def trustStoreFingerprints(keytool: Path, store: Path) -> dict[str, str]:
    """
    Read every trusted certificate from keytool's RFC listing and reject incomplete or unexpected listings.
    """
    listing = runKeytool(keytool, store, '-list', '-rfc').replace('\r\n', '\n')
    count = re.search(r'^Your keystore contains (\d+) entr(?:y|ies)$', listing, re.MULTILINE)
    entries = re.split(r'^Alias name: ', listing, flags=re.MULTILINE)[1:]
    fingerprints = {}
    for entry in entries:
        certificate = re.fullmatch(
            r'([^\n]+)\nCreation date: [^\n]+\nEntry type: trustedCertEntry\n\s*'
            r'-----BEGIN CERTIFICATE-----\n([A-Za-z0-9+/=\n]+)-----END CERTIFICATE-----\n[\s*]*',
            entry,
        )
        if certificate is None:
            raise ValueError(f'Expected only trusted certificate entries in {store}.')

        alias, pem = certificate.groups()
        fingerprints[alias] = hashlib.sha256(base64.b64decode(pem.replace('\n', ''), validate=True)).hexdigest().upper()

    if count is None or int(count[1]) != len(entries) or len(entries) != len(fingerprints):
        raise ValueError(f'Incomplete keytool listing for {store}.')

    return fingerprints


def removeRoots(home: Path, apply: bool) -> int:
    """
    Remove matching roots from a writable, JVM-local cacerts using a verified temporary copy.
    """
    store = (home / 'lib/security/cacerts').resolve(strict=True)
    original = store.stat()
    if not stat.S_ISREG(original.st_mode):
        raise ValueError(f'JVM trust store is not a regular file: {store}')

    keytool = home / 'bin/keytool'
    before = trustStoreFingerprints(keytool, store)
    aliases = [alias for alias, fingerprint in before.items() if fingerprint in REMOVED_ROOTS]
    if not aliases or not apply:
        return len(aliases)

    if not store.is_relative_to(home) or original.st_nlink != 1:
        raise ValueError(
            f'JVM trust store is shared: {store}. Remove the roots through its system trust-store manager.'
        )

    # Stage on the same filesystem so replacement is atomic and a failed delete leaves cacerts intact.
    with tempfile.TemporaryDirectory(prefix='.cacerts-', dir=store.parent) as directory:
        updated = Path(directory) / store.name
        shutil.copyfile(store, updated)
        for alias in aliases:
            runKeytool(keytool, updated, '-delete', '-alias', alias)

        expected = {alias: fingerprint for alias, fingerprint in before.items() if fingerprint not in REMOVED_ROOTS}
        if trustStoreFingerprints(keytool, updated) != expected:
            raise ValueError(f'Unexpected changes to the JVM trust store: {store}')

        current = store.stat()
        originalVersion = (original.st_dev, original.st_ino, original.st_ctime_ns)
        if (current.st_dev, current.st_ino, current.st_ctime_ns) != originalVersion:
            raise ValueError(f'JVM trust store changed during inspection: {store}. Rerun the root removal.')

        metadata = updated.stat()
        if (original.st_uid, original.st_gid) != (metadata.st_uid, metadata.st_gid):
            os.chown(updated, original.st_uid, original.st_gid)

        shutil.copystat(store, updated)
        updated.replace(store)

    return len(aliases)


def main(argv=None) -> int:
    """
    Default to read-only inspection of the selected JVM and require --apply to change its trust store.
    """
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--java-home', type=Path, help='JDK or JRE to inspect (default: JAVA_HOME)')
    parser.add_argument('--apply', action='store_true', help='Remove matching roots (default: report only)')
    args = parser.parse_args(argv)
    if sys.version_info < (3, 9) or sys.platform not in ('darwin', 'linux'):
        parser.error('Python 3.9+ on Linux or macOS is required.')

    selected = args.java_home or os.environ.get('JAVA_HOME')
    if not selected:
        parser.error('Set JAVA_HOME or pass --java-home.')

    runtime = inspectRuntime(Path(selected).expanduser().absolute())
    count = removeRoots(runtime.home, args.apply)
    verb = 'Removed' if args.apply else 'Found'
    print(f'{verb} {count} matching root certificate entries in cacerts for {runtime.home}.')
    return 0


if __name__ == '__main__':
    try:
        sys.exit(main())
    except (OSError, ValueError, subprocess.SubprocessError) as error:
        print(f'ERROR: {error}', file=sys.stderr)
        sys.exit(1)
