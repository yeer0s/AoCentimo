#!/usr/bin/env python3
"""Independent second implementation of the IRS liquidation — the corpus oracle.

WHY THIS FILE EXISTS
--------------------
Until 2026-07-24 every expected value in assets/golden-cases.json was hand-derived
by the same author who wrote scripts/estimator.py, from the same reading of the same
law. A corpus built that way detects *changes* but cannot detect a *shared mistake* —
and one had been sitting in it for a year (the income-year-2025 bracket table still
carried the pre-Lei-55-A/2025 rates, and all 19 cases agreed with it).

This module recomputes the same liquidation by a deliberately different route:

  * estimator.py walks the brackets CUMULATIVELY on the marginal rates (taxa normal).
  * oracle.py uses the TAXA-MEDIA SPLIT that Artigo 68.º n.º 1 itself publishes:
        coleta = (limite do escalao anterior x taxa media desse escalao)
               + (excedente x taxa normal do escalao)
    reading the taxa_media_at_ceiling column, not the marginal column.

Agreement to the cent across a dense sweep of rendimento coletavel is therefore
evidence about the IMPLEMENTATION (bracket walking, boundaries, the quociente
multiply-back, deduction ordering, the caps) from two directions.

HONEST LIMIT OF THIS ORACLE. For income year 2025 the taxa_media column is derived
from the same nine marginal rates, so for 2025 this file does NOT independently
verify the rate VALUES. Those are corroborated elsewhere and differently: the
consolidated Artigo 68.º for income year 2026 as first enacted (Lei n.º 73-A/2025) carried
12.5 / 15.7 / 21.2 / 24.1 / 31.1 / 34.9 / 43.1 / 44.6 / 48, in which rows 1, 6, 7, 8 and 9
are UNCHANGED from income year 2025 and rows 2-5 are exactly the further 0.3 p.p.
cut that OE2026 applied to the 2025 values 16 / 21.5 / 24.4 / 31.4. (Decreto-Lei n.º
212/2026 later lowered the 2026 rows 1-6 again, to 12.2 / 15.2 / 20.7 / 23.6 / 30.6 / 34.6.)

For income year 2026 the column is stronger: taxa_media_at_ceiling in
constants-2026.json is the statute's OWN column B, transcribed from Decreto-Lei n.º
212/2026, not derived from column A. column_consistency() therefore compares two
columns the law publishes, and a mistyped 2026 marginal rate disagrees with a
number nobody computed from it. The open 9th row is still a blind spot in both
years (see BLIND_SPOTS). Do not claim this file proves more than it proves.

The oracle carries one instance per income year that has the current-law schema
(2025, 2026). It has no 2022-2024 path: those years are single-path, and
BLIND_SPOTS_YEARS says so.

Usage
-----
    python scripts/oracle.py --crosscheck        # dual-path agreement (the gate)
    python scripts/oracle.py --derive            # regenerate golden expected values
    python scripts/oracle.py --mutation-test     # prove the column guard can fail
"""

import argparse
import copy
import json
import sys
from decimal import Decimal, ROUND_HALF_UP, getcontext
from pathlib import Path

getcontext().prec = 34

HERE = Path(__file__).resolve().parent
ASSETS = HERE.parent / "assets"
CENT = Decimal("0.01")

# Defects this oracle structurally CANNOT catch, declared rather than hidden.
# The mutation test fails on any survivor that is not listed here, AND on any entry
# here that has become catchable — so the register cannot quietly rot into an alibi.
_OPEN_TOP_ROW = (
    "The 9th escalao is open-ended, so Artigo 68.º publishes no taxa media for it "
    "and the average-rate path has nothing to cross-check against. Only gross "
    "errors are caught, via rate monotonicity. A top rate changed from 48% to, "
    "say, 47.5% would pass every gate in this skill. Cover it by re-reading "
    "Artigo 68.º n.º 1 directly whenever the bracket table is touched."
)
# Keyed (income_year, row, field). One entry per year the oracle carries: the open
# top row is structural, so it is a blind spot in EVERY year, and adding a year
# without declaring it here makes the mutation test fail as an undeclared survivor.
BLIND_SPOTS = {
    (2025, 9, "taxa_normal"): _OPEN_TOP_ROW,
    (2026, 9, "taxa_normal"): _OPEN_TOP_ROW,
}

