from app.errors import Conflict, Missing
from app.jsoncodec import digest, dump, integer, load

DEFAULT_PARAMS = {"front_slots": 1, "min_exposures": 5,
                  "arrival_threshold": 0.7, "lift_threshold": 1.25}
VERDICTS = ("intrinsic", "position_driven", "weak", "pending")
OUTCOME_EVENTS = ("selected", "completed", "rejected")


def _fraction(value, name):
    if type(value) not in (int, float) or isinstance(value, bool) or not 0 <= value <= 1:
        raise Conflict(f"{name} must be a number from 0 through 1")
    return float(value)


def _lift(value, name):
    if type(value) not in (int, float) or isinstance(value, bool) or value < 1:
        raise Conflict(f"{name} must be a number no less than 1")
    return float(value)


def review_params(payload=None):
    payload = payload or {}
    if type(payload) is not dict:
        raise Conflict("review parameters must be an object")
    params = {
        "front_slots": integer(payload.get("front_slots", DEFAULT_PARAMS["front_slots"]),
                               "front_slots", 1, 50),
        "min_exposures": integer(payload.get("min_exposures", DEFAULT_PARAMS["min_exposures"]),
                                 "min_exposures", 1, 1_000_000),
        "arrival_threshold": _fraction(payload.get("arrival_threshold",
                                                    DEFAULT_PARAMS["arrival_threshold"]),
                                       "arrival_threshold"),
        "lift_threshold": _lift(payload.get("lift_threshold",
                                            DEFAULT_PARAMS["lift_threshold"]),
                                "lift_threshold"),
    }
    if params["lift_threshold"] < 1:
        raise Conflict("lift_threshold must be at least 1")
    generation = payload.get("generation")
    if generation is not None:
        params["generation"] = integer(generation, "generation", 1)
    return params


def _rate(numerator, denominator):
    return round(numerator / denominator, 6) if denominator else None


def _empty_bucket(name):
    return {"bucket": name, "exposures": 0, "selections": 0, "completed": 0, "arrivals": 0,
            "failures": 0, "selection_rate": None, "arrival_rate": None}


def _scope_clause(generation):
    if generation is None:
        return "", ()
    return " JOIN impressions AS i ON i.id=e.impression WHERE i.generation=?", (generation,)


def _exposure_rows(db, params):
    clause, sql_params = _scope_clause(params.get("generation"))
    sql = (
        "SELECT e.item AS item, "
        "SUM(CASE WHEN e.position<=? THEN 1 ELSE 0 END) AS front, "
        "SUM(CASE WHEN e.position>? THEN 1 ELSE 0 END) AS back, "
        "MIN(e.position) AS best_position, MAX(e.position) AS worst_position, COUNT(*) AS total "
        "FROM exposure_items AS e" + clause + " GROUP BY e.item"
    )
    return db.execute(sql, (params["front_slots"], params["front_slots"], *sql_params))


def _outcome_rows(db, params):
    # Responses carry a (impression,item,event) primary key, so the grouped subquery returns
    # each confirmed event exactly once even after retries or backfills; joining after that
    # aggregation also avoids probing the response index for every one of the 480k exposure rows.
    if params.get("generation") is None:
        scope, scope_params = "", ()
    else:
        scope, scope_params = (
            " JOIN impressions AS gi ON gi.id=rs.impression WHERE gi.generation=?",
            (params["generation"],),
        )
    sql = (
        "SELECT ei.item AS item, ra.event AS event, "
        "SUM(CASE WHEN ei.position<=? THEN 1 ELSE 0 END) AS front, "
        "SUM(CASE WHEN ei.position>? THEN 1 ELSE 0 END) AS back, COUNT(*) AS total "
        "FROM (SELECT rs.impression AS impression, rs.item AS item, rs.event AS event "
        "FROM responses AS rs" + scope + " GROUP BY rs.impression, rs.item, rs.event) AS ra "
        "JOIN exposure_items AS ei ON ei.impression=ra.impression AND ei.item=ra.item"
        " GROUP BY ei.item, ra.event"
    )
    return db.execute(sql, (params["front_slots"], params["front_slots"], *scope_params))


