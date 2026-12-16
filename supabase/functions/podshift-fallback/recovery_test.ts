import { chicagoDate, fetchScoredRecovery } from "./recovery.ts";

const TODAY = "2026-01-15";
// 21:30 America/Chicago. CST is UTC-6, so this instant is the next UTC date.
const START_TODAY = "2026-01-16T03:30:00.000Z";
const START_YESTERDAY = "2026-01-15T03:30:00.000Z";
const START_OLDER = "2026-01-14T03:30:00.000Z";
const TOKEN = "synthetic-access-token";
const API = "https://api.prod.whoop.com/developer/v2";

function assertEquals(actual: unknown, expected: unknown) {
  const left = JSON.stringify(actual);
  const right = JSON.stringify(expected);
  if (left !== right) throw new Error(`expected ${right} got ${left}`);
}

function cycle(id: number, start: string) {
  return { id, start, score_state: "SCORED" };
}

function recovery(score: number, state = "SCORED", calibrating = false) {
  return {
    score_state: state,
    score: {
      user_calibrating: calibrating,
      recovery_score: score,
      hrv_rmssd_milli: 31.5,
      resting_heart_rate: 48,
    },
  };
}

function pending() {
  return { score_state: "PENDING_SCORE", score: { user_calibrating: false } };
}

function jsonResponse(status: number, body: unknown) {
  return new Response(JSON.stringify(body), {
    status,
    headers: { "content-type": "application/json" },
  });
}

async function run(
  records: unknown[],
  recoveries: Record<string, { status: number; body?: unknown }>,
) {
  const calls: string[] = [];
  const logs: string[] = [];
  const original = console.log;
  console.log = (...args: unknown[]) => {
    logs.push(args.map((value) => String(value)).join(" "));
  };
  const fetchImpl: typeof fetch = (input, init) => {
    const headers = new Headers(init?.headers);
    if (headers.get("Authorization") !== `Bearer ${TOKEN}`) {
      return Promise.reject(new Error("whoop request missing session authorization"));
    }
    const url = String(input);
    calls.push(url);
    if (url === `${API}/cycle?limit=3`) return Promise.resolve(jsonResponse(200, { records }));
    const match = url.match(/\/cycle\/([^/]+)\/recovery$/);
    if (!match) return Promise.resolve(jsonResponse(599, {}));
    const key = decodeURIComponent(match[1]);
    const found = Object.entries(recoveries).find(([id]) => id === key)?.[1];
    if (!found) return Promise.resolve(jsonResponse(599, {}));
    if (found.status === 404) return Promise.resolve(new Response("", { status: 404 }));
    return Promise.resolve(jsonResponse(found.status, found.body ?? {}));
  };
  try {
    const result = await fetchScoredRecovery(TOKEN, TODAY, fetchImpl);
    return { result, calls, logs };
  } catch (error) {
    const failure = error instanceof Error ? error : new Error("recovery lookup failed");
    throw failure;
  } finally {
    console.log = original;
  }
}

function assertLoggedCycle(logs: string[], cycleId: number | null) {
  assertEquals(logs, [JSON.stringify({ whoop_cycle_id: cycleId })]);
  const text = logs.join("\n");
  if (text.includes(TOKEN) || text.includes("recovery_score") || text.includes("hrv")) {
    throw new Error("recovery log included a token or health payload");
  }
}

function recoveryIds(calls: string[]) {
  return calls
    .filter((url) => url.includes("/recovery"))
    .map((url) => decodeURIComponent(url.split("/cycle/")[1].split("/recovery")[0]));
}

Deno.test("chicago calendar date uses America/Chicago", () => {
  assertEquals(chicagoDate(new Date("2026-01-16T03:30:00.000Z")), "2026-01-15");
  assertEquals(chicagoDate(new Date("2026-01-15T05:59:00.000Z")), "2026-01-14");
  assertEquals(chicagoDate(new Date("2026-01-15T06:05:00.000Z")), "2026-01-15");
  // 21:30 CDT (UTC-5) on 2026-07-14.
  assertEquals(chicagoDate(new Date("2026-07-15T02:30:00.000Z")), "2026-07-14");
});

Deno.test("newest cycle scored uses that cycle", async () => {
  for (const score of [72, 0, 100]) {
    const { result, calls, logs } = await run(
      [cycle(30, START_TODAY), cycle(29, START_YESTERDAY)],
      { "30": { status: 200, body: recovery(score) }, "29": { status: 200, body: recovery(40) } },
    );
    assertEquals(result, { cycleId: 30, score });
    assertEquals(calls[0], `${API}/cycle?limit=3`);
    assertEquals(recoveryIds(calls), ["30"]);
    assertLoggedCycle(logs, 30);
  }
});

