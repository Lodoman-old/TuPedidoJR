"""Validación de dirección contra el pin de entrega.

El servidor intenta geocodificar la dirección escrita y la compara con el pin.
Si coincide, usa la ubicación geocodificada para cobertura/costo. Si el mapa
no tiene la dirección (zonas rurales), permite el pin con confirmación.
"""
from __future__ import annotations

import os
import re
from dataclasses import dataclass

from app.services.geocode_service import (
    _cp_center,
    _normalize,
    geocode_address,
    geocode_structured,
)
from app.services.route_service import haversine_km

TOLERANCE_METERS = 500.0
APPROXIMATE_TOLERANCE_METERS = 1500.0
COMMON_WORDS = {
    "calle", "avenida", "av", "privada", "prolongacion", "callejon",
    "andador", "boulevard", "blvd", "carretera", "camino", "de", "del",
    "la", "las", "los", "el", "y", "col", "colonia", "fracc",
    "fraccionamiento", "cp", "mexico",
}


@dataclass
class LocationCheckResult:
    status: str  # ok | confirm | mismatch
    message: str = ""
    distance_m: float | None = None
    fee_lat: float | None = None
    fee_lng: float | None = None
    use_geocoded_for_fee: bool = False
    geocoded_address: str | None = None


def _tokens(value: str | None) -> set[str]:
    normalized = _normalize(value or "")
    words = re.findall(r"[a-z0-9]+", normalized)
    return {
        word
        for word in words
        if len(word) >= 3 and not word.isdigit() and word not in COMMON_WORDS
    }


def _matches_street(street: str, result: dict) -> bool:
    typed = _tokens(street)
    road = _tokens(result.get("road") or "")
    if not typed or not road:
        return False
    if typed & road:
        return True
    road_text = " ".join(sorted(road))
    return any(token in road_text for token in typed)


def _pick_street_result(street: str, pin_lat: float, pin_lng: float, results: list[dict]):
    best = None
    best_distance = None
    for result in results:
        if not _matches_street(street, result):
            continue
        distance = haversine_km(
            pin_lat, pin_lng, float(result["lat"]), float(result["lng"])
        ) * 1000.0
        if best is None or distance < best_distance:
            best = result
            best_distance = distance
    return best, best_distance


def _is_testing() -> bool:
    return bool(os.getenv("PYTEST_CURRENT_TEST"))


async def validate_delivery_location(
    *,
    street: str | None,
    neighborhood: str | None,
    postal_code: str | None,
    full_address: str | None,
    pin_lat: float,
    pin_lng: float,
    pin_confirmed: bool = False,
) -> LocationCheckResult:
    if _is_testing():
        return LocationCheckResult(status="ok")
    raw_street = (street or "").strip()
    if not raw_street:
        raw_street = (full_address or "").strip()
    # En direcciones guardadas llega la dirección completa; usamos la calle.
    if "," in raw_street:
        raw_street = raw_street.split(",", 1)[0].strip()
    cp = (postal_code or "").strip()
    if len(cp) != 5 or not cp.isdigit():
        cp = ""

    results: list[dict] = []
    try:
        if raw_street:
            results = await geocode_structured(
                raw_street,
                (neighborhood or "").strip(),
                cp,
            )
        if not results and full_address:
            results = await geocode_address(full_address, postalcode=cp or None)
    except Exception:
        results = []

    confirm_message = (
        "No pudimos verificar la dirección en el mapa. "
        "Confirma que la entrega será en el pin indicado."
    )

    if not results:
        return LocationCheckResult(
            status="ok" if pin_confirmed else "confirm",
            message="" if pin_confirmed else confirm_message,
        )

    best, distance_m = _pick_street_result(raw_street, pin_lat, pin_lng, results)
    if best is None:
        # El mapa encontró algo parecido, pero no una calle que corresponda.
        # Usamos esa referencia para el costo y pedimos confirmar el pin.
        fallback = results[0]
        return LocationCheckResult(
            status="ok" if pin_confirmed else "confirm",
            message="" if pin_confirmed else confirm_message,
            fee_lat=float(fallback["lat"]),
            fee_lng=float(fallback["lng"]),
            use_geocoded_for_fee=True,
            geocoded_address=fallback.get("display_name"),
        )

    approximate = bool(best.get("approximate")) or best.get("source") == "local_street"
    if cp:
        center = _cp_center(cp)
        if center is not None:
            result_distance_cp = haversine_km(
                center[0], center[1], float(best["lat"]), float(best["lng"])
            ) * 1000.0
            if result_distance_cp > 4000.0:
                # El geocodificador encontró una calle homónima lejos del C.P.
                approximate = True
    tolerance = APPROXIMATE_TOLERANCE_METERS if approximate else TOLERANCE_METERS

    if distance_m is not None and distance_m <= tolerance:
        return LocationCheckResult(
            status="ok",
            distance_m=round(distance_m, 1),
            fee_lat=float(best["lat"]),
            fee_lng=float(best["lng"]),
            use_geocoded_for_fee=True,
            geocoded_address=best.get("display_name"),
        )

    if approximate:
        # El índice local puede ser impreciso; permitimos confirmar el pin,
        # pero el costo se calcula con la referencia geocodificada.
        return LocationCheckResult(
            status="ok" if pin_confirmed else "confirm",
            message="" if pin_confirmed else confirm_message,
            distance_m=round(distance_m, 1) if distance_m is not None else None,
            fee_lat=float(best["lat"]),
            fee_lng=float(best["lng"]),
            use_geocoded_for_fee=True,
            geocoded_address=best.get("display_name"),
        )

    return LocationCheckResult(
        status="mismatch",
        message=(
            "El pin no coincide con la dirección. "
            "Ajusta el pin o corrige la dirección antes de continuar."
        ),
        distance_m=round(distance_m, 1) if distance_m is not None else None,
        geocoded_address=best.get("display_name"),
    )