def _high_water(db, table):
    return db.execute(f"SELECT COALESCE(MAX(rowid),0) FROM {table}").fetchone()[0]


def _apply_outcome(items, row, params):
    item = items.setdefault(row["item"], {
        "front": _empty_bucket("front"), "back": _empty_bucket("back"),
        "best_position": None, "worst_position": None,
    })
    event, front_count, back_count = row["event"], row["front"], row["back"]
    for bucket_name, count in (("front", front_count), ("back", back_count)):
        bucket = item[bucket_name]
        if event == "selected":
            bucket["selections"] += count
        elif event == "completed":
            bucket["completed"] += count
            bucket["arrivals"] += count
        elif event == "rejected":
            bucket["completed"] += count
            bucket["failures"] += count


def _verdict(item, params):
    front, back = item["front"], item["back"]
    total_exposures = front["exposures"] + back["exposures"]
    minimum = params["min_exposures"]
    if total_exposures < minimum:
        return "pending", "insufficient_sample"
    if front["exposures"] == 0 or back["exposures"] == 0:
        return "pending", "single_position_bucket"
    if front["exposures"] < minimum or back["exposures"] < minimum:
        return "pending", "insufficient_bucket_sample"
    front_rate, back_rate = front["arrival_rate"], back["arrival_rate"]
    front_good = front_rate is not None and front_rate >= params["arrival_threshold"]
    back_good = back_rate is not None and back_rate >= params["arrival_threshold"]
    front_bad = front_rate is not None and front_rate < params["arrival_threshold"]
    back_bad = back_rate is not None and back_rate < params["arrival_threshold"]
    # Actual receipts decide: a route cannot be reclassified just because its slot moved.
    if (front_good and back_bad) or (front_bad and back_good):
        return "pending", "conflicting_arrival_feedback"
    if front_good and back_good:
        return "intrinsic", "arrivals_consistent_across_positions"
    if front_bad and back_bad:
        return "weak", "arrivals_below_standard_in_both_positions"
    if back_good:
        return "intrinsic", "back_position_meets_arrival_standard"
    if front_good:
        if item["display_boost"]:
            return "position_driven", "front_only_signal_with_selection_boost"
        return "pending", "no_back_position_outcome"
    if front_bad:
        return "weak", "front_position_below_arrival_standard"
    if back_bad:
        return "weak", "back_position_below_arrival_standard"
    return "pending", "no_arrival_feedback"


def _finalize_item(item_id, item, params):
    for bucket in (item["front"], item["back"]):
        bucket["selection_rate"] = _rate(bucket["selections"], bucket["exposures"])
        bucket["arrival_rate"] = _rate(bucket["arrivals"], bucket["completed"])
    front, back = item["front"], item["back"]
    if front["exposures"] and back["exposures"]:
        if back["selections"] == 0:
            # The ratio is undefined when the back bucket was never selected; report the
            # front rate under a finite cap so the boost remains visible without faking infinity.
            selection_lift = round(max(front["selection_rate"] or 0.0, params["lift_threshold"]), 6)
            boost = front["selections"] > 0
        elif front["selections"] == 0:
            selection_lift, boost = 0.0, False
        else:
            selection_lift = round(front["selection_rate"] / back["selection_rate"], 6)
            boost = selection_lift >= params["lift_threshold"]
    else:
        selection_lift, boost = None, False
    item["display_boost"] = boost
    verdict, reason = _verdict(item, params)
    positions_seen = [name for name in ("front", "back") if item[name]["exposures"]]
    totals = {name: front[name] + back[name]
              for name in ("exposures", "selections", "completed", "arrivals", "failures")}
    return {
        "item_id": item_id, "positions_seen": positions_seen,
        "best_position": item["best_position"], "worst_position": item["worst_position"],
        "totals": totals, "front": front, "back": back,
        "selection_lift": selection_lift, "display_boost": boost,
        "verdict": verdict, "reason": reason,
    }


