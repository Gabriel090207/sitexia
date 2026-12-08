# Storage Rules — isolated emulator tests

Run from the repository root using existing Firebase CLI, Java 21+, Firebase SDK and
`@firebase/rules-unit-testing` tooling. No packages are installed by this suite.
If the test dependencies live outside the frontend, set
`STORAGE_RULES_TEST_MODULE_ROOT` to their package directory.

```sh
rules_test_dir=$(mktemp -d)
cp storage.rules Frontend/tests/storage-rules/firebase.json "$rules_test_dir/"
firebase emulators:exec --project demo-xiaswap-private-rules --only auth,storage \
  --config "$rules_test_dir/firebase.json" \
  "node --test --test-concurrency=1 Frontend/tests/storage-rules/privateStorage.emulator.mjs Frontend/tests/storage-rules/authStorage.emulator.mjs"
```

The temporary copy is necessary because the CLI rejects rules outside the directory
containing its config. Tests also load the repository's actual rules. The suite
refuses to run unless the demo project ID and loopback Storage port match exactly.
The emulator is stopped by `emulators:exec`. Only synthetic bytes are created;
privileged seeding/clearing happens inside the emulator test environment.

Coverage includes owner uploads/reads, anonymous/cross-account denials, immutable
UUID inputs, nested/legacy objects, denied input listing, denied managed content,
metadata, download URL lookup and writes, and default-deny namespaces.
`resource == null` explicitly prevents
replacing existing inputs, including when the emulator evaluates an upload through
its create permission. These tests assert the denial rather than accepting it as
an emulator limitation.

Existing MIME and size limits are preserved. Owners can still access individual
legacy objects and list legacy subdirectories, including `managed-old/` and
`batch/managed/`. Listings at the result roots `users/{uid}/{swaps,images,videos}`
are denied because an authorized list includes entries under the reserved prefix.
Listings of `users`, `users/{uid}`, `managed/` and its descendants are denied as
well. The current library queries Firestore and has no dependency on a Storage
root listing.

Passing these tests does not validate real V4 signatures, IAM, ACLs, CORS, browser
playback or revocation of existing Firebase download tokens. Objects outside an
owner namespace have no client access under these rules. Coordinate publication
with current private consumers and audit legacy access before production rollout.

The Auth integration suite uses two synthetic Auth Emulator accounts and one
signed-out session, with SDK reads and writes sent only to loopback. It verifies
access denial after sign-out and for privileged fixtures simulating delayed
managed uploads. Auth runs on 127.0.0.1:9397 and Storage on 127.0.0.1:9398.
Sequential test files prevent privileged fixture clearing from racing other tests.
