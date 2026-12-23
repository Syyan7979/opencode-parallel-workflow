// Narrow recognition of quota failures: do not interpret 429, generic
// "quota", context limits, authentication errors, or transport failures as
// exhausted credit. Provider response text must not be logged here.
export function isCreditExhaustion(error) {
  if (!error) return false
  if (error.type === "provider.go-limit") return true
  if (error.type !== "provider.quota") return false
  const message = typeof error.message === "string" ? error.message : ""
  const explicit = /\b(?:insufficient[_ -]?(?:credits?|balance|quota)|(?:credits?|balance|billing quota)[ -]+(?:exhausted|depleted|exceeded))\b/i
  return explicit.test(message)
}

// Only another configured and eligible candidate is a valid fallback. Never
// silently use the failed model again, or route an exhausted account to an
// unrelated model on the same provider.
export function nextCandidate(preferences, models, failed) {
  if (!Array.isArray(preferences) || !Array.isArray(models) || !failed) return null
  const failedIndex = preferences.findIndex(p => p.providerID === failed.providerID && p.modelID === failed.id)
  if (failedIndex < 0) return null
  for (const preference of preferences.slice(failedIndex + 1)) {
    if (preference.providerID === failed.providerID) continue
    const entry = models.find(m => m.providerID === preference.providerID && m.id === preference.modelID)
    if (!entry || entry.enabled === false) continue
    const variants = Array.isArray(entry.variants) ? entry.variants.map(v => typeof v === "string" ? v : v?.id) : []
    if (preference.variant && !variants.includes(preference.variant)) continue
    return { providerID: preference.providerID, id: preference.modelID, ...(preference.variant ? { variant: preference.variant } : {}) }
  }
  return null
}
