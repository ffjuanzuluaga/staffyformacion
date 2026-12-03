# -*- coding: utf-8 -*-
"""Acceso a Odoo 19 (XML-RPC) y carga de datos del dashboard.

Clasificación de línea (en este orden, el primero que aplique):
  1. crm.team  → LINEA_TEAM
  2. sale.order.service_line / project.project.service_line (módulo l10n_co_firefly_project)
  3. staff_request_id (módulo firefly_staffing) → Staff

Así se rescatan ventas/facturas aunque Paula aún no haya asignado el equipo.
"""

from __future__ import annotations

import html
import re
import threading
import unicodedata
import xmlrpc.client

import pandas as pd
import streamlit as st

LINEA_TEAM = {
    "Staff": "Staffing IT",
    "Formación": "FORMACION",
    "Fábrica de Software": "FABRICA SOFTWARE",
}

# Fallback solo si crm.team no resuelve (los ids reales salen de resolve_linea_teams).
# FABRICA SOFTWARE en Firefly es id=1 (antes existió como 4).
KNOWN_TEAMS = {
    "Staff": {"id": 11, "name": "Staffing IT"},
    "Formación": {"id": 6, "name": "FORMACION"},
    "Fábrica de Software": {"id": 1, "name": "FABRICA SOFTWARE"},
}
TEAM_ID_HINTS = {v["id"]: k for k, v in KNOWN_TEAMS.items()}

LINEA_ANALYTIC = {
    "Staff": "Staffing IT",
    "Formación": "Formación TI",
    "Fábrica de Software": "Fábrica Software",
}
ANALYTIC_TO_LINEA = {v: k for k, v in LINEA_ANALYTIC.items()}
TEAM_TO_LINEA = {v: k for k, v in LINEA_TEAM.items()}

SERVICE_TO_LINEA = {
    "staff": "Staff",
    "training": "Formación",
    "software_factory": "Fábrica de Software",
}

# Match flexible de nombres de equipo (sin tildes/espacios/mayúsculas).
TEAM_ALIASES_NORM = {
    "staffingit": "Staff",
    "staffing": "Staff",
    "staff": "Staff",
    "formacion": "Formación",
    "formacionti": "Formación",
    "fabricasoftware": "Fábrica de Software",
    "fabrica": "Fábrica de Software",
    "fabricasw": "Fábrica de Software",
}

# Equipos CRM que no son las 3 líneas (no usar service_line como fallback).
# "formacion" es subcadena de "transformacion" — no mezclar esas OV/facturas.
OTHER_TEAMS_NORM = {
    "transformaciondigital",
    "transformacion",
}
# id=5 TRANSFORMACION DIGITAL en Firefly (no es Formación).
OTHER_TEAM_IDS = {5}
# Bust de caché Streamlit cuando cambia la lógica de clasificación / vendido Staff.
_DATA_VERSION = 43


def allowed_team_ids() -> set[int]:
    """Ids de las 3 líneas según Odoo (crm.team / OV), no hardcode frágil."""
    try:
        resolved = resolve_linea_teams()
        ids = {int(v["id"]) for v in resolved.values()}
        if ids:
            return ids
    except Exception:
        pass
    return set(TEAM_ID_HINTS.keys())


def norm_name(value) -> str:
    """Normaliza para comparar nombres de equipo/cuenta: minúsculas, sin tildes ni espacios."""
    s = str(value or "").strip().lower()
    s = "".join(
        c for c in unicodedata.normalize("NFD", s)
        if unicodedata.category(c) != "Mn"
    )
    return "".join(ch for ch in s if ch.isalnum())


def linea_from_team_name(nombre: str) -> str | None:
    if not nombre or nombre == "Sin asignar":
        return None
    # name_get a veces falla y deja False/None como "nombre"
    if nombre is False or nombre is None:
        return None
    nombre = str(nombre).strip()
    if not nombre or nombre.lower() in ("false", "none", "sin asignar"):
        return None
    exact = TEAM_TO_LINEA.get(nombre)
    if exact:
        return exact
    n = norm_name(nombre)
    for team_name, linea in TEAM_TO_LINEA.items():
        if norm_name(team_name) == n:
            return linea
    alias = TEAM_ALIASES_NORM.get(n)
    if alias:
        return alias
    if n in OTHER_TEAMS_NORM or n.startswith("transformacion"):
        return None
    # Último recurso: token propio, no subcadena (transformacion ≠ formacion)
    if "fabrica" in n and "software" in n:
        return "Fábrica de Software"
    if n.startswith("fabrica"):
        return "Fábrica de Software"
    if n.startswith("formacion"):
        return "Formación"
    if "staffing" in n or n == "staff":
        return "Staff"
    return None


def es_equipo_otra_linea(nombre) -> bool:
    n = norm_name(nombre)
    return bool(n) and (n in OTHER_TEAMS_NORM or n.startswith("transformacion"))

STAFF_ACTIVE_STATES = ("confirmed",)
STAFF_COVERAGE_STATES = ("confirmed", "done")
SUB_ACTIVE_STATES = ("3_progress", "4_paused")

# Tipos de actividad comercial que pidió Paula (match flexible, sin tildes).
TIPOS_COMERCIALES = (
    "presentacion",
    "propuesta",
    "socializacion",
    "seguimiento",
    "negocio",
)

_odoo_lock = threading.Lock()


# ─────────────────────────────────────────────
# Conexión
# ─────────────────────────────────────────────
@st.cache_resource(show_spinner="Conectando con Odoo...")
def get_connection():
    cfg = st.secrets["odoo"]
    common = xmlrpc.client.ServerProxy(f"{cfg['url']}/xmlrpc/2/common", allow_none=True)
    with _odoo_lock:
        uid = common.authenticate(cfg["db"], cfg["username"], cfg["api_key"], {})
    if not uid:
        st.error("❌ Autenticación fallida. Verifica url, db, username y api_key en los Secrets.")
        st.stop()
    models = xmlrpc.client.ServerProxy(f"{cfg['url']}/xmlrpc/2/object", allow_none=True)
    return cfg, uid, models


def odoo_call(model: str, method: str, args: list, kwargs: dict | None = None):
    cfg, uid, models = get_connection()
    with _odoo_lock:
        return models.execute_kw(cfg["db"], uid, cfg["api_key"], model, method, args, kwargs or {})


def search_read(model: str, domain: list, fields: list, context: dict | None = None, **kw) -> pd.DataFrame:
    kwargs = {"fields": fields, **kw}
    if context:
        kwargs["context"] = context
    records = odoo_call(model, "search_read", [domain], kwargs)
    df = pd.DataFrame(records)
    if df.empty:
        return pd.DataFrame(columns=fields)
    return df


@st.cache_data(ttl=600, show_spinner=False)
def available_fields(model: str) -> set[str]:
    try:
        info = odoo_call(model, "fields_get", [], {"attributes": ["type"]})
        return set(info.keys())
    except Exception:
        return set()


def pick_fields(model: str, wanted: list[str]) -> list[str]:
    have = available_fields(model)
    if not have:
        return wanted
    return [f for f in wanted if f in have]


def m2o_name(series: pd.Series) -> pd.Series:
    def _name(v):
        if isinstance(v, (list, tuple)) and len(v) >= 2:
            name = v[1]
            if name is False or name is None or str(name).strip() == "":
                return "Sin asignar"
            return str(name)
        return "Sin asignar"
    return series.apply(_name)


def m2o_id(series: pd.Series) -> pd.Series:
    def _id(v):
        if isinstance(v, (list, tuple)) and v:
            try:
                return int(v[0])
            except (TypeError, ValueError):
                return None
        if isinstance(v, int) and not isinstance(v, bool):
            return v
        return None
    return series.apply(_id)


def m2o_set(series: pd.Series) -> pd.Series:
    """True si el many2one / many2many trae un valor real (no False/None)."""
    return series.apply(
        lambda v: bool(v) and v is not False and v != 0
        and not (isinstance(v, float) and pd.isna(v))
    )


def _team_id_linea_lookup(extra: dict | None = None) -> dict:
    mapping = dict(TEAM_ID_HINTS)
    try:
        mapping.update(team_id_to_linea_map())
    except Exception:
        pass
    if extra:
        mapping.update({int(k): v for k, v in extra.items()})
    other = set(OTHER_TEAM_IDS)
    # Incluir todos los ids resueltos de las 3 líneas (1/6/11 hoy; no filtrar por set fijo)
    return {int(k): v for k, v in mapping.items() if int(k) not in other}


def _mask_equipo_excluido(df: pd.DataFrame) -> pd.Series:
    """True solo para TRANSFORMACION DIGITAL (u homólogos).

    No usa allowlist de ids: eso excluía FABRICA SOFTWARE cuando pasó de id=4 a id=1.
    Las OV de otros equipos quedan en «Sin línea» vía classify, sin tumbar Fábrica.
    """
    excl = pd.Series(False, index=df.index)
    if "equipo" in df.columns:
        excl = df["equipo"].apply(es_equipo_otra_linea)
    ids = None
    if "equipo_id" in df.columns:
        ids = pd.to_numeric(df["equipo_id"], errors="coerce")
    elif "team_id" in df.columns:
        ids = pd.to_numeric(m2o_id(df["team_id"]), errors="coerce")
    if ids is not None:
        excl = excl | ids.isin(list(OTHER_TEAM_IDS))
    # Cinturón: las 3 líneas del tablero nunca se marcan excluidas
    if "equipo" in df.columns:
        is_tablero = df["equipo"].apply(linea_from_team_name).isin(list(LINEA_TEAM))
        excl = excl & ~is_tablero
    if ids is not None:
        try:
            allowed = allowed_team_ids()
        except Exception:
            allowed = set(TEAM_ID_HINTS.keys())
        if allowed:
            excl = excl & ~ids.isin(list(allowed))
    return excl.fillna(False)


def classify_linea(df: pd.DataFrame, team_id_to_linea: dict | None = None) -> pd.Series:
    out = pd.Series(pd.NA, index=df.index, dtype="object")
    other = _mask_equipo_excluido(df)
    if "equipo" in df.columns:
        out = df["equipo"].apply(linea_from_team_name)
        # Nunca mapear TRANSFORMACION* a Formación (ni por service_line)
        other = other | df["equipo"].apply(es_equipo_otra_linea)
    mapping = _team_id_linea_lookup(team_id_to_linea)
    ids = None
    if "team_id" in df.columns:
        ids = m2o_id(df["team_id"])
    elif "equipo_id" in df.columns:
        ids = pd.to_numeric(df["equipo_id"], errors="coerce")
    if ids is not None:
        other = other | ids.isin(list(OTHER_TEAM_IDS))
    if mapping is not None and ids is not None:
        by_id = ids.map(lambda i: mapping.get(int(i)) if pd.notna(i) and i is not None else None)
        out = out.where(out.notna() | other, by_id)
    if "service_line" in df.columns:
        fill = df["service_line"].map(SERVICE_TO_LINEA)
        out = out.where(out.notna() | other, fill)
    if "staff_request_id" in df.columns:
        has_staff = m2o_set(df["staff_request_id"])
        out = out.mask(out.isna() & ~other & has_staff, "Staff")
    out = out.mask(other, pd.NA)
    return out.fillna("Sin línea")


def gate_lineas_tablero(df: pd.DataFrame) -> pd.DataFrame:
    """Filtra al tablero y anula línea de equipos excluidos (defensa en profundidad)."""
    if df is None or df.empty or "linea" not in df.columns:
        return df if df is not None else pd.DataFrame()
    out = df.copy()
    excl = _mask_equipo_excluido(out)
    if "equipo" in out.columns:
        excl = excl | out["equipo"].apply(es_equipo_otra_linea)
    if "equipo_id" in out.columns:
        excl = excl | pd.to_numeric(out["equipo_id"], errors="coerce").isin(list(OTHER_TEAM_IDS))
    if excl.any():
        out.loc[excl, "linea"] = "Sin línea"
    return out[out["linea"].isin(list(LINEA_TEAM))].copy()


def month_list(start: str, n: int) -> list[str]:
    p = pd.Period(start, freq="M")
    return [str(p + i) for i in range(n)]


def months_between(d1, d2) -> list[str]:
    """Lista de meses 'YYYY-MM' inclusivos entre dos fechas."""
    p1 = pd.Period(d1, freq="M")
    p2 = pd.Period(d2, freq="M")
    if p2 < p1:
        p1, p2 = p2, p1
    return [str(p1 + i) for i in range((p2 - p1).n + 1)]


def _duration_months(start, end) -> int:
    """Meses de vigencia inclusivos (start→end). Sin fin → 1 (solo el MRR de cierre)."""
    if pd.isna(start):
        return 1
    start_p = pd.Period(start, freq="M")
    if pd.isna(end):
        return 1
    end_p = pd.Period(end, freq="M")
    if end_p < start_p:
        return 1
    return int((end_p - start_p).n) + 1


def coverage_mask(df: pd.DataFrame, start_col: str, end_col: str, mes: str) -> pd.Series:
    period = pd.Period(mes, freq="M")
    month_start = period.to_timestamp(how="start")
    month_end = period.to_timestamp(how="end")
    started = df[start_col].notna() & (df[start_col] <= month_end)
    not_ended = df[end_col].isna() | (df[end_col] >= month_start)
    return started & not_ended


