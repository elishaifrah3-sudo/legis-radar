"""Incremental Knesset OData monitor. Only labels changes 'new' with a prior snapshot."""
import json, os, re, time, hashlib
from datetime import datetime, timezone, timedelta
from pathlib import Path
from urllib.parse import urljoin
import requests

OUT = Path("docs/odata_snapshot.json")
V4 = "https://knesset.gov.il/OdataV4/ParliamentInfo/"
V3 = "https://knesset.gov.il/Odata/ParliamentInfo.svc/"
ENTITIES = {
    "bills": "KNS_Bill",
    "agendas": "KNS_Agenda",
    "questions": "KNS_Query",
    "committee_sessions": "KNS_CommitteeSession",
    "committee_agenda": "KNS_CmtSessionItem",
    "positions": "KNS_PersonToPosition",
    "plenum_sessions": "KNS_PlenumSession",
    "plenum_items": "KNS_PlmSessionItem",
    "bill_initiators": "KNS_BillInitiator",
}
MAX_ROWS = 1200
PAGE_SIZE = 100
HEADERS = {"User-Agent": "LegisRadar-DataMonitor/2.0", "Accept": "application/json"}
session = requests.Session()
session.headers.update(HEADERS)

def fetch_entity(entity):
    errors = []
    for base, version in ((V4, "v4"), (V3, "v3")):
        for ordered in (True, False):
            records, next_url, pages = [], base + entity, 0
            params = {"$format": "json", "$top": PAGE_SIZE}
            if ordered:
                params["$orderby"] = "LastUpdatedDate desc"
            try:
                while next_url and pages < MAX_ROWS // PAGE_SIZE:
                    resp = session.get(next_url, params=params if pages == 0 else None, timeout=35)
                    resp.raise_for_status()
                    payload = resp.json()
                    if isinstance(payload, dict) and "value" in payload:
                        chunk = payload["value"]
                        next_url = payload.get("@odata.nextLink") or payload.get("odata.nextLink")
                    elif isinstance(payload, dict) and "d" in payload:
                        chunk = payload["d"].get("results", [])
                        next_url = payload["d"].get("__next")
                    else:
                        raise ValueError("Unrecognized JSON format")
                    if not isinstance(chunk, list):
                        raise ValueError("No rows list")
                    records.extend(chunk)
                    pages += 1
                    if not next_url or not chunk:
                        next_url = None
                    if next_url and not next_url.startswith("http"):
                        next_url = urljoin(base, next_url)
                return records, {"status": "ok", "version": version, "ordered_by_last_update": ordered,
                                 "count_sampled": len(records), "truncated_or_more_unchecked": bool(next_url) or len(records) >= PAGE_SIZE,
                                 "limit": MAX_ROWS}
            except Exception as exc:
                errors.append(f"{version}/{('ordered' if ordered else 'unordered')}: {str(exc)[:150]}")
                time.sleep(0.25)
    return None, {"status": "error", "errors": errors}


def fetch_full_k26_bills():
    """Full, stable-ID enumeration of the CURRENT term; not a laying-date claim.

    Do not label last-update samples as new legislation. The first complete run
    initializes a baseline; only future full-to-full ID comparisons are valid.
    """
    errors = []
    for base, version, id_field in ((V4, "v4", "Id"), (V3, "v3", "BillID")):
        records, seen = [], set()
        skip, expected, next_url = 0, None, None
        try:
            for page in range(200):
                params = None if next_url else {
                    "$format": "json",
                    "$filter": "KnessetNum eq 26",
                    "$orderby": f"{id_field} asc",
                    "$top": str(PAGE_SIZE),
                    "$skip": str(skip),
                }
                if not next_url:
                    params["$count" if version == "v4" else "$inlinecount"] = (
                        "true" if version == "v4" else "allpages"
                    )
                url = next_url or base + "KNS_Bill"
                response = session.get(url, params=params, timeout=35)
                response.raise_for_status()
                payload = response.json()
                if "value" in payload:
                    chunk = payload["value"]
                    count = payload.get("@odata.count", payload.get("odata.count"))
                    following = payload.get("@odata.nextLink") or payload.get("odata.nextLink")
                elif "d" in payload:
                    body = payload["d"]
                    chunk = body.get("results", [])
                    count = body.get("__count")
                    following = body.get("__next")
                else:
                    raise ValueError("unrecognized OData payload")
                if not isinstance(chunk, list):
                    raise ValueError("missing record list")
                if count is not None:
                    expected = int(count)
                for row in chunk:
                    if int(row.get("KnessetNum") or -1) != 26:
                        raise ValueError("non-K26 bill within a K26-filtered page")
                    bill_id = row.get("Id") or row.get("BillID")
                    if bill_id is None or str(bill_id) in seen:
                        raise ValueError("missing or duplicate bill ID in full pagination")
                    seen.add(str(bill_id))
                    records.append(row)
                skip += len(chunk)
                if following:
                    next_url = following if following.startswith("http") else urljoin(base, following)
                else:
                    next_url = None
                if expected is not None and len(records) == expected:
                    break
                if not following and len(chunk) < PAGE_SIZE:
                    break
                if not chunk:
                    break
            else:
                raise ValueError("full enumeration exceeded 200 pages")

            if expected is not None and len(records) != expected:
                raise ValueError(f"incomplete K26 set: read {len(records)} expected {expected}")
            if not records:
                raise ValueError("empty K26 set: refusal to overwrite a valid baseline")
            return records, {
                "status": "ok", "version": version,
                "term": 26, "scope": "KNS_Bill KnessetNum eq 26",
                "complete_for_id_list": True,
                "ordered_by_last_update": False,
                "count_sampled": len(records),
                "expected_records": expected,
                "pages": (len(records) + PAGE_SIZE - 1) // PAGE_SIZE,
                "truncated_or_more_unchecked": False,
                "method": "full_stable_id_pagination",
                "caveat": "Full ID inventory does not prove submission or laying dates; check official bill PDFs and presidium decisions.",
            }
        except Exception as exc:
            errors.append(f"{version}: {str(exc)[:190]}")
            time.sleep(0.25)
    return None, {"status": "error", "scope": "K26 full bills", "errors": errors}


