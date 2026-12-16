// Hub ULID maker (run ids are ULIDs made by the hub). Same layout as the legacy file store ULID maker:
// 48 bits of epoch ms, then 80 random bits, 26 Crockford base32 characters.
import { nowMs } from "./clock";

const B32 = "0123456789ABCDEFGHJKMNPQRSTVWXYZ";

export function ulid(): string {
  let r = 0n;
  for (const b of crypto.getRandomValues(new Uint8Array(10))) r = (r << 8n) | BigInt(b);
  const v = (BigInt(nowMs()) << 80n) | r;
  let out = "";
  for (let i = 25; i >= 0; i--) out += B32[Number((v >> BigInt(5 * i)) & 31n)];
  return out;
}