# ─────────────────────────────────────────────
# Catálogos
# ─────────────────────────────────────────────
@st.cache_data(ttl=600, show_spinner="Cargando equipos de venta...")
def load_teams() -> pd.DataFrame:
    # active_test=False: incluir equipos archivados (si FABRICA está archivado,
    # sin esto no aparece y el tablero lo deja en cero).
    try:
        return search_read(
            "crm.team",
            [],
            ["id", "name", "active"],
            order="name",
            context={"active_test": False},
        )
    except Exception:
        return search_read("crm.team", [], ["id", "name"], order="name")


@st.cache_data(ttl=600, show_spinner=False)
def discover_teams_from_orders() -> dict:
    """Descubre equipos con read_group (todos los team_id usados en OV).

    Evita el límite de search_read(5000) que se quedaba en OV antiguas y
    nunca llegaba a FABRICA SOFTWARE (id=4 en la instancia Firefly).
    """
    resolved = {}
    groups = []
    try:
        groups = odoo_call(
            "sale.order",
            "read_group",
            [[("team_id", "!=", False)]],
            {"fields": ["team_id"], "groupby": ["team_id"], "lazy": False},
        )
    except Exception:
        groups = []

    for g in groups or []:
        raw = g.get("team_id")
        if not isinstance(raw, (list, tuple)) or len(raw) < 2:
            continue
        tid, tname = int(raw[0]), str(raw[1] if raw[1] else "")
        linea = linea_from_team_name(tname)
        if not linea and tid:
            # name_get vacío: intentar leer crm.team por id
            try:
                tdf = search_read(
                    "crm.team", [("id", "=", tid)], ["id", "name"],
                    limit=1, context={"active_test": False},
                )
                if not tdf.empty:
                    tname = str(tdf.iloc[0]["name"])
                    linea = linea_from_team_name(tname)
            except Exception:
                pass
        if linea and linea not in resolved:
            resolved[linea] = {
                "id": tid,
                "name": tname or f"team_id={tid}",
                "active": True,
                "via": "sale.order.read_group",
            }

    # Pista conocida de la instancia (URL /odoo/sales-teams/4 = FABRICA SOFTWARE)
    if "Fábrica de Software" not in resolved:
        try:
            tdf = search_read(
                "crm.team",
                ["|", ("id", "=", 4), ("name", "ilike", "FABRICA")],
                ["id", "name", "active"],
                limit=20,
                context={"active_test": False},
            )
            for _, row in tdf.iterrows():
                linea = linea_from_team_name(row["name"]) or (
                    "Fábrica de Software" if int(row["id"]) == 4 else None
                )
                if linea == "Fábrica de Software":
                    resolved[linea] = {
                        "id": int(row["id"]),
                        "name": str(row["name"]),
                        "active": bool(row.get("active", True)),
                        "via": "crm.team.id/hint",
                    }
                    break
        except Exception:
            pass
    return resolved


@st.cache_data(ttl=600, show_spinner=False)
def resolve_linea_teams() -> dict:
    """Resuelve id/nombre de cada equipo. Primero crm.team; si falla,
    descubre desde read_group de OV (+ hint id=4 para Fábrica)."""
    resolved = {}
    ctx = {"active_test": False}

    # 1) Listar TODOS los equipos visibles y mapear por nombre normalizado
    try:
        all_teams = search_read(
            "crm.team", [], ["id", "name", "active"],
            order="name", context=ctx,
        )
    except Exception:
        all_teams = pd.DataFrame()
    if not all_teams.empty:
        for _, row in all_teams.iterrows():
            linea = linea_from_team_name(row["name"])
            if linea and linea not in resolved:
                resolved[linea] = {
                    "id": int(row["id"]),
                    "name": str(row["name"]),
                    "active": bool(row.get("active", True)),
                    "via": "crm.team",
                }

    # 2) Búsqueda explícita por cada nombre canónico
    for linea, nombre in LINEA_TEAM.items():
        if linea in resolved:
            continue
        try:
            df = search_read(
                "crm.team",
                ["|", ("name", "=ilike", nombre), ("name", "ilike", nombre.split()[0])],
                ["id", "name", "active"],
                limit=20,
                context=ctx,
            )
        except Exception:
            df = pd.DataFrame()
        if not df.empty:
            target = norm_name(nombre)
            best = None
            for _, row in df.iterrows():
                if norm_name(row["name"]) == target or linea_from_team_name(row["name"]) == linea:
                    best = row
                    break
            if best is None and linea == "Fábrica de Software":
                # Cualquier resultado con FABRICA en el nombre
                for _, row in df.iterrows():
                    if "fabrica" in norm_name(row["name"]):
                        best = row
                        break
            if best is not None:
                resolved[linea] = {
                    "id": int(best["id"]),
                    "name": str(best["name"]),
                    "active": bool(best.get("active", True)),
                    "via": "crm.team.search",
                }

    # 3) Completar desde OV (read_group) + hint id=4
    from_orders = discover_teams_from_orders()
    for linea, info in from_orders.items():
        if linea not in resolved:
            resolved[linea] = info

    # 4) IDs fijos de Firefly si el usuario API no puede leer crm.team
    for linea, hint in KNOWN_TEAMS.items():
        if linea not in resolved:
            resolved[linea] = {**hint, "active": True, "via": "id conocido"}
    return resolved


@st.cache_data(ttl=600, show_spinner=False)
def team_id_to_linea_map() -> dict:
    """Mapa {team_id:int → línea} para clasificar OV aunque name_get falle."""
    resolved = resolve_linea_teams()
    return {int(v["id"]): k for k, v in resolved.items()}


def team_id_for_linea(teams_df: pd.DataFrame, linea: str) -> int | None:
    resolved = resolve_linea_teams()
    if linea in resolved:
        return resolved[linea]["id"]
    if teams_df is None or teams_df.empty:
        return None
    target = norm_name(LINEA_TEAM.get(linea, ""))
    if not target:
        return None
    for _, row in teams_df.iterrows():
        n = norm_name(row["name"])
        if n == target or linea_from_team_name(row["name"]) == linea:
            return int(row["id"])
    return None


def all_team_ids(teams_df: pd.DataFrame) -> list[int]:
    return [tid for tid in (team_id_for_linea(teams_df, l) for l in LINEA_TEAM) if tid]


@st.cache_data(ttl=600, show_spinner=False)
def company_currency_id() -> int | None:
    """Moneda de la compañía actual (COP en Firefly)."""
    try:
        companies = search_read("res.company", [], ["currency_id"], limit=1)
        if companies.empty:
            return None
        return int(m2o_id(companies["currency_id"]).iloc[0] or 0) or None
    except Exception:
        return None


@st.cache_data(ttl=600, show_spinner=False)
def lookup_fx_rate(currency_id: int, date_str: str, company_id: int | None) -> float | None:
    """Busca TRM en res.currency.rate. Devuelve rate compañía→moneda (igual que sale.order.currency_rate)."""
    if not currency_id or not date_str:
        return None
    domain = [
        ("currency_id", "=", currency_id),
        ("name", "<=", date_str[:10]),
    ]
    if company_id:
        domain = domain + ["|", ("company_id", "=", False), ("company_id", "=", company_id)]
    try:
        rates = search_read(
            "res.currency.rate", domain,
            pick_fields("res.currency.rate", ["name", "rate", "company_rate", "inverse_company_rate"]),
            order="name desc", limit=1,
        )
    except Exception:
        return None
    if rates.empty:
        return None
    row = rates.iloc[0]
    # Preferir company_rate (moneda extranjera por 1 unidad de moneda compañía),
    # que es la misma convención que sale.order.currency_rate.
    for col in ("company_rate", "rate"):
        if col in row and pd.notna(row[col]) and float(row[col]) not in (0.0, 1.0):
            return float(row[col])
    if "inverse_company_rate" in row and pd.notna(row["inverse_company_rate"]):
        inv = float(row["inverse_company_rate"])
        if inv not in (0.0, 1.0):
            return 1.0 / inv
    return None


def amount_untaxed_company_series(df: pd.DataFrame) -> tuple[pd.Series, pd.Series]:
    """Convierte amount_untaxed a moneda compañía: amount / currency_rate.

    Si la OV está en USD y currency_rate es 1 (sin TRM), intenta res.currency.rate.
    Devuelve (montos_cop, alerta_por_fila) donde alerta=True = no se pudo convertir.
    """
    if df.empty or "amount_untaxed" not in df.columns:
        return pd.Series(dtype=float), pd.Series(dtype=bool)

    company_cur = company_currency_id()
    amounts = []
    alerts = []
    for _, row in df.iterrows():
        untaxed = float(row.get("amount_untaxed") or 0.0)
        cur_id = None
        if "currency_id" in df.columns:
            raw = row.get("currency_id")
            cur_id = raw[0] if isinstance(raw, (list, tuple)) else raw
            if cur_id is False:
                cur_id = None
        rate = float(row.get("currency_rate") or 0.0) if "currency_rate" in df.columns else 0.0
        same_currency = (not cur_id) or (company_cur and int(cur_id) == int(company_cur))

        if same_currency or untaxed == 0.0:
            amounts.append(untaxed)
            alerts.append(False)
            continue

        # rate≈1 con moneda extranjera ⇒ Odoo no tenía TRM al confirmar
        needs_lookup = (not rate) or abs(rate - 1.0) < 1e-12
        if needs_lookup:
            date_str = str(row.get("date_order") or "")[:10]
            company_id = None
            if "company_id" in df.columns:
                raw_c = row.get("company_id")
                company_id = raw_c[0] if isinstance(raw_c, (list, tuple)) else raw_c
                if company_id is False:
                    company_id = None
            fetched = lookup_fx_rate(int(cur_id), date_str, int(company_id) if company_id else None)
            if fetched:
                rate = fetched
                needs_lookup = False

        if rate and not needs_lookup:
            amounts.append(untaxed / rate)
            alerts.append(False)
        else:
            # Sin TRM: dejamos el número original y marcamos alerta (USD 1100 ≠ COP)
            amounts.append(untaxed)
            alerts.append(True)

    return pd.Series(amounts, index=df.index), pd.Series(alerts, index=df.index)


@st.cache_data(ttl=600, show_spinner="Cargando metas por línea...")
def load_metas_lineas() -> pd.DataFrame:
    try:
        df = pd.read_csv("data/metas_lineas.csv")
        df["linea"] = df["linea"].str.strip()
        return df
    except FileNotFoundError:
        return pd.DataFrame(columns=["linea", "meta_anual"])


@st.cache_data(ttl=600, show_spinner="Cargando costos fijos por línea...")
def load_costos_fijos() -> pd.DataFrame:
    try:
        df = pd.read_csv("data/costos_fijos.csv")
        df["linea"] = df["linea"].str.strip()
        return df
    except FileNotFoundError:
        return pd.DataFrame(columns=["linea", "persona", "costo_mensual"])


# ─────────────────────────────────────────────
# CRM / ventas / facturas
# ─────────────────────────────────────────────
def _linea_or_domain(team_ids: list[int], fields: set[str]) -> list:
    """OR: equipo de venta O service_line de las 3 líneas O staff_request."""
    clauses: list = []
    n_or = 0
    if team_ids:
        clauses += [("team_id", "in", team_ids)]
        n_or += 1
    if "service_line" in fields:
        clauses += [("service_line", "in", list(SERVICE_TO_LINEA))]
        n_or += 1
    if "staff_request_id" in fields:
        clauses += [("staff_request_id", "!=", False)]
        n_or += 1
    if not clauses:
        return []
    return ["|"] * (n_or - 1) + clauses


@st.cache_data(ttl=600, show_spinner="Cargando leads y pipeline...")
def load_leads_full(date_from: str, date_to: str, team_ids: list[int]) -> pd.DataFrame:
    domain = [
        ("create_date", ">=", date_from),
        ("create_date", "<=", f"{date_to} 23:59:59"),
        "|", ("active", "=", True), ("active", "=", False),
    ]
    if team_ids:
        domain.append(("team_id", "in", team_ids))
    fields = pick_fields(
        "crm.lead",
        ["name", "create_date", "date_closed", "date_deadline", "user_id", "team_id",
         "source_id", "expected_revenue", "probability", "active", "type", "won_status"],
    )
    df = search_read("crm.lead", domain, fields, order="create_date")
    if df.empty:
        return df
    df["create_date"] = pd.to_datetime(df["create_date"])
    df["mes"] = df["create_date"].dt.to_period("M").astype(str)
    df["vendedor"] = m2o_name(df["user_id"]) if "user_id" in df else "Sin asignar"
    df["equipo"] = m2o_name(df["team_id"]) if "team_id" in df else "Sin asignar"
    df["origen"] = m2o_name(df["source_id"]) if "source_id" in df else "Sin asignar"
    df["linea"] = classify_linea(df)
    df["estado"] = df["won_status"].map({"won": "Ganada", "lost": "Perdida", "pending": "Abierta"})
    return df


