const RECOVERY_CODE_RE = /^[ABCDEFGHJKLMNPQRSTUVWXYZ23456789]{8}$/

export function normalizeSecondFactor(value: string): string | undefined {
  const raw = value.trim()
  const digits = raw.replace(/\s+/g, '')
  if (/^\d{6}$/.test(digits)) return digits
  if (RECOVERY_CODE_RE.test(raw.replace(/[\s-]+/g, '').toUpperCase())) return raw
}
