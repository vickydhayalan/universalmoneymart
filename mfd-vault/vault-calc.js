(function (global) {
  "use strict";

  const EPS = 0.005;
  const INFLOW_TYPES = new Set(["PURCHASE", "SWITCH_IN", "STP_IN"]);
  const OUTFLOW_TYPES = new Set(["REDEMPTION", "SWITCH_OUT", "STP_OUT", "SWP_OUT"]);

  function clampUnits(u) {
    const n = Number(u);
    if (!Number.isFinite(n) || Math.abs(n) <= EPS) return 0;
    return n;
  }

  function normalizeSchemeKey(name) {
    return String(name || "")
      .toLowerCase()
      .replace(/\(formerly known as[^)]*\)/g, " ")
      .replace(/[^a-z0-9]+/g, " ")
      .replace(/\s+/g, " ")
      .trim();
  }

  function schemeKey(order) {
    if (order && order.isin) return `ISIN:${String(order.isin).trim().toUpperCase()}`;
    if (order && order.scheme_code) return `CODE:${String(order.scheme_code).trim()}`;
    return `NAME:${normalizeSchemeKey(order && order.scheme)}`;
  }

  function resolveNav(order, navIndex) {
    const index = navIndex || {};
    const byIsin = index.byIsin || {};
    const byCode = index.byCode || {};
    const byName = index.byName || {};

    const isin = order && order.isin ? String(order.isin).trim().toUpperCase() : "";
    if (isin && byIsin[isin]) {
      return { ...byIsin[isin], matchedBy: "isin", isFallback: false };
    }

    const code = order && order.scheme_code ? String(order.scheme_code).trim() : "";
    if (code && byCode[code]) {
      return { ...byCode[code], matchedBy: "scheme_code", isFallback: true };
    }

    const norm = normalizeSchemeKey(order && order.scheme);
    if (norm && byName[norm]) {
      return { ...byName[norm], matchedBy: "name", isFallback: true };
    }

    return { nav: null, nav_date: null, matchedBy: "none", isFallback: true };
  }

  function calculateClientPortfolio(client, orders, navIndex) {
    const clientId = client && client.id ? String(client.id) : "";
    const clientPan = client && client.pan ? String(client.pan).trim().toUpperCase() : "";

    const scopedOrders = (Array.isArray(orders) ? orders : [])
      .filter((o) => {
        if (!o) return false;
        const oClient = o.client_id ? String(o.client_id) : "";
        const oPan = o.pan ? String(o.pan).trim().toUpperCase() : "";
        if (clientId && oClient) return oClient === clientId;
        if (clientPan && oPan) return oPan === clientPan;
        return false;
      })
      .sort((a, b) => String(a.order_date || "").localeCompare(String(b.order_date || "")));

    const schemes = new Map();

    for (const o of scopedOrders) {
      const key = schemeKey(o);
      if (!schemes.has(key)) {
        schemes.set(key, {
          key,
          scheme: o.scheme || "Unknown Scheme",
          isin: o.isin || null,
          scheme_code: o.scheme_code || null,
          lots: [],
          investedTotal: 0,
          redeemedTotal: 0,
          realizedPnl: 0,
          hasRealizedData: false,
          missingBuyHistory: false,
          exitDate: null,
        });
      }

      const bucket = schemes.get(key);
      const type = String(o.type || "").toUpperCase();
      const units = Math.abs(Number(o.units) || 0);
      const amount = Math.abs(Number(o.amount) || 0);

      if (INFLOW_TYPES.has(type)) {
        if (units > EPS) {
          bucket.lots.push({
            units,
            cost: amount,
            nav: units > 0 ? amount / units : 0,
            date: o.order_date || null,
          });
        }
      } else if (OUTFLOW_TYPES.has(type)) {
        let remaining = units;
        let costDrained = 0;

        while (remaining > EPS && bucket.lots.length > 0) {
          const lot = bucket.lots[0];
          const take = Math.min(remaining, lot.units);
          const sliceCost = lot.units > 0 ? (lot.cost * take) / lot.units : 0;

          costDrained += sliceCost;
          lot.units = clampUnits(lot.units - take);
          lot.cost = Math.max(0, lot.cost - sliceCost);
          remaining = clampUnits(remaining - take);

          if (lot.units <= EPS) {
            bucket.lots.shift();
          }
        }

        if (remaining > EPS) {
          bucket.missingBuyHistory = true;
        }

        bucket.investedTotal += costDrained;
        bucket.redeemedTotal += amount;
        if (!bucket.missingBuyHistory) {
          bucket.realizedPnl += amount - costDrained;
          bucket.hasRealizedData = true;
        }
        if (!bucket.exitDate || String(o.order_date || "") > bucket.exitDate) {
          bucket.exitDate = o.order_date || bucket.exitDate;
        }
      }
    }

    const activeHoldings = [];
    const exitedSchemes = [];

    for (const bucket of schemes.values()) {
      const remainingLots = bucket.lots.filter((l) => clampUnits(l.units) > EPS);
      const netUnits = clampUnits(remainingLots.reduce((sum, l) => sum + l.units, 0));
      const investedActive = remainingLots.reduce((sum, l) => sum + (Number(l.cost) || 0), 0);

      if (netUnits > EPS) {
        const navMeta = resolveNav(bucket, navIndex);
        const navVal = typeof navMeta.nav === "number" ? navMeta.nav : null;
        const currentValue = navVal !== null ? netUnits * navVal : investedActive;
        const unrealizedPnl = navVal !== null ? currentValue - investedActive : 0;

        activeHoldings.push({
          scheme: bucket.scheme,
          isin: bucket.isin,
          scheme_code: bucket.scheme_code,
          units: Number(netUnits.toFixed(3)),
          nav: navVal,
          nav_date: navMeta.nav_date || null,
          isFallbackNav: navMeta.isFallback,
          invested: Math.round(investedActive),
          current: Math.round(currentValue),
          unrealized: Math.round(unrealizedPnl),
        });
      } else if (bucket.redeemedTotal > 0 || bucket.investedTotal > 0) {
        exitedSchemes.push({
          scheme: bucket.scheme,
          isin: bucket.isin,
          exitDate: bucket.exitDate,
          invested: Math.round(bucket.investedTotal),
          redeemed: Math.round(bucket.redeemedTotal),
          pnl: bucket.missingBuyHistory || !bucket.hasRealizedData ? null : Math.round(bucket.realizedPnl),
          missingBuyHistory: bucket.missingBuyHistory,
        });
      }
    }

    const invested = activeHoldings.reduce((s, h) => s + h.invested, 0);
    const current = activeHoldings.reduce((s, h) => s + h.current, 0);
    const unrealized = current - invested;
    const hasAnyRealized = exitedSchemes.some((e) => typeof e.pnl === "number");
    const realized = hasAnyRealized
      ? exitedSchemes.reduce((s, e) => s + (typeof e.pnl === "number" ? e.pnl : 0), 0)
      : 0;

    return {
      clientId,
      clientPan,
      invested,
      current,
      unrealized,
      realized,
      hasAnyRealized,
      activeHoldings,
      exitedSchemes,
      transactionHistory: scopedOrders.slice().reverse(),
    };
  }

  global.VaultCalc = {
    EPS,
    clampUnits,
    normalizeSchemeKey,
    parseRtaDateCompatible: function (val, rta) {
      if (!val) return null;
      const m = String(val).trim().match(/^(\d{1,2})[/-](\d{1,2})[/-](\d{2,4})/);
      if (!m) return null;
      let a = parseInt(m[1], 10);
      let b = parseInt(m[2], 10);
      let y = parseInt(m[3], 10);
      if (y < 100) y += 2000;
      let month = a;
      let day = b;
      if (a > 12 && b <= 12) {
        day = a;
        month = b;
      } else if (b > 12 && a <= 12) {
        month = a;
        day = b;
      } else if (String(rta || "").toUpperCase() === "KFIN") {
        day = a;
        month = b;
      }
      return `${String(y).padStart(4, "0")}-${String(month).padStart(2, "0")}-${String(day).padStart(2, "0")}`;
    },
    calculateClientPortfolio,
  };
})(typeof window !== "undefined" ? window : globalThis);
