// Use the installed official vision MCP through its documented stdio tools.
import {readFileSync, writeFileSync, renameSync} from 'node:fs';
import path from 'node:path';
import {pathToFileURL} from 'node:url';
const [packages, file] = process.argv.slice(2);
const sdk = path.join(packages, 'node_modules/@modelcontextprotocol/sdk/dist/esm/client');
const {Client} = await import(pathToFileURL(path.join(sdk,'index.js')));
const {StdioClientTransport} = await import(pathToFileURL(path.join(sdk,'stdio.js')));
const client = new Client({name:'film-editor', version:'1'}, {capabilities:{}});
const env = {PATH:process.env.PATH, HOME:process.env.HOME, Z_AI_MODE:'ZHIPU',
             Z_AI_API_KEY:process.env.Z_AI_API_KEY, Z_AI_VISION_MODEL:'glm-5.3-flash'};
const transport = new StdioClientTransport({command:process.execPath, env, stderr:'ignore',
  args:[path.join(packages,'node_modules/@z_ai/mcp-server/build/index.js')]});
try {
  await client.connect(transport);
  const result = await client.callTool(JSON.parse(readFileSync(file,'utf8')), undefined, {timeout:600000});
  const receipt = path.join(path.dirname(file), 'provider.json');
  writeFileSync(receipt + '.part', JSON.stringify(result), {mode: 0o600, flush: true});
  renameSync(receipt + '.part', receipt);
} finally { await client.close(); }
