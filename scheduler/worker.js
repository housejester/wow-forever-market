// Starts the market sync workflow on GitHub as soon as Blizzard refreshes the
// auction data (about once an hour, a few minutes past), instead of at a fixed
// minute that reads data up to an hour old.
//
// Every minute it asks Blizzard whether one house's auctions changed since the
// refresh it last started a run for (If-Modified-Since: a 304 with no body when
// not), and stops asking once it has started a run for this hour's data. When the
// data changed it starts the workflow. If nothing has started a run for 75
// minutes (Blizzard late, the check failing), it starts one anyway.
//
// GitHub disables scheduled workflows in a public repo after 60 days without
// commits, so it re-enables the workflow first (a no-op when it is enabled).
//
// State in KV (STATE): the Battle.net token and the refresh it last started a run
// for, written a couple of dozen times a day.

const STATE_KEY = "state";

async function github(env, method, path, body) {
  const res = await fetch(`https://api.github.com/repos/${env.REPO}${path}`, {
    method,
    headers: {
      Authorization: `Bearer ${env.GITHUB_TOKEN}`,
      Accept: "application/vnd.github+json",
      "X-GitHub-Api-Version": "2022-11-28",
      "User-Agent": "wow-forever-market-scheduler",
    },
    body: body ? JSON.stringify(body) : undefined,
  });
  return { status: res.status, text: res.ok ? "" : (await res.text()).slice(0, 300) };
}

async function kick(env, why) {
  const wf = `/actions/workflows/${env.WORKFLOW}`;
  const enabled = await github(env, "PUT", `${wf}/enable`);
  const started = await github(env, "POST", `${wf}/dispatches`, { ref: env.REF });
  const line = `${why}: enable ${enabled.status}${enabled.text ? " " + enabled.text : ""}; ` +
               `dispatch ${started.status}${started.text ? " " + started.text : ""}`;
  console.log(line);
  if (started.status !== 204) throw new Error(`workflow not started: ${line}`);
}

async function battleNetToken(env, state) {
  if (state.token && state.tokenExpires > Date.now() + 60_000) return state.token;
  const res = await fetch("https://oauth.battle.net/token", {
    method: "POST",
    headers: {
      Authorization: "Basic " + btoa(`${env.BNET_CLIENT_ID}:${env.BNET_CLIENT_SECRET}`),
      "Content-Type": "application/x-www-form-urlencoded",
    },
    body: "grant_type=client_credentials",
  });
  if (!res.ok) throw new Error(`Battle.net token: HTTP ${res.status}`);
  const t = await res.json();
  state.token = t.access_token;
  state.tokenExpires = Date.now() + (t.expires_in - 300) * 1000;
  state.dirty = true;
  return state.token;
}

// The house's Last-Modified when it changed since `since`, else null.
async function refreshedSince(env, state, since) {
  const token = await battleNetToken(env, state);
  const url = `https://${env.REGION}.api.blizzard.com/data/wow/ruleset/1/auctions/${env.WATCH_HOUSE}` +
              `?namespace=dynamic-forever-${env.REGION}&locale=en_US`;
  const headers = { Authorization: `Bearer ${token}`, "User-Agent": "wow-forever-market-scheduler" };
  if (since) headers["If-Modified-Since"] = since;
  const res = await fetch(url, { headers });
  if (res.body) await res.body.cancel();   // only the header matters
  if (res.status === 304) return null;
  if (res.status === 401) { state.token = null; state.dirty = true; }
  if (!res.ok) throw new Error(`auctions ${env.WATCH_HOUSE}: HTTP ${res.status}`);
  const lm = res.headers.get("Last-Modified");
  return lm && lm !== since ? lm : null;
}

async function tick(env) {
  const state = (await env.STATE.get(STATE_KEY, "json")) ?? {};
  const now = Date.now();
  const hourStart = now - (now % 3_600_000);
  try {
    // Already started a run for this hour's refresh: nothing to ask until the next hour.
    const seenAt = state.lastModified ? Date.parse(state.lastModified) : 0;
    if (seenAt < hourStart) {
      const lm = await refreshedSince(env, state, state.lastModified);
      if (lm) {
        await kick(env, `refreshed ${lm}`);
        state.lastModified = lm;
        state.lastStarted = now;
        state.dirty = true;
      }
    }
  } catch (e) {
    console.log(`check failed: ${e.message}`);
  }
  if (!state.lastStarted || now - state.lastStarted > 75 * 60_000) {
    await kick(env, "no refresh seen for 75 minutes");
    state.lastStarted = now;
    state.dirty = true;
  }
  if (state.dirty) {
    delete state.dirty;
    await env.STATE.put(STATE_KEY, JSON.stringify(state));
  }
}

export default {
  async scheduled(event, env, ctx) {
    ctx.waitUntil(tick(env));
  },
};
