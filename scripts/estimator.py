#!/usr/bin/env python3
"""
Portugal IRS estimator + golden-case validator (multi-year, income years 2022-2026).

MOAT asset for the portugal-irs-estimator skill. Plain Python 3.10+ stdlib only:
no network, no environment access, no eval/exec/subprocess, no writes outside the
skill folder. Fiscal constants are loaded from:
  - assets/constants.json            (income year 2025, declared 2026)
  - assets/constants-2026.json       (income year 2026, declared 2027)
  - assets/constants-multiyear.json  (income years 2022, 2023, 2024)

The estimator is YEAR-PARAMETERIZED. A case with no "income_year" defaults to
DEFAULT_INCOME_YEAR (2025 — the year being filed in the current calendar year) and
reproduces the original single-year behaviour exactly. A case with
"income_year": 2022|2023|2024|2026 is computed against that year's own bracket table,
IAS, specific deduction, rent cap, global-cap endpoints, and IRS Jovem schedule.

Any year-value that could not be confirmed is stored in the constants as the literal
string "UNKNOWN"; the estimator REFUSES to compute a path that depends on it and
raises a clear error naming the year and field, rather than guessing.

Modes
-----
  python scripts/estimator.py --selftest
      Recompute every bundled golden case (2025 corpus) AND every retro-audit case
      (2022-2024 corpus) from inputs, compare to the hand-derived expected values,
      and run the UNKNOWN-refusal guard test. Exit 0 ONLY if everything passes.
      This is the hard gate.

  python scripts/estimator.py <candidate.json>
      Score a user-produced output against the estimator (measurement mode).
      Exit 0 on successful scoring; exit 1 if any case was refused (ERROR line).
"""

import argparse
import contextlib
import io
import itertools
import json
import sys
from decimal import Decimal, ROUND_HALF_UP, getcontext
from pathlib import Path

getcontext().prec = 34

HERE = Path(__file__).resolve().parent
ASSETS = HERE.parent / "assets"
CONSTANTS_PATH = ASSETS / "constants.json"
# Income years whose constants carry the full current-law schema (brackets with the
# published taxa-média column, solidariedade, mínimo de existência, the 78.º-A
# majorações). One file per income year; the year is read from the file's own
# _meta.income_year, never from its name.
CURRENT_LAW_PATHS = (CONSTANTS_PATH, ASSETS / "constants-2026.json")
MULTIYEAR_PATH = ASSETS / "constants-multiyear.json"

# The income year a case without "income_year" is computed for: the one being FILED
# in the current calendar year (income 2025, filed April-June 2026). It is not the
# newest year carried. sweep.py `constants-default-year` goes red on 1 January 2027,
# when the filing season moves on to income year 2026 and this must be flipped.
DEFAULT_INCOME_YEAR = 2025
GOLDEN_PATH = ASSETS / "golden-cases.json"
RETRO_PATH = ASSETS / "retro-cases.json"

CENT = Decimal("0.01")
UNKNOWN = "UNKNOWN"


def load_json(path):
    with open(path, "r", encoding="utf-8") as fh:
        return json.load(fh)


def D(x):
    """Coerce int/float/str/Decimal to Decimal via str (avoids float noise)."""
    if isinstance(x, Decimal):
        return x
    if x is None:
        return Decimal("0")
    return Decimal(str(x))


def cents(x):
    return D(x).quantize(CENT, rounding=ROUND_HALF_UP)


def _outcome(apuramento):
    """Signed apuramento -> outcome label (retention_total - coleta_liquida)."""
    if apuramento > 0:
        return "REEMBOLSO"
    if apuramento < 0:
        return "A_PAGAR"
    return "NEUTRO"


class UnknownValueError(ValueError):
    """Raised when a computation path depends on an UNKNOWN (unconfirmed) constant."""


def _scalar(node, key, default=0):
    """Read a constant that may be stored bare or wrapped in a {value: ...} object."""
    if node is None:
        return default
    if isinstance(node, dict):
        return node.get(key, default)
    return node


def _require_known(value, year, field):
    if value == UNKNOWN:
        raise UnknownValueError(
            "Income year %s field '%s' is UNKNOWN (unconfirmed this build); "
            "computation refused rather than guessed." % (year, field))
    return value


# Input contract: a key this engine does not read, or a null where a value is expected,
# is REFUSED by name. Dropping it silently would return a confident 0.00.
_CASE_META_KEYS = frozenset((   # corpus metadata, and the claim of a scored candidate
    "id", "label", "expected", "derivation", "derivation_check", "workings",
    "workings_historical", "law_version", "coleta_liquida", "apuramento", "outcome"))
_CASE_KEYS = _CASE_META_KEYS | frozenset((
    "income_year", "filing_status", "taxpayers", "deductions", "retention_total"))
_TAXPAYER_KEYS = frozenset((
    "cat_a_gross", "cat_b_gross", "cat_b_coefficient", "ss_contributions",
    "irs_jovem", "min_existencia_eligible", "deductions", "retention"))
_JOVEM_KEYS = frozenset(("eligible", "category", "year"))
_DEDUCTION_KEYS = frozenset((
    "health_expenses", "education_expenses", "rent_paid", "ppr_contribution",
    "ppr_age_band", "general_family_expenses", "monoparental", "dependents",
    "dependents_detail", "ascendants", "dependentes_meia_parte"))
_DEPENDANT_KEYS = frozenset(("age", "shared_residence", "in_two_declarations"))
# Keys where null already means "not given" and is handled as such.
_NULL_MEANS_ABSENT = frozenset((
    "deductions", "retention", "retention_total", "irs_jovem", "dependents_detail", "age"))

# Anything else ("married", a typo) is refused: being married does not say which regime
# applies (separate unless joint is elected - CIRS, artigos 13, n. 2, e 59; AT portal
# irs13.aspx / irs59.aspx, read 2026-12-29).
_FILING_ALIASES = {"conjunta": "joint", "separada": "separate"}
_FILING_STATUSES = ("single", "joint", "separate")


def _check_keys(node, allowed, where):
    if not isinstance(node, dict):
        raise ValueError("%s must be an object, got %s" % (where, type(node).__name__))
    for key, value in node.items():
        if key not in allowed:
            raise ValueError(
                "%s: unknown key %r - not read by this engine (keys read here: %s)"
                % (where, key, ", ".join(sorted(allowed))))
        if value is None and key not in _NULL_MEANS_ABSENT and key not in _CASE_META_KEYS:
            raise ValueError(
                "%s: %r is null - give a value or leave the key out" % (where, key))


def _check_deductions(ded, where):
    if ded is None:
        return
    _check_keys(ded, _DEDUCTION_KEYS, where)
    detail = ded.get("dependents_detail") or []
    if not isinstance(detail, list):
        raise ValueError("%s.dependents_detail must be a list" % where)
    for j, dep in enumerate(detail):
        _check_keys(dep, _DEPENDANT_KEYS, "%s.dependents_detail[%d]" % (where, j))


def _validate_case(case):
    """Refuse a case carrying a key the engine does not read, or a null value."""
    _check_keys(case, _CASE_KEYS, "case")
    taxpayers = case.get("taxpayers", [])
    if not isinstance(taxpayers, list):
        raise ValueError("case: 'taxpayers' must be a list")
    for i, tp in enumerate(taxpayers):
        where = "taxpayers[%d]" % i
        _check_keys(tp, _TAXPAYER_KEYS, where)
        if tp.get("irs_jovem") is not None:
            _check_keys(tp["irs_jovem"], _JOVEM_KEYS, where + ".irs_jovem")
        _check_deductions(tp.get("deductions"), where + ".deductions")
    _check_deductions(case.get("deductions"), "deductions")


