// Starts the hourly market sync workflow on GitHub, once per cron trigger.
// GitHub disables scheduled workflows in a public repo after 60 days without
// commits, so it re-enables the workflow first (a no-op when it is enabled).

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

async function kick(env) {
  const wf = `/actions/workflows/${env.WORKFLOW}`;
  const enabled = await github(env, "PUT", `${wf}/enable`);
  const started = await github(env, "POST", `${wf}/dispatches`, { ref: env.REF });
  const line = `enable ${enabled.status}${enabled.text ? " " + enabled.text : ""}; ` +
               `dispatch ${started.status}${started.text ? " " + started.text : ""}`;
  console.log(line);
  if (started.status !== 204) throw new Error(`workflow not started: ${line}`);
  return line;
}

export default {
  async scheduled(event, env, ctx) {
    ctx.waitUntil(kick(env));
  },
};