@st.cache_data(ttl=600, show_spinner="Cargando oportunidades ganadas (por date_closed)...")
def load_won_by_closed(date_from: str, date_to: str, team_ids: list[int]) -> pd.DataFrame:
    """Oportunidades ganadas · mes = date_closed (fecha en que se marcó Ganado).

    Regla única del tablero para dinero/cierres CRM:
      - solo won_status=won
      - valor = expected_revenue
      - mes = date_closed (cuando se ganó)
    """
    domain = [
        ("type", "=", "opportunity"),
        ("won_status", "=", "won"),
        ("date_closed", ">=", date_from),
        ("date_closed", "<=", f"{date_to} 23:59:59"),
        "|", ("active", "=", True), ("active", "=", False),
    ]
    if team_ids:
        domain.append(("team_id", "in", team_ids))
    fields = pick_fields(
        "crm.lead",
        ["name", "create_date", "date_closed", "user_id", "team_id", "partner_id",
         "expected_revenue", "source_id", "won_status"],
    )
    try:
        df = search_read("crm.lead", domain, fields, order="date_closed")
    except Exception:
        return pd.DataFrame()
    if df.empty:
        return df
    df["date_closed"] = pd.to_datetime(df.get("date_closed"), errors="coerce")
    df["create_date"] = pd.to_datetime(df.get("create_date"), errors="coerce")
    df = df[df["date_closed"].notna()].copy()
    if df.empty:
        return df
    df["mes"] = df["date_closed"].dt.to_period("M").astype(str)
    df["vendedor"] = m2o_name(df["user_id"]) if "user_id" in df else "Sin asignar"
    df["equipo"] = m2o_name(df["team_id"]) if "team_id" in df else "Sin asignar"
    df["equipo_id"] = m2o_id(df["team_id"]) if "team_id" in df else None
    df["cliente"] = m2o_name(df["partner_id"]) if "partner_id" in df else "Sin asignar"
    df["origen"] = m2o_name(df["source_id"]) if "source_id" in df else "Sin asignar"
    df["linea"] = classify_linea(df)
    df["expected_revenue"] = pd.to_numeric(df.get("expected_revenue", 0), errors="coerce").fillna(0.0)
    df["opp_won_status"] = "won"
    return df


@st.cache_data(ttl=600, show_spinner="Cargando oportunidades ganadas...")
def load_won(date_from: str, date_to: str, team_ids: list[int]) -> pd.DataFrame:
    """Alias: ganadas por date_closed (fecha en que se marcó Ganado)."""
    return load_won_by_closed(date_from, date_to, team_ids)


@st.cache_data(ttl=600, show_spinner="Cargando oportunidades ganadas (por create_date)...")
def load_won_by_create(date_from: str, date_to: str, team_ids: list[int]) -> pd.DataFrame:
    """Oportunidades ganadas · mes = create_date (referencia / legacy)."""
    domain = [
        ("type", "=", "opportunity"),
        ("won_status", "=", "won"),
        ("create_date", ">=", date_from),
        ("create_date", "<=", f"{date_to} 23:59:59"),
        "|", ("active", "=", True), ("active", "=", False),
    ]
    if team_ids:
        domain.append(("team_id", "in", team_ids))
    fields = pick_fields(
        "crm.lead",
        ["name", "create_date", "date_closed", "user_id", "team_id", "partner_id",
         "expected_revenue", "source_id", "won_status"],
    )
    try:
        df = search_read("crm.lead", domain, fields, order="create_date")
    except Exception:
        return pd.DataFrame()
    if df.empty:
        return df
    df["create_date"] = pd.to_datetime(df["create_date"], errors="coerce")
    df["date_closed"] = pd.to_datetime(df.get("date_closed"), errors="coerce")
    df = df[df["create_date"].notna()].copy()
    if df.empty:
        return df
    df["mes"] = df["create_date"].dt.to_period("M").astype(str)
    df["vendedor"] = m2o_name(df["user_id"]) if "user_id" in df else "Sin asignar"
    df["equipo"] = m2o_name(df["team_id"]) if "team_id" in df else "Sin asignar"
    df["equipo_id"] = m2o_id(df["team_id"]) if "team_id" in df else None
    df["cliente"] = m2o_name(df["partner_id"]) if "partner_id" in df else "Sin asignar"
    df["origen"] = m2o_name(df["source_id"]) if "source_id" in df else "Sin asignar"
    df["linea"] = classify_linea(df)
    df["expected_revenue"] = pd.to_numeric(df.get("expected_revenue", 0), errors="coerce").fillna(0.0)
    df["opp_won_status"] = "won"
    return df


@st.cache_data(ttl=600, show_spinner="Cargando pipeline abierto (proyección)...")
def load_open_pipeline(team_ids: list[int]) -> pd.DataFrame:
    """Oportunidades abiertas con fecha de cierre esperada — proyección real, no promedio."""
    domain = [
        ("type", "=", "opportunity"),
        ("won_status", "=", "pending"),
        ("active", "=", True),
    ]
    if team_ids:
        domain.append(("team_id", "in", team_ids))
    fields = pick_fields(
        "crm.lead",
        ["name", "date_deadline", "user_id", "team_id", "partner_id",
         "expected_revenue", "probability", "source_id"],
    )
    df = search_read("crm.lead", domain, fields, order="date_deadline")
    if df.empty:
        return df
    df["date_deadline"] = pd.to_datetime(df["date_deadline"], errors="coerce")
    df["mes"] = df["date_deadline"].dt.to_period("M").astype(str)
    df["vendedor"] = m2o_name(df["user_id"])
    df["equipo"] = m2o_name(df["team_id"])
    df["cliente"] = m2o_name(df["partner_id"])
    df["linea"] = classify_linea(df)
    return df


@st.cache_data(ttl=600, show_spinner="Cargando órdenes de venta...")
def load_sales(date_from: str, date_to: str, team_ids: list[int],
               _v: int = _DATA_VERSION) -> pd.DataFrame:
    """OV confirmadas. Montos s/imp. en moneda compañía (COP).

    IMPORTANTE: NO filtramos por team_id / team_id.name en el dominio.
    Buscar por team_id.name aplica reglas de crm.team y Oculta FABRICA SOFTWARE
    si el usuario API no puede leer ese equipo. En cambio leemos TODAS las OV
    confirmadas del período y clasificamos en cliente con el nombre del many2one.
    Solo pasan al tablero team_id ∈ {4,6,11} (o sin equipo + service_line).
    """
    del team_ids, _v
    domain = [
        ("date_order", ">=", date_from),
        ("date_order", "<=", f"{date_to} 23:59:59"),
        ("state", "in", ["sale", "done"]),
    ]
    fields = pick_fields(
        "sale.order",
        ["name", "date_order", "partner_id", "user_id", "team_id",
         "amount_untaxed", "amount_total", "currency_id", "currency_rate",
         "company_id", "service_line", "staff_request_id",
         "invoice_ids", "opportunity_id"],
    )
    try:
        df = search_read("sale.order", domain, fields, order="date_order")
    except Exception:
        fields = ["name", "date_order", "partner_id", "user_id", "team_id",
                  "amount_untaxed", "amount_total", "currency_id", "currency_rate",
                  "invoice_ids"]
        df = search_read("sale.order", domain, fields, order="date_order")

    if df.empty:
        return df

    df["date_order"] = pd.to_datetime(df["date_order"])
    df["mes"] = df["date_order"].dt.to_period("M").astype(str)
    df["vendedor"] = m2o_name(df["user_id"]) if "user_id" in df else "Sin asignar"
    df["equipo"] = m2o_name(df["team_id"]) if "team_id" in df else "Sin asignar"
    df["equipo_id"] = m2o_id(df["team_id"]) if "team_id" in df else None
    df["cliente"] = m2o_name(df["partner_id"]) if "partner_id" in df else "Sin asignar"
    df["moneda"] = m2o_name(df["currency_id"]) if "currency_id" in df else "COP"
    df["linea"] = classify_linea(df)

    untaxed = pd.to_numeric(df.get("amount_untaxed", 0), errors="coerce").fillna(0.0)
    rate = pd.to_numeric(df["currency_rate"], errors="coerce") if "currency_rate" in df else pd.Series(1.0, index=df.index)
    rate = rate.replace(0, pd.NA).fillna(1.0)
    company_cur = company_currency_id()
    cur_ids = m2o_id(df["currency_id"]) if "currency_id" in df else pd.Series([None] * len(df), index=df.index)
    same_cur = cur_ids.isna() | (cur_ids.astype("Int64") == company_cur) if company_cur else cur_ids.isna()
    foreign_without_rate = (~same_cur) & (rate.sub(1.0).abs() < 1e-12)
    df["amount_untaxed_company"] = untaxed.where(same_cur | foreign_without_rate, untaxed / rate)
    df.loc[foreign_without_rate, "amount_untaxed_company"] = untaxed.loc[foreign_without_rate]
    df["fx_sin_trm"] = foreign_without_rate.fillna(False)

    excl = _mask_equipo_excluido(df)
    meta = {}
    if excl.any():
        scol = "amount_untaxed_company" if "amount_untaxed_company" in df.columns else "amount_untaxed"
        meta = {
            "excluidas_ov": int(excl.sum()),
            "excluidas_monto": float(pd.to_numeric(df.loc[excl, scol], errors="coerce").fillna(0).sum()),
            "excluidas_equipos": (
                df.loc[excl].groupby(df.loc[excl, "equipo"].astype(str))[scol]
                .sum()
                .round(0)
                .astype(int)
                .to_dict()
                if "equipo" in df.columns else {}
            ),
        }
    out = gate_lineas_tablero(df)
    out.attrs.update(meta)
    return out


PRODUCT_LINE_TYPES = (
    "product",
    "rounding",
    "non_deductible_product",
    "non_deductible_product_total",
)
INCOME_ACCOUNT_TYPES = ("income", "income_other")


@st.cache_data(ttl=600, show_spinner="Cargando líneas de facturas...")
def load_invoices(date_from: str, date_to: str, team_ids: list[int],
                  extra_ids: list[int] | None = None,
                  _v: int = _DATA_VERSION) -> pd.DataFrame:
    """Facturado desde account.move.line (no el encabezado account.move).

    Misma fórmula que Odoo 19 en `_compute_amount`:
    amount_untaxed_signed = −Σ balance de líneas display_type ∈ product/rounding/…
    `balance` ya está en moneda compañía (COP) a la TRM de la factura.
    Clasifica por team_id del asiento. `extra_ids` se ignora.
    """
    del extra_ids, team_ids, _v
    line_fields = pick_fields(
        "account.move.line",
        ["move_id", "name", "invoice_date", "move_type", "parent_state",
         "display_type", "account_type", "account_id",
         "balance", "amount_currency", "currency_id", "partner_id"],
    )
    domain = [
        ("parent_state", "=", "posted"),
        ("move_type", "in", ["out_invoice", "out_refund", "out_receipt"]),
        ("invoice_date", ">=", date_from),
        ("invoice_date", "<=", date_to),
    ]
    if "display_type" in (set(line_fields) | available_fields("account.move.line")):
        domain.append(("display_type", "in", list(PRODUCT_LINE_TYPES)))
    try:
        df = search_read("account.move.line", domain, line_fields, order="invoice_date")
    except Exception:
        domain = [d for d in domain if not (isinstance(d, (list, tuple)) and d[0] == "display_type")]
        df = search_read("account.move.line", domain, line_fields, order="invoice_date")
        if not df.empty and "display_type" in df.columns:
            df = df[df["display_type"].isin(PRODUCT_LINE_TYPES)].copy()
        elif not df.empty and "account_type" in df.columns:
            df = df[df["account_type"].isin(INCOME_ACCOUNT_TYPES)].copy()

    if df.empty:
        return df

    if "display_type" in df.columns:
        df = df[df["display_type"].isin(PRODUCT_LINE_TYPES)].copy()
    elif "account_type" in df.columns:
        df = df[df["account_type"].isin(INCOME_ACCOUNT_TYPES)].copy()

    if df.empty:
        return df

    df["move_db_id"] = m2o_id(df["move_id"]) if "move_id" in df.columns else None
    move_ids = sorted({int(i) for i in df["move_db_id"].dropna().unique()}) if "move_db_id" in df.columns else []
    moves = (
        search_read(
            "account.move",
            [("id", "in", move_ids)],
            pick_fields(
                "account.move",
                ["name", "team_id", "invoice_user_id", "partner_id",
                 "currency_id", "invoice_date", "move_type"],
            ),
        )
        if move_ids else pd.DataFrame()
    )
    if not moves.empty:
        moves = moves.rename(columns={"id": "move_db_id", "name": "move_name"})
        keep = [c for c in ("move_db_id", "move_name", "team_id", "invoice_user_id") if c in moves.columns]
        df = df.merge(moves[keep], on="move_db_id", how="left")
        df["name"] = df["move_name"] if "move_name" in df.columns else m2o_name(df["move_id"])
        df["team_id"] = df["team_id"] if "team_id" in df.columns else None
    else:
        df["name"] = m2o_name(df["move_id"]) if "move_id" in df.columns else ""

    date_col = "invoice_date" if "invoice_date" in df.columns else None
    if date_col:
        df["invoice_date"] = pd.to_datetime(df[date_col])
        df["mes"] = df["invoice_date"].dt.to_period("M").astype(str)
    df["equipo"] = m2o_name(df["team_id"]) if "team_id" in df.columns else "Sin asignar"
    df["equipo_id"] = m2o_id(df["team_id"]) if "team_id" in df.columns else None
    df["moneda"] = m2o_name(df["currency_id"]) if "currency_id" in df.columns else "COP"
    df["vendedor"] = m2o_name(df["invoice_user_id"]) if "invoice_user_id" in df.columns else "Sin asignar"
    df["cliente"] = m2o_name(df["partner_id"]) if "partner_id" in df.columns else "Sin asignar"

    # Igual que account.move._compute_amount: amount_untaxed_signed = −Σ balance
    bal = pd.to_numeric(df.get("balance", 0), errors="coerce").fillna(0.0)
    amt_cur = pd.to_numeric(df.get("amount_currency", 0), errors="coerce").fillna(0.0)
    df["amount_untaxed_signed"] = -bal
    df["amount_untaxed_in_currency_signed"] = -amt_cur

    df["linea"] = df["equipo"].apply(linea_from_team_name)
    if "equipo_id" in df.columns:
        id_map = _team_id_linea_lookup()
        by_id = pd.to_numeric(df["equipo_id"], errors="coerce").map(
            lambda i: id_map.get(int(i)) if pd.notna(i) else None
        )
        df["linea"] = df["linea"].where(df["linea"].notna(), by_id)
    df["linea"] = df["linea"].fillna("Sin línea")
    return gate_lineas_tablero(df)