class Estimator:
    """Loads cited constants for each income year and computes the liquidation chain.

    Internally every year is normalised to a uniform `params` dict so the compute
    chain is identical across years; only the numbers differ.
    """

    def __init__(self, current_law, multiyear=None):
        # `current_law`: one constants dict (constants.json schema) or a list of them,
        # one per income year. A year appearing twice is refused, never merged.
        if isinstance(current_law, dict):
            current_law = [current_law]
        self.years = {}
        for c in current_law:
            year = int(c["_meta"]["income_year"])
            if year in self.years:
                raise ValueError("income year %s is defined by two constants files" % year)
            self.years[year] = self._normalize_current(c)
        if multiyear:
            for ystr, block in multiyear.get("years", {}).items():
                if int(ystr) in self.years:
                    raise ValueError("income year %s is defined by two constants files" % ystr)
                self.years[int(ystr)] = self._normalize_multiyear(block, int(ystr))

    # ---- normalisation: current-law schema (constants.json 2025, constants-2026.json) ----
    def _normalize_current(self, c):
        year = int(c["_meta"]["income_year"])
        try:
            return self._normalize_current_unchecked(c, year)
        except UnknownValueError as exc:
            return {"blocked": str(exc)}

    def _normalize_current_unchecked(self, c, year):
        # Year-keyed blocks carry the year in their NAME (brackets_2025, ias_2026_eur),
        # so a file cannot be read as another year's by accident: the lookup fails.
        brackets = []
        for r in _require_known(c["brackets_%d" % year]["rows"], year, "brackets"):
            brackets.append((D(r["lower_eur"]), r["upper_eur"],
                             D(_require_known(r["taxa_normal"], year, "brackets.taxa_normal"))))
        jv = c["irs_jovem_current_law"]
        pct = {
            1: D(jv["ten_year_schedule_exempt_pct"]["year_1"]),
        }
        for y in (2, 3, 4):
            pct[y] = D(jv["ten_year_schedule_exempt_pct"]["years_2_to_4"])
        for y in (5, 6, 7):
            pct[y] = D(jv["ten_year_schedule_exempt_pct"]["years_5_to_7"])
        for y in (8, 9, 10):
            pct[y] = D(jv["ten_year_schedule_exempt_pct"]["years_8_to_10"])
        ceiling = D(_require_known(jv["annual_ceiling"]["ceiling_%d_eur" % year],
                                   year, "irs_jovem.annual_ceiling"))
        cap = {y: ceiling for y in range(1, 11)}
        ded = c["deducoes_a_coleta"]
        gc = c["global_cap_%d" % year]
        me_ref = c["minimo_existencia"]["valor_referencia_eur"]
        return {
            "brackets": brackets,
            "spec_a": D(_require_known(c["categoria_a_specific_deduction_eur"]["value"],
                                       year, "categoria_a_specific_deduction_eur")),
            "jovem_pct": pct,
            "jovem_cap": cap,
            "jovem_max_year": 10,
            "dep_fixed": D(ded["dependent_fixed_eur"]["value"]),
            "health": (D(ded["health"]["rate"]), D(ded["health"]["cap_eur"])),
            "edu": (D(ded["education"]["rate"]), D(ded["education"]["cap_eur"])),
            "rent": (D(ded["rent_habitacao"]["rate"]),
                     D(_require_known(ded["rent_habitacao"]["cap_eur"], year, "rent.cap_eur"))),
            "ppr_rate": D(ded["ppr"]["rate"]),
            "ppr_bands": {k: D(v) for k, v in ded["ppr"]["cap_by_age_band_eur"].items()},
            "gen_rate": D(ded["despesas_gerais_familiares"]["rate"]),
            "gen_cap_per_tp": D(ded["despesas_gerais_familiares"]["cap_eur_per_taxpayer"]),
            "gen_rate_mono": D(ded["despesas_gerais_familiares"]["monoparental_rate"]),
            "gen_cap_mono": D(ded["despesas_gerais_familiares"]["monoparental_cap_eur"]),
            # Artigo 78.º n.º 7 fixes the taper endpoints BY REFERENCE, so they are
            # derived here, never hard-coded:
            #   a)/b) lower  = "o valor do 1.º escalão do n.º 1 artigo 68.º"
            #   b)/c) upper  = "o valor mínimo do primeiro escalão do n.º 1 do
            #                   artigo 68.º-A"  -> the solidarity table's first floor.
            # These are DIFFERENT ARTICLES and they do not have to coincide. They
            # coincided in income year 2024 (both 80 000), which is how the upper
            # endpoint came to be hard-coded to Artigo 68.º's 8th-bracket ceiling and
            # then silently followed it to 83 696 when the 2025 brackets moved,
            # granting up to 73.30 EUR of deduction the statute does not allow.
            "gc_lower": D(brackets[0][1]),
            "gc_upper": D(c["taxa_adicional_solidariedade"]["bands"][0]["lower_eur"]),
            "gc_slope": Decimal("1500"),
            "gc_clamp_low": Decimal("1000"),
            "gc_clamp_high": Decimal("2500"),
            "gc_maj_min_deps": int(gc["majoracao_dependentes"]["min_dependentes"]),
            "gc_maj_pct": D(gc["majoracao_dependentes"]["pct_por_dependente"]),
            "deps": {k: D(v) for k, v in c["deducoes_a_coleta"]["dependentes_ascendentes"].items()
                     if isinstance(v, (int, float)) and not isinstance(v, bool)},
            "dep_half_factor": D(c["deducoes_a_coleta"]["reducao_dependente_em_duas_declaracoes"]["factor"]),
            "solidarity": [(D(b["lower_eur"]), b["upper_eur"], D(b["rate"]))
                           for b in c["taxa_adicional_solidariedade"]["bands"]],
            # UNKNOWN here is not a refusal: minimo_existencia() flags the year instead.
            "me_ref": me_ref if me_ref == UNKNOWN else D(me_ref),
            "me_excl_mult": D(c["minimo_existencia"]["exclusao_n4_multiplo_ias"]),
            "me_taper": c["minimo_existencia"]["taper_L_formula"],
            "ias": D(_require_known(c["ias_%d_eur" % year]["value"], year, "ias")),
            "coeff_default": D(c["categoria_b_simplified"]["coefficient_services_151"]),
            "blocked": None,
        }

    # ---- normalisation: constants-multiyear.json (2022-2024) ----
    def _normalize_multiyear(self, b, year):
        try:
            rows = _require_known(b["brackets"]["rows"], year, "brackets")
            brackets = []
            for r in rows:
                _require_known(r["taxa_normal"], year, "brackets.taxa_normal")
                brackets.append((D(r["lower_eur"]), r["upper_eur"], D(r["taxa_normal"])))
            spec_a = D(_require_known(b["categoria_a_specific_deduction_eur"]["value"],
                                      year, "categoria_a_specific_deduction_eur"))
            ded = b["deducoes_a_coleta"]
            gc = b["global_cap"]
            jv = b["irs_jovem"]
            pct, cap = {}, {}
            for row in _require_known(jv["schedule"], year, "irs_jovem.schedule"):
                y = int(row["year"])
                pct[y] = D(_require_known(row["exempt_pct"], year, "irs_jovem.exempt_pct"))
                cap[y] = D(_require_known(row["cap_eur"], year, "irs_jovem.cap_eur"))
            return {
                "brackets": brackets,
                "spec_a": spec_a,
                "jovem_pct": pct,
                "jovem_cap": cap,
                "jovem_max_year": int(jv["max_year"]),
                "dep_fixed": D(ded["dependent_fixed_eur"]["value"]),
                "health": (D(ded["health"]["rate"]), D(ded["health"]["cap_eur"])),
                "edu": (D(ded["education"]["rate"]), D(ded["education"]["cap_eur"])),
                "rent": (D(_require_known(ded["rent_habitacao"]["rate"], year, "rent.rate")),
                         D(_require_known(ded["rent_habitacao"]["cap_eur"], year, "rent.cap_eur"))),
                "ppr_rate": D(ded["ppr"]["rate"]),
                "ppr_bands": {k: D(v) for k, v in ded["ppr"]["cap_by_age_band_eur"].items()},
                "gen_rate": D(ded["despesas_gerais_familiares"]["rate"]),
                "gen_cap_per_tp": D(ded["despesas_gerais_familiares"]["cap_eur_per_taxpayer"]),
                "gen_rate_mono": D(ded["despesas_gerais_familiares"].get("monoparental_rate")
                                   or ded["despesas_gerais_familiares"]["rate"]),
                "gen_cap_mono": D(ded["despesas_gerais_familiares"].get("monoparental_cap_eur")
                                  or ded["despesas_gerais_familiares"]["cap_eur_per_taxpayer"]),
                # Features added after the 2022-2024 corpus was cited. Absent here =>
                # NOT modelled for that year, surfaced as a flag on the result rather
                # than silently applied with a current-year number (see _assess).
                "gc_maj_min_deps": int(gc.get("majoracao_dependentes", {}).get("min_dependentes", 0) or 0),
                "gc_maj_pct": D(gc.get("majoracao_dependentes", {}).get("pct_por_dependente", 0) or 0),
                "deps": {k: D(v) for k, v in ded.get("dependentes_ascendentes", {}).items()
                         if isinstance(v, (int, float)) and not isinstance(v, bool)},
                "dep_half_factor": D(ded.get("reducao_dependente_em_duas_declaracoes", {})
                                     .get("factor", 0.5)),
                "solidarity": [(D(_bnd["lower_eur"]), _bnd["upper_eur"], D(_bnd["rate"]))
                               for _bnd in b.get("taxa_adicional_solidariedade", {}).get("bands", [])],
                "me_ref": b.get("minimo_existencia", {}).get("valor_referencia_eur", UNKNOWN),
                "me_excl_mult": D(b.get("minimo_existencia", {})
                                  .get("exclusao_n4_multiplo_ias", 0) or 0),
                "me_taper": UNKNOWN,
                "ias": D(_scalar(b.get("ias_eur"), "value")),
                "gc_lower": D(_require_known(gc["first_ceiling_eur"], year, "global_cap.first_ceiling_eur")),
                "gc_upper": D(_require_known(gc["last_ceiling_eur"], year, "global_cap.last_ceiling_eur")),
                "gc_slope": D(gc["slope_eur"]),
                "gc_clamp_low": D(gc["clamp_low_eur"]),
                "gc_clamp_high": D(gc["clamp_high_eur"]),
                "coeff_default": D(b["categoria_b_simplified"]["coefficient_services_151"]),
                "blocked": None,
            }
        except UnknownValueError as exc:
            return {"blocked": str(exc)}

    def _params_for(self, year):
        p = self.years.get(int(year))
        if p is None:
            raise ValueError(
                "No constants loaded for income year %s (have %s)."
                % (year, sorted(self.years)))
        if p.get("blocked"):
            raise UnknownValueError(
                "Income year %s is UNKNOWN-blocked: %s" % (year, p["blocked"]))
        return p

    # --- bracket tax on a single (already divided) coletável value ---
    def tax_on(self, p, rc):
        rc = D(rc)
        if rc <= 0:
            return Decimal("0")
        tax = Decimal("0")
        for lower, upper, rate in p["brackets"]:
            if upper is None:
                if rc > lower:
                    tax += (rc - lower) * rate
                break
            upper = D(upper)
            if rc > upper:
                tax += (upper - lower) * rate
            elif rc > lower:
                tax += (rc - lower) * rate
                break
            else:
                break
        return tax

    # --- IRS Jovem exempt slice for one taxpayer's qualifying income ---
    def jovem_exempt(self, p, qualifying_income, year_index):
        yi = int(year_index)
        pct = p["jovem_pct"].get(yi)
        if pct is None:
            raise ValueError(
                "IRS Jovem year must be 1..%d for this income year, got %r"
                % (p["jovem_max_year"], year_index))
        return min(pct * D(qualifying_income), p["jovem_cap"][yi])

    # --- net income (rendimento liquido) contributed by one taxpayer ---
    def taxpayer_components(self, p, tp):
        """Decompose one taxpayer into the pieces the liquidation chain needs.

        Returns net (rendimento líquido contributed to the household RC), gross
        (rendimentos brutos, the art. 70.º base) and espec (deduções específicas,
        the art. 70.º n.º 5 b) term). The split exists because the mínimo de
        existência is computed on gross and specific deductions, not on net.
        """
        jovem = tp.get("irs_jovem") or {}
        eligible = bool(jovem.get("eligible"))
        jcat = jovem.get("category", "A")
        jyear = jovem.get("year", 1)

        net = Decimal("0")
        espec = Decimal("0")
        exempt_a = exempt_b = Decimal("0")

        # Categoria A: exemption on gross, then the specific deduction.
        # Artigo 25.º n.º 2: where mandatory social-security contributions EXCEED the
        # flat limit of n.º 1 a), the deduction is the full amount of those
        # contributions. Modelled when the case supplies ss_contributions; absent, the
        # flat figure applies (its own documented approximation).
        a_gross = D(tp.get("cat_a_gross", 0))
        if a_gross > 0 or (eligible and jcat == "A"):
            if eligible and jcat == "A":
                exempt_a = self.jovem_exempt(p, a_gross, jyear)
            espec_a = max(p["spec_a"], D(tp.get("ss_contributions", 0)))
            espec += espec_a
            net_a = (a_gross - exempt_a) - espec_a
            if net_a < 0:
                net_a = Decimal("0")
            net += net_a

        # Categoria B simplified: coefficient first, then exemption on the result.
        b_gross = D(tp.get("cat_b_gross", 0))
        if b_gross > 0:
            coeff = D(tp.get("cat_b_coefficient", p["coeff_default"]))
            net_b_pre = coeff * b_gross
            if eligible and jcat == "B":
                exempt_b = self.jovem_exempt(p, net_b_pre, jyear)
            net_b = net_b_pre - exempt_b
            if net_b < 0:
                net_b = Decimal("0")
            net += net_b
            # The art. 31.º coefficient IS the cat-B specific deduction (art. 70.º
            # n.º 5 b) names art. 31.º n.º 1 b) explicitly).
            espec += (b_gross - net_b_pre)

        return {
            "net": net,
            "gross": a_gross + b_gross,
            "espec": espec,
            # Read by _assess only to flag an omission; neither changes a figure.
            "cat_b_gross": b_gross,
            "jovem_exempt": exempt_a + exempt_b,
            # art. 70.º n.º 2 applies to titulares whose gross income is
            # predominantly cat A / anexo-I activities / pensions.
            "me_eligible": bool(tp.get("min_existencia_eligible", a_gross >= b_gross)),
        }

    def taxpayer_net(self, p, tp):
        """Back-compatible accessor: rendimento líquido only."""
        return self.taxpayer_components(p, tp)["net"]

    # --- Artigo 70.º mínimo de existência: abatimento ao rendimento coletável ---
    def minimo_existencia(self, p, comps, n_sujeitos_passivos, flags):
        """Abatimento por mínimo de existência, per titular, summed.

        Only art. 70.º n.º 2 a) is modelled — titulares whose rendimentos brutos do
        not exceed the valor de referência. The n.º 2 b)/c) taper depends on the
        variable L of n.º 3, whose formula could not be reconstructed from the
        offline capture without producing an absurd result (see constants.json
        minimo_existencia.taper_L_note); it is UNKNOWN and deliberately not guessed.
        Direction of error where the taper would have applied: OVERSTATES tax.
        """
        ref = p.get("me_ref", UNKNOWN)
        if ref == UNKNOWN:
            flags.append("minimo_existencia_nao_modelado_neste_ano")
            return Decimal("0")
        ref = D(ref)

        total_gross = sum((c["gross"] for c in comps), Decimal("0"))
        # n.º 4 a): no abatimento for ANY titular once household gross exceeds
        # 2,2 x 14 x IAS x n.º de sujeitos passivos.
        ceiling = p["me_excl_mult"] * Decimal("14") * p["ias"] * D(n_sujeitos_passivos)
        if p["me_excl_mult"] > 0 and p["ias"] > 0 and total_gross > ceiling:
            return Decimal("0")

        limite_desp_gerais = p["gen_cap_per_tp"]
        taxa_1 = p["brackets"][0][2]
        abat_total = Decimal("0")
        for c in comps:
            if not c["me_eligible"] or c["gross"] <= 0:
                continue
            if c["gross"] > ref:
                if p.get("me_taper") == UNKNOWN:
                    flags.append("minimo_existencia_taper_nao_modelado_brutos_acima_da_referencia")
                continue
            base = ref - (c["espec"] + limite_desp_gerais / taxa_1)
            # n.º 2 d): floor zero, ceiling (brutos - deduções específicas).
            base = max(Decimal("0"), min(base, c["gross"] - c["espec"]))
            abat_total += base
        return cents(abat_total)

    # --- Artigo 68.º-A taxa adicional de solidariedade ---
    def solidarity(self, p, rc_divided, flags):
        bands = p.get("solidarity") or []
        if not bands:
            if rc_divided > Decimal("80000"):
                flags.append("adicional_solidariedade_nao_modelado_neste_ano")
            return Decimal("0")
        extra = Decimal("0")
        for lower, upper, rate in bands:
            if upper is None:
                if rc_divided > lower:
                    extra += (rc_divided - lower) * rate
                break
            upper = D(upper)
            if rc_divided > upper:
                extra += (upper - lower) * rate
            elif rc_divided > lower:
                extra += (rc_divided - lower) * rate
                break
        return extra

    # --- Artigo 78.º-A dependentes e ascendentes (full, with majorações) ---
    def dependentes_ascendentes(self, p, ded, flags, scope=""):
        """Return (deduction_eur, n_dependentes) per art. 78.º-A. `scope` follows each
        amount quoted in a flag (" per taxpayer" in separate filing).

        `dependents` as a bare integer keeps the legacy behaviour (count x 600, no
        majorações). `dependents_detail` unlocks the full article: a list of
        {age, shared_residence, in_two_declarations}.
        """
        d = p.get("deps") or {}
        detail = ded.get("dependents_detail")
        if not detail:
            n = int(D(ded.get("dependents", 0)))
            if n:
                flags.append("dependentes_sem_detalhe_majoracoes_78a_nao_aplicadas")
            base = p["dep_fixed"] * D(n)
            asc = self._ascendentes(p, ded)
            return cents((base + asc) * self._meia_parte(p, ded)), n

        if not d:
            flags.append("majoracoes_78a_nao_disponiveis_neste_ano")
        # WHICH DEPENDANT IS "THE FIRST" IS A CONVENTION OF THIS ENGINE, NOT THE LAW:
        # Artigo 78.º-A n.º 3 pays "o segundo dependente e seguintes" and does not say
        # how the first is chosen. Here the ELDEST is the first (it goes without the
        # n.º 3 amount); of several tied, the one whose n.º 3 amount is largest (the
        # lower deduction). Any other possible amount is flagged below.
        # An age that is not given may be ANY age: the LOWEST total over all of them is used.
        meia = bool(ded.get("dependentes_meia_parte"))
        asc = self._ascendentes(p, ded) * self._meia_parte(p, ded)
        known = [dep["age"] for dep in detail if dep.get("age") is not None]
        eldest = max(known, default=None)
        # `top` = the age of the eldest once every gap is filled: the eldest known age, or
        # one age per older class. With no gaps only the eldest known age has a first.
        tops = [a for a in self._AGE_CLASSES if eldest is None or a > eldest]
        if known:
            tops.append(eldest)
        totals = []
        for top in tops:
            later, first = [], []
            for dep in detail:
                age = dep.get("age")
                options = ([age] if age is not None
                           else [top] + [a for a in self._AGE_CLASSES if a < top])
                later.append(min(self._dependente_linha(p, dep, a, meia)[0] for a in options))
                first.append(self._dependente_linha(p, dep, top, meia)[1]
                             if age is None or age == top else None)
            totals += [sum(later, Decimal("0")) - l + f
                       for l, f in zip(later, first) if f is not None]
        used = cents(min(totals) + asc)
        if len(known) < len(detail):
            flags.append(
                "dependentes_78a_n3_idade_desconhecida: %d of %d ages not given; used %s%s, the "
                "lowest amount any ages could give with the eldest as the first dependant (a "
                "convention of this engine; art. 78.º-A n.º 3 does not settle which applies); "
                "with this convention the real ages can only raise it%s"
                % (len(detail) - len(known), len(detail), used, scope,
                   "; another choice of first dependant may give less" if len(detail) > 1 else ""))
            return used, len(detail)
        lines = [self._dependente_linha(p, dep, dep["age"], meia) for dep in detail]
        all_later = sum((l for l, _ in lines), Decimal("0"))
        others = sorted({cents(all_later - l + f + asc) for l, f in lines} - {used})
        if others:
            flags.append(
                "dependentes_78a_n3_primeiro_dependente_por_convencao: used %s%s (eldest "
                "taken as the first dependant - a convention of this engine); another "
                "choice gives %s%s; art. 78.º-A n.º 3 does not settle which applies"
                % (used, scope, ", ".join(str(o) for o in others), scope))
        return used, len(detail)

    # One age per class of art. 78.º-A n.os 2 and 3 (up to 3, up to 6, older): the lowest.
    _AGE_CLASSES = (0, 4, 7)

    @staticmethod
    def _dependente_linha(p, dep, age, meia):
        """(amount as a second-or-later dependant, amount as the first) at `age`."""
        d = p.get("deps") or {}
        shared = bool(dep.get("shared_residence"))
        base = (d.get("dependent_shared_residence_eur", Decimal("300")) if shared
                else d.get("dependent_fixed_eur", p["dep_fixed"]))
        # n.º 2 a) and n.º 3 are NOT cumulative (n.º 4) — take the larger.
        maj_n2 = Decimal("0")
        maj_n3 = Decimal("0")
        if age <= 3:
            maj_n2 = (d.get("maj_n2_shared_under3_eur", Decimal("63")) if shared
                      else d.get("maj_n2_dependent_under3_eur", Decimal("126")))
        if age <= 6:
            maj_n3 = (d.get("maj_n3_shared_second_plus_under6_eur", Decimal("150")) if shared
                      else d.get("maj_n3_second_plus_under6_eur", Decimal("300")))
            if age <= 3:   # own amount in the 2022 data only (Lei n.º 12/2022)
                maj_n3 = d.get("maj_n3_shared_second_plus_under3_eur" if shared
                               else "maj_n3_second_plus_under3_eur", maj_n3)
        # art. 78.º n.º 9: halved ONCE, marked per dependant, on the bundle or both.
        factor = (p["dep_half_factor"] if (dep.get("in_two_declarations") or meia)
                  else Decimal("1"))
        return (base + max(maj_n2, maj_n3)) * factor, (base + maj_n2) * factor

    @staticmethod
    def _meia_parte(p, ded):
        """art. 78.º n.º 9 halving factor, applied once at the deduction total."""
        return p["dep_half_factor"] if ded.get("dependentes_meia_parte") else Decimal("1")

    def _ascendentes(self, p, ded):
        n = int(D(ded.get("ascendants", 0)))
        if n <= 0:
            return Decimal("0")
        d = p.get("deps") or {}
        total = d.get("ascendant_fixed_eur", Decimal("525")) * D(n)
        if n == 1:
            total += d.get("ascendant_single_uplift_eur", Decimal("110"))
        return total

    def _cap(self, rate, cap_eur, expense):
        return cents(min(D(rate) * D(expense), D(cap_eur)))

    def global_limit(self, p, rc):
        """Global dedução-à-coleta cap for a given rendimento coletável."""
        rc = D(rc)
        if rc <= p["gc_lower"]:
            return None  # uncapped
        if rc > p["gc_upper"]:
            return p["gc_clamp_low"]
        raw = (p["gc_clamp_low"]
               + p["gc_slope"] * (p["gc_upper"] - rc) / (p["gc_upper"] - p["gc_lower"]))
        if raw < p["gc_clamp_low"]:
            raw = p["gc_clamp_low"]
        if raw > p["gc_clamp_high"]:
            raw = p["gc_clamp_high"]
        return cents(raw)

    # --- one liquidation unit: a set of taxpayers pooled under a single ---
    # quociente divisor, with one deductions bundle and one retention figure.
    # Called ONCE for single/joint (all taxpayers in one unit, divisor 1/2) and
    # ONCE PER taxpayer for tributação separada (each taxpayer alone, divisor 1).
    def _assess(self, p, taxpayers, divisor, ded, retention, limit_factor=Decimal("1")):
        ded = ded or {}
        retention = D(retention)
        n_taxpayers = max(1, len(taxpayers))
        flags = []

        # 1. rendimento coletável, then the art. 70.º abatimento
        comps = [self.taxpayer_components(p, tp) for tp in taxpayers]
        # Omissions constants.json declares ("modeled": false): flagged, no figure changes.
        for c in comps:
            if c["cat_b_gross"] > 0:
                flags.append("cat_b_reducao_15pct_despesas_justificadas_nao_modelada")
            if c["jovem_exempt"] > 0:
                flags.append("irs_jovem_englobamento_para_taxa_nao_modelado")
        rc_pre = sum((c["net"] for c in comps), Decimal("0"))
        abat = self.minimo_existencia(p, comps, n_taxpayers, flags)
        rc = max(Decimal("0"), rc_pre - abat)

        # 2. coleta bruta with the art. 69.º quociente, + art. 68.º-A solidariedade.
        #    Both the general rates and the additional rate operate on the DIVIDED
        #    rendimento coletável and are multiplied back (art. 68.º-A n.º 3).
        rc_divided = rc / divisor
        coleta_geral = cents(self.tax_on(p, rc_divided) * divisor)
        coleta_solidariedade = cents(self.solidarity(p, rc_divided, flags) * divisor)
        coleta_bruta = cents(coleta_geral + coleta_solidariedade)

        # 3. deduções à coleta
        # Artigo 78.º n.º 14 a): "No caso do regime de tributacao separada, quando o
        # valor das deducoes a coleta e determinado por referencia ao agregado
        # familiar ... os limites dessas deducoes sao reduzidos para metade."
        # Halved: saude, educacao, encargos com imoveis and the n.º 7 global limit -
        # all defined per agregado. NOT halved: despesas gerais familiares (art.
        # 78.º-B already sets it "por sujeito passivo") and PPR (per taxpayer, by age
        # band). Dependentes are governed by n.º 9 instead. Which caps n.º 14 reaches
        # is the one part of this the offline captures cannot settle outright - the
        # reading applied here is recorded in documented_approximations.
        health = self._cap(p["health"][0], p["health"][1] * limit_factor, ded.get("health_expenses", 0))
        education = self._cap(p["edu"][0], p["edu"][1] * limit_factor, ded.get("education_expenses", 0))
        rent = self._cap(p["rent"][0], p["rent"][1] * limit_factor, ded.get("rent_paid", 0))
        # Artigo 78.º-E n.º 4: for rendimento coletável (after the art. 69.º divisor,
        # same rc_divided the global-cap band below is chosen on) not exceeding
        # 30 000 EUR, the n.º 1 a) rent limit is RAISED (up to 1100 EUR at the
        # first-bracket ceiling, tapering down to the flat base above it; n.º 10 keeps
        # this higher figure "quando o limite de dedução daí resultante seja
        # superior"). The phase-in base (artigo 3.º da Lei n.º 36/2024) is not settled from
        # primary text for every year, so the majorado limit is NOT computed here —
        # only the flat cap above is applied, which UNDERSTATES the deduction (and so
        # OVERSTATES tax) whenever 15 % of the rent paid would have exceeded that flat
        # cap. Flagged per case rather than silently guessed (see constants.json /
        # constants-2026.json documented_approximations).
        rent_paid = D(ded.get("rent_paid", 0))
        if rent_paid > 0 and rc_divided <= Decimal("30000"):
            flat_rent_limit = p["rent"][1] * limit_factor
            if p["rent"][0] * rent_paid > flat_rent_limit:
                flags.append("renda_78e_n4_limite_majorado_nao_modelado")

        ppr = Decimal("0.00")
        if D(ded.get("ppr_contribution", 0)) > 0:
            band = ded.get("ppr_age_band", "under_35")
            band_cap = p["ppr_bands"][band]
            ppr = cents(min(p["ppr_rate"] * D(ded["ppr_contribution"]), band_cap))

        subject_sum = health + education + rent + ppr

        dependents, n_dependentes = self.dependentes_ascendentes(
            p, ded, flags, " per taxpayer" if limit_factor != Decimal("1") else "")

        # art. 78.º n.º 7 corpo: in tributação conjunta the limit band is chosen on the
        # rendimento coletável AFTER the art. 69.º divisor, not on the pooled figure.
        limit = self.global_limit(p, rc_divided)
        if limit is not None and limit_factor != Decimal("1"):
            limit = cents(limit * limit_factor)   # art. 78.º n.º 14 a)
        # art. 78.º n.º 8: households with three or more dependents get the limit
        # majorado by 5% PER DEPENDENT (all of them, not only those past the second).
        if limit is not None and p["gc_maj_min_deps"] and n_dependentes >= p["gc_maj_min_deps"]:
            limit = cents(limit * (Decimal("1") + p["gc_maj_pct"] * D(n_dependentes)))
        elif limit is not None and n_dependentes >= 3 and subject_sum > limit:
            # 2022-2024 carry no n.º 8 data: the limit applied is too low, so say so.
            flags.append("majoracao_78_n8_limite_global_nao_modelada_neste_ano")
        capped_subject = subject_sum if limit is None else min(subject_sum, limit)

        if ded.get("monoparental"):
            gen_rate, gen_cap = p["gen_rate_mono"], p["gen_cap_mono"] * n_taxpayers
        else:
            gen_rate, gen_cap = p["gen_rate"], p["gen_cap_per_tp"] * n_taxpayers
        general = cents(min(gen_rate * D(ded.get("general_family_expenses", 0)), gen_cap))

        total_deducoes = cents(capped_subject + general + dependents)

        # 4. coleta líquida + apuramento
        coleta_liquida = cents(max(Decimal("0"), coleta_bruta - total_deducoes))
        apuramento = cents(retention - coleta_liquida)

        return {
            "rendimento_coletavel": cents(rc),
            "abatimento_minimo_existencia": cents(abat),
            "coleta_bruta": coleta_bruta,
            "coleta_solidariedade": coleta_solidariedade,
            "global_limit": ("uncapped" if limit is None else str(limit)),
            "total_deducoes": total_deducoes,
            "coleta_liquida": coleta_liquida,
            "apuramento": apuramento,
            "outcome": _outcome(apuramento),
            "flags": sorted(set(flags)),
        }

    @staticmethod
    def _taxpayer_gross(tp):
        """Gross income used to pro-rata a case-level retention across spouses."""
        return D(tp.get("cat_a_gross", 0)) + D(tp.get("cat_b_gross", 0))

    @staticmethod
    def _has_income(tp):
        """True if any income category this engine reads is non-zero. retencao_nao_indicada
        exists to catch forgotten withholding; a taxpayer with no income has none to forget."""
        return any(D(tp.get(k, 0)) != 0 for k in ("cat_a_gross", "cat_b_gross"))

    # Deduction-attribution convention for tributação separada (documented in
    # constants.json documented_approximations): a case-level household
    # "deductions" bundle is split 50/50 across the two assessments (CIRS default
    # for shared dependents'/family expenses; direction of error: ignores the
    # optimised NIF allocation a couple could elect, so it neither over- nor
    # under-states systematically — it forgoes the best-case split). A
    # per-taxpayer "deductions" object on the taxpayer dict OVERRIDES this split.
    _SPLITTABLE_DED = (
        "health_expenses", "education_expenses", "rent_paid",
        "ppr_contribution", "general_family_expenses",
    )

    def _split_deductions(self, ded, n):
        if not ded:
            return {}
        share = D(1) / D(n)
        out = {}
        for k, v in ded.items():
            out[k] = D(v) * share if k in self._SPLITTABLE_DED else v
        # Dependentes/ascendentes are NOT split by expense share — art. 78.º n.º 9
        # halves the per-dependent deduction itself when the same dependent appears
        # on more than one declaration, which is exactly what tributação separada
        # produces. Flagged here and applied once, at the deduction total, so the
        # legacy integer-count path and the dependents_detail path agree.
        # art. 78.º n.º 9 halves the per-dependent deduction when the same dependent
        # appears on more than one declaration - which is what tributacao separada
        # produces. Apply it EXACTLY ONCE. The detail path halves per dependent line
        # (via in_two_declarations); the legacy integer path and ascendentes have no
        # per-line mechanism, so they use the bundle-level factor. Setting BOTH, as a
        # first version did, quartered the deduction: a single dependent flagged
        # in_two_declarations in a separada case yielded 300.00 combined instead of
        # 600.00. No bundled case exercised that combination.
        if ded.get("dependents_detail"):
            out["dependents_detail"] = [dict(d, in_two_declarations=True)
                                        for d in ded["dependents_detail"]]
        if ded.get("dependents") or ded.get("ascendants"):
            out["dependentes_meia_parte"] = True
        return out

    def _compute_separate(self, p, year, taxpayers, household_ded, household_retention):
        """Tributação separada: assess EACH taxpayer individually, then sum.

        Each spouse has their own rendimento coletável (divisor 1), own coleta,
        own deduções à coleta, own global-cap limit computed on THEIR OWN RC, and
        own retenção. The household comparison figure is the SUM of the individual
        liquidações — NOT one pooled assessment. Attribution conventions:
          * deductions: prefer a per-taxpayer "deductions" object; otherwise the
            case-level household bundle is split 50/50 (see _split_deductions).
          * retention: a per-taxpayer "retention" field is honoured; what is left
            of the case-level retention_total is split PRO-RATA to gross among the
            taxpayers who gave none, so the credits add up to the retention given
            and only the per-taxpayer breakdown is approximate.
        Both conventions are documented in constants.json documented_approximations.
        """
        n = len(taxpayers)
        gross_list = [self._taxpayer_gross(tp) for tp in taxpayers]
        household_split = self._split_deductions(household_ded, n)
        case_flags = []

        # art. 78.º n.º 2 deducts the retentions actually made, so the credits must ADD
        # UP to them; the residual cent of the pro-rata split goes to the last taxpayer.
        unit_rets = [None if tp.get("retention") is None else D(tp["retention"])
                     for tp in taxpayers]
        given_sum = sum((r for r in unit_rets if r is not None), Decimal("0"))
        open_idx = [i for i, r in enumerate(unit_rets) if r is None]
        if not open_idx:
            # All explicit: retention_total absent or 0 means "see the taxpayers".
            if household_retention != 0 and cents(household_retention) != cents(given_sum):
                raise ValueError(
                    "per-taxpayer 'retention' adds up to %s but retention_total is %s; "
                    "make them agree or leave retention_total out"
                    % (cents(given_sum), cents(household_retention)))
        else:
            if len(open_idx) < n and household_retention == 0:
                remainder = Decimal("0")
                earners = [i for i in open_idx if self._has_income(taxpayers[i])]
                if earners:
                    case_flags.append(
                        "retencao_nao_indicada: no withholding given for taxpayer(s) %s - "
                        "credited 0.00" % ", ".join(str(i + 1) for i in earners))
            else:
                remainder = household_retention - given_sum
                if remainder < 0:
                    raise ValueError(
                        "per-taxpayer 'retention' adds up to %s, more than "
                        "retention_total %s" % (cents(given_sum), cents(household_retention)))
            open_gross = sum((gross_list[i] for i in open_idx), Decimal("0"))
            allocated = Decimal("0")
            for i in open_idx[:-1]:
                share = (gross_list[i] / open_gross if open_gross > 0
                         else D(1) / D(len(open_idx)))
                unit_rets[i] = cents(remainder * share)
                allocated += unit_rets[i]
            unit_rets[open_idx[-1]] = remainder - allocated

        breakdown = []
        for i, tp in enumerate(taxpayers):
            # An empty {} overrides the split with nothing; null means absent.
            own_ded = tp.get("deductions")
            unit_ded = own_ded if own_ded is not None else household_split
            if n == 1 and unit_ded:
                case_flags.append(
                    "separada_despesas_tratadas_como_proprias: the amounts given are "
                    "treated as the taxpayer's own; art. 78.º n.º 14 b) counts only 50% "
                    "of the dependants' expenses and the input does not say whose they are")
            breakdown.append(self._assess(p, [tp], Decimal("1"), unit_ded, unit_rets[i],
                                          limit_factor=Decimal("0.5")))

        def _sum(key):
            return cents(sum((u[key] for u in breakdown), Decimal("0")))

        combined_ap = _sum("apuramento")
        return {
            "income_year": int(year),
            "filing_status": "separate",
            "rendimento_coletavel": _sum("rendimento_coletavel"),
            "abatimento_minimo_existencia": _sum("abatimento_minimo_existencia"),
            "coleta_bruta": _sum("coleta_bruta"),
            "coleta_solidariedade": _sum("coleta_solidariedade"),
            "global_limit": "per-taxpayer (tributação separada)",
            "total_deducoes": _sum("total_deducoes"),
            "coleta_liquida": _sum("coleta_liquida"),
            "apuramento": combined_ap,
            "outcome": _outcome(combined_ap),
            "flags": sorted({f for u in breakdown for f in u["flags"]} | set(case_flags)),
            "per_taxpayer": breakdown,
        }

    def compute(self, case):
        _validate_case(case)
        year = case.get("income_year", DEFAULT_INCOME_YEAR)
        p = self._params_for(year)

        filing = case.get("filing_status", "single")
        filing = _FILING_ALIASES.get(filing, filing)
        if filing not in _FILING_STATUSES:
            raise ValueError(
                "filing_status %r is not 'single', 'joint' (alias 'conjunta') or 'separate' "
                "(alias 'separada'); a couple is taxed separately unless it elects joint "
                "taxation, so say which" % (filing,))
        taxpayers = case.get("taxpayers", [])
        if filing == "single" and len(taxpayers) > 1:
            raise ValueError(
                "filing_status 'single' with %d taxpayers: two taxpayers are assessed "
                "as 'separate' or 'joint', never pooled with divisor 1" % len(taxpayers))
        ded = case.get("deductions", {}) or {}
        retention = D(case.get("retention_total", 0))

        # Tributação separada is NOT one pooled assessment — assess each taxpayer
        # individually and sum. One taxpayer filing separately goes the same way, so the
        # art. 78.º n.º 14 a) halved limits and the n.º 9 halving reach them too.
        if filing == "separate" and taxpayers:
            return self._compute_separate(p, year, taxpayers, ded, retention)

        # One bundle and one credit cover the whole return. Null or an empty {} says nothing.
        own_sum, own_missing = Decimal("0"), []
        for i, tp in enumerate(taxpayers):
            if tp.get("deductions") is not None and tp["deductions"] != {}:
                raise ValueError(
                    "taxpayers[%d]: 'deductions' is not read per taxpayer when filing_status "
                    "is %r - give it at case level, as 'deductions'" % (i, filing))
            own = tp.get("retention")
            if own is None or own == {}:
                own_missing.append(str(i + 1))   # "none given" is not 0: the total may cover it
                continue
            if (isinstance(own, bool) or not isinstance(own, (int, float, Decimal))
                    or not D(own).is_finite() or own < 0):
                raise ValueError(
                    "taxpayers[%d]: 'retention' must be a number, 0 or more, got %r" % (i, own))
            own_sum += D(own)
        # Withheld tax is never dropped in silence: used when no total is given, else it must
        # agree - or stay below the total while a taxpayer has no value (the total is credited).
        if own_sum > 0:
            if case.get("retention_total") is None:
                retention = own_sum
            elif (cents(retention) != cents(own_sum)
                    and not (own_missing and cents(own_sum) < cents(retention))):
                raise ValueError(
                    "per-taxpayer 'retention' adds up to %s but retention_total is %s: put all "
                    "the tax withheld in retention_total, then remove the per-taxpayer values"
                    % (cents(own_sum), cents(retention)))
        case_flags = []
        if (filing == "joint" and case.get("retention_total") is None
                and 0 < len(own_missing) < len(taxpayers)):
            earners = [n for n in own_missing if self._has_income(taxpayers[int(n) - 1])]
            if earners:
                case_flags.append(
                    "retencao_nao_indicada: no withholding given for taxpayer(s) %s - "
                    "credited 0.00" % ", ".join(earners))

        divisor = Decimal("2") if filing == "joint" else Decimal("1")
        unit =self._assess(p, taxpayers, divisor, ded, retention)
        return {
            "income_year": int(year),
            "rendimento_coletavel": unit["rendimento_coletavel"],
            "abatimento_minimo_existencia": unit["abatimento_minimo_existencia"],
            "coleta_bruta": unit["coleta_bruta"],
            "coleta_solidariedade": unit["coleta_solidariedade"],
            "global_limit": unit["global_limit"],
            "total_deducoes": unit["total_deducoes"],
            "coleta_liquida": unit["coleta_liquida"],
            "apuramento": unit["apuramento"],
            "outcome": unit["outcome"],
            "flags": sorted(unit["flags"] + case_flags),
        }


