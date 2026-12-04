## Summary

<!-- What changed and why. -->

## How to test

- [ ] `python -m unittest discover -s tests -v`
- [ ] `node --test tests/ao_retry.test.mjs`
- [ ] Local demo still answers `GET /health` and `GET /api/npcs?limit=1`

## Notes

- [ ] No wallets, `.env` files, or cloud project ids are in the diff
- [ ] New network calls set a timeout
- [ ] Public response changes are called out above