def invoice_ids_from_sales(sales: pd.DataFrame) -> list[int]:
    if sales.empty or "invoice_ids" not in sales.columns:
        return []
    ids: set[int] = set()
    for raw in sales["invoice_ids"]:
        if isinstance(raw, list):
            ids.update(int(i) for i in raw)
    return sorted(ids)


# ─────────────────────────────────────────────
# Staff: solicitudes + suscripciones + renovaciones
# ─────────────────────────────────────────────
@st.cache_data(ttl=600, show_spinner="Cargando solicitudes de Staff (firefly_staffing)...")
def load_staffing_requests():
    cols = [
        "name", "partner_id", "role_id", "resource_partner_id", "state",
        "date_start", "date_end", "monthly_amount_company_currency",
        "purchase_amount_company_currency", "margin_company_currency",
        "user_id", "crm_lead_id", "current_subscription_id",
    ]
    if "firefly.staffing.request" not in _models_exist(("firefly.staffing.request",)):
        return pd.DataFrame(columns=cols), (
            "El módulo `firefly_staffing` no está disponible en esta base. "
            "Las plazas se calculan con suscripciones (sale.order)."
        )
    fields = pick_fields("firefly.staffing.request", cols)
    try:
        df = search_read(
            "firefly.staffing.request",
            [("state", "in", ["confirmed", "done", "profile"])],
            fields,
            order="date_start desc",
        )
    except Exception as e:
        return pd.DataFrame(columns=cols), f"No se pudo leer firefly.staffing.request: {e}"
    if df.empty:
        return df, None
    df["cliente"] = m2o_name(df["partner_id"])
    df["rol"] = m2o_name(df["role_id"]) if "role_id" in df else "Sin rol"
    df["recurso"] = m2o_name(df["resource_partner_id"]) if "resource_partner_id" in df else "Sin recurso"
    df["responsable"] = m2o_name(df["user_id"]) if "user_id" in df else "Sin asignar"
    df["date_start"] = pd.to_datetime(df["date_start"], errors="coerce")
    df["date_end"] = pd.to_datetime(df["date_end"], errors="coerce")
    for col in ("monthly_amount_company_currency", "purchase_amount_company_currency",
                "margin_company_currency"):
        if col not in df:
            df[col] = 0.0
        df[col] = pd.to_numeric(df[col], errors="coerce").fillna(0.0)
    return df, None


@st.cache_data(ttl=600, show_spinner="Cargando historial de renovaciones Staff...")
def load_staffing_renewals(date_from: str, date_to: str):
    cols = ["date", "event_type", "staff_request_id", "subscription_id", "notes", "user_id"]
    if "firefly.staffing.history" not in _models_exist(("firefly.staffing.history",)):
        return pd.DataFrame(columns=cols), None
    try:
        df = search_read(
            "firefly.staffing.history",
            [
                ("event_type", "=", "renewal"),
                ("date", ">=", date_from),
                ("date", "<=", f"{date_to} 23:59:59"),
            ],
            pick_fields("firefly.staffing.history", cols),
            order="date",
        )
    except Exception as e:
        return pd.DataFrame(columns=cols), f"No se pudo leer firefly.staffing.history: {e}"
    if df.empty:
        return df, None
    df["date"] = pd.to_datetime(df["date"])
    df["mes"] = df["date"].dt.to_period("M").astype(str)
    df["staff"] = m2o_name(df["staff_request_id"]) if "staff_request_id" in df else ""
    df["usuario"] = m2o_name(df["user_id"]) if "user_id" in df else ""
    return df, None


# ── Staff vía firefly_sale_staff (sale.order service_line=staff) ─────────

_STAFF_STATE_RANK = {
    "3_progress": 0, "4_paused": 1, "6_churn": 2, "5_renewed": 3,
    "confirmed": 0, "done": 2,
}


def _staff_one_per_chain(df: pd.DataFrame) -> pd.DataFrame:
    """Una fila por cadena de contrato (origin_order_id); prioriza en progreso."""
    if df is None or df.empty or "chain_id" not in df.columns:
        return df if df is not None else pd.DataFrame()
    out = df.copy()
    if "subscription_state" in out.columns:
        out["_rank"] = out["subscription_state"].map(_STAFF_STATE_RANK).fillna(9)
    elif "state" in out.columns:
        out["_rank"] = out["state"].map(_STAFF_STATE_RANK).fillna(9)
    else:
        out["_rank"] = 5
    out = out.sort_values(["chain_id", "_rank", "id"] if "id" in out.columns else ["chain_id", "_rank"])
    return out.drop_duplicates(subset=["chain_id"], keep="first").drop(columns=["_rank"], errors="ignore")


def staff_vigente_mask(df: pd.DataFrame, as_of=None) -> pd.Series:
    """Vigencia contractual: start ≤ as_of ≤ end (end vacío = sin tope).

    Misma regla que `firefly_sale_staff` al buscar contratos activos para OC.
    Sin `start_date` la fila NO cuenta (no abrir el filtro).

    Además: la OV debe existir ya en `as_of` (`date_order` / `create_date` ≤ corte).
    Evita contar inicios retroactivos (p. ej. DECEVAL start 12/09 creada el 22/10).
    """
    if df is None or df.empty:
        return pd.Series(dtype=bool)
    as_of = pd.Timestamp(as_of).normalize() if as_of is not None else pd.Timestamp.today().normalize()
    start_col = "date_start" if "date_start" in df.columns else (
        "start_date" if "start_date" in df.columns else None
    )
    end_col = "date_end" if "date_end" in df.columns else (
        "end_date" if "end_date" in df.columns else None
    )
    if start_col is None:
        # Sin fecha de inicio no podemos afirmar vigencia → excluir.
        return pd.Series(False, index=df.index)
    start = pd.to_datetime(df[start_col], errors="coerce").dt.normalize()
    started = start.notna() & (start <= as_of)
    if end_col is None:
        vigente = started
    else:
        end = pd.to_datetime(df[end_col], errors="coerce").dt.normalize()
        not_ended = end.isna() | (end >= as_of)
        vigente = started & not_ended

    # Documento comercial ya creado/confirmado a la fecha de corte.
    doc = None
    if "date_order" in df.columns:
        doc = pd.to_datetime(df["date_order"], errors="coerce").dt.normalize()
    if "create_date" in df.columns:
        created = pd.to_datetime(df["create_date"], errors="coerce").dt.normalize()
        doc = created if doc is None else doc.fillna(created)
    if doc is not None:
        existente = doc.notna() & (doc <= as_of)
        vigente = vigente & existente
    return vigente


def staff_active_state_mask(df: pd.DataFrame) -> pd.Series:
    """En progreso / Pausada. Prefiere subscription_state; fallback a state remapeado."""
    if df is None or df.empty:
        return pd.Series(dtype=bool)
    if "subscription_state" in df.columns:
        sub = df["subscription_state"].fillna("").astype(str)
        return sub.isin(SUB_ACTIVE_STATES)
    if "state" in df.columns:
        return df["state"].isin(STAFF_ACTIVE_STATES)
    return pd.Series(False, index=df.index)


def staff_active_today(df: pd.DataFrame, as_of=None) -> pd.DataFrame:
    """Plazas activas a `as_of`: estado En progreso/Pausada + vigencia start/end.

    Alineado con el dominio del cron de OC en firefly_sale_staff:
      subscription_state in (3_progress, 4_paused)
      start_date <= hoy
      end_date vacío o >= hoy
    Una fila por cadena (`chain_id`).
    """
    if df is None or df.empty:
        return pd.DataFrame()
    out = df.loc[staff_active_state_mask(df)].copy()
    if out.empty:
        return out
    out = out.loc[staff_vigente_mask(out, as_of=as_of)]
    return _staff_one_per_chain(out)


def count_staff_plazas_activas(df: pd.DataFrame, as_of=None) -> int:
    """Cuenta plazas (cadenas) activas a `as_of`."""
    act = staff_active_today(df, as_of=as_of)
    if act.empty:
        return 0
    if "chain_id" in act.columns:
        return int(act["chain_id"].nunique())
    return int(len(act))


@st.cache_data(ttl=600, show_spinner="Cargando plazas Staff (sale.order · firefly_sale_staff)...")
def load_staff_sale_orders():
    """Plazas Staff desde suscripciones `service_line=staff` (módulo firefly_sale_staff).

    Reemplaza `firefly.staffing.request`. Columnas normalizadas para cobertura/P&L:
      date_start/date_end, state (confirmed|done), monthly/purchase*_company_currency.
    """
    have = available_fields("sale.order")
    if "service_line" not in have:
        return pd.DataFrame(), (
            "sale.order no tiene `service_line`. Instala l10n_co_firefly_project / firefly_sale_staff."
        )
    wanted = [
        "name", "partner_id", "user_id", "team_id", "state", "subscription_state",
        "start_date", "end_date", "next_invoice_date", "origin_order_id", "service_line",
        "recurring_monthly", "amount_untaxed", "currency_id", "currency_rate",
        "staff_role_id", "staff_profile", "staff_resource_partner_id",
        "staff_purchase_amount", "staff_purchase_currency_id",
        "plan_id", "is_subscription", "date_order", "create_date",
    ]
    fields = pick_fields("sale.order", wanted)
    domain = [("service_line", "=", "staff")]
    try:
        df = search_read(
            "sale.order", domain, fields,
            context={"active_test": False},
            order="start_date desc",
        )
    except Exception as e:
        return pd.DataFrame(), f"No se pudo leer sale.order Staff: {e}"
    if df.empty:
        return df, None

    df["cliente"] = m2o_name(df["partner_id"]) if "partner_id" in df else "Sin asignar"
    df["responsable"] = m2o_name(df["user_id"]) if "user_id" in df else "Sin asignar"
    df["equipo"] = m2o_name(df["team_id"]) if "team_id" in df else "Sin asignar"
    df["equipo_id"] = m2o_id(df["team_id"]) if "team_id" in df else None
    df["rol"] = m2o_name(df["staff_role_id"]) if "staff_role_id" in df else "Sin rol"
    df["recurso"] = (
        m2o_name(df["staff_resource_partner_id"])
        if "staff_resource_partner_id" in df else "Sin recurso"
    )
    df["start_date"] = pd.to_datetime(df.get("start_date"), errors="coerce")
    df["end_date"] = pd.to_datetime(df.get("end_date"), errors="coerce")
    df["date_start"] = df["start_date"]
    df["date_end"] = df["end_date"]
    if "next_invoice_date" in df.columns:
        df["next_invoice_date"] = pd.to_datetime(df["next_invoice_date"], errors="coerce")
    if "date_order" in df.columns:
        df["date_order"] = pd.to_datetime(df["date_order"], errors="coerce")
    if "create_date" in df.columns:
        df["create_date"] = pd.to_datetime(df["create_date"], errors="coerce")

    # Cadena = 1 plaza comercial
    origin = m2o_id(df["origin_order_id"]) if "origin_order_id" in df else pd.Series([pd.NA] * len(df))
    ids = pd.to_numeric(df.get("id"), errors="coerce")
    df["chain_id"] = origin.fillna(ids).astype("Int64")

    # Estado compatible con coverage: confirmed = activa, done = cerrada/histórica
    sub_st = df.get("subscription_state", pd.Series([None] * len(df))).fillna("").astype(str)
    df["state"] = "other"
    df.loc[sub_st.isin(SUB_ACTIVE_STATES), "state"] = "confirmed"
    df.loc[sub_st.isin(("6_churn", "5_renewed")), "state"] = "done"

    # Ingreso mensual COP (recurring_monthly)
    mrr = pd.to_numeric(df.get("recurring_monthly", 0), errors="coerce").fillna(0.0)
    untaxed = pd.to_numeric(df.get("amount_untaxed", 0), errors="coerce").fillna(0.0)
    ingreso = mrr.where(mrr > 0, untaxed)
    rate = pd.to_numeric(df.get("currency_rate", 1), errors="coerce").replace(0, pd.NA).fillna(1.0)
    company_cur = company_currency_id()
    cur_ids = m2o_id(df["currency_id"]) if "currency_id" in df else pd.Series([None] * len(df))
    if company_cur:
        same_cur = cur_ids.isna() | (cur_ids.astype("Int64") == company_cur)
        foreign_flat = (~same_cur) & (rate.sub(1.0).abs() < 1e-12)
        df["monthly_amount_company_currency"] = ingreso.where(same_cur | foreign_flat, ingreso / rate)
        df.loc[foreign_flat, "monthly_amount_company_currency"] = ingreso.loc[foreign_flat]
    else:
        df["monthly_amount_company_currency"] = ingreso

    # Costo proveedor COP (staff_purchase_amount)
    purchase = pd.to_numeric(df.get("staff_purchase_amount", 0), errors="coerce").fillna(0.0)
    purch_cur = (
        m2o_id(df["staff_purchase_currency_id"])
        if "staff_purchase_currency_id" in df
        else pd.Series([None] * len(df))
    )
    if company_cur:
        same_p = purch_cur.isna() | (purch_cur.astype("Int64") == company_cur)
        same_as_so = (
            purch_cur.notna() & cur_ids.notna()
            & (purch_cur.astype("Int64") == cur_ids.astype("Int64"))
        )
        costo = purchase.copy()
        convert = (~same_p) & same_as_so & (rate.sub(1.0).abs() >= 1e-12)
        costo.loc[convert] = (purchase / rate).loc[convert]
        # Misma moneda compañía o sin conversión posible: valor nominal
        df["purchase_amount_company_currency"] = costo
    else:
        df["purchase_amount_company_currency"] = purchase

    df["margin_company_currency"] = (
        df["monthly_amount_company_currency"] - df["purchase_amount_company_currency"]
    )
    df["plan"] = m2o_name(df["plan_id"]) if "plan_id" in df else ""
    df["fuente_staff"] = "sale.order · firefly_sale_staff (service_line=staff)"
    return df, None


