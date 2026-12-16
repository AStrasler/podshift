// WHOOP cycles are sleep-to-sleep, newest first. Tonight's sleep has no
// recovery yet. Once that cycle's start falls on today in America/Chicago,
// use the previous cycle if its recovery is already scored.

const API = "https://api.prod.whoop.com/developer/v2";

type CycleRecord = { id?: string | number; start?: string };
type RecoveryBody = {
  score_state?: string;
  score?: { user_calibrating?: boolean; recovery_score?: unknown };
};

export function chicagoDate(now = new Date()): string {
  const parts = new Intl.DateTimeFormat("en-US", {
    timeZone: "America/Chicago",
    year: "numeric",
    month: "2-digit",
    day: "2-digit",
  }).formatToParts(now);
  const part = (type: string) => {
    const found = parts.find((value) => value.type === type);
    return found ? found.value : "";
  };
  return part("year") + "-" + part("month") + "-" + part("day");
}

export function usableRecoveryScore(recovery: RecoveryBody | null | undefined): number | null {
  if (!recovery || recovery.score_state !== "SCORED") return null;
  if (recovery.score?.user_calibrating) return null;
  const score = recovery.score?.recovery_score;
  if (typeof score !== "number" || !Number.isFinite(score) || score < 0 || score > 100) return null;
  return score;
}

function cycleStartedOn(start: string | undefined, today: string): boolean {
  if (!start) return false;
  const parsed = new Date(start);
  if (Number.isNaN(parsed.getTime())) return false;
  return chicagoDate(parsed) === today;
}

function logCycle(cycleId: string | number | null) {
  console.log(JSON.stringify({ whoop_cycle_id: cycleId }));
}

function readCycleId(record: CycleRecord): string | number | null {
  const id = record.id;
  if (typeof id === "string" || typeof id === "number") return id;
  return null;
}

async function readRecovery(
  fetchImpl: typeof fetch,
  headers: { Authorization: string },
  cycleId: string | number,
): Promise<RecoveryBody | null> {
  const response = await fetchImpl(
    API + "/cycle/" + encodeURIComponent(String(cycleId)) + "/recovery",
    { headers, signal: AbortSignal.timeout(30000) },
  );
  if (response.status === 404) return null;
  if (!response.ok) throw new Error("whoop_recovery_http_" + response.status);
  return await response.json();
}

export async function fetchScoredRecovery(
  accessToken: string,
  today: string,
  fetchImpl: typeof fetch = fetch,
): Promise<{ cycleId: string | number; score: number } | null> {
  const headers = { Authorization: "Bearer " + accessToken };
  const response = await fetchImpl(API + "/cycle?limit=3", {
    headers,
    signal: AbortSignal.timeout(30000),
  });
  if (!response.ok) throw new Error("whoop_cycle_http_" + response.status);
  const cycles = await response.json();
  const records: CycleRecord[] = Array.isArray(cycles?.records) ? cycles.records : [];
  if (records.length === 0) {
    logCycle(null);
    return null;
  }
  const newest = records[0];
  const newestId = readCycleId(newest);
  if (newestId === null) {
    logCycle(null);
    return null;
  }
  const newestScore = usableRecoveryScore(await readRecovery(fetchImpl, headers, newestId));
  if (newestScore !== null) {
    logCycle(newestId);
    return { cycleId: newestId, score: newestScore };
  }
  if (!cycleStartedOn(newest.start, today) || records.length < 2) {
    logCycle(null);
    return null;
  }
  const previousId = readCycleId(records[1]);
  if (previousId === null) {
    logCycle(null);
    return null;
  }
  const previousScore = usableRecoveryScore(await readRecovery(fetchImpl, headers, previousId));
  if (previousScore === null) {
    logCycle(null);
    return null;
  }
  logCycle(previousId);
  return { cycleId: previousId, score: previousScore };
}
