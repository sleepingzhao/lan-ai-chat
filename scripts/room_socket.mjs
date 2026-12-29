import { createInterface } from 'node:readline';
import { isIPv4 } from 'node:net';

const target = new URL(process.argv[2]);
const loopback = target.hostname === '[::1]' ||
  (isIPv4(target.hostname) && target.hostname.startsWith('127.'));
if (target.protocol !== 'ws:' || !loopback || !target.port ||
    target.username || target.password || target.pathname !== '/' ||
    target.search || target.hash) process.exit(1);
const ws = new WebSocket(target);
let waitingFor;
let guard = setTimeout(() => process.exit(2), 2500);
ws.addEventListener('open', () => {
  clearTimeout(guard);
  process.stdout.write('ready\n');
  const lines = createInterface({input: process.stdin});
  lines.on('line', line => {
    const message = JSON.parse(line);
    ws.send(JSON.stringify(message));
    if (message.id !== undefined) {
      waitingFor = message.id;
      clearTimeout(guard);
      guard = setTimeout(() => process.exit(2), 10000);
    }
  });
  lines.on('close', () => ws.close());
});
ws.addEventListener('message', event => {
  const msg = JSON.parse(event.data);
  if (msg.id === undefined || msg.id !== waitingFor || msg.method !== undefined) return;
  clearTimeout(guard);
  waitingFor = undefined;
  process.stdout.write(event.data + '\n');
});
ws.addEventListener('error', () => process.exit(2));
ws.addEventListener('close', () => process.exit(0));