@st.cache_data(ttl=600, show_spinner="Cargando renovaciones Staff (firefly_sale_staff)...")
def load_staff_sale_renewals(date_from: str, date_to: str):
    """Renovaciones desde `firefly.sale.staff.history` (reemplaza firefly.staffing.history).

    Enriquece cada evento con montos de la OV nueva (para sumar al Vendido Staff).
    """
    model = "firefly.sale.staff.history"
    cols = ["date", "event_type", "staff_sale_order_id", "notes", "user_id", "old_value", "new_value"]
    if model not in _models_exist((model,)):
        # Fallback legacy
        return load_staffing_renewals(date_from, date_to)
    try:
        df = search_read(
            model,
            [
                ("event_type", "=", "renewal"),
                ("date", ">=", date_from),
                ("date", "<=", f"{date_to} 23:59:59"),
            ],
            pick_fields(model, cols),
            order="date",
        )
    except Exception as e:
        return pd.DataFrame(columns=cols), f"No se pudo leer {model}: {e}"
    if df.empty:
        return df, None
    df["date"] = pd.to_datetime(df["date"])
    df["mes"] = df["date"].dt.to_period("M").astype(str)
    df["staff"] = m2o_name(df["staff_sale_order_id"]) if "staff_sale_order_id" in df else ""
    df["usuario"] = m2o_name(df["user_id"]) if "user_id" in df else ""
    df["order_id"] = m2o_id(df["staff_sale_order_id"]) if "staff_sale_order_id" in df else pd.NA

    # Montos de la OV de renovación (valor a sumar al vendido).
    so_ids = sorted({int(i) for i in pd.to_numeric(df["order_id"], errors="coerce").dropna().unique()})
    so_cols = [
        "name", "amount_untaxed", "recurring_monthly",
        "start_date", "end_date", "date_order", "opportunity_id", "partner_id",
    ]
    sos = pd.DataFrame()
    if so_ids:
        try:
            sos = search_read(
                "sale.order",
                [("id", "in", so_ids)],
                pick_fields("sale.order", so_cols),
                context={"active_test": False},
            )
        except Exception:
            sos = pd.DataFrame()
    if not sos.empty:
        sos = sos.rename(columns={"id": "order_id", "name": "ov_name"})
        sos["order_id"] = pd.to_numeric(sos["order_id"], errors="coerce")
        sos["amount_untaxed"] = pd.to_numeric(sos.get("amount_untaxed", 0), errors="coerce").fillna(0.0)
        sos["recurring_monthly"] = pd.to_numeric(sos.get("recurring_monthly", 0), errors="coerce").fillna(0.0)
        sos["start_date"] = pd.to_datetime(sos.get("start_date"), errors="coerce")
        sos["end_date"] = pd.to_datetime(sos.get("end_date"), errors="coerce")
        sos["opp_id"] = m2o_id(sos["opportunity_id"]) if "opportunity_id" in sos.columns else pd.NA
        sos["cliente"] = m2o_name(sos["partner_id"]) if "partner_id" in sos.columns else ""
        keep = ["order_id", "ov_name", "amount_untaxed", "recurring_monthly",
                "start_date", "end_date", "opp_id", "cliente"]
        df = df.merge(sos[keep], on="order_id", how="left")
    else:
        df["ov_name"] = df.get("staff", "")
        df["amount_untaxed"] = 0.0
        df["recurring_monthly"] = 0.0
        df["start_date"] = pd.NaT
        df["end_date"] = pd.NaT
        df["opp_id"] = pd.NA
        df["cliente"] = ""
    return df, None


@st.cache_data(ttl=600, show_spinner="Cargando suscripciones de Staff...")
def load_subscriptions(team_id: int | None):
    wanted = [
        "name", "partner_id", "subscription_state", "state", "start_date", "end_date",
        "first_contract_date", "create_date", "origin_order_id", "team_id", "next_invoice_date",
        "recurring_monthly", "recurring_total", "plan_id", "staff_request_id", "user_id",
        "amount_untaxed", "currency_id", "currency_rate", "is_subscription", "date_order",
        "opportunity_id",
    ]
    have = available_fields("sale.order")
    # Incluir suscripciones del equipo Y pedidos Staff con create_date / first_contract_date
    # (venta puntual tras cancelar plan recurrente, p.ej. 7M un mes).
    parts = []
    if "is_subscription" in have:
        if team_id:
            parts.append([("is_subscription", "=", True), ("team_id", "=", team_id)])
        else:
            parts.append([("is_subscription", "=", True)])
    elif "plan_id" in have:
        if team_id:
            parts.append([("plan_id", "!=", False), ("team_id", "=", team_id)])
        else:
            parts.append([("plan_id", "!=", False)])
    if team_id:
        # Pedidos Staff del equipo (cierre por create_date), con o sin plan recurrente.
        parts.append([("team_id", "=", team_id), ("state", "in", ["sale", "done", "cancel"])])
    if "staff_request_id" in have:
        parts.append([("staff_request_id", "!=", False)])

    if not parts:
        return pd.DataFrame(columns=wanted), (
            "Esta base no expone is_subscription ni plan_id en sale.order. "
            "Revisa que sale_subscription esté instalado."
        )

    # OR de todos los bloques
    domain: list = []
    if len(parts) == 1:
        domain = parts[0]
    else:
        # ['|', '|', A..., '|', B..., C...] — n-1 pipes for n parts
        domain = ["|"] * (len(parts) - 1)
        for block in parts:
            if len(block) > 1:
                domain.extend(["&"] * (len(block) - 1))
            domain.extend(block)

    try:
        # active_test=False: no perder canceladas / archivadas que sí vendieron.
        df = search_read(
            "sale.order", domain, pick_fields("sale.order", wanted),
            context={"active_test": False},
        )
    except Exception as e:
        return pd.DataFrame(columns=wanted), f"No se pudo consultar suscripciones: {e}"
    if df.empty:
        return df, None
    df["cliente"] = m2o_name(df["partner_id"])
    df["start_date"] = pd.to_datetime(df["start_date"], errors="coerce")
    df["end_date"] = pd.to_datetime(df["end_date"], errors="coerce")
    if "create_date" in df.columns:
        df["create_date"] = pd.to_datetime(df["create_date"], errors="coerce")
    else:
        df["create_date"] = pd.NaT
    if "first_contract_date" in df.columns:
        df["first_contract_date"] = pd.to_datetime(df["first_contract_date"], errors="coerce")
    else:
        df["first_contract_date"] = pd.NaT
    if "date_order" in df.columns:
        df["date_order"] = pd.to_datetime(df["date_order"], errors="coerce")
    else:
        df["date_order"] = pd.NaT
    # Fecha de cierre comercial del gráfico = create_date (fallback date_order).
    miss_cd = df["create_date"].isna()
    df.loc[miss_cd, "create_date"] = df.loc[miss_cd, "date_order"]
    if "next_invoice_date" in df:
        df["next_invoice_date"] = pd.to_datetime(df["next_invoice_date"], errors="coerce")
    df["equipo"] = m2o_name(df["team_id"]) if "team_id" in df else "Sin asignar"
    df["equipo_id"] = m2o_id(df["team_id"]) if "team_id" in df else None
    df["origin_id"] = m2o_id(df["origin_order_id"]) if "origin_order_id" in df else df.get("id")
    df["plan"] = m2o_name(df["plan_id"]) if "plan_id" in df else ""
    df["moneda"] = m2o_name(df["currency_id"]) if "currency_id" in df else "COP"

    # Recurrente (MRR). Para cierre comercial usamos la cifra del listado Odoo
    # (`recurring_monthly` en moneda del pedido). La conversión a COP compañía
    # solo aplica si conocemos la moneda compañía; si no, no dividir por rate
    # (eso inflaba p.ej. 14M → ~22M).
    mrr = pd.to_numeric(df.get("recurring_monthly", 0), errors="coerce").fillna(0.0)
    if "recurring_monthly" not in df.columns:
        df["recurring_monthly"] = mrr
    untaxed = pd.to_numeric(df.get("amount_untaxed", 0), errors="coerce").fillna(0.0)
    if "amount_untaxed" not in df.columns:
        df["amount_untaxed"] = untaxed
    rate = pd.to_numeric(df["currency_rate"], errors="coerce") if "currency_rate" in df else pd.Series(1.0, index=df.index)
    rate = rate.replace(0, pd.NA).fillna(1.0)
    company_cur = company_currency_id()
    cur_ids = m2o_id(df["currency_id"]) if "currency_id" in df else pd.Series([None] * len(df), index=df.index)
    if company_cur:
        same_cur = cur_ids.isna() | (cur_ids.astype("Int64") == company_cur)
        foreign_without_rate = (~same_cur) & (rate.sub(1.0).abs() < 1e-12)
        df["recurring_monthly_company"] = mrr.where(same_cur | foreign_without_rate, mrr / rate)
        df.loc[foreign_without_rate, "recurring_monthly_company"] = mrr.loc[foreign_without_rate]
    else:
        df["recurring_monthly_company"] = mrr

    # Valor de la oportunidad CRM: solo GANADAS (won_status=won).
    df["oportunidad"] = ""
    df["expected_revenue"] = 0.0
    df["opp_won_status"] = ""
    df["opp_id"] = pd.Series([pd.NA] * len(df), dtype="Int64")
    if "opportunity_id" in df.columns:
        df["opp_id"] = m2o_id(df["opportunity_id"]).astype("Int64")
        df["oportunidad"] = m2o_name(df["opportunity_id"]).fillna("")
        opp_ids = [int(i) for i in df["opp_id"].dropna().unique()]
        if opp_ids:
            try:
                opps = search_read(
                    "crm.lead",
                    [("id", "in", opp_ids)],
                    pick_fields("crm.lead", ["name", "expected_revenue", "won_status"]),
                )
            except Exception:
                opps = pd.DataFrame()
            if not opps.empty and "id" in opps.columns:
                opps = opps.copy()
                opps["id"] = pd.to_numeric(opps["id"], errors="coerce").astype("Int64")
                status = opps.get("won_status", pd.Series("", index=opps.index)).fillna("").astype(str)
                rev = pd.to_numeric(opps.get("expected_revenue", 0), errors="coerce").fillna(0.0)
                # Solo ingreso esperado de oportunidades ganadas.
                rev = rev.where(status == "won", 0.0)
                rev_map = dict(zip(opps["id"], rev))
                status_map = dict(zip(opps["id"], status))
                name_map = dict(zip(opps["id"], opps.get("name", pd.Series(dtype=str)).fillna("")))
                df["expected_revenue"] = df["opp_id"].map(rev_map).fillna(0.0)
                df["opp_won_status"] = df["opp_id"].map(status_map).fillna("")
                from_lead = df["opp_id"].map(name_map).fillna("")
                miss_name = df["oportunidad"].astype(str).str.strip().isin(["", "False", "None"])
                df.loc[miss_name, "oportunidad"] = from_lead.loc[miss_name]

    return df, None