def _build_estimator():
    current = [load_json(p) for p in CURRENT_LAW_PATHS]
    multiyear = load_json(MULTIYEAR_PATH) if MULTIYEAR_PATH.exists() else None
    return Estimator(current, multiyear)


def run_golden_selftest(est):
    golden = load_json(GOLDEN_PATH)
    cases = golden["cases"]
    passed = failed = 0
    years = sorted({int(c.get("income_year", DEFAULT_INCOME_YEAR)) for c in cases})
    print("Golden corpus (income years %s)" % ", ".join(map(str, years)))
    print("-" * 66)
    for case in cases:
        got = est.compute(case)
        exp = case["expected"]
        ok = (got["coleta_liquida"] == cents(exp["coleta_liquida"])
              and got["apuramento"] == cents(exp["apuramento"])
              and got["outcome"] == exp["outcome"])
        # For tributação-separada cases, also verify the per-taxpayer breakdown so
        # the sum can't accidentally match while the decomposition is wrong.
        if "per_taxpayer" in exp:
            got_pt = got.get("per_taxpayer", [])
            ok = ok and len(got_pt) == len(exp["per_taxpayer"])
            for g_tp, e_tp in zip(got_pt, exp["per_taxpayer"]):
                ok = ok and (g_tp["coleta_liquida"] == cents(e_tp["coleta_liquida"])
                             and g_tp["apuramento"] == cents(e_tp["apuramento"]))
        if ok:
            passed += 1
            print("PASS  %-34s y%s CL=%s  apur=%s  %s"
                  % (case["id"], got["income_year"], got["coleta_liquida"],
                     got["apuramento"], got["outcome"]))
        else:
            failed += 1
            print("FAIL  %-34s y%s" % (case["id"], got["income_year"]))
            print("      expected CL=%s apur=%s %s"
                  % (cents(exp["coleta_liquida"]), cents(exp["apuramento"]), exp["outcome"]))
            print("      got      CL=%s apur=%s %s"
                  % (got["coleta_liquida"], got["apuramento"], got["outcome"]))
    print("golden: %d/%d passed, %d failed (bar %s)."
          % (passed, passed + failed, failed, golden["_meta"]["min_bar"]))
    return passed, failed


