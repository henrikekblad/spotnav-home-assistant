# Development

Two ratchets keep code quality from slipping while the existing debt is paid down. Both compare against a committed baseline per file: a count may never go up, and when it goes down the baseline must be lowered in the same change.

## Type checking (Pyright)

Pyright runs in basic mode over `custom_components/spotnav` (config in `pyrightconfig.json`, Home Assistant's own types from the installed `homeassistant`). CI runs the "Pyright ratchet" job in `.github/workflows/validate.yml`.

    pip install pyright==1.1.414
    python tools/typecheck_ratchet.py            # check, as CI does
    python tools/typecheck_ratchet.py --update   # lower the baseline after fixing errors
    python -m pyright path/to/file.py            # see the actual errors

The baseline is `tools/pyright_baseline.json` (error count per file). Use the same Home Assistant version as `requirements_test.txt`, since the counts depend on its types.

## Broad excepts

`tests/test_broad_except_ratchet.py` counts `except Exception` and bare `except:` per module and fails if a module gains one, or loses one without the baseline being lowered. Prefer catching the specific errors.

    python tests/test_broad_except_ratchet.py --update   # rewrite tests/broad_except_baseline.json
