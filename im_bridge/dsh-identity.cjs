// Runs inside the selected DSH profile. No agent session or model request is created.
exports.inject = ["agentDefaultModel", "credentials", "deepseekAccount"];

async function signedInAccount(ctx, config) {
  try {
    const state = await ctx.deepseekAccount.getState();
    if (state.status !== "credential-stored") return "";
    const profile = await ctx.deepseekAccount.getProfile({
      version: process.env.DSH_CLIENT_VERSION || config.version || "unknown",
      locale: "zh-CN",
      timezoneOffsetSeconds: -new Date().getTimezoneOffset() * 60,
    });
    const value = profile?.status === "ready" ? profile.value : null;
    return value?.contact || value?.name || value?.id || "";
  } catch { return ""; }
}

async function identity(ctx, config) {
  const route = ctx.agentDefaultModel.currentSelection().provider;
  if (route === "deepseek-account") return {kind: "account", display: await signedInAccount(ctx, config)};
  if (route !== "deepseek-official" || !config.keyRef) return {kind: "unknown"};
  const optionalAccount = Promise.race([signedInAccount(ctx, config), new Promise(resolve => setTimeout(() => resolve(""), 2500))]);
  const [credential, account] = await Promise.all([ctx.credentials.resolve(config.keyRef), optionalAccount]);
  const key = credential?.value;
  if (typeof key !== "string" || !key) return {kind: "api_key", account};
  if (key.length <= 10) return {kind: "api_key", short: true, account};
  return {kind: "api_key", display: key.slice(0, 5) + "•••••" + key.slice(-5), account};
}

exports.apply = async (ctx, config) => {
  let result;
  try { result = await identity(ctx, config); }
  catch { result = {kind: "unknown"}; }
  process.stdout.write("CYBERSAM_IDENTITY " + JSON.stringify(result) + "\n", () => process.exit(0));
};
