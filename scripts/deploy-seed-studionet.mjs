// Deploy GitHub Issue Bounty Escrow to GenLayer Studionet and seed one demo bounty.
//
//   npm install
//   DRY_RUN=1 node scripts/deploy-seed-studionet.mjs                 # print the plan, touch nothing
//   node scripts/deploy-seed-studionet.mjs                           # deploy + seed a demo switch
//   CHECK=1 node scripts/deploy-seed-studionet.mjs                  # also run check(<bounty id>) once
//   CONTRACT=0x... node scripts/deploy-seed-studionet.mjs           # use an existing deployment
//
// Demo bounty: HUNTER (default: the deployer), ISSUE_URL (a public GitHub issue you pick;
// there is no safe default, so set it), DEADLINE_DAYS=30, ESCROW_GEN=0.000001.
// The escrow is deliberately dust: the throwaway signer is funded by Studionet's
// sim_fundAccount faucet call only. For a real escrow, run with PRIVATE_KEY set to an
// account that holds test GEN (e.g. your GenLayer Studio wallet) and a larger ESCROW_GEN.
//
// Constructor: none (limits are constants in the contract).
// Signer: PRIVATE_KEY if set, otherwise a throwaway key in the git-ignored artifacts/keys.json,
// funded with Studionet's sim_fundAccount faucet call. State goes to deployments/studionet.json.

import fs from "node:fs";

const DRY = !!process.env.DRY_RUN;
const DO_CHECK = process.env.CHECK === "1";
const HUNTER = (process.env.HUNTER || "").trim();
const ISSUE_URL = (process.env.ISSUE_URL || "").trim();
const DEADLINE_DAYS = Number(process.env.DEADLINE_DAYS || 30);
const ESCROW_GEN = process.env.ESCROW_GEN || "0.000001";
const KEYS = new URL("../artifacts/keys.json", import.meta.url);
const OUT = new URL("../deployments/studionet.json", import.meta.url);
const CODE = new URL("../contracts/github_issue_bounty_escrow.py", import.meta.url);

const escrowWei = (gen) => {
  const [whole = "0", frac = ""] = String(gen).split(".");
  return BigInt(whole + frac.padEnd(18, "0").slice(0, 18));
};

if (DRY) {
  console.log("DRY RUN: no network calls, no transactions, no signing.\n");
  console.log(`1. deploy contracts/github_issue_bounty_escrow.py (${fs.statSync(CODE).size} bytes)`);
  console.log("   constructor args: none");
  console.log(`2. create_bounty(hunter=${HUNTER || "<deployer>"}, issue_url=${ISSUE_URL || "<set ISSUE_URL>"}, deadline_days=${DEADLINE_DAYS}) with value ${ESCROW_GEN} GEN`);
  console.log("3. after the issue closes as completed (or with CHECK=1): check(<bounty id>), then release(<bounty id>) pays the hunter");
  process.exit(0);
}

const { createClient, createAccount, generatePrivateKey } = await import("genlayer-js");
const { studionet } = await import("genlayer-js/chains");
const client = createClient({ chain: studionet });
const json = (v) => JSON.parse(JSON.stringify(v, (_, x) => (typeof x === "bigint" ? x.toString() : x instanceof Map ? Object.fromEntries(x) : x)));
const sleep = (ms) => new Promise((r) => setTimeout(r, ms));
const state = fs.existsSync(OUT) ? JSON.parse(fs.readFileSync(OUT, "utf8")) : { transactions: [] };

function save(extra = {}) {
  fs.mkdirSync(new URL("../deployments/", import.meta.url), { recursive: true });
  Object.assign(state, extra, { network: "studionet", rpc: "https://studio.genlayer.com/api", updated_at: new Date().toISOString() });
  fs.writeFileSync(OUT, JSON.stringify(json(state), null, 2) + "\n");
}

async function retry(fn, tries = 6) {
  for (let i = 1; ; i++) {
    try { return await fn(); } catch (e) { if (i >= tries) throw e; await sleep(3000 * i); }
  }
}

