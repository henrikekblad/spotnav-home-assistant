---
title: Development
description: Run the tests, build the card, and contribute code or translations.
order: 97
section: Advanced
---

# Development

```sh
pip install -r requirements_test.txt
pytest tests/
cd frontend && npm ci && npm test && npm run check-dist
```

The card source is in `frontend/`. The compiled bundle in `custom_components/spotnav/www/` and its language files in
`www/i18n/` are committed. `npm run build` regenerates both, and `npm run check-dist` fails while either is stale.

`docs/supported.md` is generated from the integration's own tables: edit `tools/gen_supported.py` and run
`python tools/gen_supported.py`, never the page itself.

Pull requests are welcome, for code as well as [translations](translating.md).

## Reporting a problem

Open an issue with the [bug report form](https://github.com/henrikekblad/spotnav-home-assistant/issues/new/choose),
then send the debug info from the card (**Settings → Support → Send debug info**) and mention the reference it shows.
Or download the file and e-mail it to **support@sensnology.se** with the issue's number in the subject. The file holds
your entity names and charging times, so do not attach it to the public issue. See
[Troubleshooting](troubleshooting.md).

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
