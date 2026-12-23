/**
 * UMM Vault CRM — Portfolio & Cost-Basis Engine (Drop-in)
 * Handles:
 *  - Scheme name normalization + '(Formerly known as ...)' stripping
 *  - Regular + Growth NAV matching (excludes Direct / IDCW) + last-known NAV fallback
 *  - Orphan SWITCH_IN / STP_IN (missing external_ref) exclusion from cost-basis inflation
 *  - Exited / zero-unit holdings separation
 */

export function normalizeSchemeName(raw = '') {
  return String(raw)
    .replace(/\(Formerly known as[^)]*\)?/gi, '')
    .replace(/^['"]+|['"]+$/g, '')
    .replace(/\s*-\s*/g, ' - ')
    .replace(/\s+/g, ' ')
    .trim()
    .toLowerCase();
}

export function isRegularGrowthScheme(name = '') {
  const s = normalizeSchemeName(name);
  if (s.includes('direct')) return false;
  if (s.includes('idcw') || s.includes('dividend')) return false;
  return true;
}

export function resolveNav(schemeName, navMap = {}, fallbackNav = 0) {
  const norm = normalizeSchemeName(schemeName);
  const direct = navMap[norm];
  const parsed = Number(direct);

  if (Number.isFinite(parsed) && parsed > 0) {
    return { nav: parsed, isFallback: false };
  }
  if (Number.isFinite(Number(fallbackNav)) && Number(fallbackNav) > 0) {
    return { nav: Number(fallbackNav), isFallback: true };
  }
  return { nav: 0, isFallback: true };
}

function isOrphanSwitchIn(order) {
  const t = String(order.type || '').toUpperCase();
  const hasRef = Boolean(order.external_ref && String(order.external_ref).trim());
  return (t === 'SWITCH_IN' || t === 'STP_IN') && !hasRef;
}

export function computeClientPortfolio(orders = [], navMap = {}) {
  const byScheme = new Map();
  let realizedGain = 0;
  let grossInflow = 0;

  const sorted = [...orders].sort(
    (a, b) => new Date(a.order_date) - new Date(b.order_date) || (a.id || 0) - (b.id || 0)
  );

  for (const o of sorted) {
    if (!isRegularGrowthScheme(o.scheme)) continue;

    const key = normalizeSchemeName(o.scheme);
    if (!byScheme.has(key)) {
      byScheme.set(key, {
        scheme: String(o.scheme || '').replace(/^['"]+|['"]+$/g, '').trim(),
        normalizedKey: key,
        lots: [], // FIFO lots: { units, costPerUnit }
        lastNav: 0,
        lastExitDate: null,
        investedExited: 0,
        redeemedExited: 0,
        realizedPnl: 0,
      });
    }

    const bucket = byScheme.get(key);
    const type = String(o.type || '').toUpperCase();
    const amount = Number(o.amount) || 0;
    const units = Number(o.units) || 0;

    if (units > 0 && amount > 0) {
      bucket.lastNav = amount / units;
    }

    if (type === 'SIP' || type === 'PURCHASE' || type === 'STP_IN' || type === 'SWITCH_IN') {
      if (isOrphanSwitchIn(o)) {
        continue; // Prevent unlinked switch-in rows from inflating cost basis
      }
      if (units > 0) {
        const effectiveAmount = Math.max(0, amount);
        grossInflow += effectiveAmount;
        bucket.lots.push({
          units,
          costPerUnit: effectiveAmount > 0 ? effectiveAmount / units : bucket.lastNav,
        });
      }
    } else if (type === 'REDEMPTION' || type === 'SWITCH_OUT' || type === 'STP_OUT' || type === 'SWP') {
      let remainingToSell = Math.abs(units);
      let lotCostUsed = 0;

      while (remainingToSell > 1e-6 && bucket.lots.length > 0) {
        const lot = bucket.lots[0];
        const take = Math.min(lot.units, remainingToSell);
        lotCostUsed += take * lot.costPerUnit;
        lot.units -= take;
        remainingToSell -= take;
        if (lot.units <= 1e-6) bucket.lots.shift();
      }

      const proceeds = Math.max(0, amount);
      const pnl = proceeds - lotCostUsed;
      bucket.investedExited += lotCostUsed;
      bucket.redeemedExited += proceeds;
      bucket.realizedPnl += pnl;
      realizedGain += pnl;
      bucket.lastExitDate = o.order_date;
    } else if (type === 'REDEMPTION_REVERS') {
      const revUnits = Math.abs(units);
      const revAmount = Math.abs(amount);
      if (revUnits > 0) {
        bucket.lots.push({
          units: revUnits,
          costPerUnit: revAmount > 0 ? revAmount / revUnits : bucket.lastNav,
        });
      }
    }
  }

  const activeHoldings = [];
  const exitedSchemes = [];

  let activeInvested = 0;
  let currentValue = 0;

  for (const bucket of byScheme.values()) {
    const netUnits = bucket.lots.reduce((sum, l) => sum + l.units, 0);
    const costBasis = bucket.lots.reduce((sum, l) => sum + l.units * l.costPerUnit, 0);

    if (netUnits > 0.001) {
      const { nav, isFallback } = resolveNav(bucket.scheme, navMap, bucket.lastNav);
      const curVal = netUnits * nav;
      activeInvested += costBasis;
      currentValue += curVal;

      activeHoldings.push({
        scheme: bucket.scheme,
        units: Number(netUnits.toFixed(3)),
        nav: Number(nav.toFixed(2)),
        navFallback: isFallback,
        invested: Math.round(costBasis),
        current: Math.round(curVal),
        pnl: Math.round(curVal - costBasis),
      });
    } else if (bucket.investedExited > 0 || bucket.redeemedExited > 0) {
      exitedSchemes.push({
        scheme: bucket.scheme,
        exitDate: bucket.lastExitDate,
        invested: Math.round(bucket.investedExited),
        redeemed: Math.round(bucket.redeemedExited),
        pnl: Math.round(bucket.realizedPnl),
      });
    }
  }

  const unrealizedGain = currentValue - activeInvested;

  return {
    invested: Math.round(activeInvested),
    current: Math.round(currentValue),
    unrealized: Math.round(unrealizedGain),
    realized: Math.round(realizedGain),
    grossInflow: Math.round(grossInflow),
    activeHoldings,
    exitedSchemes,
  };
}