def run_retro_selftest(est):
    if not RETRO_PATH.exists():
        print("RETRO corpus missing (%s)" % RETRO_PATH.name)
        return 0, 1
    retro = load_json(RETRO_PATH)
    cases = retro["cases"]
    passed = failed = 0
    print("\nRetro-audit corpus (income years 2022-2024)")
    print("-" * 66)
    for case in cases:
        try:
            orig = est.compute(case["scenario_original"])
            corr = est.compute(case["scenario_corrected"])
        except ValueError as exc:
            failed += 1
            print("FAIL  %-30s raised %s" % (case["id"], exc))
            continue
        exp = case["expected"]
        recoverable = cents(orig["coleta_liquida"] - corr["coleta_liquida"])
        ok = (orig["coleta_liquida"] == cents(exp["cl_original"])
              and corr["coleta_liquida"] == cents(exp["cl_corrected"])
              and recoverable == cents(exp["recoverable"]))
        # flag consistency: no_recovery flags require recoverable == 0; others > 0.
        flag = exp.get("recoverable_flag", "")
        if flag == "no_recovery_cap_bound":
            ok = ok and recoverable == Decimal("0.00")
        elif flag in ("recoverable", "recoverable_below_materiality",
                      "unrecoverable_time_barred"):
            ok = ok and recoverable > Decimal("0.00")
        if ok:
            passed += 1
            print("PASS  %-30s y%s  recuperavel=%s  [%s]"
                  % (case["id"], orig["income_year"], recoverable, flag))
        else:
            failed += 1
            print("FAIL  %-30s" % case["id"])
            print("      exp cl_orig=%s cl_corr=%s recuperavel=%s"
                  % (cents(exp["cl_original"]), cents(exp["cl_corrected"]),
                     cents(exp["recoverable"])))
            print("      got cl_orig=%s cl_corr=%s recuperavel=%s"
                  % (orig["coleta_liquida"], corr["coleta_liquida"], recoverable))
    print("retro: %d/%d passed, %d failed (bar %s)."
          % (passed, passed + failed, failed, retro["_meta"]["min_bar"]))
    return passed, failed


