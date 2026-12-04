/**
 * Wallet loading, timeouts, and retries for AO / Arweave scripts.
 *
 * A signed AO message is retried only when the failure looks like a
 * transport error. If the gateway accepted the message and the client
 * timed out, a retry can deliver it twice. Keep retries small.
 */
import fs from "fs";

const RETRYABLE = /timeout|timed out|ECONN|ENOTFOUND|EAI_AGAIN|429|502|503|504|fetch failed|network|socket/i;

export function loadWallet(walletPath) {
    if (!walletPath) {
        throw new Error(
            "WALLET_PATH is required. Point it at your Arweave JWK (see .env.example). Do not commit that file."
        );
    }
    if (!fs.existsSync(walletPath)) {
        throw new Error(
            `Wallet file not found at ${walletPath}. Set WALLET_PATH to your Arweave JWK.`
        );
    }
    let wallet;
    try {
        wallet = JSON.parse(fs.readFileSync(walletPath, "utf8"));
    } catch {
        throw new Error(`Wallet file is not valid JSON: ${walletPath}`);
    }
    if (!wallet || typeof wallet !== "object" || Array.isArray(wallet) || !wallet.kty || !wallet.n || !wallet.d) {
        throw new Error("Wallet file is not an Arweave JWK (expected kty, n, and d).");
    }
    return wallet;
}

export function withTimeout(promise, ms, label = "AO request") {
    const limit = Number(ms);
    if (!Number.isFinite(limit) || limit <= 0) {
        return promise;
    }
    let timer;
    const timeout = new Promise((_, reject) => {
        timer = setTimeout(() => reject(new Error(`${label} timed out after ${limit}ms`)), limit);
    });
    return Promise.race([promise, timeout]).finally(() => clearTimeout(timer));
}

export async function withRetries(fn, { retries = 2, backoffMs = 400, label = "AO request" } = {}) {
    let lastError;
    const attempts = Math.max(1, retries + 1);
    for (let attempt = 0; attempt < attempts; attempt += 1) {
        try {
            return await fn();
        } catch (error) {
            lastError = error;
            const message = String(error && error.message ? error.message : error);
            const retryable = RETRYABLE.test(message);
            if (!retryable || attempt >= attempts - 1) {
                throw error;
            }
            const delay = backoffMs * (2 ** attempt);
            console.warn(`${label} failed (${message}); retrying in ${delay}ms`);
            await new Promise((resolve) => setTimeout(resolve, delay));
        }
    }
    throw lastError;
}
