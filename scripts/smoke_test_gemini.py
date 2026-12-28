"""End-to-end check of Gemini support using Google's OFFICIAL SDK against a running gateway.

    pip install google-genai
    ADMIN_TOKEN=admin-secret python scripts/smoke_gemini.py

(Point the gateway's GEMINI_BASE_URL at the mock provider to run this without a Google key.)
"""
import os
import secrets
import sys
import time

import httpx

try:
    from google import genai
    from google.genai import errors, types
except ImportError:
    sys.exit("This script needs Google's SDK:  pip install google-genai")

GW = os.getenv("GATEWAY_URL", "http://localhost:8000")
ADMIN = {"authorization": "Bearer " + os.getenv("ADMIN_TOKEN", "")}
RUN = secrets.token_hex(3)
MODEL, NEW_MODEL = "gemini-3-flash-preview", f"gemini-x-{RUN}"
results: list[bool] = []
http = httpx.Client(base_url=GW, timeout=30, headers=ADMIN)


def check(name, cond, detail=""):
    results.append(bool(cond))
    print(("PASS  " if cond else "FAIL  ") + name + (f"   [{detail}]" if detail else ""))


def client_for(key):
    return genai.Client(api_key=key, http_options=types.HttpOptions(base_url=GW, api_version="v1beta"))


def new_key(**body):
    r = http.post("/admin/keys", json=body)
    assert r.status_code == 201, r.texttest_gemini_api_call
    return r.json()


def refused(fn):
    try:
        fn()
    except errors.APIError as e:
        return e
    return None


def spend(team):
    time.sleep(2.2)                                                      # batch writer flush
    return float(http.get("/admin/keys", params={"team": team}).json()[0]["spent_this_month_usd"])


team = f"gem-{RUN}"
k = new_key(team=team, project="p1", name=f"gem-{RUN}")
sdk = client_for(k["key"])

# ---- normal calls with the official client -------------------------------------------------------------------------
r = sdk.models.generate_content(model=MODEL, contents="Explain AI in sinlge sentence")
check("generate_content works through the gateway", bool(r.text), (r.text or ""))
u = r.usage_metadata
check("the SDK receives usage metadata untouched", u and u.prompt_token_count > 0 and u.candidates_token_count > 0, f"prompt={u.prompt_token_count} out={u.candidates_token_count}")

################################################
################################################
############ Additional Test Cases #############
################################################
################################################

# chunks = list(sdk.models.generate_content_stream(model=MODEL, contents="Say hello", alt="sse"))
# check("streaming (alt=sse) works and arrives in several chunks", len(chunks) >= 3 and "".join(c.text or "" for c in chunks))
# check("only the last chunk carries usage", chunks[-1].usage_metadata is not None and all(       c.usage_metadata is None for c in chunks[:-1]))
# check("the response model version is passed through", chunks[0].model_version == MODEL)
# s = spend(team)
# check("both calls were metered and costed from the seeded price", s > 0, f"${s:.8f} this month")

# # ---- the other way Google clients authenticate ----------------------------------------------------------------------------
# r = httpx.post(f"{GW}/v1beta/models/{MODEL}:generateContent", params={"key": k["key"]}, json={"contents": [{"parts": [{"text": "hi"}]}]})
# check("a gateway key in the ?key= parameter works too", r.status_code == 200)

# # ---- a model nobody priced yet, then price it through the admin API -----------------------------------------------------------
# sdk.models.generate_content(model=NEW_MODEL, contents="hi")
# before = spend(team)
# unpriced = [x for x in http.get("/admin/prices/unpriced").json() if x["model"] == NEW_MODEL]
# check("an unpriced Gemini model is reported by /admin/prices/unpriced", len(unpriced) == 1 and unpriced[0]["provider"] == "gemini")
# r = http.put(f"/admin/prices/gemini/{NEW_MODEL}", json={"input_per_mtok": "1.0", "output_per_mtok": "2.0"})
# check("the admin API accepts prices for provider 'gemini'", r.status_code == 200)
# sdk.models.generate_content(model=NEW_MODEL, contents="hi")
# after = spend(team)
# check("the new price applies immediately", after > before, f"+${after - before:.8f}")

# # ---- refusals reach the SDK as proper Google errors ------------------------------------------------------------------------------
# bad_sdk = client_for("gw-not-a-real-key")            # keep a reference: the SDK closes its HTTP client when garbage-collected
# e = refused(lambda: bad_sdk.models.generate_content(model=MODEL, contents="hi"))
# check("unknown key -> 401 UNAUTHENTICATED", e and (e.code, e.status) == (401, "UNAUTHENTICATED"), e and f"{e.code} {e.status}")
# google_sdk = client_for("AIzaSyThisIsARealLookingGoogleKey000000000")
# e = refused(lambda: google_sdk.models.generate_content(model=MODEL, contents="hi"))
# check("a real Google key is refused, never forwarded", e and e.code == 401)

# http.patch(f"/admin/keys/{k['id']}", json={"allowed_models": [MODEL]})
# e = refused(lambda: sdk.models.generate_content(model="gemini-2.0-flash", contents="hi"))
# check("model outside the allow-list (read from the URL) -> 403", e and (e.code, e.status) == (403, "PERMISSION_DENIED"), e and f"{e.code} {e.status}")
# check("an allowed model still works", bool(sdk.models.generate_content(model=MODEL, contents="hi").text))

# http.patch(f"/admin/keys/{k['id']}", json={"rate_limit_rpm": 2})
# time.sleep(0.2)
# codes = []
# for _ in range(4):
#     e = refused(lambda: sdk.models.generate_content(model=MODEL, contents="hi"))
#     codes.append(e.code if e else 200)
# check("rate limit -> 429 RESOURCE_EXHAUSTED", 429 in codes, str(codes))

# poor = new_key(team=f"gem-poor-{RUN}", name="tiny", monthly_budget_usd="0.0001")
# psdk = client_for(poor["key"])
# codes = []
# for _ in range(40):
#     e = refused(lambda: psdk.models.generate_content(model=MODEL, contents="Say hello"))
#     codes.append(e.code if e else 200)
#     if e:
#         break
# check("budget exhausted -> 402", codes[-1] == 402 and codes.count(200) >= 1, f"{codes.count(200)} ok, then {codes[-1]}")

# # ---- unsupported methods fail clearly instead of bypassing metering -----------------------------------------------------------------------
# e = refused(lambda: sdk.models.embed_content(model="gemini-embedding-001", contents="hello"))
# check("embeddings are refused clearly (not metered, so not offered)", e and (e.code, e.status) == (404, "NOT_FOUND"))
# e = refused(lambda: sdk.models.count_tokens(model=MODEL, contents="hello"))
# check("countTokens is refused clearly", e and e.code == 404)

# sys.exit(0 if all(results) else 1)