@st.cache_data(ttl=600, show_spinner="Cargando log de suscripciones (MRR / renovaciones)...")
def load_subscription_logs(date_from: str, date_to: str, team_ids: list[int]):
    cols = ["event_type", "event_date", "order_id", "team_id", "amount_signed",
            "recurring_monthly", "subscription_state", "plan_id"]
    if "sale.order.log" not in _models_exist(("sale.order.log",)):
        return pd.DataFrame(columns=cols), None
    domain = [
        ("event_date", ">=", date_from),
        ("event_date", "<=", date_to),
    ]
    if team_ids:
        domain.append(("team_id", "in", team_ids))
    try:
        df = search_read("sale.order.log", domain, pick_fields("sale.order.log", cols))
    except Exception as e:
        return pd.DataFrame(columns=cols), f"No se pudo leer sale.order.log: {e}"
    if df.empty:
        return df, None
    df["event_date"] = pd.to_datetime(df["event_date"], errors="coerce")
    df["mes"] = df["event_date"].dt.to_period("M").astype(str)
    df["suscripcion"] = m2o_name(df["order_id"]) if "order_id" in df else ""
    df["equipo"] = m2o_name(df["team_id"]) if "team_id" in df else "Sin asignar"
    df["equipo_id"] = m2o_id(df["team_id"]) if "team_id" in df else None
    df["plan"] = m2o_name(df["plan_id"]) if "plan_id" in df else ""
    df["plan_id_num"] = m2o_id(df["plan_id"]) if "plan_id" in df else None
    return df, None


@st.cache_data(ttl=600, show_spinner="Cargando MRR Breakdown (sale.order.log.report)...")
def load_sale_order_log_report(date_from: str, date_to: str, team_ids: list[int]):
    """Fuente de cierre alineada a Odoo → Suscripciones → MRR Breakdown.

    Preferimos `sale.order.log.report` (SQL view). Fallback: `sale.order.log`.
    """
    cols = [
        "event_type", "event_date", "first_contract_date", "order_id", "origin_order_id",
        "team_id", "plan_id", "amount_signed", "recurring_monthly", "subscription_state",
    ]
    model = None
    existing = _models_exist(("sale.order.log.report", "sale.order.log"))
    if "sale.order.log.report" in existing:
        model = "sale.order.log.report"
    elif "sale.order.log" in existing:
        model = "sale.order.log"
    else:
        return pd.DataFrame(columns=cols), None

    # Cargamos por event_date (siempre en el log); el mes de cierre usa first_contract_date.
    have = available_fields(model)
    domain = [
        ("event_date", ">=", date_from),
        ("event_date", "<=", date_to),
        ("event_type", "=", "0_creation"),
    ]
    if team_ids and "team_id" in have:
        domain.append(("team_id", "in", team_ids))
    try:
        df = search_read(model, domain, pick_fields(model, cols))
    except Exception as e:
        return pd.DataFrame(columns=cols), f"No se pudo leer {model}: {e}"
    if df.empty:
        return df, None
    df["event_date"] = pd.to_datetime(df.get("event_date"), errors="coerce")
    if "first_contract_date" in df.columns:
        df["first_contract_date"] = pd.to_datetime(df["first_contract_date"], errors="coerce")
    else:
        df["first_contract_date"] = pd.NaT
    df["suscripcion"] = m2o_name(df["order_id"]) if "order_id" in df else ""
    df["equipo"] = m2o_name(df["team_id"]) if "team_id" in df else "Sin asignar"
    df["equipo_id"] = m2o_id(df["team_id"]) if "team_id" in df else None
    df["plan"] = m2o_name(df["plan_id"]) if "plan_id" in df else ""
    df["plan_id_num"] = m2o_id(df["plan_id"]) if "plan_id" in df else None
    df["_model"] = model
    return df, None


@st.cache_data(ttl=600, show_spinner="Cargando planes de suscripción...")
def load_subscription_plans() -> pd.DataFrame:
    if "sale.subscription.plan" not in _models_exist(("sale.subscription.plan",)):
        return pd.DataFrame(columns=["id", "name", "billing_period_value", "billing_period_unit"])
    cols = ["name", "billing_period_value", "billing_period_unit"]
    try:
        df = search_read("sale.subscription.plan", [], pick_fields("sale.subscription.plan", cols))
    except Exception:
        return pd.DataFrame(columns=["id", "name", "billing_period_value", "billing_period_unit"])
    if df.empty:
        return df
    df["billing_period_value"] = pd.to_numeric(df.get("billing_period_value", 1), errors="coerce").fillna(1.0)
    df["billing_period_unit"] = df.get("billing_period_unit", "month").fillna("month").astype(str)
    return df


def plan_period_months(value, unit) -> float:
    """Meses equivalentes del período de facturación del plan (Odoo INTERVAL_FACTOR inverso)."""
    try:
        v = float(value) if value is not None and not pd.isna(value) else 1.0
    except (TypeError, ValueError):
        v = 1.0
    unit = (unit or "month").lower()
    if unit == "year":
        return v * 12.0
    if unit == "week":
        return v * 7.0 / 30.437
    if unit == "day":
        return v / 30.437
    return max(v, 1.0)  # month (default)


def staffing_coverage(df: pd.DataFrame, months: list[str],
                      states: tuple[str, ...] = STAFF_COVERAGE_STATES) -> pd.DataFrame:
    """Plazas activas al **cierre de cada mes** (no solape parcial del mes).

    Misma regla que el KPI / cron firefly_sale_staff, evaluada al último día:
      · estado en `states` (histórico: confirmed+done; proyección: confirmed)
      · start_date ≤ fin_mes
      · end_date vacío o ≥ fin_mes
    Así un churn con fin el día 8 no infla el cierre de ese mes.
    Una plaza = una cadena (`chain_id`).
    """
    if df is None or df.empty:
        return pd.DataFrame({"mes": months, "activas": [0] * len(months)})
    sub = df[df["state"].isin(states)] if "state" in df.columns else df
    rows = []
    for mes in months:
        as_of = pd.Period(mes, freq="M").to_timestamp(how="end").normalize()
        active = sub.loc[staff_vigente_mask(sub, as_of=as_of)] if not sub.empty else sub
        if "chain_id" in active.columns:
            n = int(active["chain_id"].nunique())
        else:
            n = int(len(active))
        rows.append({"mes": mes, "activas": n})
    return pd.DataFrame(rows)


def subscription_coverage(df: pd.DataFrame, months: list[str]) -> pd.DataFrame:
    """Plazas/suscripciones activas al cierre de cada mes (fallback sin service_line)."""
    if df is None or df.empty:
        return pd.DataFrame({"mes": months, "activas": [0] * len(months)})
    sub = df
    if "subscription_state" in df.columns:
        # Histórico: incluir churn/renewed para reconstruir vigencia por end_date.
        sub = df[df["subscription_state"].isin(
            (*SUB_ACTIVE_STATES, "6_churn", "5_renewed")
        )]
    rows = []
    for mes in months:
        as_of = pd.Period(mes, freq="M").to_timestamp(how="end").normalize()
        active = sub.loc[staff_vigente_mask(sub, as_of=as_of)] if not sub.empty else sub
        if "chain_id" in active.columns or "origin_id" in active.columns:
            key = "chain_id" if "chain_id" in active.columns else "origin_id"
            n = int(pd.to_numeric(active[key], errors="coerce").nunique())
        else:
            n = int(len(active))
        rows.append({"mes": mes, "activas": n})
    return pd.DataFrame(rows)


def staffing_pnl_monthly(requests: pd.DataFrame, months: list[str],
                         costo_fijo_mensual: float) -> pd.DataFrame:
    """Ingreso de plazas − costo del recurso − costo fijo (Diego) por mes.

    Acepta el frame de `load_staff_sale_orders` (con chain_id) o el legacy request.
    """
    rows = []
    usable = requests[requests["state"].isin(STAFF_COVERAGE_STATES)] if (
        not requests.empty and "state" in requests.columns
    ) else requests
    start_col = "date_start" if "date_start" in usable.columns else "start_date"
    end_col = "date_end" if "date_end" in usable.columns else "end_date"
    for mes in months:
        if usable.empty:
            rows.append({
                "mes": mes, "plazas": 0, "ingreso_plazas": 0.0,
                "costo_recurso": 0.0, "costo_fijo": costo_fijo_mensual,
                "neto": -costo_fijo_mensual,
            })
            continue
        mask = coverage_mask(usable, start_col, end_col, mes)
        active = usable[mask]
        if "chain_id" in active.columns:
            active = _staff_one_per_chain(active)
        ingreso = float(pd.to_numeric(
            active.get("monthly_amount_company_currency", 0), errors="coerce"
        ).fillna(0.0).sum())
        costo = float(pd.to_numeric(
            active.get("purchase_amount_company_currency", 0), errors="coerce"
        ).fillna(0.0).sum())
        n = int(len(active))
        rows.append({
            "mes": mes,
            "plazas": n,
            "ingreso_plazas": ingreso,
            "costo_recurso": costo,
            "costo_fijo": costo_fijo_mensual,
            "neto": ingreso - costo - costo_fijo_mensual,
        })
    return pd.DataFrame(rows)


# Cierre comercial: incluye churn y canceladas (la venta ya ocurrió).
# Excluye renovada / upsell / cotización para no duplicar la cadena.
SUB_CIERRE_STATES = ("3_progress", "4_paused", "6_churn")
SUB_CIERRE_EXCLUDE = ("2_renewal", "5_renewed", "7_upsell", "1_draft")
SUB_CIERRE_STATE_RANK = {
    "3_progress": 0, "4_paused": 1, "6_churn": 2,
    False: 3, None: 3, "": 3,
}


def _subscription_cierre_frame(subs: pd.DataFrame, team_id: int | None = None) -> pd.DataFrame:
    """Pedidos Staff con fecha de primer contrato (incluye churn/canceladas / sin plan)."""
    if subs is None or subs.empty:
        return pd.DataFrame()
    sub = subs.copy()
    # Solo equipo Staffing IT: el OR staff_request_id trae ruido de otros equipos.
    if team_id is not None and "equipo_id" in sub.columns:
        sub = sub[pd.to_numeric(sub["equipo_id"], errors="coerce") == int(team_id)]
    elif "equipo" in sub.columns:
        sub = sub[sub["equipo"].map(linea_from_team_name) == "Staff"]
    if "subscription_state" in sub.columns:
        st_col = sub["subscription_state"]
        # Incluir estados de cierre + vacíos (p.ej. cancelada / sin plan recurrente).
        keep = st_col.isin(SUB_CIERRE_STATES) | st_col.isna() | (st_col == False) | (st_col.astype(str).isin(["False", "", "None"]))
        # Nunca renovaciones / upsell / draft
        drop = st_col.isin(SUB_CIERRE_EXCLUDE)
        sub = sub[keep & ~drop]
    # Pedido cancelado en Odoo: igual cuenta la venta si tiene create_date.
    # (no filtramos state=cancel)
    if "create_date" not in sub.columns and "date_order" not in sub.columns:
        return pd.DataFrame()
    if "create_date" not in sub.columns:
        sub["create_date"] = pd.NaT
    if "date_order" in sub.columns:
        miss = sub["create_date"].isna()
        sub.loc[miss, "create_date"] = sub.loc[miss, "date_order"]
    sub = sub[sub["create_date"].notna()].copy()
    if sub.empty:
        return sub

    # Una fila por cadena de suscripción (origin_order_id). Preferir En progreso.
    if "origin_id" in sub.columns:
        chain = pd.to_numeric(sub["origin_id"], errors="coerce")
        chain = chain.fillna(pd.to_numeric(sub["id"], errors="coerce"))
    else:
        chain = pd.to_numeric(sub["id"], errors="coerce")
    sub["_chain"] = chain
    sub["_rank"] = sub["subscription_state"].map(SUB_CIERRE_STATE_RANK).fillna(5)
    sub = sub.sort_values(["_chain", "_rank", "id"])
    sub = sub.drop_duplicates(subset=["_chain"], keep="first")
    return sub.drop(columns=["_chain", "_rank"], errors="ignore")


def log_cierre_monthly(logs: pd.DataFrame, months: list[str],
                         team_id: int | None = None,
                         plans: pd.DataFrame | None = None) -> pd.DataFrame:
    """Cierre desde sale.order.log(.report): eventos New (0_creation).

    Valor = amount_signed (MRR change del log) × meses del plan de facturación.
    Así un plan trimestral (MRR 8M, período 3) aporta 24M; un plan mensual
    (MRR 14M) aporta 14M aunque la vigencia calendario sea más larga.
    Igual que el importe de un período (`recurring_total`) en Odoo.
    """
    model = "sale.order.log.report"
    if logs is not None and not logs.empty and "_model" in logs.columns:
        model = str(logs["_model"].iloc[0])
    fuente = f"{model} · New · amount_signed × período del plan"
    if not months:
        return pd.DataFrame(columns=["mes", "vendido", "fuente"])
    empty = pd.DataFrame({"mes": months, "vendido": [0.0] * len(months),
                          "fuente": [fuente] * len(months)})
    if logs is None or logs.empty:
        return empty
    df = logs.copy()
    if team_id is not None and "equipo_id" in df.columns:
        df = df[pd.to_numeric(df["equipo_id"], errors="coerce") == int(team_id)]
    if "event_type" in df.columns:
        df = df[df["event_type"] == "0_creation"]
    if df.empty:
        return empty

    # Mes del cierre = first_contract_date (como el reporte Odoo); fallback event_date.
    if "first_contract_date" in df.columns and df["first_contract_date"].notna().any():
        df["_mes_src"] = df["first_contract_date"].fillna(df.get("event_date"))
    else:
        df["_mes_src"] = df["event_date"]
    df = df[df["_mes_src"].notna()].copy()
    if df.empty:
        return empty
    df["mes"] = pd.to_datetime(df["_mes_src"]).dt.to_period("M").astype(str)

    amount = pd.to_numeric(df.get("amount_signed", 0), errors="coerce").fillna(0.0)
    mrr_log = pd.to_numeric(df.get("recurring_monthly", 0), errors="coerce").fillna(0.0)
    factor = pd.Series(1.0, index=df.index)
    if plans is not None and not plans.empty and "plan_id_num" in df.columns:
        plan_map = plans.set_index("id") if "id" in plans.columns else None
        if plan_map is not None:
            for idx, pid in df["plan_id_num"].items():
                if pd.isna(pid):
                    continue
                try:
                    pid_i = int(pid)
                except (TypeError, ValueError):
                    continue
                if pid_i not in plan_map.index:
                    continue
                row = plan_map.loc[pid_i]
                if isinstance(row, pd.DataFrame):
                    row = row.iloc[0]
                factor.loc[idx] = plan_period_months(
                    row.get("billing_period_value", 1),
                    row.get("billing_period_unit", "month"),
                )
    # Estándar Odoo: amount_signed (creación) = MRR → × período del plan = recurring_total.
    # Si amount_signed ya ≈ MRR×plan, no remultiplicar (evita 24×3).
    valores = []
    for a, m, f in zip(amount, mrr_log, factor):
        f = float(f) if f else 1.0
        if f <= 1.01:
            valores.append(float(a))
            continue
        periodo = (m if m else a) * f
        if m > 0 and abs(a - m) / max(abs(m), 1.0) < 0.08:
            valores.append(float(a) * f)  # amount es MRR
        elif abs(a - periodo) / max(abs(periodo), 1.0) < 0.08:
            valores.append(float(a))  # amount ya es total del período
        else:
            valores.append(float(a) * f)
    df["_valor"] = valores
    por_mes = df.groupby("mes", as_index=False)["_valor"].sum().rename(columns={"_valor": "vendido"})
    out = pd.DataFrame({"mes": months}).merge(por_mes, on="mes", how="left")
    out["vendido"] = out["vendido"].fillna(0.0)
    out["fuente"] = fuente
    return out


