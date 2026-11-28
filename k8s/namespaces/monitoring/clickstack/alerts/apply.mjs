import { readFileSync } from 'node:fs';

const MANAGED_TAG = 'git-managed';
const WEBHOOK_NAME = 'Discord';
const PAGE_SIZE = 100;

const dir = process.env.ALERTS_DIR ?? import.meta.dirname;
const dryRun = process.env.DRY_RUN === 'true';

function requireEnv(name) {
  const value = process.env[name];
  if (!value) {
    throw new Error(`${name} is not set`);
  }
  return value;
}

function trimTrailingSlashes(url) {
  let end = url.length;
  while (end > 0 && url[end - 1] === '/') {
    end--;
  }
  return url.slice(0, end);
}

const apiUrl = trimTrailingSlashes(requireEnv('HYPERDX_API_URL'));
const accessKey = requireEnv('HYPERDX_ACCESS_KEY');
const discordUrl = requireEnv('DISCORD_WEBHOOK_URL');

async function api(method, path, body) {
  const res = await fetch(`${apiUrl}${path}`, {
    method,
    headers: {
      authorization: `Bearer ${accessKey}`,
      'content-type': 'application/json',
    },
    body: body === undefined ? undefined : JSON.stringify(body),
    signal: AbortSignal.timeout(30_000),
  });
  const text = await res.text();
  if (!res.ok) {
    throw new Error(`${method} ${path} -> ${res.status} ${text.slice(0, 2000)}`);
  }
  return text ? JSON.parse(text) : {};
}

async function list(path) {
  const items = [];
  for (let offset = 0; ; offset += PAGE_SIZE) {
    const page = await api('GET', `${path}?limit=${PAGE_SIZE}&offset=${offset}`);
    items.push(...page.data);
    if (page.data.length < PAGE_SIZE) {
      return items;
    }
  }
}

async function write(method, path, body) {
  if (dryRun) {
    return { data: { id: 'dry-run' } };
  }
  return api(method, path, body);
}

async function applyWebhook() {
  const desired = {
    name: WEBHOOK_NAME,
    service: 'generic',
    url: discordUrl,
    description: 'Managed from git',
    body: readFileSync(`${dir}/discord-body.hbs`, 'utf8'),
  };
  const existing = (await list('/webhooks')).find(
    w => w.name === WEBHOOK_NAME && w.service === 'generic',
  );
  if (existing) {
    await write('PUT', `/webhooks/${existing.id}`, desired);
    console.log(`webhook updated: ${WEBHOOK_NAME}`);
    return existing.id;
  }
  const created = await write('POST', '/webhooks', desired);
  console.log(`webhook created: ${WEBHOOK_NAME}`);
  return created.data.id;
}

function toPayload(definition, sourceIds, webhookId) {
  const { source, ...chartConfig } = definition.chartConfig;
  const sourceId = sourceIds.get(source);
  if (!sourceId) {
    throw new Error(
      `alert "${definition.name}": unknown source "${source}" (have: ${[...sourceIds.keys()].join(', ')})`,
    );
  }
  return {
    ...definition,
    source: 'inline',
    tags: [MANAGED_TAG],
    channel: { type: 'webhook', webhookId },
    chartConfig: { ...chartConfig, name: definition.name, sourceId },
  };
}

async function applyAlert(definition, managed, sourceIds, webhookId) {
  const payload = toPayload(definition, sourceIds, webhookId);
  const existing = managed.find(a => a.name === definition.name);
  if (existing) {
    await write('PUT', `/alerts/${existing.id}`, payload);
    console.log(`alert updated: ${definition.name}`);
  } else {
    await write('POST', '/alerts', payload);
    console.log(`alert created: ${definition.name}`);
  }
}

async function deleteAlert(alert) {
  await write('DELETE', `/alerts/${alert.id}`);
  console.log(`alert deleted: ${alert.name}`);
}

async function main() {
  const definitions = JSON.parse(readFileSync(`${dir}/alerts.json`, 'utf8'));
  const names = definitions.map(d => d.name);
  const duplicate = names.find((n, i) => names.indexOf(n) !== i);
  if (duplicate) {
    throw new Error(`duplicate alert name: ${duplicate}`);
  }

  const sourceIds = new Map((await list('/sources')).map(s => [s.name, s.id]));
  const webhookId = await applyWebhook();
  const managed = (await list('/alerts')).filter(a =>
    (a.tags ?? []).includes(MANAGED_TAG),
  );

  const results = await Promise.allSettled(
    definitions.map(d => applyAlert(d, managed, sourceIds, webhookId)),
  );
  let failed = 0;
  results.forEach((result, i) => {
    if (result.status === 'rejected') {
      failed++;
      console.error(`alert failed: ${definitions[i].name}: ${result.reason.message}`);
    }
  });

  await Promise.all(
    managed.filter(a => !names.includes(a.name)).map(deleteAlert),
  );

  if (failed > 0) {
    throw new Error(`${failed} alert(s) failed to apply`);
  }
}

try {
  await main();
} catch (e) {
  console.error(e.message);
  process.exitCode = 1;
}