def run_unknown_guard_test(est):
    """Prove the estimator REFUSES an UNKNOWN-blocked path rather than guessing."""
    print("\nUNKNOWN-refusal guard")
    print("-" * 66)
    synthetic = {
        "brackets": {"rows": [{"lower_eur": 0.0, "upper_eur": None, "taxa_normal": UNKNOWN}]},
        "categoria_a_specific_deduction_eur": {"value": UNKNOWN},
        "deducoes_a_coleta": {
            "dependent_fixed_eur": {"value": 600.0},
            "health": {"rate": 0.15, "cap_eur": 1000.0},
            "education": {"rate": 0.30, "cap_eur": 800.0},
            "rent_habitacao": {"rate": 0.15, "cap_eur": UNKNOWN},
            "ppr": {"rate": 0.20, "cap_by_age_band_eur": {"under_35": 400.0}},
            "despesas_gerais_familiares": {"rate": 0.35, "cap_eur_per_taxpayer": 250.0},
        },
        "global_cap": {"first_ceiling_eur": UNKNOWN, "last_ceiling_eur": UNKNOWN,
                       "slope_eur": 1500.0, "clamp_low_eur": 1000.0, "clamp_high_eur": 2500.0},
        "irs_jovem": {"max_year": 5, "schedule": [{"year": 1, "exempt_pct": UNKNOWN, "cap_eur": UNKNOWN}]},
        "categoria_b_simplified": {"coefficient_services_151": 0.75},
    }
    est.years[1900] = est._normalize_multiyear(synthetic, 1900)
    fails = 0
    try:
        est.compute({"income_year": 1900, "taxpayers": [{"cat_a_gross": 20000.0}]})
        print("FAIL  did NOT refuse an UNKNOWN-blocked year")
        fails += 1
    except UnknownValueError:
        print("PASS  refused to compute UNKNOWN-blocked income year 1900")
    del est.years[1900]

    # The current-law schema (constants.json, constants-2026.json) has its own
    # normaliser; prove IT refuses too. The newest year's real file is loaded and
    # one load-bearing figure — the rent limit, the cap that moved in 2026 — is
    # replaced by UNKNOWN under a synthetic year.
    newest = load_json(CURRENT_LAW_PATHS[-1])
    newest["_meta"]["income_year"] = 1901
    for base in ("brackets_%d", "ias_%d_eur", "global_cap_%d"):
        newest[base % 1901] = newest.pop(base % max(est.years))
    jv = newest["irs_jovem_current_law"]["annual_ceiling"]
    jv["ceiling_1901_eur"] = jv.pop("ceiling_%d_eur" % max(est.years))
    newest["deducoes_a_coleta"]["rent_habitacao"]["cap_eur"] = UNKNOWN
    est.years[1901] = est._normalize_current(newest)
    try:
        est.compute({"income_year": 1901, "taxpayers": [{"cat_a_gross": 20000.0}]})
        print("FAIL  did NOT refuse an UNKNOWN current-law value (rent.cap_eur)")
        fails += 1
    except UnknownValueError:
        print("PASS  refused to compute current-law year 1901 with rent.cap_eur UNKNOWN")
    del est.years[1901]
    return 1 if fails else 0


