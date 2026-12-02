"""Trade finder: search 1-for-1, 2-for-1, 1-for-2 and 2-for-2 trades for one team.

How a trade is scored for you
  For every category we estimate your chance to beat each other team in a typical
  week (the same normal model the matchup and trade pages use) and average it.
  Your score is the weighted sum of those chances, with your priorities as the
  weights (Need 2, Normal 1, Don't care 0). Win chances flatten out near 100%,
  so adding to a category you already win easily is worth little: that's what
  makes "more of what I already have" score poorly without any special rule.

How the other team is judged
  The same way, with their own weights: we assume a team punts any category it
  wins in under 20% of weeks (weight 0) and cares about the rest equally. The
  default "win-win" mode only keeps trades that raise BOTH teams' weekly
  category wins, so a lower-ranked player can be the right return if he fits
  your team better (and yours fits theirs).

Value guard (also applied to your side in win-win mode, so you don't give away far more than you get)
  Each player's ranking value (the selected system, no punts), squared
  so one star is worth more than two average players (managers won't
  hand over a star for two decent players of the same total value). The other team's
  net value = what they get - what they give, adjusted for the roster spot:
  the side that receives more players drops its lowest-valued player, the side
  that receives fewer picks up a free agent. We also report their category gain,
  so trades that help both teams stand out.

Everything is vectorised: a team's weekly line is the sum of its players'
per-game lines times games per player, so a trade just adds and subtracts rows.
"""
from __future__ import annotations

from itertools import combinations

import numpy as np
import pandas as pd
from scipy.stats import norm

from . import engine as E
from .league import IR_SLOT, SIGN, free_agent_ids, _pinfo

SHAPES = {"1-1": (1, 1), "2-1": (2, 1), "1-2": (1, 2), "2-2": (2, 2)}
# mode -> (min trade-value change for the other team, both teams must gain?)
FAIRNESS = {"winwin": (-0.20, True), "fair": (-0.10, False), "any": (None, False)}
MIN_GAIN = 0.05            # cats/week that counts as "helps"
PUNT_BELOW = 0.20          # a team that wins a category under 20% of weeks is treated as punting it
STAR_POWER = 2.0
WEEK_GAMES = 3.5


def _stat_cols(cats: list[str]) -> list[str]:
    cols = [c for c in cats if c not in ("fg", "ft")]
    return cols + ["fgm", "fga", "ftm", "fta"]


def _mu_var(tot: np.ndarray, g: float | np.ndarray, cats: list[str], cols: list[str]):
    """tot: (..., K) per-game sums -> weekly mean and variance per category (..., C)."""
    ix = {c: i for i, c in enumerate(cols)}
    g = np.asarray(g)[..., None] if np.ndim(g) else g
    wk = tot * g
    mus, vs = [], []
    for c in cats:
        if c in ("fg", "ft"):
            m, a = (ix["fgm"], ix["fga"]) if c == "fg" else (ix["ftm"], ix["fta"])
            att = np.maximum(wk[..., a], 1e-9)
            p = np.clip(wk[..., m] / att, 0, 1)
            mus.append(p)
            vs.append(np.maximum(E.DISPERSION[c] * p * (1 - p) / att, 1e-6))
        else:
            x = wk[..., ix[c]]
            mus.append(x)
            vs.append(np.maximum(E.DISPERSION[c] * x, 1e-6))
    return np.stack(mus, -1), np.stack(vs, -1)


def _cat_p(mu, var, omu, ovar, sign):
    """P(win each category) of team(s) mu vs opponent(s) omu, broadcast."""
    return norm.cdf(sign * (mu - omu) / np.sqrt(var + ovar + 1e-12))


