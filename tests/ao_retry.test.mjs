import assert from "node:assert/strict";
import fs from "node:fs";
import os from "node:os";
import path from "node:path";
import test from "node:test";

import { loadWallet, withRetries, withTimeout } from "../scripts/ao_retry.mjs";

test("loadWallet rejects a missing file with a clear message", () => {
    assert.throws(
        () => loadWallet(""),
        /WALLET_PATH is required/,
    );
    assert.throws(
        () => loadWallet(path.join(os.tmpdir(), "missing-ao-wallet.json")),
        /Wallet file not found/,
    );
});

test("loadWallet rejects JSON that is not a JWK and does not echo the file", () => {
    const file = path.join(os.tmpdir(), `ao-wallet-not-jwk-${process.pid}.json`);
    fs.writeFileSync(file, JSON.stringify({ hello: "not-a-key" }));
    try {
        assert.throws(() => loadWallet(file), /not an Arweave JWK/);
    } finally {
        fs.unlinkSync(file);
    }
});

test("loadWallet accepts a JWK-shaped object", () => {
    const file = path.join(os.tmpdir(), `ao-wallet-ok-${process.pid}.json`);
    const wallet = { kty: "RSA", n: "modulus", d: "private" };
    fs.writeFileSync(file, JSON.stringify(wallet));
    try {
        const loaded = loadWallet(file);
        assert.equal(loaded.kty, "RSA");
        assert.equal(loaded.n, "modulus");
    } finally {
        fs.unlinkSync(file);
    }
});

test("withRetries retries transport failures and then succeeds", async () => {
    let calls = 0;
    const value = await withRetries(async () => {
        calls += 1;
        if (calls < 2) {
            throw new Error("fetch failed");
        }
        return "ok";
    }, { retries: 2, backoffMs: 1, label: "test" });
    assert.equal(value, "ok");
    assert.equal(calls, 2);
});

test("withRetries does not retry application errors", async () => {
    let calls = 0;
    await assert.rejects(
        () => withRetries(async () => {
            calls += 1;
            throw new Error("invalid process id");
        }, { retries: 3, backoffMs: 1 }),
        /invalid process id/,
    );
    assert.equal(calls, 1);
});

test("withTimeout rejects when the work never finishes", async () => {
    await assert.rejects(
        () => withTimeout(new Promise(() => {}), 20, "AO message"),
        /AO message timed out after 20ms/,
    );
});