def scrub(value):
    if isinstance(value, dict):
        return {k: scrub(v) for k, v in value.items()
                if k not in ("__metadata",) and not k.startswith("@odata.")}
    if isinstance(value, list):
        return [scrub(v) for v in value]
    return value

def record_id(row):
    for key in ("Id", "BillID", "AgendaID", "QueryID", "CommitteeSessionID", "CommitteeSessionAgendaID", "CmtSessionItemID", "PersonToPositionID", "PlenumSessionID", "PlmSessionItemID", "BillInitiatorID"):
        if row.get(key) is not None:
            return str(row[key])
    return None

def fingerprint(row):
    return hashlib.sha256(json.dumps(row, sort_keys=True, ensure_ascii=False, default=str).encode()).hexdigest()

def is_business_bill(row):
    text = str(row.get("Name", "")).strip()
    tokens = ["עסק", "מסחר", "קמעונ", "יבוא", "ייצוא", "יצוא", "מכס", "מס הכנסה", "מע״מ",
              "מס ערך מוסף", "מסים", "מיסוי", "תקציב", "רגולצ", "תחרות", "צרכנ",
              "עבודה", "עובד", "מעסיק", "שכר", "ביטוח", "בנק", "אשראי", "פיננס",
              "תעשיי", "אנרגי", "חשמל", "דלק", "תחבור", "תעופ", "נמל", "תשתית",
              "תכנון והבני", "רישוי", "טכנולוג", "סייבר", "תקשורת", "שידור",
              "מזון", "מחיר", "חקלא", "רשות המס", "חברה", "תאגיד", "ארנונה",
              "פטור", "מכרז", "אסדרה", "ייבוא"]
    return any(word in text for word in tokens)

def bill_url(row):
    ident = row.get("BillID") or row.get("Id")
    return f"https://main.knesset.gov.il/Activity/Legislation/Laws/Pages/LawBill.aspx?t=lawsuggestionssearch&lawitemid={ident}" if ident else None

def main():
    now = datetime.now(timezone.utc).isoformat()
    try:
        previous = json.loads(OUT.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        previous = {}
    has_baseline = bool(previous.get("entities"))
    entities, coverage, changes = {}, {}, {}
    for logical, entity in ENTITIES.items():
        rows, state = (fetch_full_k26_bills() if logical == "bills" else fetch_entity(entity))
        coverage[logical] = state
        if rows is None:
            # Preserve previous data, explicitly mark stale. Never infer 'no changes' from failure.
            entities[logical] = previous.get("entities", {}).get(logical, {})
            changes[logical] = {"status": "unavailable", "added": [], "changed": []}
            continue
        current = {}
        for original in rows:
            row = scrub(original)
            ident = record_id(row)
            if ident:
                current[ident] = {"hash": fingerprint(row), "record": row}
        old = previous.get("entities", {}).get(logical, {})
        full_bill_baseline = bool(previous.get("coverage", {}).get("bills", {}).get("complete_for_id_list"))
        added = [x["record"] for ident, x in current.items() if ident not in old] if has_baseline and (logical != "bills" or full_bill_baseline) else []
        changed = [x["record"] for ident, x in current.items() if ident in old and x["hash"] != old[ident]["hash"]] if has_baseline and (logical != "bills" or full_bill_baseline) else []
        # An ID appearing in a limited rolling window is not necessarily first-ever created.
        changes[logical] = {
            "status": ("full_id_baseline_initialized" if logical == "bills" and not full_bill_baseline else ("comparison_available" if has_baseline else "baseline_initialized")),
            "added_to_sample_not_necessarily_new": added[:500],
            "modified_records": changed[:500],
            "added_count": len(added), "modified_count": len(changed),
            "full_id_comparison": logical == "bills" and full_bill_baseline,
            "knesset_term": 26 if logical == "bills" else None,
        }
        entities[logical] = current
        print(logical, state["status"], len(current), "added in sampled window", len(added), "modified", len(changed))
    candidates = changes.get("bills", {}).get("added_to_sample_not_necessarily_new", [])
    business = [dict(row, source_url=bill_url(row)) for row in candidates if is_business_bill(row)]
    report = {
        "generated_at": now, "first_snapshot": not has_baseline,
        "source": "Knesset OData V4 where reachable; legacy OData V3 fallback",
        "coverage": coverage,
        "changes": changes,
        "business_bills_added_to_sample": business,
        "warning": "KNS_Bill for K26 uses a full, verified ID set; the first complete run initializes a new baseline and is NOT a set of new bills. Full-to-full changes are ID discoveries, not official filing or laying dates: verify against dated Knesset PDFs and presidium records. All other entities remain bounded samples; LastUpdatedDate is never a laying date."
    }
    OUT.parent.mkdir(parents=True, exist_ok=True)
    OUT.write_text(json.dumps({"generated_at": now, "entities": entities, "coverage": coverage}, ensure_ascii=False, indent=2), encoding="utf-8")
    Path("docs/odata_changes.json").write_text(json.dumps(report, ensure_ascii=False, indent=2), encoding="utf-8")

if __name__ == "__main__":
    main()
