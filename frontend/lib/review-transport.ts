import { decryptProvisioningPayload } from "./provisioning-crypto";

const maxLogBytes = 12 * 1024 * 1024;
const maxChunks = 1400;
const chunkLine = /^(?:\S+ )?JOBSIFT_SEALED_REVIEW=([a-f0-9-]{36}):([1-9][0-9]{0,3})\/([1-9][0-9]{0,3}):([A-Za-z0-9_.-]{1,8192})$/;

export function validReviewKey(raw: string): boolean {
  return /^[A-Za-z0-9_-]{43}$/.test(raw) &&
    Buffer.from(raw, "base64url").toString("base64url") === raw;
}

export async function readSealedReview(
  response: Response, requestId: string, key: string, kind: "batch" | "deferred" = "batch",
): Promise<unknown> {
  const reader = response.body?.getReader();
  if (!reader) throw new Error("Review evidence unavailable.");
  let log = "";
  let bytes = 0;
  const decoder = new TextDecoder();
  try {
    for (;;) {
      const next = await reader.read();
      if (next.done) break;
      bytes += next.value.byteLength;
      if (bytes > (kind === "deferred" ? 256 * 1024 : maxLogBytes)) throw new Error("Review evidence exceeds its transport limit.");
      log += decoder.decode(next.value, { stream: true });
    }
    log += decoder.decode();
  } finally {
    await reader.cancel().catch(() => {});
  }

  const chunks: string[] = [];
  let total = 0;
  for (const line of log.split("\n")) {
    const match = chunkLine.exec(line.trim());
    if (!match) continue;
    const [, id, sequenceRaw, totalRaw, chunk] = match;
    const sequence = Number(sequenceRaw);
    const declaredTotal = Number(totalRaw);
    if (id !== requestId || sequence !== chunks.length + 1 || sequence > declaredTotal ||
        declaredTotal > maxChunks || (total !== 0 && total !== declaredTotal)) {
      throw new Error("Review evidence does not belong to this request.");
    }
    total = declaredTotal;
    chunks.push(chunk);
  }
  if (!total || chunks.length !== total) throw new Error("Incomplete review evidence.");
  const context = kind === "deferred" ? "jobsift-client-deferred-review-v1:" : "jobsift-client-review-v1:";
  const plain = decryptProvisioningPayload(key, chunks.join(""), context + requestId);
  if (!plain) throw new Error("Review evidence could not be authenticated.");
  const evidence = JSON.parse(plain);
  if (evidence?.schema_version !== (kind === "deferred" ? "operator-deferred-review-v1" : "operator-review-v1")) throw new Error("Invalid review evidence.");
  return evidence;
}