async function waitFinal(hash) {
  for (;;) {
    const tx = await retry(() => client.getTransaction({ hash }));
    const name = tx?.statusName ?? tx?.status_name ?? tx?.status;
    if (["FINALIZED", "CANCELED", "UNDETERMINED", "LEADER_TIMEOUT", "VALIDATORS_TIMEOUT"].includes(name)) return json(tx);
    await sleep(5000);
  }
}

function leaderReturn(tx) {
  const leader = tx.consensus_data?.leader_receipt?.[0] ?? tx.consensus_data?.leader_receipt ?? {};
  return leader.result?.payload?.readable ?? leader.result?.payload ?? null;
}

async function send(label, fn) {
  process.stdout.write(`- ${label} ... `);
  const hash = await retry(fn);
  state.transactions.push({ label, hash, submitted_at: new Date().toISOString() });
  save();
  const tx = await waitFinal(hash);
  const rec = state.transactions[state.transactions.length - 1];
  Object.assign(rec, { status: tx.statusName ?? tx.status_name ?? tx.status, returnValue: leaderReturn(tx) });
  save();
  console.log(`${rec.status} ${JSON.stringify(rec.returnValue ?? "").slice(0, 400)}`);
  return { tx, rec };
}

async function main() {
  let key = process.env.PRIVATE_KEY;
  if (!key) {
    if (!fs.existsSync(KEYS)) {
      fs.mkdirSync(new URL("../artifacts/", import.meta.url), { recursive: true });
      fs.writeFileSync(KEYS, JSON.stringify({ deployer: generatePrivateKey() }, null, 2));
    }
    key = JSON.parse(fs.readFileSync(KEYS, "utf8")).deployer;
  }
  const account = createAccount(key);
  if (!state.account) {
    if (!process.env.PRIVATE_KEY) await retry(() => client.request({ method: "sim_fundAccount", params: [account.address, 10_000_000_000_000] }));
    save({ account: account.address });
  }
  if (process.env.CONTRACT) save({ contract: process.env.CONTRACT });
  if (!state.contract) {
    const code = fs.readFileSync(CODE, "utf8");
    const { tx } = await send("deploy", () => client.deployContract({ account, code, args: [] }));
    const address = tx.data?.contract_address ?? tx.recipient ?? tx.to_address ?? tx.txDataDecoded?.contractAddress;
    if (!address) throw new Error("no contract address in the deploy receipt");
    save({ contract: address, constructor_args: [] });
    console.log(`  contract: ${address}`);
  }
  const C = state.contract;
  const hunter = HUNTER || account.address;
  if (!ISSUE_URL) throw new Error("set ISSUE_URL to a public GitHub issue URL");
  const write = (functionName, args, value = 0n) => () => client.writeContract({ account, address: C, functionName, args, value });
  const read = (functionName, args) => retry(() => client.readContract({ address: C, functionName, args }));

  if (!state.bounty) {
    const { rec } = await send(
      `create_bounty(hunter=${hunter}, ${ISSUE_URL}, ${DEADLINE_DAYS} days, ${ESCROW_GEN} GEN)`,
      write("create_bounty", [hunter, ISSUE_URL, DEADLINE_DAYS], escrowWei(ESCROW_GEN)),
    );
    const bid = Number(rec.returnValue);
    if (!bid) throw new Error("no bounty id in the create_bounty return value");
    save({ bounty: { id: bid, sponsor: account.address, hunter, issue_url: ISSUE_URL, deadline_days: DEADLINE_DAYS, escrow_gen: ESCROW_GEN } });
    console.log(`\nDemo bounty #${bid} created against ${ISSUE_URL}.`);
    console.log(`  check(${bid}) after the issue closes as completed, then release(${bid}) pays the hunter.`);
  }
  if (DO_CHECK) {
    await send(`check(${state.bounty.id})`, write("check", [state.bounty.id]));
    save({ final_state: { bounty: json(await read("get_bounty", [state.bounty.id])), stats: json(await read("get_stats", [])) } });
    console.log(JSON.stringify(state.final_state, null, 2));
  }
}

main().catch((e) => { save(); console.error(e); process.exit(1); });