def subscription_cierre_monthly(subs: pd.DataFrame, months: list[str],
                                team_id: int | None = None,
                                plans: pd.DataFrame | None = None) -> pd.DataFrame:
    """Fallback sin logs: importe de un período del plan por first_contract_date.

    Preferimos `recurring_total` (= price_subtotal del período en Odoo).
    Si no está: recurring_monthly × meses del plan (no de start→end).
    """
    fuente = "sale.order · first_contract_date + recurring_total (período del plan)"
    if not months:
        return pd.DataFrame(columns=["mes", "vendido", "fuente"])
    empty = pd.DataFrame({"mes": months, "vendido": [0.0] * len(months),
                          "fuente": [fuente] * len(months)})
    sub = _subscription_cierre_frame(subs, team_id=team_id)
    if sub.empty:
        return empty

    sub = sub.copy()
    sub["mes"] = sub["first_contract_date"].dt.to_period("M").astype(str)
    total = pd.to_numeric(sub.get("recurring_total", 0), errors="coerce")
    untaxed = pd.to_numeric(sub.get("amount_untaxed", 0), errors="coerce")
    mrr = pd.to_numeric(sub.get("recurring_monthly", 0), errors="coerce").fillna(0.0)

    factor = pd.Series(1.0, index=sub.index)
    if plans is not None and not plans.empty and "plan_id" in sub.columns:
        plan_ids = m2o_id(sub["plan_id"]) if not pd.api.types.is_numeric_dtype(sub["plan_id"]) else pd.to_numeric(sub["plan_id"], errors="coerce")
        plan_map = plans.set_index("id") if "id" in plans.columns else None
        if plan_map is not None:
            for idx, pid in plan_ids.items():
                if pd.isna(pid):
                    continue
                try:
                    pid_i = int(pid)
                except (TypeError, ValueError):
                    continue
                if pid_i not in plan_map.index:
                    continue
                row = plan_map.loc[pid_i]
                if isinstance(row, pd.DataFrame):
                    row = row.iloc[0]
                factor.loc[idx] = plan_period_months(
                    row.get("billing_period_value", 1),
                    row.get("billing_period_unit", "month"),
                )

    # recurring_total / amount_untaxed ya son el importe del período.
    valor = total.where(total.notna() & (total > 0), untaxed)
    valor = valor.where(valor.notna() & (valor > 0), mrr * factor)
    sub["_valor"] = valor.fillna(0.0)
    por_mes = sub.groupby("mes", as_index=False)["_valor"].sum().rename(columns={"_valor": "vendido"})
    out = pd.DataFrame({"mes": months}).merge(por_mes, on="mes", how="left")
    out["vendido"] = out["vendido"].fillna(0.0)
    out["fuente"] = fuente
    return out


def staffing_cierre_monthly(requests: pd.DataFrame, months: list[str]) -> pd.DataFrame:
    """Fallback: valor mensual × meses (date_start→date_end) en el mes de date_start."""
    fuente = "sale.order Staff · valor mensual × meses del contrato"
    if not months:
        return pd.DataFrame(columns=["mes", "vendido", "fuente"])
    empty = pd.DataFrame({"mes": months, "vendido": [0.0] * len(months),
                          "fuente": [fuente] * len(months)})
    if requests is None or requests.empty:
        return empty
    usable = requests[requests["state"].isin(STAFF_COVERAGE_STATES)].copy() if "state" in requests.columns else requests.copy()
    if usable.empty or "date_start" not in usable.columns:
        return empty
    usable = usable[usable["date_start"].notna()].copy()
    if usable.empty:
        return empty
    usable["mes"] = usable["date_start"].dt.to_period("M").astype(str)
    usable = usable[usable["mes"].isin(months)].copy()
    if usable.empty:
        return empty
    mrr = pd.to_numeric(usable.get("monthly_amount_company_currency", 0), errors="coerce").fillna(0.0)
    end = usable["date_end"] if "date_end" in usable.columns else pd.Series(pd.NaT, index=usable.index)
    vals = []
    for m, s, e in zip(mrr, usable["date_start"], end):
        if pd.isna(s):
            meses = 1
        elif pd.isna(e):
            meses = 1
        else:
            sp, ep = pd.Period(s, freq="M"), pd.Period(e, freq="M")
            meses = 1 if ep < sp else int((ep - sp).n) + 1
        vals.append(float(m) * meses)
    usable["_valor"] = vals
    por_mes = usable.groupby("mes", as_index=False)["_valor"].sum().rename(columns={"_valor": "vendido"})
    out = pd.DataFrame({"mes": months}).merge(por_mes, on="mes", how="left")
    out["vendido"] = out["vendido"].fillna(0.0)
    out["fuente"] = fuente
    return out


def staff_cierre_monthly(requests: pd.DataFrame | None, subs: pd.DataFrame | None,
                         months: list[str], team_id: int | None = None,
                         logs: pd.DataFrame | None = None,
                         plans: pd.DataFrame | None = None) -> pd.DataFrame:
    """Cierre comercial: sale.order.log.report (New) → fallback suscripciones → staffing."""
    if logs is not None and not logs.empty:
        out = log_cierre_monthly(logs, months, team_id=team_id, plans=plans)
        if out["vendido"].sum() > 0:
            return out
    if subs is not None and not subs.empty:
        return subscription_cierre_monthly(subs, months, team_id=team_id, plans=plans)
    return staffing_cierre_monthly(
        requests if requests is not None else pd.DataFrame(), months
    )


def staff_cierre_detail(subs: pd.DataFrame | None, team_id: int | None = None) -> pd.DataFrame:
    """Detalle de suscripciones que entran al cierre (mismo filtro que el KPI de cierre)."""
    return _subscription_cierre_frame(subs if subs is not None else pd.DataFrame(), team_id=team_id)


def subscription_recurrente_monthly(subs: pd.DataFrame, months: list[str],
                                    team_id: int | None = None) -> pd.DataFrame:
    """Total con recurrencia = valor Recurrente × periodos del plan en vigencia.

    Con plan mensual (el de Staff): cada mes vigente aporta `recurring_monthly`
    (ya es el valor de la suscripción normalizado al plan). Suma anual ≈ los ~333M
    cuando hay plazas activas todo el año.
    """
    fuente = "suscripción × plan recurrente (Recurrente × meses vigentes)"
    if not months:
        return pd.DataFrame(columns=["mes", "vendido", "fuente"])
    empty = pd.DataFrame({"mes": months, "vendido": [0.0] * len(months),
                          "fuente": [fuente] * len(months)})
    sub = _subscription_cierre_frame(subs, team_id=team_id)
    if sub.empty:
        return empty
    tmp = sub.copy()
    start = tmp["start_date"] if "start_date" in tmp.columns else tmp["first_contract_date"]
    if "first_contract_date" in tmp.columns:
        start = start.fillna(tmp["first_contract_date"])
    tmp["date_start"] = start
    tmp["date_end"] = tmp["end_date"] if "end_date" in tmp.columns else pd.NaT
    # recurring_monthly = valor del pedido según plan, ya llevado a base mensual.
    tmp["_mrr"] = pd.to_numeric(tmp.get("recurring_monthly", 0), errors="coerce").fillna(0.0)
    rows = []
    for mes in months:
        mask = coverage_mask(tmp, "date_start", "date_end", mes)
        rows.append({"mes": mes, "vendido": float(tmp.loc[mask, "_mrr"].sum()), "fuente": fuente})
    return pd.DataFrame(rows)


def staffing_recurrente_monthly(requests: pd.DataFrame, months: list[str]) -> pd.DataFrame:
    """Ingreso mensual de plazas vigentes (firefly_sale_staff o legacy request)."""
    fuente = "plazas Staff · valor mensual × meses vigentes"
    if not months:
        return pd.DataFrame(columns=["mes", "vendido", "fuente"])
    if requests is None or requests.empty:
        return pd.DataFrame({"mes": months, "vendido": [0.0] * len(months),
                             "fuente": [fuente] * len(months)})
    pnl = staffing_pnl_monthly(requests, months, 0.0)
    return pd.DataFrame({
        "mes": pnl["mes"],
        "vendido": pnl["ingreso_plazas"].astype(float),
        "fuente": fuente,
    })


def staff_recurrente_monthly(requests: pd.DataFrame | None, subs: pd.DataFrame | None,
                             months: list[str], team_id: int | None = None) -> pd.DataFrame:
    """Serie de ingreso mensual de plazas (referencia; no es el KPI de vendido CRM).

    Prioriza el frame de `load_staff_sale_orders` (firefly_sale_staff).
    """
    if requests is not None and not requests.empty:
        out = staffing_recurrente_monthly(requests, months)
        if not out.empty and float(out["vendido"].sum()) > 0:
            # Renombrar fuente si viene del nuevo módulo
            if "fuente_staff" in requests.columns or "chain_id" in requests.columns:
                out = out.copy()
                out["fuente"] = "sale.order Staff · recurring_monthly × vigencia"
            return out
    return subscription_recurrente_monthly(
        subs if subs is not None else pd.DataFrame(), months, team_id=team_id
    )


# Compat: nombre antiguo → cierre comercial.
def staff_vendido_monthly(requests: pd.DataFrame | None, subs: pd.DataFrame | None,
                          months: list[str], team_id: int | None = None) -> pd.DataFrame:
    return staff_cierre_monthly(requests, subs, months, team_id=team_id)


# ─────────────────────────────────────────────
# Proyectos (Formación / Fábrica) — l10n_co_firefly_project
# ─────────────────────────────────────────────
@st.cache_data(ttl=600, show_spinner="Cargando proyectos por línea de servicio...")
def load_projects(date_from: str, date_to: str):
    cols = [
        "name", "date_start", "date", "create_date", "partner_id", "user_id",
        "service_line", "sale_order_id", "metodologia_progress",
    ]
    have = available_fields("project.project")
    if "service_line" not in have:
        return pd.DataFrame(columns=cols), (
            "project.project no tiene `service_line` (módulo l10n_co_firefly_project). "
            "Cursos/proyectos entregados se estiman con oportunidades ganadas."
        )
    domain = [
        ("service_line", "in", ["training", "software_factory"]),
        "|", ("active", "=", True), ("active", "=", False),
    ]
    try:
        df = search_read("project.project", domain, pick_fields("project.project", cols))
    except Exception as e:
        return pd.DataFrame(columns=cols), f"No se pudo leer project.project: {e}"
    if df.empty:
        return df, None
    df["date_start"] = pd.to_datetime(df["date_start"], errors="coerce")
    df["date"] = pd.to_datetime(df["date"], errors="coerce")
    df["create_date"] = pd.to_datetime(df["create_date"], errors="coerce")
    # Fecha de entrega proxy: date (fin de proyecto). Si no hay, date_start, luego create_date.
    # El campo dedicado de entrega de capacitaciones aún no existe (pendiente JUAN Z).
    entrega = df["date"].where(df["date"].notna(), df["date_start"])
    df["fecha_entrega"] = entrega.where(entrega.notna(), df["create_date"])
    df["mes"] = df["fecha_entrega"].dt.to_period("M").astype(str)
    df["cliente"] = m2o_name(df["partner_id"]) if "partner_id" in df else "Sin asignar"
    df["responsable"] = m2o_name(df["user_id"]) if "user_id" in df else "Sin asignar"
    df["linea"] = df["service_line"].map(SERVICE_TO_LINEA).fillna("Sin línea")
    lo = pd.Timestamp(date_from)
    hi = pd.Timestamp(date_to) + pd.Timedelta(days=1)
    df = df[df["fecha_entrega"].between(lo, hi, inclusive="left")]
    return df, None


