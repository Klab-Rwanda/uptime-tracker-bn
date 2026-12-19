#!/usr/bin/env node
import { createInterface } from 'node:readline';
import { execSync } from 'node:child_process';
import { createHash } from 'node:crypto';

const rl = createInterface({
  input: process.stdin,
  output: process.stdout,
  terminal: false,
});

let verificationCode = '';
let pairComplete = false;

async function main() {
  console.log('=== UpTimeTracker SDK Initialization ===\n');
  console.log('This will open your browser to log in and select a project.\n');

  // Step 1: Start the pairing flow
  console.log('1. Starting OAuth flow...\n');
  const startResp = await fetch('https://uptime-tracker-api.onrender.com/v1/sdk/pair/start', {
    method: 'POST',
    headers: {
      'Content-Type': 'application/json',
    },
  });

  const startData = await startResp.json();
  verificationCode = startData.code;
  const verifyUrl = startData.verification_url;

  console.log(`   Verification code: ${verificationCode}`);
  console.log(`   Open this URL in your browser: ${verifyUrl}`);
  console.log('   Log in, select your project, click "Allow".\n');

  // Step 2: Poll for completion
  console.log('2. Polling for completion...\n');

  let attempts = 0;
  while (!pairComplete && attempts < 60) {
    attempts++;
    await new Promise(r => setTimeout(r, 2000)); // 2 second wait

    try {
      const pollResp = await fetch('https://uptime-tracker-api.onrender.com/v1/sdk/pair/poll', {
        method: 'POST',
        headers: {
          'Content-Type': 'application/json',
        },
        body: JSON.stringify({ code: verificationCode }),
      });

      const pollData = await pollResp.json();
      console.log(`   Poll #${attempts}: ${pollData.completed ? 'COMPLETE ✓' : 'pending...'}`);

      if (pollData.completed) {
        pairComplete = true;
        console.log('\n   Authentication complete!\n');

        // Step 3: Write .env file
        console.log('3. Writing environment variables...\n');

        const apiKey = pollData.api_key;
        const projectId = pollData.project_id;

        // Ask user for URL or use default
        const url = await ask('   Enter API base URL (or press Enter for default): ') || 'https://uptime-tracker-1.onrender.com';

        // Write .env file
        const envContent = `
UPTIME_TRACKER_API_KEY=${apiKey}
UPTIME_TRACKER_PROJECT_ID=${projectId}
UPTIME_TRACKER_URL=${url}
`;

        const fs = await import('node:fs');
        await fs.writeFile('.env', envContent, 'utf-8');

        console.log('   ✅ .env file created successfully!');
        console.log('   ✅ Variables written:');
        console.log(`     - UPTIME_TRACKER_API_KEY`);
        console.log(`     - UPTIME_TRACKER_PROJECT_ID`);
        console.log(`     - UPTIME_TRACKER_URL`);
        console.log('\n   🎉 Initialization complete!');
        console.log('   Run: node dist/index.js');
        process.exit(0);
      }
    } catch (err) {
      console.error(`   Poll error: ${err.message}`);
    }
  }

  if (!pairComplete) {
    console.error('\n   ❌ Timeout: Pairing not completed within 2 minutes.');
    console.log('Please run the init command again.');
    process.exit(1);
  }
}

function ask(question) {
  return new Promise((resolve) => {
    rl.question(question, (answer) => {
      resolve(answer);
    });
  });
}

main().catch((err) => {
  console.error('❌ Fatal error:', err.message);
  process.exit(1);
});