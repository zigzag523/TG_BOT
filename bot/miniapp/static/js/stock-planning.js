export function manualStockPlan(available, rate, lead, safety) {
  if (![available, rate, lead, safety].every(Number.isFinite)
      || !Number.isInteger(available) || available < 0
      || rate < 0.01 || rate > 1000000 || lead < 1 || lead > 365 || !Number.isInteger(lead)
      || safety < 0 || safety > 1000000 || !Number.isInteger(safety)) return null;
  return { days: available / rate, replenish: Math.max(0, Math.ceil(rate * lead + safety - available)) };
}