Deno.test("newest unscored started today uses previous scored", async () => {
  const { result, calls, logs } = await run(
    [cycle(30, START_TODAY), cycle(29, START_YESTERDAY), cycle(28, START_OLDER)],
    {
      "30": { status: 200, body: pending() },
      "29": { status: 200, body: recovery(64) },
      "28": { status: 200, body: recovery(99) },
    },
  );
  assertEquals(result, { cycleId: 29, score: 64 });
  assertEquals(recoveryIds(calls), ["30", "29"]);
  assertLoggedCycle(logs, 29);
});

Deno.test("newest unscored started yesterday returns null", async () => {
  const { result, calls, logs } = await run(
    [cycle(30, START_YESTERDAY), cycle(29, START_OLDER)],
    {
      "30": { status: 200, body: pending() },
      "29": { status: 200, body: recovery(64) },
    },
  );
  assertEquals(result, null);
  assertEquals(recoveryIds(calls), ["30"]);
  assertLoggedCycle(logs, null);
});

Deno.test("newest unscored and previous unscored or calibrating returns null", async () => {
  const previous = {
    pending: { status: 200, body: pending() },
    calibrating: { status: 200, body: recovery(88, "SCORED", true) },
  };
  for (const found of Object.values(previous)) {
    const { result, calls, logs } = await run(
      [cycle(30, START_TODAY), cycle(29, START_YESTERDAY), cycle(28, START_OLDER)],
      {
        "30": { status: 200, body: pending() },
        "29": found,
        "28": { status: 200, body: recovery(99) },
      },
    );
    assertEquals(result, null);
    assertEquals(recoveryIds(calls), ["30", "29"]);
    assertLoggedCycle(logs, null);
  }
});

Deno.test("recovery 404 without a scored fallback returns null", async () => {
  const only = await run([cycle(30, START_TODAY)], { "30": { status: 404 } });
  assertEquals(only.result, null);
  assertEquals(recoveryIds(only.calls), ["30"]);
  assertLoggedCycle(only.logs, null);

  const yesterday = await run(
    [cycle(30, START_YESTERDAY), cycle(29, START_OLDER)],
    { "30": { status: 404 }, "29": { status: 200, body: recovery(64) } },
  );
  assertEquals(yesterday.result, null);
  assertEquals(recoveryIds(yesterday.calls), ["30"]);
  assertLoggedCycle(yesterday.logs, null);
});

Deno.test("recovery 404 started today uses previous scored", async () => {
  const { result, calls, logs } = await run(
    [cycle(30, START_TODAY), cycle(29, START_YESTERDAY)],
    { "30": { status: 404 }, "29": { status: 200, body: recovery(64) } },
  );
  assertEquals(result, { cycleId: 29, score: 64 });
  assertEquals(recoveryIds(calls), ["30", "29"]);
  assertLoggedCycle(logs, 29);
});

Deno.test("newest out of range or calibrating started today uses previous", async () => {
  const newest = [
    recovery(101),
    recovery(-1),
    recovery(90, "SCORED", true),
  ];
  for (const body of newest) {
    const { result, calls } = await run(
      [cycle(30, START_TODAY), cycle(29, START_YESTERDAY)],
      { "30": { status: 200, body }, "29": { status: 200, body: recovery(64) } },
    );
    assertEquals(result, { cycleId: 29, score: 64 });
    assertEquals(recoveryIds(calls), ["30", "29"]);
  }
});

Deno.test("recovery server error is not treated as unscored", async () => {
  let thrown: Error | null = null;
  try {
    await run(
      [cycle(30, START_TODAY), cycle(29, START_YESTERDAY)],
      { "30": { status: 500, body: { message: "unavailable" } }, "29": { status: 200, body: recovery(64) } },
    );
  } catch (error) {
    thrown = error instanceof Error ? error : new Error("unknown");
  }
  if (!thrown) throw new Error("expected recovery HTTP 500 to throw");
  if (!thrown.message.includes("500")) throw new Error(`expected status 500 in ${thrown.message}`);
  if (thrown.message.includes(TOKEN)) throw new Error("error included the access token");
});

Deno.test("nightly function uses the scored-cycle fallback", async () => {
  const source = await Deno.readTextFile(new URL("./index.ts", import.meta.url));
  if (source.includes("/cycle?limit=1")) throw new Error("still reads only the newest cycle");
  if (!source.includes("fetchScoredRecovery")) {
    throw new Error("recoveryScore does not use fetchScoredRecovery");
  }
});
