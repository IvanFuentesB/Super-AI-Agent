# Offline assistant source snapshot

SOURCE_MANIFEST.json identifies the original six-file snapshot at the parent commit.
FIXTURE_FOLLOWUP.json pins the current source, including the two changes needed
for the synthetic renderer and isolated test imports.
The planner and approval workflow tests use synthetic task and event data. The
workflow test needs an existing compatible Hermes source checkout and interpreter
with its dependencies. Run it in a fresh process with a scrubbed environment
and disposable home and profile paths. The script creates its own temporary
Hermes home and OS profile before importing Hermes and removes them on exit.
Its renderer only answers approval frames for the synthetic Nova session and
calendar tool. The calendar test uses a mock transport, including the official
client test.

```text
python test_nova_planner.py
python test_nova_google_readonly.py
python -I -B test_nova_workflow.py <hermes-source>
```

This port carries source and offline tests for review. The installed runtime,
authorized host callback, real accounts and live calendar acceptance have
separate gates. No runtime records, credentials, speech, or native-host
integration changes are included.
