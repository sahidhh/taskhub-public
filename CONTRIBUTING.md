# Contributing

## Set up

```bash
pip install -r requirements-dev.txt
cd hub && npm ci --ignore-scripts && cd ..
```

Requirements: Python 3.10 or newer, Node 22, git. For `apps/android`: JDK 17 and the Android SDK 35.

## Run the checks

```bash
bash scripts/gate.sh --fast   # secret scan, identity scan, forbidden files (about 1 min)
bash scripts/gate.sh          # full: also install, lint, build and test in a clean copy
```

Single suites:

```bash
cd hub && npm run typecheck && npm test
python -m pytest -q -n auto schema/tests cli/tests export/tests tools/tests tests
python -m pytest -q -n auto worker/tests          # about 5 minutes
python -I schema/gen.py --check                    # generated files are current
cd apps/tui && python -m unittest discover
cd apps/android && ./gradlew testDebugUnitTest
```

Optional tools. Some worker tests skip without them: `gitleaks`, `bwrap`, `nft`. The tests that need a POSIX file system skip on Windows.

## Rules for a change

- Write a test first for a bug or a new behavior.
- When you change `schema/write_table.json` or a file in `schema/`, run `python schema/gen.py` and commit the generated files. Copy `schema/out/Schema.kt` to `apps/android/app/src/main/java/taskhub/schema/`.
- Never commit a token, a key, a real hub URL, a database id, or personal data. Use `example.invalid` and fake values. The gate checks this.
- Keep a change small and one topic per pull request.
- A change to the wire format or the token model needs a note in `docs/threat-model.md`.

## Commit identity

Use your own name and an email you accept to make public, or your GitHub `noreply` address.
