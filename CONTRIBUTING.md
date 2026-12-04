# Contributing

Thanks for looking at AO World Engine. Issues and pull requests are welcome.

## Ground rules

- Be kind. The [code of conduct](CODE_OF_CONDUCT.md) applies to issues, pull requests, and discussions.
- This repository is MIT, copyright Wandern Inc. Contributions are licensed under MIT as well. Do not add a dependency whose license would force the project to become GPL or AGPL without opening that discussion first. `@permaweb/aoconnect` is already a Business Source License dependency from the AO repository. That does not relicense this engine.
- Do not commit wallets, `.env` files, API keys, cloud project ids, or personal machine paths. Use `.env.example` placeholders.
- Do not commit generated test output (`*_test_results.json`, `watcher_view.json`, deployment dumps).

## Local setup

```bash
python3 -m venv .venv
source .venv/bin/activate
pip install -r demo/requirements.txt
python demo/server.py
```

Run the tests the CI workflow runs:

```bash
python -m unittest discover -s tests -v
node --test tests/ao_retry.test.mjs
```

A wallet, AO access, or GCP credentials are not required for those tests.

## Pull requests

- Describe the behavior change and how you tested it.
- Keep the public HTTP responses stable unless you are fixing a bug. Say so in the pull request when a status code changes (for example a crash becoming HTTP 400).
- Prefer a small patch. A drive-by rewrite of an unrelated module is harder to review.
- New network calls need a timeout. Read-only Arweave and AO calls should go through `api/netutil.py` (`request_with_retries`) or `scripts/ao_retry.mjs`. Do not retry a request that spends tokens or stores a message unless you know the first attempt never reached the server.

## Reporting bugs

Use the bug report template. Include the command you ran, the Python or Node version, and the error text. Leave out wallet files and `.env` contents.

Security issues follow [SECURITY.md](SECURITY.md).
