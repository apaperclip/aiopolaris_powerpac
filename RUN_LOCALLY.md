# Running with your real card (outside the dev container)

Run these in your own host terminal, not through a coding agent or the dev container: the throwaway container
below sees only this folder, and your card number and PIN disappear with it.

Everyday development happens in the Home Assistant integration's dev container, which mounts this repository
beside the integration (see its `docs/development/LIBRARY_WORKSPACE.md`). The old agent workspace with its own
`dockerfile` is retired.

## 1. On the host, go to this repository's folder

```bash
cd "$POLARIS_LIB_DIR"           # or wherever aiopolaris_powerpac is checked out
ls                              # should show: pyproject.toml  src  tests  ...
```

## 2. Start a throwaway container and enter it

```bash
docker run --rm -it \
  -v "$PWD:/app" \
  -w /app \
  python:3.14-slim \
  bash
```

Your prompt changes to something like `root@3f2a1c9b7d10:/app#`.

## 3. Install the library (inside the container)

```bash
pip install -q --force-reinstall --no-deps . 2>/dev/null || pip install -q .
aiopolaris-powerpac --version     # should print 0.11.0 or newer
```

## 4. Enter credentials (PIN is not echoed)

```bash
read -r POLARIS_URL        # paste catalog URL, Enter
read -r POLARIS_BARCODE    # card number, Enter
read -rs POLARIS_PIN       # PIN, Enter
export POLARIS_URL POLARIS_BARCODE POLARIS_PIN
```

## 5. Run

```bash
aiopolaris-powerpac                                                            # show checkouts and holds
aiopolaris-powerpac --dump fixtures --redact "Firstname" --redact "Lastname"   # save cleaned-up test files
```

## 6. Leave (container and credentials are deleted)

```bash
exit
```

## 7. On the host, read the files before sharing

```bash
less fixtures/itemsout.html fixtures/requests.html
```

## Optional: lockout check

Wait more than 5 minutes after any failed login, then inside the container:

```bash
POLARIS_BARCODE=29999000000000 POLARIS_PIN=0000 aiopolaris-powerpac "$POLARIS_URL"
```

- "Attempt 1 of 5": failures are counted per card number.
- A higher number: failures are counted per IP (shared across your network).

## If something goes wrong

- `fixtures/` owned by root on the host: `sudo chown -R $USER fixtures`
- `pip install` fails mentioning `.venv`: delete `.venv` and retry
