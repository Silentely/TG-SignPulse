const RECOVERY_CODE_RE = /^[ABCDEFGHJKLMNPQRSTUVWXYZ23456789]{8}$/

export function isValidSecondFactor(value: string): boolean {
  const raw = value.trim()
  return /^\d{6}$/.test(raw.replace(/\s+/g, '')) ||
    RECOVERY_CODE_RE.test(raw.replace(/[\s-]+/g, '').toUpperCase())
}
