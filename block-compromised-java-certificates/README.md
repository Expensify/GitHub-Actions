# Block compromised Java certificates

Patch the selected JVM's certificate blocklist **after Java setup/cache restoration and before Maven, Gradle, SDK tools, or other Java network operations** to protect against the [eMudhra intermediate CA compromise](https://ops.java/emudhra).

```yaml
- uses: actions/setup-java@<reviewed-commit-sha>
  with:
    distribution: temurin
    java-version: '25'

# If using gradle/actions/setup-gradle, run it here so its cache restoration finishes first.
- uses: Expensify/GitHub-Actions/block-compromised-java-certificates@main
  with:
    remove-compromised-roots: 'true'
    restrict-gradle: 'true'

- run: ./gradlew build
```

## Behavior

- Defaults to `JAVA_HOME` from `actions/setup-java`.
- Inspects the selected executable's actual `java.home`, vendor, and runtime version. Discovers `lib/security/blocked.certs` or `lib/security/blacklisted.certs` there, including the Java 8 nested JRE layout and distro symlinks.
- Appends only missing fingerprints for the [checked-in certificates](./compromised-java-certificates.pem), including their [alternate encodings](#alternate-encodings).
- Merges into existing files, preserving existing blocklist entries. Verifies the resulting file and is idempotent.
- Uses `sudo tee -a` only if a normal append is denied. Interactive runs explain why elevated permission is needed before sudo can prompt; CI and headless runs never prompt. The script and discovered Java binaries run with the caller's privileges, including root when invoked as root.
- Fails the job loudly if patching the blocklist fails.

## Alternate encodings

The JVM blocks a certificate by the SHA-256 hash of its exact bytes. The issuer's signature covers only part of a certificate, so some bytes can change without making the certificate invalid. Like OpenJDK's own `blocked.certs`, the action also blocks each certificate:

- With and without `NULL` parameters in the outer signature algorithm. The JVM treats both forms as equal.
- For an ECDSA signature `(r, s)`, with `(r, n - s)` instead, which verifies the same way.

That makes 2 fingerprints for each RSA-signed certificate and 4 for each ECDSA-signed certificate. A hash blocklist cannot list every possible encoding of a certificate, so it does not replace removing the compromised roots from the trust store, as current JDKs do.

## Remove distrusted roots from `cacerts`

For a JDK provisioned for the job, set `remove-compromised-roots: 'true'` to apply the same root removal as [OpenJDK](https://github.com/openjdk/jdk/commit/8e492bf50b8ef7b61090178c905c70ddaae8328f). The default is `'false'`. The action matches these four certificates by SHA-256 fingerprint, regardless of their keystore aliases:

- AAA Certificate Services
- emSign ECC Root CA - G3
- emSign Root CA - G1
- emSign Root CA - G2

The step uses the selected JVM's `keytool` and the default `cacerts` password (`changeit`). It checks that all other certificates are preserved before replacing the store. If the four certificates are already absent, it leaves the store untouched. The action fails if the store can't be read or still needs removal but can't be updated. For a shared, OS-managed trust store, apply the root update through the OS packages. Root removal does not request `sudo`.

To inspect a selected JVM locally, run `python3 scripts/removeCompromisedJavaRoots.py --java-home /path/to/jdk` from the repository root. Add `--apply` to remove the matching entries. Restart existing JVMs that loaded the trust store. This step covers `cacerts`; manage custom Java trust stores separately.

## Gradle builds

Set `restrict-gradle: 'true'` to configure Gradle **after the selected JVM is successfully protected**. It defaults to `'false'` and is intended for CI builds that use one JDK. The action writes an overriding block to `$GRADLE_USER_HOME/gradle.properties`, or `$HOME/.gradle/gradle.properties` when `GRADLE_USER_HOME` is unset:

- Selects the protected JDK with `org.gradle.java.home`.
- Disables toolchain auto-detection and auto-download.
- Clears additional environment-provided toolchain locations and restricts installation paths to the protected JDK.
- Preserves unrelated file contents and permissions; repeating the same configuration is a no-op.

`JAVA_HOME` must select the protected JDK, including when the `java-home` input is supplied. This keeps the Gradle launcher on the same JVM; the action does not switch `JAVA_HOME` or `PATH`. Run it after Java setup and **all Gradle cache restoration**, before any Gradle command. Reapply if a later step replaces the JDK, changes the Gradle user home, or overwrites these properties. Restart existing Gradle daemons before resuming builds.

The selected JDK must satisfy the build's Java/toolchain requirements and any `gradle/gradle-daemon-jvm.properties` criteria. A build requiring another JDK will fail rather than select/download an unprotected installation. Multi-JDK builds should explicitly provision and protect their required runtimes and configure their own toolchain policy. Explicit command-line/property overrides, a different `--gradle-user-home`, and custom Java launches can bypass this configuration; it is not a sandbox for arbitrary build code.

See Gradle's [toolchain configuration](https://docs.gradle.org/current/userguide/toolchains.html#sec:auto_detection) and [daemon JVM criteria](https://docs.gradle.org/current/userguide/gradle_daemon.html#sec:daemon_jvm_criteria).

## Developer laptops

Requires Python 3.9+ on Linux/macOS, with no packages to install. From an Expensidev checkout:

```bash
python3 GitHub-Actions/scripts/blockCompromisedJavaCertificates.py --all --dry-run
python3 GitHub-Actions/scripts/blockCompromisedJavaCertificates.py --all --apply
```

Discovery checks `JAVA_HOME`, `JDK_HOME`, all Java entries on `PATH`, the macOS Java registry, standard JDK directories, Homebrew, SDKMAN/asdf/mise/jenv, Gradle JDKs, Android Studio/JetBrains runtimes, and CI tool caches. Runtime aliases and resolved blocklist paths are deduplicated before any files are updated.

Searches are bounded (normally six directory levels); they do not scan the entire filesystem. Add custom or deeper locations with `--all --search-root /path/to/jdks`. Arbitrary locations, archives, inaccessible directories, other users' homes, containers, and VMs require separate coverage. `--json` includes searched roots, skipped locations, a `runtimes` inventory, and per-file results in `blocklists`. Any search/access/patch failure produces a nonzero exit, while other discovered files are still processed.

A clean `--all` scan that finds no Java succeeds without making changes, in both dry-run and apply modes. Text output says there is nothing to patch; JSON returns empty `runtimes`, `blocklists`, and `errors` arrays. Discovery/permission errors and failures inspecting an explicitly selected JVM still fail. Provisioning that requires Java can use `--all --require-java --apply` to reject an empty inventory. The composite action continues to require a valid selected JVM.

Dry-run is the default and never modifies blocklists or requests sudo. Run as your normal user on laptops so discovery uses your home directory and environment. If an append requires sudo, interactive runs explain why and allow sudo to request your password. CI and headless runs use noninteractive sudo and fail if authorization is unavailable. To target one installation, use `--java-home /path/to/jdk` instead of `--all` (or set `JAVA_HOME`).

VM/image provisioning can run `--all --require-java --apply` directly as root. Root execution is also supported by the composite action. Installation paths, Java binaries, and the environment must be trusted for the privileges used to run the script.

Restart existing JVMs, IDEs, and Gradle daemons after patching. Rerun after JDK installations or updates, including newly downloaded Gradle toolchains. The blocklist protects standard JVM certificate validation, not custom TLS implementations that bypass it.