# ─────────────────────────────────────────────
# Analítica: costos y horas
# ─────────────────────────────────────────────
@st.cache_data(ttl=600, show_spinner="Cargando costos analíticos por línea...")
def load_analytic_costs(date_from: str, date_to: str):
    cols = ["date", "amount", "account_id"]
    domain = [
        ("account_id.name", "in", list(LINEA_ANALYTIC.values())),
        ("date", ">=", date_from), ("date", "<=", date_to),
        ("amount", "<", 0),
    ]
    try:
        df = search_read("account.analytic.line", domain, cols)
    except Exception as e:
        return pd.DataFrame(columns=cols), (
            f"No se pudo consultar costos analíticos: {e}. "
            f"Cuentas esperadas: {', '.join(LINEA_ANALYTIC.values())}."
        )
    if df.empty:
        return df, None
    df["date"] = pd.to_datetime(df["date"])
    df["mes"] = df["date"].dt.to_period("M").astype(str)
    df["linea"] = m2o_name(df["account_id"]).map(ANALYTIC_TO_LINEA).fillna("Sin línea")
    df["costo"] = -df["amount"]
    return df, None


@st.cache_data(ttl=600, show_spinner="Cargando horas del equipo por línea...")
def load_analytic_hours(date_from: str, date_to: str):
    cols = ["date", "unit_amount", "account_id", "employee_id", "name"]
    domain = [
        ("account_id.name", "in", list(LINEA_ANALYTIC.values())),
        ("date", ">=", date_from), ("date", "<=", date_to),
        ("unit_amount", ">", 0),
    ]
    try:
        df = search_read("account.analytic.line", domain, pick_fields("account.analytic.line", cols))
    except Exception as e:
        return pd.DataFrame(columns=cols), f"No se pudo consultar horas del equipo: {e}"
    if df.empty:
        return df, None
    df["date"] = pd.to_datetime(df["date"])
    df["mes"] = df["date"].dt.to_period("M").astype(str)
    df["linea"] = m2o_name(df["account_id"]).map(ANALYTIC_TO_LINEA).fillna("Sin línea")
    df["persona"] = m2o_name(df["employee_id"]) if "employee_id" in df else "Sin asignar"
    return df, None


@st.cache_data(ttl=600, show_spinner="Cargando vendedores de los equipos de venta...")
def load_sales_team_employees(team_ids: list[int]) -> pd.DataFrame:
    cols = ["employee_id", "user_id", "vendedor"]
    if not team_ids:
        return pd.DataFrame(columns=cols)
    teams = search_read("crm.team", [("id", "in", team_ids)], ["id", "member_ids"])
    if teams.empty:
        return pd.DataFrame(columns=cols)
    user_ids = sorted({uid for ids in teams["member_ids"] for uid in (ids or [])})
    if not user_ids:
        return pd.DataFrame(columns=cols)
    emp = search_read("hr.employee", [("user_id", "in", user_ids)], ["id", "user_id", "name"])
    if emp.empty:
        return pd.DataFrame(columns=cols)
    emp["user_id"] = m2o_id(emp["user_id"])
    return emp.rename(columns={"id": "employee_id", "name": "vendedor"})[cols]


@st.cache_data(ttl=600, show_spinner="Cargando horas por proyecto...")
def load_hours_by_project(date_from: str, date_to: str, employee_ids: list[int]):
    cols = ["date", "unit_amount", "project_id", "employee_id"]
    domain = [
        ("date", ">=", date_from), ("date", "<=", date_to),
        ("unit_amount", ">", 0),
        ("project_id", "!=", False),
    ]
    if employee_ids:
        domain.append(("employee_id", "in", employee_ids))
    try:
        df = search_read("account.analytic.line", domain, cols)
    except Exception as e:
        return pd.DataFrame(columns=cols), f"No se pudo consultar horas por proyecto: {e}"
    if df.empty:
        return df, None
    df["date"] = pd.to_datetime(df["date"])
    df["mes"] = df["date"].dt.to_period("M").astype(str)
    df["proyecto"] = m2o_name(df["project_id"])
    df["vendedor"] = m2o_name(df["employee_id"])
    return df, None


# ─────────────────────────────────────────────
# Actividades: histórico (crm.activity.report) + backlog + horas (calendar)
# ─────────────────────────────────────────────
@st.cache_data(ttl=600, show_spinner="Cargando actividades históricas del CRM...")
def load_activity_report(date_from: str, date_to: str, team_ids: list[int]):
    """Actividades YA hechas: crm.activity.report lee mail.message con
    mail_activity_type_id (Odoo no guarda mail.activity al completarlas)."""
    cols = [
        "date", "mail_activity_type_id", "user_id", "team_id", "author_id",
        "lead_id", "won_status", "body",
    ]
    if "crm.activity.report" not in _models_exist(("crm.activity.report",)):
        return pd.DataFrame(columns=cols), (
            "crm.activity.report no está disponible. Se usará solo el backlog de mail.activity."
        )
    domain = [
        ("date", ">=", date_from),
        ("date", "<=", f"{date_to} 23:59:59"),
    ]
    if team_ids:
        domain.append(("team_id", "in", team_ids))
    try:
        # lang español: los nombres de mail.activity.type traducidos coinciden con la UI.
        df = search_read(
            "crm.activity.report",
            domain,
            pick_fields("crm.activity.report", cols),
            context={"lang": "es_CO"},
        )
    except Exception as e:
        return pd.DataFrame(columns=cols), f"No se pudo leer crm.activity.report: {e}"
    if df.empty:
        return df, None
    df["date"] = pd.to_datetime(df["date"])
    df["mes"] = df["date"].dt.to_period("M").astype(str)
    tipo_m2o = (
        m2o_name(df["mail_activity_type_id"])
        if "mail_activity_type_id" in df.columns
        else pd.Series(["Sin tipo"] * len(df), index=df.index)
    )
    # La UI de Odoo muestra el texto del body ("Propuesta … hecho"); a veces es
    # más fiel que el nombre crudo del many2one vía XML-RPC.
    if "body" in df.columns:
        tipo_body = df["body"].map(_tipo_desde_body_actividad)
        df["tipo"] = tipo_body.where(tipo_body.notna() & (tipo_body != ""), tipo_m2o)
    else:
        df["tipo"] = tipo_m2o
    df["vendedor"] = m2o_name(df["user_id"]) if "user_id" in df else "Sin asignar"
    df["equipo"] = m2o_name(df["team_id"]) if "team_id" in df else "Sin asignar"
    df["linea"] = classify_linea(df)
    return df, None


def _tipo_desde_body_actividad(body) -> str | None:
    """Extrae el nombre del tipo desde el mensaje 'X hecho' del chatter."""
    if body is None or body is False or (isinstance(body, float) and pd.isna(body)):
        return None
    text = str(body)
    if not text.strip():
        return None
    text = re.sub(r"<[^>]+>", " ", text)
    text = html.unescape(text)
    text = re.sub(r"\s+", " ", text).strip()
    m = re.search(r"(.+?)\s+hecho\b", text, flags=re.IGNORECASE)
    if not m:
        return None
    nombre = m.group(1).strip(" -:·|")
    # Evitar basura demasiado larga (body con notas largas).
    if not nombre or len(nombre) > 80:
        return None
    return nombre


@st.cache_data(ttl=600, show_spinner="Cargando actividades pendientes...")
def load_team_activities(team_ids: list[int], _v: int = _DATA_VERSION):
    """Pendientes abiertas sobre oportunidades (`mail.activity` / crm.lead).

    Equipo = mismo criterio que Odoo «Asignada a → Equipos de ventas»:
      - `user_id.sale_team_id` = equipo, o
      - `user_id` ∈ `crm.team.member_ids`.
    Solo `res_model=crm.lead` (no Pedido de Venta). Mes = `date_deadline`.
    """
    empty_cols = [
        "res_id", "activity_type_id", "user_id", "date_deadline", "create_date",
        "equipo", "equipo_id", "tipo", "vendedor", "mes", "linea",
    ]
    if not team_ids:
        return pd.DataFrame(columns=empty_cols), None

    teams = search_read(
        "crm.team",
        [("id", "in", [int(t) for t in team_ids])],
        ["id", "name", "member_ids"],
        limit=100,
    )
    if teams.empty:
        return pd.DataFrame(columns=empty_cols), None

    frames = []
    for _, team in teams.iterrows():
        tid = int(team["id"])
        tname = str(team["name"])
        members = [int(u) for u in (team.get("member_ids") or []) if u is not False and u is not None]
        # Dominio alineado al filtro de Odoo por equipo del asignado.
        domain = [
            ("res_model", "=", "crm.lead"),
            "|",
            ("user_id.sale_team_id", "=", tid),
            ("user_id", "in", members if members else [0]),
        ]
        try:
            part = search_read(
                "mail.activity",
                domain,
                ["res_id", "activity_type_id", "user_id", "date_deadline", "create_date"],
                limit=5000,
            )
        except Exception:
            # Fallback si sale_team_id no es filtrable vía XML-RPC.
            if not members:
                continue
            try:
                part = search_read(
                    "mail.activity",
                    [("res_model", "=", "crm.lead"), ("user_id", "in", members)],
                    ["res_id", "activity_type_id", "user_id", "date_deadline", "create_date"],
                    limit=5000,
                )
            except Exception as e:
                return pd.DataFrame(columns=empty_cols), f"No se pudo consultar mail.activity: {e}"
        if part.empty:
            continue
        part = part.copy()
        part["equipo"] = tname
        part["equipo_id"] = tid
        frames.append(part)

    if not frames:
        return pd.DataFrame(columns=empty_cols), None

    out = pd.concat(frames, ignore_index=True)
    # Misma actividad + mismo equipo no se duplica; sí puede estar en 2 equipos.
    out = out.drop_duplicates(subset=["id", "equipo_id"] if "id" in out.columns else ["res_id", "user_id", "date_deadline", "equipo_id"])
    out["tipo"] = m2o_name(out["activity_type_id"])
    out["vendedor"] = m2o_name(out["user_id"])
    out["date_deadline"] = pd.to_datetime(out["date_deadline"])
    out["mes"] = out["date_deadline"].dt.to_period("M").astype(str)
    out["linea"] = out["equipo"].map(linea_from_team_name).fillna("Sin línea")
    return out, None


@st.cache_data(ttl=600, show_spinner="Cargando horas de reuniones CRM (calendario)...")
def load_calendar_hours(date_from: str, date_to: str, team_ids: list[int]):
    """Horas de calendar.event ligadas a una oportunidad — proxy de
    'horas dedicadas a cada tipo de actividad' (mail.activity no guarda duración)."""
    cols = ["name", "start", "duration", "opportunity_id", "user_id"]
    have = available_fields("calendar.event")
    if "opportunity_id" not in have:
        return pd.DataFrame(columns=cols + ["linea", "persona", "mes"]), (
            "calendar.event no tiene opportunity_id. No se pueden cruzar reuniones con el CRM."
        )
    domain = [
        ("start", ">=", date_from),
        ("start", "<=", f"{date_to} 23:59:59"),
        ("opportunity_id", "!=", False),
    ]
    try:
        df = search_read("calendar.event", domain, pick_fields("calendar.event", cols))
    except Exception as e:
        return pd.DataFrame(columns=cols), f"No se pudo leer calendar.event: {e}"
    if df.empty:
        return df, None
    df["start"] = pd.to_datetime(df["start"])
    df["mes"] = df["start"].dt.to_period("M").astype(str)
    df["persona"] = m2o_name(df["user_id"]) if "user_id" in df else "Sin asignar"
    df["duration"] = pd.to_numeric(df.get("duration", 0), errors="coerce").fillna(0.0)
    opp_ids = [int(i) for i in m2o_id(df["opportunity_id"]).dropna().unique()]
    leads_domain = [("id", "in", opp_ids)]
    if team_ids:
        leads_domain.append(("team_id", "in", team_ids))
    leads = (
        search_read("crm.lead", leads_domain, ["id", "team_id", "name"])
        if opp_ids else pd.DataFrame(columns=["id", "team_id"])
    )
    if leads.empty:
        return df.iloc[0:0], None
    leads["equipo"] = m2o_name(leads["team_id"])
    df["opp_id"] = m2o_id(df["opportunity_id"])
    df = df.merge(leads[["id", "equipo"]], left_on="opp_id", right_on="id", how="inner")
    df["linea"] = classify_linea(df)
    df["tipo"] = df["name"].fillna("Reunión").astype(str)
    return df, None


def es_tipo_comercial(nombre: str) -> bool:
    n = (
        str(nombre).lower()
        .replace("á", "a").replace("é", "e").replace("í", "i")
        .replace("ó", "o").replace("ú", "u")
    )
    return any(t in n for t in TIPOS_COMERCIALES)


# ─────────────────────────────────────────────
# Helpers internos
# ─────────────────────────────────────────────
@st.cache_data(ttl=600, show_spinner=False)
def _models_exist(names: tuple[str, ...]) -> set[str]:
    found = set()
    for name in names:
        try:
            odoo_call(name, "fields_get", [], {"attributes": ["type"]})
            found.add(name)
        except Exception:
            continue
    return found