# Income years the estimator computes that this oracle does NOT: no second path,
# so a green selftest on them is a regression check, never a confirmation.
BLIND_SPOTS_YEARS = {
    2022: "constants-multiyear.json schema: no taxa-media column, no oracle path.",
    2023: "constants-multiyear.json schema: no taxa-media column, no oracle path.",
    2024: "constants-multiyear.json schema: no taxa-media column, no oracle path.",
}

# Every income year with the current-law schema. The oracle reads its own copy of
# this list rather than the estimator's, so that a year the estimator forgets is
# still cross-checked here.
CURRENT_LAW_FILES = ("constants.json", "constants-2026.json")


def D(x):
    if isinstance(x, Decimal):
        return x
    return Decimal("0") if x is None else Decimal(str(x))


def cents(x):
    return D(x).quantize(CENT, rounding=ROUND_HALF_UP)


class TaxaMediaOracle:
    """Artigo 68.º by the average-rate split, plus an independently written chain."""

    def __init__(self, constants):
        self.c = constants
        self.year = int(constants["_meta"]["income_year"])
        self.rows = constants["brackets_%d" % self.year]["rows"]

    # --- Artigo 68.º via the taxa-media split ---
    # Two variants, because they answer different questions:
    #   exact_media()  — the average at the previous ceiling computed at full
    #                    precision. Used for the cent-exact traversal check: it
    #                    catches boundary comparisons, ordering and multiply-back
    #                    bugs without being defeated by published rounding.
    #   stored column  — the 6-dp taxa_media_at_ceiling actually in constants.json.
    #                    Checked separately (column_consistency) because a stale
    #                    column is exactly the defect that hid for a year.
    def _tax_at_ceiling(self, i):
        """Tax on the ceiling of bracket i, summed over the marginal rates (exact)."""
        cum = Decimal("0")
        for row in self.rows[:i + 1]:
            lower, upper = D(row["lower_eur"]), row["upper_eur"]
            if upper is None:
                raise AssertionError("open bracket has no ceiling")
            cum += (D(upper) - lower) * D(row["taxa_normal"])
        return cum

    def exact_media(self, i):
        """Effective average rate at the ceiling of bracket i, full precision."""
        return self._tax_at_ceiling(i) / D(self.rows[i]["upper_eur"])

    def coleta(self, rc):
        rc = D(rc)
        if rc <= 0:
            return Decimal("0")
        for i, row in enumerate(self.rows):
            upper = row["upper_eur"]
            if upper is not None and rc > D(upper):
                continue
            lower = D(row["lower_eur"])
            if i == 0:
                return rc * D(row["taxa_normal"])
            # lower x average, multiplied BEFORE dividing: lower is the previous
            # ceiling, so this is exact. Dividing first (lower * exact_media) leaves a
            # 28-digit quotient whose product can land a hair under a half cent and
            # round the wrong way: with the Decreto-Lei n.º 212/2026 rates the tax at
            # RC = 29 397 is exactly 5 919,405 and the divide-first form gave 5 919,40.
            prev_ceiling = D(self.rows[i - 1]["upper_eur"])
            avg_part = lower * self._tax_at_ceiling(i - 1) / prev_ceiling
            return avg_part + (rc - lower) * D(row["taxa_normal"])
        raise AssertionError("bracket table does not terminate in an open row")

    def column_consistency(self, tol=Decimal("0.000005")):
        """Assert the STORED taxa_media column still matches the marginal rates.

        This is the direct guard against the class of defect found on 2026-07-24:
        the marginal rates were a year stale and nothing compared them to anything.
        A rate edited without regenerating this column now fails here.
        """
        bad = []
        for i, row in enumerate(self.rows):
            stored = row["taxa_media_at_ceiling"]
            if stored is None:
                # The open top bracket has no ceiling, so it has no average — this
                # method structurally cannot see it. Registered in BLIND_SPOTS and
                # partially covered by rate monotonicity below.
                continue
            got = self.exact_media(i)
            if abs(D(stored) - got) > tol:
                bad.append((row["n"], stored, got))
        # Partial cover for the open row: Artigo 68.º is strictly progressive, so a
        # top rate at or below its predecessor is detectable even without an average.
        rates = [D(r["taxa_normal"]) for r in self.rows]
        for i in range(1, len(rates)):
            if rates[i] <= rates[i - 1]:
                bad.append((self.rows[i]["n"], rates[i], "non-monotonic vs previous bracket"))
        return bad

    def solidariedade(self, rc):
        rc, extra = D(rc), Decimal("0")
        for band in self.c["taxa_adicional_solidariedade"]["bands"]:
            lo, hi, rate = D(band["lower_eur"]), band["upper_eur"], D(band["rate"])
            if rc <= lo:
                break
            top = rc if hi is None else min(rc, D(hi))
            extra += (top - lo) * rate
        return extra

    def global_limit(self, rc, n_dependentes=0):
        rc = D(rc)
        lo = D(self.rows[0]["upper_eur"])                                  # art. 68.º 1.º escalao
        hi = D(self.c["taxa_adicional_solidariedade"]["bands"][0]["lower_eur"])  # art. 68.º-A n.1
        if rc <= lo:
            return None
        limit = D(1000) if rc > hi else D(1000) + D(1500) * (hi - rc) / (hi - lo)
        limit = min(max(limit, D(1000)), D(2500))
        maj = self.c["global_cap_%d" % self.year]["majoracao_dependentes"]
        if n_dependentes >= int(maj["min_dependentes"]):
            limit = limit * (D(1) + D(maj["pct_por_dependente"]) * D(n_dependentes))
        return cents(limit)

    def liquidate(self, case):
        """Independently written liquidation chain for this instance's income year
        (an oracle, not a second product). Mirrors the statute, not estimator.py's
        structure."""
        if int(case.get("income_year", self.year)) != self.year:
            raise ValueError("oracle for %d handed a %s case" % (self.year, case.get("income_year")))
        if case.get("filing_status") == "separate":
            raise ValueError(
                "oracle.py does not model tributação separada (filing_status "
                "'separate') — this case must go through scripts/estimator.py only; "
                "see golden-cases.json _meta.method / separate_filing_note")
        ded = case.get("deductions") or {}
        tps = case.get("taxpayers", [])
        # One deductions bundle covers the whole return, so one written inside a taxpayer
        # would be dropped in silence.
        holders = [str(n) for n, tp in enumerate(tps, 1) if tp.get("deductions") not in (None, {})]
        if holders:
            raise ValueError(
                "oracle.py takes no 'deductions' inside a taxpayer (found in taxpayer %s): a "
                "single or joint return carries it once, at case level" % ", ".join(holders))
        # Artigo 78.º n.º 2 credits the tax actually withheld, whoever suffered it: the
        # taxpayers' own figures are the credit when no total is given, a check when one is.
        # With fewer figures than taxpayers they are only a part, so they may fall short of it.
        withheld = case.get("retention_total")
        slips = [tp["retention"] for tp in tps if tp.get("retention") not in (None, {})]
        for slip in slips:
            if type(slip) not in (int, float, Decimal) or not D(slip).is_finite() or slip < 0:
                raise ValueError("oracle.py: a taxpayer's 'retention' is %r, not an amount of "
                                 "0 or more" % (slip,))
        slip_total = sum(map(D, slips), Decimal("0"))
        if any(slips) and withheld is None:
            withheld = slip_total
        elif any(slips):
            short_by = cents(withheld) - cents(slip_total)
            if short_by < 0 or (short_by != 0 and len(slips) == len(tps)):
                raise ValueError(
                    "oracle.py: taxpayers' 'retention' values total %s, retention_total says %s; "
                    "put all the tax withheld in retention_total, then remove the per-taxpayer "
                    "values" % (cents(slip_total), cents(withheld)))
        joint =case.get("filing_status") == "joint"
        divisor = D(2) if joint else D(1)
        n_sp = max(1, len(tps))

        spec_flat = D(self.c["categoria_a_specific_deduction_eur"]["value"])
        jv = self.c["irs_jovem_current_law"]
        sched = {1: D(jv["ten_year_schedule_exempt_pct"]["year_1"])}
        for y in (2, 3, 4):
            sched[y] = D(jv["ten_year_schedule_exempt_pct"]["years_2_to_4"])
        for y in (5, 6, 7):
            sched[y] = D(jv["ten_year_schedule_exempt_pct"]["years_5_to_7"])
        for y in (8, 9, 10):
            sched[y] = D(jv["ten_year_schedule_exempt_pct"]["years_8_to_10"])
        ceiling = D(jv["annual_ceiling"]["ceiling_%d_eur" % self.year])

        rc, brutos, especs = Decimal("0"), [], []
        for tp in tps:
            a, b = D(tp.get("cat_a_gross", 0)), D(tp.get("cat_b_gross", 0))
            j = tp.get("irs_jovem") or {}
            elig, jcat, jyr = bool(j.get("eligible")), j.get("category", "A"), j.get("year", 1)
            espec = Decimal("0")
            if a > 0 or (elig and jcat == "A"):
                ex = min(sched[jyr] * a, ceiling) if (elig and jcat == "A") else Decimal("0")
                e = max(spec_flat, D(tp.get("ss_contributions", 0)))
                espec += e
                rc += max(Decimal("0"), a - ex - e)
            if b > 0:
                coef = D(tp.get("cat_b_coefficient",
                                self.c["categoria_b_simplified"]["coefficient_services_151"]))
                pre = coef * b
                ex = min(sched[jyr] * pre, ceiling) if (elig and jcat == "B") else Decimal("0")
                rc += max(Decimal("0"), pre - ex)
                espec += b - pre
            brutos.append(a + b)
            especs.append((espec, bool(tp.get("min_existencia_eligible", a >= b))))

        # Artigo 70.º n.º 2 a) only (see constants.json minimo_existencia).
        me = self.c["minimo_existencia"]
        ref, abat = D(me["valor_referencia_eur"]), Decimal("0")
        ceil_n4 = (D(me["exclusao_n4_multiplo_ias"]) * D(14)
                   * D(self.c["ias_%d_eur" % self.year]["value"]) * D(n_sp))
        if sum(brutos, Decimal("0")) <= ceil_n4:
            lim_dg = D(self.c["deducoes_a_coleta"]["despesas_gerais_familiares"]["cap_eur_per_taxpayer"])
            taxa1 = D(self.rows[0]["taxa_normal"])
            for gross, (espec, ok) in zip(brutos, especs):
                if ok and 0 < gross <= ref:
                    abat += max(Decimal("0"), min(ref - (espec + lim_dg / taxa1), gross - espec))
        rc = max(Decimal("0"), rc - cents(abat))

        rc_div = rc / divisor
        coleta_bruta = cents(cents(self.coleta(rc_div) * divisor)
                             + cents(self.solidariedade(rc_div) * divisor))

        dc = self.c["deducoes_a_coleta"]
        def capped(key, expense):
            return cents(min(D(dc[key]["rate"]) * D(expense), D(dc[key]["cap_eur"])))
        subject = (capped("health", ded.get("health_expenses", 0))
                   + capped("education", ded.get("education_expenses", 0))
                   + capped("rent_habitacao", ded.get("rent_paid", 0)))
        if D(ded.get("ppr_contribution", 0)) > 0:
            band = dc["ppr"]["cap_by_age_band_eur"][ded.get("ppr_age_band", "under_35")]
            subject += cents(min(D(dc["ppr"]["rate"]) * D(ded["ppr_contribution"]), D(band)))

        da = dc["dependentes_ascendentes"]
        # Artigo 78.º n.º 9: a dependant or ascendant on more than one declaration is
        # halved ONCE. The case may say so per dependant (in_two_declarations), on the
        # whole bundle (dependentes_meia_parte) or both; both must not quarter it.
        half = D(dc["reducao_dependente_em_duas_declaracoes"]["factor"])
        whole_bundle = bool(ded.get("dependentes_meia_parte"))
        detail = ded.get("dependents_detail")
        if detail:
            n_dep = len(detail)
            # Artigo 78.º-A n.º 3 pays its amount to the second dependant and the
            # following ones and does not say which dependant is the first. CONVENTION
            # (not the law): the eldest is the first; of several equally old, the one
            # that would get most from n.º 3. So: let each dependant who can be the
            # eldest be the first in turn and keep the lowest total. An age that is not
            # given may fall in any band, as long as nobody is older than the first. The
            # result cannot depend on the order of the list.
            def age_band(age):   # 0: up to 3 years, 1: up to 6, 2: older
                return (age > 3) + (age > 6)

            priced = []   # (age, amounts by band as the first, amounts by band as a later one)
            for dep in detail:
                sh = bool(dep.get("shared_residence"))
                fixed = D(da["dependent_shared_residence_eur" if sh else "dependent_fixed_eur"])
                m2 = D(da["maj_n2_shared_under3_eur" if sh else "maj_n2_dependent_under3_eur"])
                m3 = D(da["maj_n3_shared_second_plus_under6_eur" if sh
                          else "maj_n3_second_plus_under6_eur"])
                scale = half if (whole_bundle or dep.get("in_two_declarations")) else D(1)
                priced.append((dep.get("age"),
                               [(fixed + m) * scale for m in (m2, D(0), D(0))],
                               [(fixed + m) * scale for m in (max(m2, m3), m3, D(0))]))
            oldest = max((age for age, _, _ in priced if age is not None), default=0)
            deps_eur = None
            for i, (age, as_first, _) in enumerate(priced):
                if age is not None and age != oldest:
                    continue   # somebody is older
                for b in ([age_band(age)] if age is not None else range(age_band(oldest), 3)):
                    amount = as_first[b] + sum(
                        (min(as_later[:b + 1]) if other is None else as_later[age_band(other)]
                         for j, (other, _, as_later) in enumerate(priced) if j != i), Decimal("0"))
                    deps_eur = amount if deps_eur is None else min(deps_eur, amount)
        else:
            n_dep = int(D(ded.get("dependents", 0)))
            deps_eur = D(da["dependent_fixed_eur"]) * D(n_dep)
            if whole_bundle:
                deps_eur *= half
        n_asc = int(D(ded.get("ascendants", 0)))
        if n_asc:
            asc_eur = D(da["ascendant_fixed_eur"]) * D(n_asc)
            if n_asc == 1:
                asc_eur += D(da["ascendant_single_uplift_eur"])
            deps_eur += asc_eur * half if whole_bundle else asc_eur
        deps_eur = cents(deps_eur)

        limit = self.global_limit(rc_div, n_dep)
        subject = subject if limit is None else min(subject, limit)

        g = dc["despesas_gerais_familiares"]
        mono = bool(ded.get("monoparental"))
        gen = cents(min(D(g["monoparental_rate" if mono else "rate"])
                        * D(ded.get("general_family_expenses", 0)),
                        D(g["monoparental_cap_eur" if mono else "cap_eur_per_taxpayer"]) * D(n_sp)))

        total_ded = cents(subject + gen + deps_eur)
        cl = cents(max(Decimal("0"), coleta_bruta - total_ded))
        ap = cents(D(withheld) - cl)
        return {"rendimento_coletavel": cents(rc), "coleta_bruta": coleta_bruta,
                "total_deducoes": total_ded, "coleta_liquida": cl, "apuramento": ap,
                "global_limit": "uncapped" if limit is None else str(limit)}