def run_rent_78e_n4_flag_test(est):
    """Golden-free: Artigo 78.º-E n.º 4 is not modelled (see documented_approximations),
    so a case where the majorado limit would bind must carry
    renda_78e_n4_limite_majorado_nao_modelado, and a case where it plainly would not
    must NOT carry it."""
    print("\nrenda 78.o-E n.4 flag (low-RC rent majoracao, not modelled)")
    print("-" * 66)
    fails = 0
    flag = "renda_78e_n4_limite_majorado_nao_modelado"

    low_rc = est.compute({
        "income_year": 2026,
        "taxpayers": [{"cat_a_gross": 17000.0}],
        "deductions": {"rent_paid": 8000.0},
        "retention_total": 0,
    })
    if flag in low_rc["flags"]:
        print("PASS  low RC (17000 gross, rent 8000) carries the flag")
    else:
        print("FAIL  low RC (17000 gross, rent 8000) is missing the flag; got %s"
              % low_rc["flags"])
        fails += 1

    high_rc = est.compute({
        "income_year": 2026,
        "taxpayers": [{"cat_a_gross": 60000.0}],
        "deductions": {"rent_paid": 8000.0},
        "retention_total": 0,
    })
    if flag not in high_rc["flags"]:
        print("PASS  high RC (60000 gross, rent 8000) does not carry the flag")
    else:
        print("FAIL  high RC (60000 gross, rent 8000) wrongly carries the flag")
        fails += 1

    return 1 if fails else 0


# ---------------------------------------------------------------------------
# Golden-free behaviour checks; each goes RED when its fix is reverted. Shared probe:
# income year 2025, 'single', one taxpayer, cat_a_gross 40000, retention_total 8000.
# ---------------------------------------------------------------------------

def _probe(deductions=None, **overrides):
    return dict({"income_year": 2025, "filing_status": "single",
                 "taxpayers": [{"cat_a_gross": 40000.0}], "retention_total": 8000.0,
                 "deductions": deductions or {}}, **overrides)


def _couple(status, first=None, second=None, **overrides):
    """Two taxpayers, 30000 each, income year 2025."""
    return dict({"income_year": 2025, "filing_status": status,
                 "taxpayers": [dict({"cat_a_gross": 30000.0}, **(tp or {}))
                               for tp in (first, second)]}, **overrides)


def _deps(*ages, **common):
    return {"dependents_detail": [dict({"age": a}, **common) for a in ages]}


def _expect(ok, label, got=None):
    print(("PASS  " if ok else "FAIL  ") + label + ("" if ok else "; got %s" % (got,)))
    return 0 if ok else 1


def _refusal(est, case, run=None):
    """The ValueError message compute() (or `run`) refuses `case` with, or None if it computes."""
    try:
        (run or est.compute)(case)
    except ValueError as exc:
        return str(exc)
    return None


def _second_engine(year):
    """scripts/oracle.py's own engine for `year`, for tests that must hold in BOTH."""
    if str(HERE) not in sys.path:
        sys.path.insert(0, str(HERE))
    import oracle  # noqa: E402
    for name in oracle.CURRENT_LAW_FILES:
        constants = load_json(ASSETS / name)
        if int(constants["_meta"]["income_year"]) == year:
            return oracle.TaxaMediaOracle(constants)
    raise ValueError("oracle.py carries no income year %s" % year)


def run_dependant_order_convention_test(est):
    """Artigo 78.º-A n.º 3: eldest-first is a CONVENTION of this engine, not the law.
    Neither engine may depend on input order; every other amount must be flagged."""
    fails = 0
    orc = _second_engine(2025)
    prefix = "dependentes_78a_n3_primeiro_dependente_por_convencao"
    for ages, used, others in (((2, 5), "1500.00", ("1626.00",)),
                               ((4, 10), "1500.00", ("1200.00",)),
                               ((2, 5, 10), "2400.00", ("2100.00", "2226.00")),
                               ((10, 10), "1200.00", ())):
        for order in (ages, ages[::-1]):
            case = _probe(_deps(*order))
            got, second = est.compute(case), orc.liquidate(case)
            flag = "".join(f for f in got["flags"] if f.startswith(prefix))
            told = (used, "convention", "does not settle") + others if others else ()
            fails += _expect(
                str(got["total_deducoes"]) == str(second["total_deducoes"]) == used
                and bool(flag) == bool(others) and all(t in flag for t in told),
                "ages %s: %s in both engines, other amounts flagged: %s"
                % (list(order), used, ", ".join(others) or "none"),
                (got["total_deducoes"], second["total_deducoes"], got["flags"]))
    # Same age, one in shared residence: the first is the one that would get most from n.º 3.
    pair = [{"age": 5}, {"age": 5, "shared_residence": True}]
    for order in (pair, pair[::-1]):
        case = _probe({"dependents_detail": order})
        got = [str(run(case)["total_deducoes"]) for run in (est.compute, orc.liquidate)]
        fails += _expect(got == ["1050.00"] * 2, "same-age tie: 1050.00 in both engines", got)
    flags = " ".join(est.compute(_couple("separate", deductions=_deps(4, 10)))["flags"])
    fails += _expect("used 750.00 per taxpayer" in flags and "600.00 per taxpayer" in flags,
                     "separate: the flagged amounts are called per taxpayer", flags)
    return fails


def run_unknown_age_test(est):
    """An age not given: the deduction is the lowest that any ages could give."""
    fails = 0
    prefix = "dependentes_78a_n3_idade_desconhecida"
    orc = _second_engine(2025)
    tail = ("with this convention the real ages can only raise it; another choice of first "
            "dependant may give less")
    for ages in ((None, 4), (4, None), (None, 2), (2, None)):
        case = _probe(_deps(*ages))
        got, second = est.compute(case), orc.liquidate(case)
        flag = "".join(f for f in got["flags"] if f.startswith("dependentes_78a_n3"))
        fails += _expect(
            all((str(r["total_deducoes"]), str(r["coleta_liquida"])) == ("1500.00", "6896.67")
                for r in (got, second))
            and flag.startswith(prefix) and "used 1500.00, the lowest" in flag
            and flag.endswith(tail),
            "ages %s: 1500.00 in both engines, flagged as the lowest by convention" % list(ages),
            (got, second))
    flags = est.compute(_probe(_deps(None)))["flags"]
    fails += _expect(any(f.startswith(prefix) and "used 600.00, the lowest" in f
                         and f.endswith("the real ages can only raise it") for f in flags),
                     "one dependant, age not given: no other choice of first is mentioned", flags)
    shared, halved = {"shared_residence": True}, {"in_two_declarations": True}
    for year in sorted(est.years):
        def total(detail):
            return est.dependentes_ascendentes(
                est.years[year], {"dependents_detail": detail}, [])[0]
        second = _second_engine(year) if year >= 2025 else None   # oracle.BLIND_SPOTS_YEARS
        bad = []
        for shape in ([{}], [{}, {"age": 4}], [shared, {"age": 4}], [{}, dict(shared, age=5)],
                      [halved, {"age": 2}, {"age": 10}], [{}, shared, {"age": 5}],
                      [{}, shared, halved]):
            gaps = [i for i, dep in enumerate(shape) if "age" not in dep]
            fill = sorted({0, 3, 4, 6, 7, 39} | {dep["age"] for dep in shape if "age" in dep})
            possible = set()
            for ages in itertools.product(fill, repeat=len(gaps)):
                whole = [dict(dep) for dep in shape]
                for i, age in zip(gaps, ages):
                    whole[i]["age"] = age
                possible.add(total(whole))
            seen = {total(shape), total(shape[::-1])}
            if second:
                seen.add(second.liquidate(_probe({"dependents_detail": shape},
                                                 income_year=year))["total_deducoes"])
            if seen != {min(possible)}:
                bad.append((shape, seen, sorted(possible)))
        fails += _expect(not bad, "%d: unknown ages give the lowest possible amount" % year, bad)
    return fails


