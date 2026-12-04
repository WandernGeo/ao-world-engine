#!/usr/bin/env node
/**
 * AO World Engine - Send Signed Message
 *
 * Sends a signed message to the AO process to persist state changes.
 *
 * Usage:
 *   WALLET_PATH=./wallet.json node scripts/send_ao_message.mjs <action> '<json>'
 */

import { message, result, createDataItemSigner } from '@permaweb/aoconnect';
import { loadWallet, withRetries, withTimeout } from './ao_retry.mjs';

const PROCESS_ID = process.env.AO_PROCESS_ID || '3KJMDJ81ob8qHUB8Fc-fn9n4pmSBqIh2S1DOM1zkqt0';
const WALLET_PATH = process.env.WALLET_PATH || '';
const AO_TIMEOUT_MS = Number(process.env.AO_TIMEOUT_MS || 20000);

async function aoCall(label, fn) {
    return withRetries(
        () => withTimeout(fn(), AO_TIMEOUT_MS, label),
        { retries: 1, label }
    );
}

async function sendMessage(action, data) {
    console.log(`🌍 AO World Engine - Send Message\n`);
    console.log(`Process: ${PROCESS_ID}`);
    console.log(`Action:  ${action}`);
    console.log(`Data:    ${JSON.stringify(data)}\n`);

    const wallet = loadWallet(WALLET_PATH);
    const signer = createDataItemSigner(wallet);

    console.log('📤 Sending signed message...\n');

    const msgId = await aoCall('AO message', () => message({
        process: PROCESS_ID,
        signer,
        tags: [
            { name: 'Action', value: action }
        ],
        data: JSON.stringify(data)
    }));

    console.log(`✅ Message sent!`);
    console.log(`   Message ID: ${msgId}\n`);
    console.log('⏳ Waiting for result...\n');

    const res = await aoCall('AO result', () => result({
        message: msgId,
        process: PROCESS_ID
    }));

    if (res.Messages && res.Messages.length > 0) {
        console.log('📨 Response received:');
        for (const msg of res.Messages) {
            if (msg.Data) {
                try {
                    const parsed = JSON.parse(msg.Data);
                    console.log(JSON.stringify(parsed, null, 2));
                } catch {
                    console.log(msg.Data);
                }
            }
        }
    }

    if (res.Output && res.Output.data) {
        console.log('\n📋 Output:', res.Output.data);
    }

    return { msgId, signer };
}

const action = process.argv[2] || 'Init';
const dataArg = process.argv[3] || '{"population": 800}';

let data;
try {
    data = JSON.parse(dataArg);
} catch {
    console.error('Third argument must be JSON.');
    process.exit(1);
}

try {
    const { signer } = await sendMessage(action, data);
    console.log('\n--- Verifying State ---\n');

    const stateId = await aoCall('AO state message', () => message({
        process: PROCESS_ID,
        signer,
        tags: [{ name: 'Action', value: 'get-state' }],
        data: '{}'
    }));

    const stateRes = await aoCall('AO state result', () => result({
        message: stateId,
        process: PROCESS_ID
    }));

    if (stateRes.Messages && stateRes.Messages.length > 0) {
        const stateData = JSON.parse(stateRes.Messages[0].Data);
        console.log('═══════════════════════════════════════');
        console.log('📊 VERIFIED WORLD STATE');
        console.log('═══════════════════════════════════════');
        console.log(`  World Tick:     ${stateData.tick}`);
        console.log(`  World Day:      ${stateData.day}`);
        console.log(`  Population:     ${stateData.population}`);
        console.log(`  City Budget:    ${stateData.budget} GEP`);
        console.log('═══════════════════════════════════════\n');
    }
} catch (error) {
    console.error('❌ Error:', error.message);
    process.exit(1);
}
