# Test copies

A test copy is a separate Railway service with its own Postgres and made-up data
(`PUBLIC_PREVIEW_MODE=true`, seeded by `app/preview_seed.py`). It never touches the live shop.

## No code, no password

Owner, Nov 29 2026: test copies should never need him to type anything. Set:

- `PREVIEW_OPEN_ACCESS=true`
- no `PREVIEW_ACCESS_CODE`, and no Quo, texting, mail or payment keys

The customer site then opens straight away, and the sign-in page lists every active test login
as a button ("Sign in as"). Anyone with the link can get in, so a test copy holds made-up data only
and is deleted when testing is done. This only works in preview mode, so never in production.

## Cost

About $2 a month for the app and its database while it is up. Delete both services when done.
