#!/usr/bin/env node

// Cross-platform icon generator launcher avoiding Windows Store's broken `python3` alias stub.
import { spawnSync } from 'node:child_process';
import { existsSync } from 'node:fs';
import path from 'node:path';
import { fileURLToPath } from 'node:url';

const __filename = fileURLToPath(import.meta.url);
const __dirname = path.dirname(__filename);
const scriptPath = path.join(__dirname, 'gen_icons.py');
const repoRoot = path.resolve(__dirname, '..', '..');

const systemCandidates = process.platform === 'win32'
  ? [['python', [scriptPath]], ['py', ['-3', scriptPath]]]
  : [['python3', [scriptPath]], ['python', [scriptPath]]];

const preferredCandidates = [];
const envPython = (process.env.AVALON_PYTHON || '').trim();
if (envPython) {
  preferredCandidates.push([envPython, [scriptPath]]);
}

const venvCandidates = process.platform === 'win32'
  ? [path.join(repoRoot, '.venv', 'Scripts', 'python.exe')]
  : [
      path.join(repoRoot, '.venv', 'bin', 'python3'),
      path.join(repoRoot, '.venv', 'bin', 'python'),
    ];
for (const venvPy of venvCandidates) {
  if (existsSync(venvPy)) {
    preferredCandidates.push([venvPy, [scriptPath]]);
  }
}

const candidates = [...preferredCandidates, ...systemCandidates];

let lastStatus = 1;
for (const [cmd, args] of candidates) {
  const res = spawnSync(cmd, args, { stdio: 'inherit' });
  if (res.error) {
    continue;
  }
  if (res.status === 0) {
    process.exit(0);
  }
  lastStatus = typeof res.status === 'number' ? res.status : 1;
}

console.error('Avalon icon generator: no working Python interpreter found (tried python / py -3 / python3).');
process.exit(lastStatus);
