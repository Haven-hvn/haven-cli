// Test the JSON-RPC bridge like Python does
import process from 'node:process';
import { createSynapseWrapper } from './synapse-wrapper.ts';

// Simulate JSON-RPC protocol
let requestId = 1;

function sendResponse(id: number | string, result: unknown) {
  console.log(JSON.stringify({ jsonrpc: "2.0", result, id }));
}

function sendError(id: number | string, code: number, message: string) {
  console.log(JSON.stringify({ jsonrpc: "2.0", error: { code, message }, id }));
}

// Signal ready
console.log(JSON.stringify({ jsonrpc: "2.0", method: "ready", params: { version: "test" } }));

// Read stdin for commands
const decoder = new TextDecoder();
let buffer = '';

let synapseWrapper: ReturnType<typeof createSynapseWrapper> | null = null;

for await (const chunk of process.stdin) {
  const bytes = typeof chunk === 'string' ? new TextEncoder().encode(chunk) : chunk;
  buffer += decoder.decode(bytes, { stream: true });
  
  let newlineIndex;
  while ((newlineIndex = buffer.indexOf('\n')) !== -1) {
    const line = buffer.slice(0, newlineIndex).trim();
    buffer = buffer.slice(newlineIndex + 1);
    
    if (!line) continue;
    
    try {
      const req = JSON.parse(line);
      console.error(`[bridge] Received: ${req.method}`);
      
      if (req.method === 'synapse.connect') {
        console.error('[bridge] Connecting to Synapse...');
        synapseWrapper = createSynapseWrapper();
        const result = await synapseWrapper.connect(req.params);
        console.error('[bridge] Connected!');
        sendResponse(req.id, result);
      } else if (req.method === 'synapse.upload') {
        if (!synapseWrapper?.isConnected) {
          sendError(req.id, -32000, 'Synapse not connected');
          continue;
        }
        console.error('[bridge] Starting upload...');
        const result = await synapseWrapper.upload(req.params, (progress) => {
          console.error('[bridge] Progress:', progress.percentage + '%');
        });
        console.error('[bridge] Upload complete!');
        sendResponse(req.id, result);
      } else if (req.method === 'shutdown') {
        if (synapseWrapper) await synapseWrapper.disconnect();
        sendResponse(req.id, { status: 'shutting_down' });
        process.exit(0);
      }
    } catch (e) {
      const message = e instanceof Error ? e.message : String(e);
      console.error('[bridge] Error:', message);
      sendError(requestId++, -32000, message);
    }
  }
}
