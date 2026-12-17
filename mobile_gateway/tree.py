"""Click targets and compact views derived from a visual structure tree."""

import unicodedata
from statistics import median


def normalize_label(text):
    return "".join(unicodedata.normalize("NFKC", text).casefold().split())


def match_terms(query):
    return tuple(filter(None, (normalize_label(term) for term in (query or "").split("|"))))


def add_tap_targets(nodes, width, height):
    pairs = []
    for label in nodes:
        text = normalize_label(label["text"])
        if label["role"] != "text" or not text or len(text) > 24:
            continue
        _, top, _, bottom = label["bbox"]
        if bottom - top > .032:
            continue
        options = []
        for icon in nodes:
            if icon["interactable"] is not True:
                continue
            left, y1, right, y2 = icon["bbox"]
            icon_width, icon_height = right - left, y2 - y1
            gap = top - y2
            center_distance = abs(label["center"][0] - icon["center"][0])
            if (.11 <= icon_width <= .22 and .052 <= icon_height <= .13
                    and .72 <= (icon_width * width) / (icon_height * height) <= 1.38
                    and -.012 <= gap <= .037 and center_distance <= .043):
                options.append((center_distance + abs(gap) / 2, icon))
        options.sort(key=lambda option: option[0])
        if options and (len(options) == 1 or options[1][0] - options[0][0] >= .014):
            pairs.append((label, options[0][1]))

    # Only infer this relationship on an app grid with multiple rows and columns.
    if len({round(label["center"][0] * 8) for label, _ in pairs}) < 3 or len(
        {round(label["center"][1] * 10) for label, _ in pairs}
    ) < 2:
        return
    for label, icon in pairs:
        label["tap_target"] = {"kind": "icon", "id": icon["id"], "center": icon["center"]}
    offset = median(label["center"][1] - icon["center"][1] for label, icon in pairs)
    for label in nodes:
        x, y = label["center"]
        if (label["role"] != "text" or label.get("tap_target") or
                not normalize_label(label["text"]) or len(normalize_label(label["text"])) > 24 or
                label["bbox"][3] - label["bbox"][1] > .032):
            continue
        column = [icon["center"][0] for peer, icon in pairs if abs(x - peer["center"][0]) < .035]
        row = [peer for peer, _ in pairs if abs(y - peer["center"][1]) < .025]
        if column and row:
            label["tap_target"] = {
                "kind": "grid_icon", "id": label["id"],
                "center": [round(median(column), 5), round(y - offset, 5)],
            }


def page_labels(nodes):
    labels = set()
    for item in nodes:
        if item["role"] == "text" and .065 <= item["center"][1] <= .945:
            text = normalize_label(item["text"])
            if len(text) >= 2 and any(character.isalpha() for character in text):
                labels.add(text[:100])
    return labels


def same_page(previous, current):
    union = previous | current
    if not union:
        return True
    return len(previous & current) / len(union) >= .80


def compact_tree(snapshot, query, limit, since):
    nodes = snapshot["tree"]["children"]
    terms = match_terms(query)
    candidates = [
        item for item in nodes
        if any(term in normalize_label(item.get(field, "")) for term in terms for field in ("text", "value", "state"))
    ] if terms else [item for item in nodes if item["text"].strip()]
    if terms:
        candidates.sort(key=lambda item: (
            normalize_label(item["text"]) not in terms,
            not bool(item.get("tap_target")),
            item["role"] != "text",
        ))
    else:
        candidates.sort(key=lambda item: (
            not item["interactable"], item["center"][1] < .065,
            round(item["center"][1] * 30), item["center"][0],
        ))
    items = []
    seen = set()
    for item in candidates:
        label = normalize_label(item["text"])
        key = (label, round(item["center"][0] * 15), round(item["center"][1] * 30))
        if key in seen:
            continue
        seen.add(key)
        lean = {field: item[field] for field in ("id", "role", "text", "center", "interactable")}
        lean["text"] = lean["text"][:220]
        for field in ("kind", "state", "value"):
            if field in item:
                lean[field] = item[field]
        if item.get("tap_target"):
            lean["tap_target"] = item["tap_target"]
        if terms:
            row_values = [
                other["text"][:120] for other in nodes
                if other["role"] == "text" and other["id"] != item["id"] and
                abs(other["center"][1] - item["center"][1]) <= .017 and
                other["center"][0] > item["center"][0] + .045
            ]
            if row_values:
                lean["nearby_text"] = list(dict.fromkeys(row_values))[:3]
        items.append(lean)
        if len(items) == limit:
            break
    response = {key: value for key, value in snapshot.items() if key != "tree"}
    response.update({"total_nodes": len(nodes), "matched_nodes": len(candidates)})
    if since == snapshot["page_id"] and not terms:
        response["unchanged"] = True
        items = []
    response["tree"] = {"id": "screen", "role": "screen", "children": items}
    return response