def _load():
    """Return (estimator module, {income_year: TaxaMediaOracle})."""
    sys.path.insert(0, str(HERE))
    import estimator as V  # noqa: E402
    oracles = {}
    for name in CURRENT_LAW_FILES:
        constants = json.load(open(ASSETS / name, encoding="utf-8"))
        o = TaxaMediaOracle(constants)
        if o.year in oracles:
            raise ValueError("income year %d defined twice (%s)" % (o.year, name))
        oracles[o.year] = o
    return V, oracles


def _case_year(V, case):
    return int(case.get("income_year", V.DEFAULT_INCOME_YEAR))


def crosscheck():
    V, oracles = _load()
    est = V._build_estimator()
    total = 0

    missing = sorted(set(est.years) - set(oracles) - set(BLIND_SPOTS_YEARS))
    if missing:
        print("UNDECLARED single-path income year(s) %s: the estimator computes them, "
              "this oracle does not, and BLIND_SPOTS_YEARS does not say so" % missing)
        total += len(missing)

    for year in sorted(oracles):
        oracle = oracles[year]
        print("=" * 66)
        print("INCOME YEAR %d" % year)
        print("=" * 66)
        # 0. Stored taxa-media column vs the marginal rates it must agree with.
        print("taxa-media column consistency (guards a stale rate edit)")
        bad = oracle.column_consistency()
        n_cols = sum(1 for r in oracle.rows if r["taxa_media_at_ceiling"] is not None)
        for n, stored, got in bad:
            print("  STALE row %s: stored %s, marginal rates imply %s" % (n, stored, got))
        print("  %d/%d rows consistent" % (n_cols - len(bad), n_cols))

        # 1. Dense RC sweep through every boundary, both filing shapes.
        print("dual-path bracket sweep (marginal-cumulative vs taxa-media split)")
        fails = checked = 0
        for gross in range(0, 300000, 337):
            for joint in (False, True):
                tps = [{"cat_a_gross": gross}] if not joint else \
                      [{"cat_a_gross": gross}, {"cat_a_gross": 0}]
                case = {"income_year": year, "taxpayers": tps, "retention_total": 0,
                        "filing_status": "joint" if joint else "single"}
                a, b = est.compute(case), oracle.liquidate(case)
                checked += 1
                for k in ("rendimento_coletavel", "coleta_bruta", "coleta_liquida"):
                    if a[k] != b[k]:
                        fails += 1
                        print("  MISMATCH gross=%s joint=%s %s: engine=%s oracle=%s"
                              % (gross, joint, k, a[k], b[k]))
                        break
        print("  %d profiles checked, %d mismatched" % (checked, fails))

        # 2. Exact bracket boundaries (+/- 1 cent) — where an off-by-one lives.
        print("boundary probes")
        edges = [r["upper_eur"] for r in oracle.rows if r["upper_eur"]] + [80000.0, 250000.0]
        bfail = 0
        for edge in edges:
            for delta in (Decimal("-0.01"), Decimal("0"), Decimal("0.01")):
                rc = D(edge) + delta
                gross = rc + D(oracle.c["categoria_a_specific_deduction_eur"]["value"])
                case = {"income_year": year, "taxpayers": [{"cat_a_gross": float(gross)}],
                        "retention_total": 0}
                a, b = est.compute(case), oracle.liquidate(case)
                if a["coleta_bruta"] != b["coleta_bruta"]:
                    bfail += 1
                    print("  MISMATCH at RC=%s: engine=%s oracle=%s"
                          % (rc, a["coleta_bruta"], b["coleta_bruta"]))
        print("  %d edge probes, %d mismatched" % (len(edges) * 3, bfail))

        # 2b. Dependant shapes no golden case carries.
        print("dependant shapes (78.º n.º 9 halved once; 78.º-A n.º 3 order-independent)")

        def _dep_case(ages, bundle=False, each=False):
            deds = {"dependents_detail": [
                dict({"age": a}, **({"in_two_declarations": True} if each else {}))
                for a in ages]}
            if bundle:
                deds["dependentes_meia_parte"] = True
            return {"income_year": year, "filing_status": "single", "deductions": deds,
                    "taxpayers": [{"cat_a_gross": 40000.0}], "retention_total": 8000.0}

        groups = (   # every case in a group must give the same deduction total
            ("n.º 9 marked on the bundle / per dependant / both",
             [_dep_case((10, 10), bundle=True), _dep_case((10, 10), each=True),
              _dep_case((10, 10), bundle=True, each=True)]),
            ("ages 2 and 5, either order", [_dep_case((2, 5)), _dep_case((5, 2))]),
            ("ages 4 and 10, either order", [_dep_case((4, 10)), _dep_case((10, 4))]),
            ("ages 3, 6 and 9, three orders",
             [_dep_case((3, 6, 9)), _dep_case((9, 3, 6)), _dep_case((6, 9, 3))]),
            ("age 4 and an age not given, either order",
             [_dep_case((None, 4)), _dep_case((4, None))]),
        )
        dfail = dchecked = 0
        for label, cases in groups:
            totals = set()
            for case in cases:
                a, b = est.compute(case), oracle.liquidate(case)
                dchecked += 1
                totals.add(b["total_deducoes"])
                if (a["total_deducoes"] != b["total_deducoes"]
                        or a["coleta_liquida"] != b["coleta_liquida"]):
                    dfail += 1
                    print("  MISMATCH %s: engine ded=%s CL=%s, oracle ded=%s CL=%s"
                          % (label, a["total_deducoes"], a["coleta_liquida"],
                             b["total_deducoes"], b["coleta_liquida"]))
            if len(totals) != 1:
                dfail += 1
                print("  NOT ONE AMOUNT %s: oracle gives %s"
                      % (label, sorted(str(t) for t in totals)))
        print("  %d dependant shapes checked, %d problems" % (dchecked, dfail))
        total += fails + bfail + len(bad) + dfail

    # 3. Every bundled golden case of a year the oracle carries, through both paths.
    print("=" * 66)
    print("golden corpus dual-path")
    golden = json.load(open(ASSETS / "golden-cases.json", encoding="utf-8"))
    gfail = gchecked = sep = single_path = 0
    for case in golden["cases"]:
        if case.get("filing_status") == "separate":
            sep += 1
            continue  # oracle models single/joint only, by design
        year = _case_year(V, case)
        if year not in oracles:
            single_path += 1
            continue
        gchecked += 1
        a, b = est.compute(case), oracles[year].liquidate(case)
        if a["coleta_liquida"] != b["coleta_liquida"] or a["apuramento"] != b["apuramento"]:
            gfail += 1
            print("  MISMATCH %s (y%d): engine CL=%s oracle CL=%s"
                  % (case["id"], year, a["coleta_liquida"], b["coleta_liquida"]))
    print("  %d of %d cases dual-pathed, %d mismatched (%d tributação-separada cases "
          "are single-path — the oracle models single/joint only; %d are in a year "
          "the oracle does not carry)"
          % (gchecked, len(golden["cases"]), gfail, sep, single_path))
    total += gfail + single_path

    # 4. --derive's stamp, on copies: figures refreshed in both blocks, and a case only
    # the estimator computed must not come out labelled dual-path.
    sfail = 0
    for case in golden["cases"]:
        redone = copy.deepcopy(case)
        redone["expected"]["coleta_liquida"] = redone["derivation_check"]["coleta_liquida"] = -1
        _restamp(redone, est.compute(case))
        separate = case.get("filing_status") == "separate"
        same = (redone == case if separate else
                all(redone["derivation_check"][k] == case["expected"][k] == redone["expected"][k]
                    for k in ("coleta_liquida", "apuramento")))
        if not same:
            sfail += 1
            print("  RESTAMP %s: --derive would write wrong figures or provenance" % case["id"])
    print("  %d derive stamps checked, %d problems" % (len(golden["cases"]), sfail))
    total += sfail

    print("\n" + "=" * 66)
    print("ORACLE CROSSCHECK: %s (%d disagreements) — income years %s"
          % ("PASS" if total == 0 else "FAIL", total, ", ".join(map(str, sorted(oracles)))))
    return 0 if total == 0 else 1