def find_trades(league: dict, pool: pd.DataFrame, cats: list[str], team_id: int,
                weights: dict[str, float], fair_value: dict[str, float],
                untouchable=(), shop=(), targets=(), partner: int | None = None,
                shapes=("1-1", "2-1", "1-2", "2-2"), fairness: str = "winwin",
                limit: int = 40) -> dict:
    cols = _stat_cols(cats)
    sign = np.array([SIGN[c] for c in cats])
    w = np.array([float(weights.get(c, 1.0)) for c in cats])
    if w.sum() <= 0:
        raise ValueError("Give at least one category some weight.")
    pv = pool.drop_duplicates("id").set_index("id")
    X = pv.reindex(columns=cols).fillna(0.0)
    inj = pv["inj_status"] if "inj_status" in pv else pd.Series("ACTIVE", index=pv.index)
    val = pd.Series(fair_value).reindex(pv.index).fillna(0.0)          # ranking value
    tv = np.maximum(val, 0.0) ** STAR_POWER                              # trade value
    starters = league["starters"]

    teams = {t["id"]: t for t in league["teams"]}
    if team_id not in teams:
        raise ValueError("Unknown team.")
    active = {tid: [r["id"] for r in t["roster"] if r.get("slot") != IR_SLOT and r["id"] in X.index]
              for tid, t in teams.items()}
    gpp = {tid: WEEK_GAMES * min(1.0, starters / max(len(ids) * 0.5, 1e-9)) for tid, ids in active.items()}
    tot = {tid: X.loc[ids].to_numpy().sum(0) if ids else np.zeros(len(cols)) for tid, ids in active.items()}
    tids = list(teams)
    MU, VAR = {}, {}
    for tid in tids:
        MU[tid], VAR[tid] = _mu_var(tot[tid], gpp[tid], cats, cols)

    def score(mu, var, opp_ids, wts, extra=None):
        """Weighted expected categories won vs the listed opponents (+ an extra, changed one)."""
        omu = np.array([MU[o] for o in opp_ids]); ovar = np.array([VAR[o] for o in opp_ids])
        p = _cat_p(mu[..., None, :], var[..., None, :], omu, ovar, sign)       # (..., O, C)
        if extra is not None:
            emu, evar = extra
            pe = _cat_p(mu, var, emu, evar, sign)[..., None, :]
            p = np.concatenate([p, pe], -2)
        return (p * wts).sum(-1).mean(-1), p.mean(-2)

    others = [t for t in tids if t != team_id]
    base_me, base_me_cat = score(MU[team_id], VAR[team_id], others, w)
    ones = np.ones(len(cats))
    # each team's category win rates, and the categories they seem to punt
    team_cat = {}
    for tid in tids:
        _, team_cat[tid] = score(MU[tid], VAR[tid], [o for o in tids if o != tid], ones)
    tw = {tid: np.where(team_cat[tid] < PUNT_BELOW, 0.0, 1.0) for tid in tids}
    tw = {tid: (x if x.sum() else ones) for tid, x in tw.items()}

    # free agents each team would pick up for an open spot (best of the top few by value)
    fa_ids = free_agent_ids(teams.values(), pool)[:12]
    def best_fa(tid, wts):
        if not fa_ids:
            return None
        cand = np.array([tot[tid] + X.loc[f].to_numpy() for f in fa_ids])
        m, v = _mu_var(cand, gpp[tid], cats, cols)
        s, _ = score(m, v, [o for o in tids if o != tid], wts)
        return fa_ids[int(np.argmax(s))]
    my_fa = best_fa(team_id, w)

    ok = lambda pid: str(inj.get(pid, "ACTIVE")).upper() != "OUT"
    untouch, shop, targets = set(untouchable), set(shop), set(targets)
    give_pool = [p for p in active[team_id] if p not in untouch and ok(p)]
    by_val_me = sorted(active[team_id], key=lambda p: val[p])          # lowest first

    def sets(ids, k, must):
        out = [c for c in combinations(ids, k)]
        return [c for c in out if not must or must & set(c)]

    results = []
    lim, both = FAIRNESS.get(fairness, FAIRNESS["winwin"])
    partners = [partner] if partner else others
    for pt in partners:
        if pt not in teams or pt == team_id:
            continue
        their = [p for p in active[pt] if ok(p)]
        if targets and not (targets & set(their)):
            continue
        by_val_pt = sorted(active[pt], key=lambda p: val[p])
        pt_fa = best_fa(pt, tw[pt])
        if pt_fa == my_fa and len(fa_ids) > 1:
            pt_fa = next(f for f in fa_ids if f != my_fa)
        rest = [o for o in tids if o not in (team_id, pt)]
        for shape in shapes:
            if shape not in SHAPES:
                continue
            a, b = SHAPES[shape]
            G = sets(give_pool, a, shop)
            R = sets(their, b, targets)
            if not G or not R:
                continue
            Gv = np.array([X.loc[list(s)].to_numpy().sum(0) for s in G])       # (nG, K)
            Rv = np.array([X.loc[list(s)].to_numpy().sum(0) for s in R])       # (nR, K)
            gval = np.array([tv[list(s)].sum() for s in G])
            rval = np.array([tv[list(s)].sum() for s in R])
            me_adj = np.zeros((len(G), len(R), len(cols))); pt_adj = np.zeros_like(me_adj)
            me_vadj = np.zeros((len(G), len(R))); pt_vadj = np.zeros_like(me_vadj)
            my_drop = pt_drop = None
            if a > b:      # I have an open spot, they have one too many
                if my_fa:
                    me_adj += X.loc[my_fa].to_numpy(); me_vadj += tv[my_fa]
                pt_drop = [next(p for p in by_val_pt if p not in s) for s in R]
                pt_adj -= np.array([X.loc[d].to_numpy() for d in pt_drop])[None, :, :]
                pt_vadj -= np.array([tv[d] for d in pt_drop])[None, :]
            elif b > a:    # I have one too many, they have an open spot
                my_drop = [next(p for p in by_val_me if p not in s) for s in G]
                me_adj -= np.array([X.loc[d].to_numpy() for d in my_drop])[:, None, :]
                me_vadj -= np.array([tv[d] for d in my_drop])[:, None]
                if pt_fa:
                    pt_adj += X.loc[pt_fa].to_numpy(); pt_vadj += tv[pt_fa]
            me_tot = tot[team_id] - Gv[:, None, :] + Rv[None, :, :] + me_adj
            pt_tot = tot[pt] + Gv[:, None, :] - Rv[None, :, :] + pt_adj
            me_mu, me_var = _mu_var(me_tot, gpp[team_id], cats, cols)
            pt_mu, pt_var = _mu_var(pt_tot, gpp[pt], cats, cols)
            s_me, cat_me = score(me_mu, me_var, rest, w, (pt_mu, pt_var))
            s_pt, _ = score(pt_mu, pt_var, rest, tw[pt], (me_mu, me_var))
            base_pt, _ = score(MU[pt], VAR[pt], [o for o in tids if o != pt], tw[pt])
            my_net = rval[None, :] - gval[:, None] + me_vadj
            pt_net = gval[:, None] - rval[None, :] + pt_vadj
            gain = s_me - base_me
            keep = gain > (MIN_GAIN if both else 0.02)
            if both:       # both must gain, and neither side gives away much more value than it gets
                keep &= ((s_pt - base_pt) > MIN_GAIN) & (my_net >= lim)
            if lim is not None:
                keep &= pt_net >= lim
            for i, j in zip(*np.nonzero(keep)):
                results.append({
                    "partner": pt, "give": G[i], "get": R[j], "shape": shape,
                    "gain": float(gain[i, j]), "partner_gain": float(s_pt[i, j] - base_pt),
                    "my_net": float(my_net[i, j]), "partner_net": float(pt_net[i, j]),
                    "cat": cat_me[i, j], "my_fa": my_fa if a > b else None,
                    "my_drop": my_drop[i] if my_drop else None,
                    "pt_fa": pt_fa if b > a else None, "pt_drop": pt_drop[j] if pt_drop else None,
                })

    # best for me first; keep the list varied (no player in more than a few trades)
    if both:       # win-win: what the trade adds for the two teams together
        results.sort(key=lambda r: -(r["gain"] + 0.5 * r["partner_gain"]))
    else:
        results.sort(key=lambda r: -(r["gain"] + 0.25 * max(0.0, r["partner_gain"])))
    seen_get, seen_give, out = {}, {}, []
    for r in results:
        # skip a trade that is just an earlier one plus a throw-in
        if any(o["partner"] == r["partner"] and set(o["give"]) <= set(r["give"]) and set(o["get"]) <= set(r["get"])
               for o in out):
            continue
        if any(seen_get.get(p, 0) >= 2 for p in r["get"]) or any(seen_give.get(p, 0) >= 4 for p in r["give"]):
            continue
        for p in r["get"]:
            seen_get[p] = seen_get.get(p, 0) + 1
        for p in r["give"]:
            seen_give[p] = seen_give.get(p, 0) + 1
        out.append(r)
        if len(out) >= limit:
            break

    interest = []
    for p in sorted(shop):
        if p not in X.index:
            continue
        rows = []
        for pt in others:
            drop = next((q for q in sorted(active[pt], key=lambda q: val[q])), None)
            t2 = tot[pt] + X.loc[p].to_numpy() - (X.loc[drop].to_numpy() if drop else 0)
            m, v = _mu_var(t2, gpp[pt], cats, cols)
            s2, c2 = score(m, v, [o for o in tids if o != pt], tw[pt])
            s0, _ = score(MU[pt], VAR[pt], [o for o in tids if o != pt], tw[pt])
            rows.append({"team_id": pt, "team": teams[pt]["name"], "gain": round(float(s2 - s0), 2),
                         "helps": [c for k, c in enumerate(cats) if c2[k] - team_cat[pt][k] >= 0.08 and tw[pt][k]]})
        rows.sort(key=lambda r: -r["gain"])
        interest.append({"player": _pinfo(pv, p), "teams": rows})

    info = lambda p: {**_pinfo(pv, p), "value": round(float(val[p]), 2)} if p else None
    names = {t["id"]: t["name"] for t in league["teams"]}
    return {
        "team_id": team_id, "cats": cats, "searched": len(results), "mode": fairness,
        "interest": interest,
        "base": {c: round(float(base_me_cat[k]) * 100, 1) for k, c in enumerate(cats)},
        "trades": [{
            "partner_id": r["partner"], "partner": names[r["partner"]], "shape": r["shape"],
            "give": [info(p) for p in r["give"]], "get": [info(p) for p in r["get"]],
            "my_fa": info(r["my_fa"]), "my_drop": info(r["my_drop"]),
            "partner_fa": info(r["pt_fa"]), "partner_drop": info(r["pt_drop"]),
            "gain": round(r["gain"], 2),
            "partner_gain": round(r["partner_gain"], 2),
            "partner_punts": [c for k, c in enumerate(cats) if tw[r["partner"]][k] == 0],
            "my_net": round(r["my_net"], 2), "partner_net": round(r["partner_net"], 2),
            "cat_delta": {c: round(float(r["cat"][k] - base_me_cat[k]) * 100, 1) for k, c in enumerate(cats)},
        } for r in out],
    }
