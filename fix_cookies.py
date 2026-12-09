import json
import time

path = "tiktok_state.json"
with open(path, "r", encoding="utf-8") as f:
    data = json.load(f)

fixed = []
future = int(time.time()) + 86400 * 30
seen = set()

for c in data.get("cookies", []):
    dom = c.get("domain", ".tiktok.com")
    if dom == "tiktok.com":
        dom = ".tiktok.com"
    exp = c.get("expires", -1)
    if exp is None or exp <= 0:
        exp = future
    c["domain"] = dom
    c["expires"] = exp
    key = (c["name"], c["domain"])
    if key not in seen:
        fixed.append(c)
        seen.add(key)

    if c["name"] in ("sessionid", "sessionid_ss", "sid_tt", "sid_guard", "uid_tt", "uid_tt_ss", "ttwid", "msToken", "cmpl_token"):
        for extra_dom in (".tiktok.com", "www.tiktok.com"):
            k2 = (c["name"], extra_dom)
            if k2 not in seen:
                c2 = dict(c)
                c2["domain"] = extra_dom
                fixed.append(c2)
                seen.add(k2)

data["cookies"] = fixed
with open(path, "w", encoding="utf-8") as f:
    json.dump(data, f, indent=2)

print("УСПЕШНО починено кук:", len(fixed))
print("Список кук:", sorted(list({x["name"] for x in fixed})))