def _restamp(case, got):
    """Write the figures `got` into a golden case. Separate filing never went through the
    oracle, so those cases keep the estimator-only provenance they carry."""
    exp, chk = case["expected"], case.setdefault("derivation_check", {})
    for block in (exp, chk):
        block["coleta_liquida"] = float(got["coleta_liquida"])
        block["apuramento"] = float(got["apuramento"])
    exp["outcome"] = got["outcome"]
    for e_tp, g_tp in zip(exp.get("per_taxpayer", []), got.get("per_taxpayer", [])):
        e_tp["coleta_liquida"] = float(g_tp["coleta_liquida"])
        e_tp["apuramento"] = float(g_tp["apuramento"])
    if case.get("filing_status") != "separate":
        case["derivation"] = chk["method"] = (
            "dual-path: scripts/estimator.py (marginal-cumulative) and "
            "scripts/oracle.py (taxa-media split) agree to the cent")


def derive():
    """Recompute every golden expected value through BOTH paths and rewrite the
    corpus only where they agree. A case the two paths disagree on is left
    untouched and reported — it is a finding, not a value to publish. The
    law_version stamp is written per income year, never across years."""
    V, oracles = _load()
    est = V._build_estimator()
    path = ASSETS / "golden-cases.json"
    golden = json.load(open(path, encoding="utf-8"))
    updated = skipped = 0
    for case in golden["cases"]:
        got = est.compute(case)
        if case.get("filing_status") != "separate":
            year = _case_year(V, case)
            if year not in oracles:
                print("SKIP %s — no oracle for income year %d" % (case["id"], year))
                skipped += 1
                continue
            orc = oracles[year].liquidate(case)
            if orc["coleta_liquida"] != got["coleta_liquida"]:
                print("SKIP %s — dual-path disagreement (engine %s / oracle %s)"
                      % (case["id"], got["coleta_liquida"], orc["coleta_liquida"]))
                skipped += 1
                continue
        _restamp(case, got)
        updated += 1
    with open(path, "w", encoding="utf-8") as fh:
        json.dump(golden, fh, ensure_ascii=False, indent=2)
        fh.write("\n")
    print("derived %d case(s), skipped %d — restamp _meta.law_version_by_year for any "
          "year whose law changed" % (updated, skipped))
    return 1 if skipped else 0


