# Security policy

## Reporting

Please report vulnerabilities privately to contact@geoechoes.com. Do not open a public issue for a leaked key, a wallet file, or an unauthenticated upload endpoint.

Include the affected path, the version or commit, and a short description of the impact. You do not need to send a full exploit if a proof of concept would expose credentials.

## Supported versions

Security fixes land on the default branch. There are no versioned releases yet.

## Secrets

Do not commit Arweave JWKs, `.env` files, cloud credentials, or private service URLs. `WALLET_PATH` and the variables in `.env.example` are the supported configuration.

Git history is not rewritten in this repository without an explicit maintainer decision. If a credential was ever committed, rotate it. Removing the file from the latest tree does not remove it from old commits.

## Network calls

AO and Arweave clients must set a timeout. Read-only calls may retry. Requests that spend AR or store a user message must not be retried after the server may have accepted them.
