// Only called by the Linux rehearsal with a hash-checked upstream module and a temporary project.
import { readFileSync } from 'node:fs';
import { pathToFileURL } from 'node:url';

const [module, root, folder] = process.argv.slice(2);
const { createChatSessions } = await import(pathToFileURL(module).href);
const project = 'relay-sample';
const sessions = createChatSessions({
  projectRoots: () => [{ name: project, root, source: 'codex' }],
  currentWorkspace: () => root,
  folder,
});
const taskId = 'fixture.completed';
const url = 'https://chatgpt.com/c/synthetic-local-bridge-protocol-test';
const { pending } = sessions.request({ project, taskId, url });
const { active } = sessions.activate({ project, requestId: pending.requestId, observedUrl: url, verifiedProject: project });
const generation = active.generation;
sessions.linkThread({ project, taskId, generation, threadId: readFileSync(0, 'utf8').trim() });
sessions.checkpoint({ project, taskId, generation, iteration: 1, protocolState: 'DONE', waitingFor: 'none' });