def build_sheet(db, params):
    items = {}
    for row in _exposure_rows(db, params):
        items[row["item"]] = {
            "front": {**_empty_bucket("front"), "exposures": row["front"]},
            "back": {**_empty_bucket("back"), "exposures": row["back"]},
            "best_position": row["best_position"], "worst_position": row["worst_position"],
        }
    event_totals = {event: 0 for event in OUTCOME_EVENTS}
    for row in _outcome_rows(db, params):
        _apply_outcome(items, row, params)
        event_totals[row["event"]] += row["total"]
    finalized = [_finalize_item(item_id, item, params) for item_id, item in sorted(items.items())]
    verdict_counts = {verdict: 0 for verdict in VERDICTS}
    for entry in finalized:
        verdict_counts[entry["verdict"]] += 1
    generation = params.get("generation")
    if generation is None:
        impressions = db.execute("SELECT COUNT(*) FROM impressions").fetchone()[0]
    else:
        impressions = db.execute("SELECT COUNT(*) FROM impressions WHERE generation=?",
                                 (generation,)).fetchone()[0]
    return {
        "scope": {"generation": generation},
        "parameters": {key: params[key] for key in
                       ("front_slots", "min_exposures", "arrival_threshold", "lift_threshold")},
        "high_water": {"exposure": _high_water(db, "exposure_items"),
                       "response": _high_water(db, "responses")},
        "totals": {
            "impressions": impressions,
            "exposures": sum(entry["totals"]["exposures"] for entry in finalized),
            "items": len(finalized),
            "events": event_totals,
            "verdicts": verdict_counts,
        },
        "items": finalized,
    }


def _content_checksum(sheet):
    return digest({key: value for key, value in sheet.items() if key not in ("review_no", "checksum")})


def publish_sheet(db, actor, params):
    sheet = build_sheet(db, params)
    checksum = _content_checksum(sheet)
    cursor = db.execute(
        "INSERT INTO review_sheets(actor,body,checksum,exposure_high_water,response_high_water) "
        "VALUES (?,?,?,?,?)",
        (actor, dump({**sheet, "checksum": checksum}), checksum,
         sheet["high_water"]["exposure"], sheet["high_water"]["response"]),
    )
    review_no = cursor.lastrowid
    db.execute(
        "INSERT INTO live_review VALUES (1,?) "
        "ON CONFLICT(singleton) DO UPDATE SET review_no=excluded.review_no",
        (review_no,),
    )
    return get_sheet(db, review_no)


def get_sheet(db, review_no):
    integer(review_no, "review_no", 1)
    row = db.execute("SELECT * FROM review_sheets WHERE review_no=?", (review_no,)).fetchone()
    if row is None:
        raise Missing("Review sheet does not exist")
    sheet = load(row["body"])
    if _content_checksum(sheet) != row["checksum"]:
        raise Conflict("Stored review sheet does not match its checksum")
    if sheet.get("review_no") != review_no:
        sheet = {**sheet, "review_no": review_no}
    return sheet


def live_sheet(db):
    row = db.execute("SELECT review_no FROM live_review").fetchone()
    return None if row is None else get_sheet(db, row["review_no"])


def recent_sheets(db, limit=50):
    integer(limit, "limit", 1, 100)
    rows = db.execute(
        "SELECT review_no,actor,created,checksum,exposure_high_water,response_high_water,body "
        "FROM review_sheets ORDER BY review_no DESC LIMIT ?", (limit,))
    return [{"review_no": row["review_no"], "actor": row["actor"], "created": row["created"],
             "checksum": row["checksum"],
             "exposure_high_water": row["exposure_high_water"],
             "response_high_water": row["response_high_water"],
             "verdicts": load(row["body"])["totals"]["verdicts"]} for row in rows]