def run_refusals_test(est):
    """Input that would give a confident wrong answer is refused, naming the reason."""
    fails = 0
    for label, case, needle in (
            ("unknown income key", _probe(taxpayers=[{"cat_h_gross": 50000.0}]), "'cat_h_gross'"),
            ("null income", _probe(taxpayers=[{"cat_a_gross": None}]), "'cat_a_gross'"),
            ("misspelt deduction", _probe({"health_expense": 2000.0}), "'health_expense'"),
            ("filing_status 'married'", _couple("married"), "'married'"),
            ("'single' with two taxpayers", _couple("single"), "'single' with 2"),
            ("explicit retention 7000 of a 6000 total",
             _couple("separate", {"retention": 7000.0}, retention_total=6000.0), "7000.00"),
            ("all-explicit retention 5000 against a 6000 total",
             _couple("separate", {"retention": 2000.0}, {"retention": 3000.0},
                     retention_total=6000.0), "5000.00"),
            ("per-taxpayer deductions, single",
             _probe(taxpayers=[{"cat_a_gross": 40000.0,
                                "deductions": {"health_expenses": 2000.0}}]), "'deductions' is not"),
            ("per-taxpayer deductions, joint",
             _couple("joint", None, {"deductions": {"health_expenses": 2000.0}}),
             "'deductions' is not")):
        msg = _refusal(est, case)
        fails += _expect(msg is not None and needle in msg, "refused: " + label, msg)
    for label, case, want in (
            ("null per-taxpayer retention and deductions, single",
             _probe(taxpayers=[{"cat_a_gross": 40000.0, "retention": None, "deductions": None}]),
             "-396.67"),
            ("null retention_total, 5000 + 3000 per taxpayer",
             _couple("separate", {"retention": 5000.0},
                     {"cat_a_gross": 20000.0, "retention": 3000.0}, retention_total=None),
             "603.39")):
        msg = _refusal(est, case) or str(est.compute(case)["apuramento"])
        fails += _expect(msg == want, "%s: absent, apuramento %s" % (label, want), msg)
    second = _second_engine(2025).liquidate   # oracle.py called directly, not after compute()
    own = {"deductions": {"health_expenses": 2000.0}}
    for status, case in (("single", _probe(taxpayers=[dict(own, cat_a_gross=40000.0)])),
                         ("joint", _couple("joint", None, own))):
        msg = _refusal(est, case, second)
        fails += _expect(msg is not None and "oracle.py" in msg and "'deductions'" in msg,
                         "oracle refuses per-taxpayer deductions, %s" % status, msg)
    for blank in (None, {}):
        case = _probe(taxpayers=[{"cat_a_gross": 40000.0, "retention": blank, "deductions": blank}])
        msg = _refusal(est, case, second) or str(second(case)["apuramento"])
        fails += _expect(msg == "-396.67", "oracle: per-taxpayer %r is absent" % (blank,), msg)
    scored = _probe(id="scored-item", label="inputs + claim", coleta_liquida=1, apuramento=1)
    fails += _expect(_refusal(est, scored) is None, "a scored item (inputs + claim) computes",
                     _refusal(est, scored))
    for alias, name in (("conjunta", "joint"), ("separada", "separate")):
        msg = _refusal(est, _couple(alias))
        fails += _expect(msg is None and est.compute(_couple(alias))["coleta_liquida"]
                         == est.compute(_couple(name))["coleta_liquida"],
                         "'%s' equals '%s'" % (alias, name), msg)
    return fails


def run_pooled_retention_test(est):
    """Single / joint: withholding given per taxpayer is credited once or refused, never
    dropped (78.o n.2). It may stay below the total only while a taxpayer has no value:
    absent or null is not 0. Every case goes through both engines."""
    fails = 0

    def one(own, **total):
        return dict({"income_year": 2025, "filing_status": "single",
                     "taxpayers": [{"cat_a_gross": 40000.0, "retention": own}]}, **total)

    def two(**total):
        return _couple("joint", {"retention": 5000.0},
                       {"cat_a_gross": 20000.0, "retention": 3000.0}, **total)

    def pair(first, second, total):
        return _couple("joint", first, dict({"cat_a_gross": 20000.0}, **second),
                       retention_total=total)

    engines = (("estimator", est.compute), ("oracle", _second_engine(2025).liquidate))
    for label, case, want in (
            ("joint 5000 + 3000, total 8000", two(retention_total=8000.0), "878.77"),
            ("joint 5000 + 3000, no total", two(), "878.77"),
            ("joint 5000 + 3000, null total", two(retention_total=None), "878.77"),
            ("joint 5000 + 3000, total equal to the cent", two(retention_total=8000.004), "878.77"),
            ("joint, no per-taxpayer value, total 8000", pair({}, {}, 8000.0), "878.77"),
            ("joint 5000 + absent, total 8000", pair({"retention": 5000.0}, {}, 8000.0), "878.77"),
            ("joint 5000 + null, total 8000",
             pair({"retention": 5000.0}, {"retention": None}, 8000.0), "878.77"),
            ("joint 0 + absent, total 8000", pair({"retention": 0}, {}, 8000.0), "878.77"),
            ("single 0, total 8000", one(0, retention_total=8000.0), "-396.67"),
            ("single 0, no total", one(0), "-8396.67"),
            ("single 8000, no total", one(8000.0), "-396.67")):
        for name, run in engines:
            msg = _refusal(est, case, run) or str(run(case)["apuramento"])
            fails += _expect(msg == want, "%s, %s: apuramento %s" % (name, label, want), msg)
    advice = "put all the tax withheld in retention_total, then remove the per-taxpayer values"
    for label, case, needles in (
            ("8000 against a 7000 total", two(retention_total=7000.0),
             ("8000.00", "7000.00", advice)),
            ("8000 against a total of 0", two(retention_total=0), ("8000.00", " 0.00", advice)),
            ("5000 + absent against a 4000 total", pair({"retention": 5000.0}, {}, 4000.0),
             ("5000.00", "4000.00", advice)),
            ("0 + 5000, both given, against an 8000 total",
             pair({"retention": 0}, {"retention": 5000.0}, 8000.0),
             ("5000.00", "8000.00", advice)),
            ("negative", one(-5.0), ("'retention'", "-5.0")),
            ("text", one("8000"), ("'retention'", "'8000'")),
            ("false", one(False), ("'retention'", "False")),
            ("not a number", one(float("nan")), ("'retention'", "nan"))):
        for name, run in engines:
            msg = _refusal(est, case, run)
            fails += _expect(msg is not None and all(n in msg for n in needles),
                             "%s refuses per-taxpayer retention: %s" % (name, label), msg)
    # Joint, no total, one value missing: the figures of the same case with a 0, plus a flag.
    given, zero = {"retention": 5000.0}, {"retention": 0}
    text = "retencao_nao_indicada: no withholding given for taxpayer(s) %s - credited 0.00"
    for label, case, who, same in (
            ("5000 + absent, no total", _couple("joint", given), "2", _couple("joint", given, zero)),
            ("absent + 5000, null total", _couple("joint", None, given, retention_total=None), "1",
             _couple("joint", zero, given)),
            ("5000 + null, no total", _couple("joint", given, {"retention": None}), "2",
             _couple("joint", given, zero)),
            ("0 + absent, no total", _couple("joint", zero), "2", _couple("joint", zero, zero)),
            ("both given, no total", two(), None, None),
            ("5000 + 0, no total", _couple("joint", given, zero), None, None),
            ("neither given, no total", _couple("joint"), None, None),
            ("5000 + absent, total 8000", pair(given, {}, 8000.0), None, None),
            ("0 + absent, total 0", pair(zero, {}, 0), None, None),
            ("single, none given, no total", one(None), None, None),
            ("single 8000, no total", one(8000.0), None, None)):
        got = est.compute(case)
        flags = [f for f in got["flags"] if f.startswith("retencao_nao_indicada")]
        figures = same is None or (dict(got, flags=None) == dict(est.compute(same), flags=None))
        fails += _expect(flags == ([text % who] if who else []) and figures,
                         "%s: %s" % (label, "flagged, taxpayer " + who if who else "no flag"), got)
    return fails


def run_amounts_test(est):
    """Deduction totals, coletas and credited withholding no bundled case covers."""
    fails = 0
    spend = {"health_expenses": 2000.0, "general_family_expenses": 2000.0, "rent_paid": 6000.0}
    health = {"health_expenses": 2000.0}
    empty, null = {"deductions": {}}, {"deductions": None}
    stale = "majoracoes_78a_nao_disponiveis_neste_ano"
    for label, case, ded, cl in (
            ("one-taxpayer separate, halved limits (78.o n.14 a))",
             _probe(spend, filing_status="separate"), "900.00", "7496.67"),
            ("one-taxpayer separate, dependant aged 10 (78.o n.9)",
             _probe(_deps(10), filing_status="separate"), "300.00", None),
            ("separate, per-taxpayer {} overrides the household split",
             _couple("separate", empty, empty, deductions=health), "0.00", "10013.68"),
            ("separate, per-taxpayer null keeps the household split",
             _couple("separate", null, null, deductions=health), "300.00", None),
            ("2022 ages 10, 5", _probe(_deps(10, 5), income_year=2022), "1350.00", "8864.82"),
            ("2022 ages 10, 5 shared residence",
             _probe(_deps(10, 5, shared_residence=True), income_year=2022), "675.00", None),
            ("2022 ages 10, 2", _probe(_deps(10, 2), income_year=2022), "1500.00", None),
            ("2022 ages 10, 2 shared residence",
             _probe(_deps(10, 2, shared_residence=True), income_year=2022), "750.00", None),
            ("2025 ages 10, 2 shared residence",
             _probe(_deps(10, 2, shared_residence=True)), "750.00", None),
            ("2023 ages 10, 5", _probe(_deps(10, 5), income_year=2023), "1500.00", None),
            ("2024 ages 10, 5", _probe(_deps(10, 5), income_year=2024), "1500.00", None)):
        got = est.compute(case)
        fails += _expect(str(got["total_deducoes"]) == ded and stale not in got["flags"]
                         and cl in (None, str(got["coleta_liquida"])),
                         "%s: deductions %s" % (label, ded), got)

    orc = _second_engine(2025)
    for label, ded in (   # 78.o n.9: a shared dependant is halved ONCE, however marked
            ("on the bundle", dict(_deps(10, 10), dependentes_meia_parte=True)),
            ("per dependant", _deps(10, 10, in_two_declarations=True)),
            ("both", dict(_deps(10, 10, in_two_declarations=True), dependentes_meia_parte=True))):
        cls = [str(run(_probe(ded))["coleta_liquida"]) for run in (est.compute, orc.liquidate)]
        fails += _expect(cls == ["7796.67"] * 2,
                         "78.o n.9 marked %s: CL 7796.67 in both engines" % label, cls)

    got = [str(run(_probe(_deps(3)))["total_deducoes"]) for run in (est.compute, orc.liquidate)]
    fails += _expect(got == ["726.00"] * 2,
                     "78.o-A n.2, one dependant aged exactly 3: 726.00 in both engines", got)

    for label, case, want in (   # 78.o n.2: credits add up to the retention given
            ("2000 explicit of a 6000 total",
             _couple("separate", {"retention": 2000.0}, retention_total=6000.0), "6000.00"),
            ("total 0.01, none explicit", _couple("separate", retention_total=0.01), "0.01"),
            ("2000 + 3000 explicit, total 0",
             _couple("separate", {"retention": 2000.0}, {"retention": 3000.0},
                     retention_total=0), "5000.00"),
            ("2000 explicit, no total",
             _couple("separate", {"retention": 2000.0}), "2000.00")):
        got = est.compute(case)
        credited = str(cents(got["apuramento"] + got["coleta_liquida"]))
        fails += _expect(credited == want, "separate, %s: %s credited" % (label, want), credited)
    return fails


