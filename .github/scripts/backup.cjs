'use strict';

const fs = require('node:fs');
const { createCipheriv, createDecipheriv, randomBytes } = require('node:crypto');

// v1 stores a 12-byte nonce, a 16-byte authentication tag, then ciphertext.
function processBackup() {
  const mode = process.argv[2];
  const hex = process.env.PRODUCTION_BACKUP_KEY || '';
  const run = process.env.QOPP_BACKUP_RUN || '';
  if (process.argv.length !== 3 || !['seal', 'open'].includes(mode)) {
    throw new Error('Invalid mode');
  }
  if (!/^[0-9a-fA-F]{64}$/.test(hex) || !/^[0-9]+$/.test(run)) {
    throw new Error('Invalid configuration');
  }
  const key = Buffer.from(hex, 'hex');
  const aad = Buffer.from(`fujimekaido/qopp-pages qopp.ru v1 ${run}`);
  const input = fs.readFileSync(0);
  if (mode === 'seal') {
    const iv = randomBytes(12);
    const cipher = createCipheriv('aes-256-gcm', key, iv);
    cipher.setAAD(aad);
    const encrypted = cipher.update(input);
    const tail = cipher.final();
    return Buffer.concat([iv, cipher.getAuthTag(), encrypted, tail]);
  }
  if (input.length < 28) throw new Error('Truncated backup');
  const decipher = createDecipheriv('aes-256-gcm', key, input.subarray(0, 12), { authTagLength: 16 });
  decipher.setAAD(aad);
  decipher.setAuthTag(input.subarray(12, 28));
  // Hold all plaintext until final() authenticates the complete message.
  return Buffer.concat([decipher.update(input.subarray(28)), decipher.final()]);
}

try {
  fs.writeFileSync(1, processBackup());
} catch {
  process.stderr.write('Backup operation failed. Check the mode, key, run ID and input.\n');
  process.exitCode = 1;
}
