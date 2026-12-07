"""Fetch part metadata from the LCSC product API."""

from __future__ import annotations

import json
import urllib.error
import urllib.request
from dataclasses import dataclass, field
from typing import Any

from .errors import ImportErrorWithExitCode
from .types import LcscId

LCSC_API_URL = "https://wmsc.lcsc.com/ftps/wm/product/detail"
JLCPCB_DETAIL_URL = "https://cart.jlcpcb.com/shoppingCart/smtGood/getComponentDetail"


@dataclass
class LCSCPart:
    lcsc_id: LcscId
    manufacturer: str
    mpn: str
    description: str
    datasheet_url: str
    package: str
    category: str
    parent_category: str
    attributes: dict[str, str] = field(default_factory=dict)
    stock: int | None = None
    jlcpcb_part_type: str | None = None


def parse_jlcpcb_info(body: dict[str, Any]) -> tuple[str | None, int | None]:
    """Extract (jlcpcb_part_type, stock) from a JLCPCB component-detail response."""
    data = body.get("data")
    if not isinstance(data, dict):
        return None, None
    raw_type = data.get("componentLibraryType")
    part_type: str | None = None
    if raw_type == "base":
        part_type = "Basic"
    elif raw_type == "expand":
        part_type = "Extended"
    raw_stock = data.get("stockCount")
    stock = raw_stock if isinstance(raw_stock, int) and not isinstance(raw_stock, bool) else None
    return part_type, stock


def fetch_jlcpcb_info(lcsc_id: LcscId) -> tuple[str | None, int | None]:
    """Best-effort lookup of JLCPCB Basic/Extended classification and stock."""
    url = f"{JLCPCB_DETAIL_URL}?componentCode={lcsc_id}"
    req = urllib.request.Request(
        url,
        headers={"User-Agent": "kicad-partsmith/0.1"},
    )
    try:
        with urllib.request.urlopen(req, timeout=10) as resp:
            body = json.loads(resp.read())
    except (urllib.error.URLError, TimeoutError, ValueError):
        return None, None
    return parse_jlcpcb_info(body)


def fetch_part(lcsc_id: LcscId) -> LCSCPart:
    """Fetch part details from the LCSC product API (and JLCPCB Basic/stock info)."""
    url = f"{LCSC_API_URL}?productCode={lcsc_id}"
    req = urllib.request.Request(
        url,
        headers={"User-Agent": "kicad-partsmith/0.1"},
    )
    try:
        with urllib.request.urlopen(req, timeout=15) as resp:
            body = json.loads(resp.read())
    except (urllib.error.URLError, TimeoutError) as err:
        raise ImportErrorWithExitCode(
            f"failed to fetch {lcsc_id} from LCSC: {err}", exit_code=2
        ) from err
    part = parse_part(lcsc_id, body)
    part_type, jlc_stock = fetch_jlcpcb_info(lcsc_id)
    part.jlcpcb_part_type = part_type
    if jlc_stock is not None:
        part.stock = jlc_stock
    return part


def parse_part(lcsc_id: LcscId, body: dict[str, Any]) -> LCSCPart:
    """Build an LCSCPart from an LCSC product API response body."""
    if not body.get("ok") or body.get("result") is None:
        msg = body.get("msg", "unknown error")
        raise ImportErrorWithExitCode(f"LCSC API error for {lcsc_id}: {msg}", exit_code=2)

    result = body["result"]

    attributes: dict[str, str] = {}
    for param in result.get("paramVOList") or []:
        name = param.get("paramNameEn", "")
        value = param.get("paramValueEn", "")
        if name and value:
            attributes[name] = value

    def text(key: str) -> str:
        value = result.get(key)
        return value if isinstance(value, str) else ""

    raw_stock = result.get("stockNumber")
    stock = raw_stock if isinstance(raw_stock, int) and not isinstance(raw_stock, bool) else None

    return LCSCPart(
        lcsc_id=lcsc_id,
        manufacturer=text("brandNameEn"),
        mpn=text("productModel"),
        description=text("productDescEn"),
        datasheet_url=text("pdfUrl"),
        package=text("encapStandard"),
        category=text("catalogName"),
        parent_category=text("parentCatalogName"),
        attributes=attributes,
        stock=stock,
    )