def run_flags_test(est):
    """A partial or assumed result says so; a complete one does not."""
    fails = 0
    cat_b = "cat_b_reducao_15pct_despesas_justificadas_nao_modelada"
    jovem = "irs_jovem_englobamento_para_taxa_nao_modelado"
    own = "separada_despesas_tratadas_como_proprias"
    no_ret = "retencao_nao_indicada"
    maj_n8 = "majoracao_78_n8_limite_global_nao_modelada_neste_ano"
    large = dict(_deps(10, 10, 10), health_expenses=10000.0, education_expenses=4000.0,
                 rent_paid=6000.0)
    for label, case, want in (
            ("cat B income", _probe(taxpayers=[{"cat_b_gross": 50000.0}]), {cat_b}),
            ("IRS Jovem exemption", _probe(taxpayers=[{
                "cat_a_gross": 100000.0,
                "irs_jovem": {"eligible": True, "category": "A", "year": 1}}]), {jovem}),
            ("plain cat A", _probe(), set()),
            ("one-taxpayer separate with expenses",
             _probe({"health_expenses": 2000.0}, filing_status="separate"), {own}),
            ("separate, one withholding not given",
             _couple("separate", {"retention": 2000.0}), {no_ret}),
            ("2023, three dependants, limit binds", _probe(large, income_year=2023), {maj_n8}),
            ("2025, three dependants (n.8 modelled)", _probe(large), set())):
        flags = est.compute(case)["flags"]
        got = {k for k in (cat_b, jovem, own, no_ret, maj_n8)
               if any(f.startswith(k) for f in flags)}
        fails += _expect(got == want, "%s: flags %s" % (label, sorted(want) or "none"), flags)
    return fails


def run_no_income_flag_test(est):
    """retencao_nao_indicada catches forgotten withholding: a taxpayer with no income has
    none to forget and is not flagged; one with cat A or cat B income still is. Either way
    the figures are those of the same case with that withholding given as 0."""
    fails = 0
    text = "retencao_nao_indicada: no withholding given for taxpayer(s) %s - credited 0.00"
    earner = {"cat_a_gross": 40000.0, "retention": 8000.0}
    no_income = {"cat_a_gross": 0}
    for status in ("joint", "separate"):
        for label, second, who in (
                ("no income", no_income, None),
                ("cat B income only", {"cat_a_gross": 0, "cat_b_gross": 20000.0}, "2"),
                ("cat A income", {"cat_a_gross": 20000.0}, "2")):
            got = est.compute(_couple(status, earner, second))
            same = est.compute(_couple(status, earner, dict(second, retention=0)))
            flags = [f for f in got["flags"] if f.startswith("retencao_nao_indicada")]
            figures = dict(got, flags=None) == dict(same, flags=None)
            fails += _expect(flags == ([text % who] if who else []) and figures,
                             "%s, 40000/8000 + spouse with %s, none given, no total: %s"
                             % (status, label, "flagged, taxpayer " + who if who else "no flag"),
                             got)
    got = est.compute(_couple("joint", earner, no_income))
    fails += _expect(str(got["apuramento"]) == "2230.01" and got["outcome"] == "REEMBOLSO",
                     "joint, 40000/8000 + spouse with no income, no total: refund 2230.01",
                     got["apuramento"])
    return fails


def run_score_output_test(est):
    """Score mode: flags printed; a refused case or an unreadable claim is one ERROR
    line, not a traceback, and the run goes on and exits 1."""
    buf = io.StringIO()
    try:
        with contextlib.redirect_stdout(buf):
            rc = _score_items(est, {}, [
                _probe(id="bad-year", income_year=1999),
                _probe(id="bad-claim", coleta_liquida="n/a"),
                _probe(id="flagged-cat-b", taxpayers=[{"cat_b_gross": 50000.0}])])
    except (ValueError, ArithmeticError) as exc:
        return _expect(False, "score mode survives a bad case", repr(exc))
    out = buf.getvalue()
    return _expect(rc == 1 and all(t in out for t in (
        "ERROR bad-year:", "ERROR bad-claim:", "CALC  flagged-cat-b", "FLAG  cat_b_reducao")),
        "score mode: ERROR lines, exit 1, later case computed with its flag", (rc, out))


def run_asset_text_test(est):
    """Asset prose must state the rule the law and the engine apply."""
    fails = 0
    matrix = {r["id"]: json.dumps(r, ensure_ascii=False)
              for r in load_json(ASSETS / "deduction-matrix.json")["rows"]}
    surtax = [i["direction"] for i in load_json(CONSTANTS_PATH)["documented_approximations"]["items"]
              if "68.º-A" in i["item"]][0]
    for name, text, stale, stated in (
            ("global-cap-2025", matrix["global-cap-2025"], ("83696", "beyond the second"), "80000"),
            ("global-cap-2026", matrix["global-cap-2026"], ("83696", "beyond the second"), "80000"),
            ("lares", matrix["lares"], ("IAS", "920"), "retribuicao minima mensal garantida"),
            ("lares, whose income counts", matrix["lares"], ("beneficiary's own income",),
             "the taxpayer (no income limit) and for dependants, ascendants and collaterals"),
            ("consignacao", matrix["consignacao"], ("0.5%",), "1% of the tax"),
            ("solidarity surtax note", surtax, ("do not carry",), "2022-2024 carry")):
        fails += _expect(stated in text and not any(s in text for s in stale),
                         "%s: states '%s'" % (name, stated), text)
    for year in (2022, 2023, 2024):
        got = est.compute(_probe(taxpayers=[{"cat_a_gross": 120000.0}], income_year=year))
        fails += _expect(got["coleta_solidariedade"] > 0, "%d: solidarity surtax applied" % year,
                         got["coleta_solidariedade"])
    return fails


def run_selftest():
    est = _build_estimator()
    print("IRS estimator self-test (multi-year %d-%d)" % (min(est.years), max(est.years)))
    print("=" * 66)
    gp, gf = run_golden_selftest(est)
    rp, rf = run_retro_selftest(est)
    guard = run_unknown_guard_test(est)
    rent_flag = run_rent_78e_n4_flag_test(est)
    print("\nBehaviour checks")
    print("-" * 66)
    behaviour = sum(test(est) for test in (
        run_dependant_order_convention_test, run_unknown_age_test, run_refusals_test,
        run_pooled_retention_test, run_amounts_test, run_flags_test, run_no_income_flag_test,
        run_score_output_test, run_asset_text_test))
    print("=" * 66)
    total_fail = gf + rf + guard + rent_flag + behaviour
    print("SUMMARY: golden %d passed/%d failed | retro %d passed/%d failed | "
          "unknown-guard %s | renda-78e-n4-flag %s | behaviour checks %s"
          % (gp, gf, rp, rf, "PASS" if guard == 0 else "FAIL",
             "PASS" if rent_flag == 0 else "FAIL",
             "PASS" if behaviour == 0 else "FAIL (%d)" % behaviour))
    return 0 if total_fail == 0 else 1


def run_score(candidate_path):
    est = _build_estimator()
    golden = load_json(GOLDEN_PATH)
    golden_by_id = {c["id"]: c for c in golden["cases"]}
    try:
        cand = load_json(Path(candidate_path))
    except Exception as exc:  # noqa: BLE001
        print("ERROR: could not read candidate JSON: %s" % exc)
        return 1
    if isinstance(cand, dict) and "cases" in cand:
        items = cand["cases"]
    elif isinstance(cand, list):
        items = cand
    else:
        items = [cand]
    return _score_items(est, golden_by_id, items)


def _score_items(est, golden_by_id, items):
    """The scoring loop of run_score, on loaded items so the self-test can drive it. A
    case that cannot be scored prints one ERROR line; the run goes on and exits 1."""
    print("Scoring candidate output against the IRS estimator")
    print("=" * 66)
    checked = matched = errors = 0
    for item in items:
        if not isinstance(item, dict):
            errors += 1
            print("ERROR <no-id>: a case must be a JSON object")
            continue
        cid = item.get("id", "<no-id>")
        if "taxpayers" in item or "filing_status" in item:
            source_case = item
        elif cid in golden_by_id:
            source_case = golden_by_id[cid]
        else:
            print("SKIP  %-34s (no inputs and unknown id)" % cid)
            continue
        claim_cl = item.get("coleta_liquida")
        claim_ap = item.get("apuramento")
        try:
            got = est.compute(source_case)
            cl_ok = claim_cl is None or cents(claim_cl) == got["coleta_liquida"]
            ap_ok = claim_ap is None or cents(claim_ap) == got["apuramento"]
        except (ValueError, KeyError, TypeError, ArithmeticError) as exc:
            errors += 1
            print("ERROR %s: %s" % (cid, exc))
            continue
        checked += 1
        if claim_cl is None and claim_ap is None:
            print("CALC  %-34s CL=%s  apur=%s  %s"
                  % (cid, got["coleta_liquida"], got["apuramento"], got["outcome"]))
        else:
            if cl_ok and ap_ok:
                matched += 1
                print("MATCH %-34s CL=%s  apur=%s  %s"
                      % (cid, got["coleta_liquida"], got["apuramento"], got["outcome"]))
            else:
                print("DIFF  %-34s" % cid)
                print("      claimed  CL=%s  apur=%s" % (claim_cl, claim_ap))
                print("      computed CL=%s  apur=%s  %s"
                      % (got["coleta_liquida"], got["apuramento"], got["outcome"]))
        for flag in got["flags"]:
            print("      FLAG  %s" % flag)
    print("=" * 66)
    print("SCORE: %d checked, %d matched the estimator, %d refused with an error."
          % (checked, matched, errors))
    return 1 if errors else 0


def main(argv=None):
    parser = argparse.ArgumentParser(
        description="IRS multi-year estimator: --selftest (gate) or score a candidate JSON.")
    parser.add_argument("--selftest", action="store_true",
                        help="Validate the golden set + retro corpus + unknown-guard (gate).")
    parser.add_argument("candidate", nargs="?", default=None,
                        help="Path to a candidate JSON output to score against the estimator.")
    args = parser.parse_args(argv)

    if args.selftest:
        return run_selftest()
    if args.candidate:
        return run_score(args.candidate)
    parser.print_help()
    return 2


if __name__ == "__main__":
    sys.exit(main())
