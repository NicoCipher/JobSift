// Per-instance backstop for the single owner. Vercel Firewall covers all instances.
export function createLoginLimit() {
  let resetAt = 0;
  let attempts = 0;
  return (now = Date.now()) => {
    if (now >= resetAt) {
      resetAt = now + 60_000;
      attempts = 0;
    }
    return ++attempts > 10 ? Math.ceil((resetAt - now) / 1000) : 0;
  };
}