def mutation_test():
    """Prove the consistency guard CAN fail, in every income year it guards.

    A gate that has only ever been observed green is not evidence. This injects
    each defect the guard claims to catch and asserts the guard reports it. If a
    mutation survives, the guard is decorative and the run exits non-zero.
    """
    _, oracles = _load()
    survivors = []
    print("mutation test — injecting the defects the guard claims to catch")
    for year in sorted(oracles):
        oracle = oracles[year]
        # A baseline that is already red cannot tell a caught mutation from the
        # existing defect. Say so and fail, rather than crash the sweep that calls
        # this and take every later check down with it.
        if oracle.column_consistency():
            print("  y%d: the UNMUTATED table already fails column_consistency — fix the "
                  "rates first; mutation testing a red baseline proves nothing" % year)
            print("=" * 66)
            print("MUTATION TEST: FAIL (baseline for %d is not green)" % year)
            return 1
        for row in oracle.rows:
            for field, delta in (("taxa_normal", 0.001), ("taxa_media_at_ceiling", 0.001)):
                original = row[field]
                if original is None:
                    continue
                row[field] = round(original + delta, 6)
                caught = bool(oracle.column_consistency())
                row[field] = original
                if not caught:
                    survivors.append((year, row["n"], field))
                print("  y%d row %d %-22s +0.001 -> %s"
                      % (year, row["n"], field, "caught" if caught else "SURVIVED"))
        assert not oracle.column_consistency(), "mutation test failed to restore state"

    registered = set(BLIND_SPOTS)
    found = set(survivors)
    unregistered = sorted(found - registered)
    stale = sorted(registered - found)
    for year, n, field in unregistered:
        print("  UNREGISTERED BLIND SPOT: y%d row %d %s is unguarded and undeclared"
              % (year, n, field))
    for year, n, field in stale:
        print("  STALE REGISTER ENTRY: y%d row %d %s is now caught — delete it from "
              "BLIND_SPOTS so the register keeps meaning something" % (year, n, field))
    for year, n, field in sorted(found & registered):
        print("  known blind spot (declared): y%d row %d %s — %s"
              % (year, n, field, BLIND_SPOTS[(year, n, field)]))
    ok = not unregistered and not stale
    print("=" * 66)
    print("MUTATION TEST: %s (%d survivor(s), %d declared, %d undeclared, %d stale)"
          % ("PASS" if ok else "FAIL", len(survivors), len(found & registered),
             len(unregistered), len(stale)))
    return 0 if ok else 1


def main(argv=None):
    ap = argparse.ArgumentParser(description="Independent taxa-media oracle.")
    ap.add_argument("--crosscheck", action="store_true")
    ap.add_argument("--derive", action="store_true")
    ap.add_argument("--mutation-test", action="store_true")
    a = ap.parse_args(argv)
    if a.crosscheck:
        return crosscheck()
    if a.mutation_test:
        return mutation_test()
    if a.derive:
        return derive()
    ap.print_help()
    return 2


if __name__ == "__main__":
    sys.exit(main())
