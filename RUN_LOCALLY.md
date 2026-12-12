# Running with your real card (outside the agent's container)

Run these in your own host terminal, not through the coding agent.

## 1. On the host, go to the folder containing `aiopolaris-powerpac`

```bash
cd /path/to/your/workspace      # the folder mounted as /workspace
ls                              # should show: dockerfile  aiopolaris-powerpac
```

## 2. Start a throwaway container and enter it

```bash
docker run --rm -it \
  -v "$PWD/aiopolaris-powerpac:/app" \
  -w /app \
  python:3.13-slim \
  bash
```

Your prompt changes to something like `root@3f2a1c9b7d10:/app#`.

## 3. Install the library (inside the container)

```bash
pip install -q --force-reinstall --no-deps . 2>/dev/null || pip install -q .
aiopolaris-powerpac --version     # should print 0.10.0 or newer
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
less aiopolaris-powerpac/fixtures/itemsout.html aiopolaris-powerpac/fixtures/requests.html
```

## Optional: lockout check

Wait more than 5 minutes after any failed login, then inside the container:

```bash
POLARIS_BARCODE=29999000000000 POLARIS_PIN=0000 aiopolaris-powerpac "$POLARIS_URL"
```

- "Attempt 1 of 5": failures are counted per card number.
- A higher number: failures are counted per IP (shared across your network).

## If something goes wrong

- `fixtures/` owned by root on the host: `sudo chown -R $USER aiopolaris-powerpac/fixtures`
- `pip install` fails mentioning `.venv`: delete `aiopolaris-powerpac/.venv` and retry
