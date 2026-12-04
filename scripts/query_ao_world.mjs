/**
 * Query AO World Process State
 * 
 * Verifies the deployed world process is working.
 */

import { connect, createDataItemSigner } from "@permaweb/aoconnect";
import fs from "fs";
import path from "path";
import { fileURLToPath } from "url";
import { loadWallet, withRetries, withTimeout } from "./ao_retry.mjs";

const __dirname = path.dirname(fileURLToPath(import.meta.url));
const AO_TIMEOUT_MS = Number(process.env.AO_TIMEOUT_MS || 20000);

function loadProcessId() {
    if (process.env.AO_PROCESS_ID) {
        return process.env.AO_PROCESS_ID;
    }
    const configPath = path.join(__dirname, "../ao-process-ids.json");
    if (!fs.existsSync(configPath)) {
        throw new Error(
            "AO_PROCESS_ID is not set and ao-process-ids.json was not found. Copy ao-process-ids.example.json and set world, or export AO_PROCESS_ID."
        );
    }
    const config = JSON.parse(fs.readFileSync(configPath, "utf-8"));
    if (!config.world) {
        throw new Error("ao-process-ids.json is missing a world process id.");
    }
    return config.world;
}

async function queryWorld() {
    const processId = loadProcessId();

    console.log("========================================");
    console.log("  AO World Engine - Query State");
    console.log("========================================\n");
    console.log(`Process ID: ${processId}\n`);

    const ao = connect();

    // Load wallet for signing
    const wallet = loadWallet(process.env.WALLET_PATH || path.join(__dirname, "../wallet.json"));
    const signer = createDataItemSigner(wallet);

    // Query state
    console.log("Querying world state...\n");

    const msgId = await withRetries(
        () => withTimeout(ao.message({
            process: processId,
            signer,
            tags: [{ name: "Action", value: "Eval" }],
            data: `
      local state = get_state()
      return require("json").encode({
        world_tick = state.world_tick,
        population = state.population,
        districts = state.districts,
        budget = state.budget,
        time = state.current_time
      })
    `
        }), AO_TIMEOUT_MS, "AO message"),
        { retries: 1, label: "AO message" }
    );

    const result = await withRetries(
        () => withTimeout(ao.result({
            process: processId,
            message: msgId
        }), AO_TIMEOUT_MS, "AO result"),
        { retries: 1, label: "AO result" }
    );

    console.log("Result:", JSON.stringify(result, null, 2));

    if (result.Messages?.[0]?.Data) {
        try {
            const state = JSON.parse(result.Messages[0].Data);
            console.log("\n✅ WORLD STATE:");
            console.log(`  - Tick: ${state.world_tick}`);
            console.log(`  - Population: ${state.population}`);
            console.log(`  - Districts: ${state.districts}`);
            console.log(`  - Budget: ${state.budget}`);
            console.log(`  - Time: ${state.time}`);
        } catch (e) {
            console.log("\nRaw response:", result.Messages[0].Data);
        }
    }

    console.log("\n✓ Query complete");
}

queryWorld().catch((error) => {
    console.error(error.message || error);
    process.exit(1);
});
