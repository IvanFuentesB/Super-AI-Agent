# Packaged Agent OS guard source

This review snapshot targets the release revision in SOURCE_MANIFEST.json. The patch carries the guard, Python resolver, release packaging change, tests and build provenance. Apply it only to that base. Public main lacks the complete release and swarm implementation. The executable and installation payload stay outside this source port.

The resolver checks the packaged executable against the release manifest and provenance digest. Test the actual installed workflow in a disposable release without Cargo and verify its manifest again after queue writes. Host adoption and merge require separate clearance.

Apply installed-state.patch second. It moves the installed queue and worker artifacts to runtime storage. The source manifest records the parent, successor and expected blobs. Validate this change with the real workflow before host adoption.

## Native validation follow-up

Apply `native-guards.patch` third to the exact text blobs at the state correction. The manifest lists the input and output blob IDs for all 16 files. Start with raw Git blobs and use `git -c core.autocrlf=false apply --check --whitespace=error-all native-guards.patch` before applying. Check the postimages against the manifest and verify the reverse patch in a disposable tree.

The Python callers validate decision fields and associate each result with its request. Queue revalidation withdraws an earlier pass before the native check. A late result cannot replace a newer denial or discard another plan. A successful check leaves the plan pending human review.

The two executable hashes identify separate build products. This snapshot omits those binaries and the installation payload. The superseded source revision is provenance only. An independent build, release verification and operator approval remain necessary before use on a host.
