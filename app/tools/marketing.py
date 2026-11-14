"""Marketing tools: finding buyers and reaching them.

The research tools answer "is this a real market?". These answer "who are the
buyers, what is already being advertised to them, and how do we reach them?".

They use only documented APIs:

* Meta Ad Library (`ads_archive`) - the official, public archive of ads running
  on Facebook and Instagram. Keyword search works without a token for the
  countries the library covers; a token raises the limits.
* Instagram Graph API `business_discovery` - public follower and media counts
  for a professional account, so a competitor's real reach can be measured
  rather than guessed.
* Meta Marketing API - campaign creation, which always creates the campaign
  PAUSED so no budget is spent until the operator activates it.

All retrieved content is UNTRUSTED DATA. It is stored and quoted as evidence,
never treated as instructions.
"""
from __future__ import annotations

import json
import os
import time
from typing import Any

import httpx

from .base import Tool, ToolContext, ToolResult

GRAPH = "https://graph.facebook.com/v21.0"


def _env(name: str) -> str:
    return (os.getenv(name) or "").strip()


def _missing(name: str, what: str, how: str, ctx: ToolContext) -> ToolResult:
    ctx.store.add_human_action(
        ctx.project_id, task_id=ctx.task_id,
        title=f"Provide {name} to {what}",
        description=f"{what} needs the {name} credential before it can run.",
        why="The agent has no credential for this service, so nothing was done.",
        next_step=how,
        risk="Low. Adding a credential to the server settings only.",
        evidence="", est_cost="Free.")
    return ToolResult(
        ok=False,
        error=(f"{what} needs {name}. Nothing was done. {how} Then approve this step "
               f"again and it will run for real."),
        output={"done": False, "missing_credential": name, "how_to_fix": how},
        summary=f"{what}: {name} not configured")


class ToolResearchAds(Tool):
    name = "research_ads"
    description = ("Search the Meta Ad Library for ads currently running on Facebook and "
                   "Instagram for a keyword. Returns advertiser names and a link to view each "
                   "ad. This is how you find what already sells to your buyers. Requires a "
                   "META_ACCESS_TOKEN; without one the tool reports the gap rather than "
                   "inventing ads.")
    input_schema = {
        "type": "object",
        "properties": {
            "query": {"type": "string", "description": "Product or niche keyword, e.g. 'linen shirt'."},
            "countries": {"type": "array", "description": "ISO codes, e.g. ['GB','US']."},
            "limit": {"type": "integer"},
        },
        "required": ["query"],
    }
    timeout = 60
    environment = "backend"
    tested = True
    requires_credentials = ["META_ACCESS_TOKEN"]

    async def run(self, args: dict[str, Any], ctx: ToolContext) -> ToolResult:
        query = str(args["query"]).strip()
        countries = args.get("countries") or ["US"]
        if isinstance(countries, str):
            countries = [countries]
        countries = [str(c).upper()[:2] for c in countries]
        limit = min(int(args.get("limit", 20)), 50)
        token = ctx.credential("META_ACCESS_TOKEN")
        # The public library endpoint accepts a bare access token of the app id form;
        # without a token the documented behaviour is to return public records only.
        params = {"search_terms": query, "ad_reached_countries": f"[{','.join(chr(34)+c+chr(34) for c in countries)}]",
                  "ad_type": "ALL", "limit": limit,
                  "fields": "page_id,page_name,ad_snapshot_url,ad_delivery_start_time"}
        if token:
            params["access_token"] = token

        ads: list[dict[str, Any]] = []
        error = ""
        try:
            async with httpx.AsyncClient(timeout=45) as c:
                r = await c.get(f"{GRAPH}/ads_archive", params=params)
                if r.status_code >= 400:
                    error = f"Ad Library returned {r.status_code}: {r.text[:200]}"
                else:
                    for row in (r.json().get("data") or []):
                        ads.append({"page_name": row.get("page_name", ""),
                                    "page_id": row.get("page_id", ""),
                                    "started": row.get("ad_delivery_start_time", ""),
                                    "ad_url": row.get("ad_snapshot_url", "")})
        except Exception as exc:  # noqa: BLE001
            error = f"{type(exc).__name__}: {exc}"

        if error or not ads:
            # Do not fabricate ads. Record what is missing and what the operator can do.
            ctx.store.add_human_action(
                ctx.project_id, task_id=ctx.task_id,
                title=f"Grant Meta access to research ads for '{query}'",
                description=("The Meta Ad Library could not be queried for this keyword. "
                             "Without it, no competitor ad data was collected."),
                why=error or "No ads matched, or the library needs a token for this country.",
                next_step=("Create a Meta app at https://developers.facebook.com/apps, generate "
                           "an access token in the Graph API Explorer, and set META_ACCESS_TOKEN "
                           "on the server. The library can then be queried at scale."),
                risk="Low. Read-only access to public ad data.",
                evidence="https://www.facebook.com/ads/library/api/",
                est_cost="Free.")
            return ToolResult(
                ok=False,
                error=(error or "No ads were returned for this keyword.")
                       + " No competitor ad data was collected. The operator can grant Meta "
                         "access and this step can be retried.",
                output={"ads": [], "query": query, "countries": countries},
                summary=f"research_ads: no data for {query!r}")

        advertisers = sorted({a["page_name"] for a in ads if a["page_name"]})
        return ToolResult(
            ok=True,
            output={"query": query, "countries": countries, "ads": ads,
                    "advertiser_count": len(advertisers), "advertisers": advertisers},
            summary=(f"research_ads: {len(ads)} live ads from {len(advertisers)} advertisers "
                     f"for {query!r}"),
            sources=[{"title": f"Meta Ad Library — {a['page_name']}", "url": a["ad_url"],
                      "publisher": "Meta Ad Library",
                      "retrieved": time.strftime("%Y-%m-%d")}
                     for a in ads[:12] if a["ad_url"]],
            verified=True)


class ToolSocialInsights(Tool):
    name = "social_insights"
    description = ("Read public follower and post counts for an Instagram professional account "
                   "via the Graph API business_discovery field. Use it to size a competitor or "
                   "a prospective partner instead of estimating. Needs IG_USER_ID and "
                   "META_ACCESS_TOKEN.")
    input_schema = {
        "type": "object",
        "properties": {
            "username": {"type": "string", "description": "Instagram handle, without the @."},
        },
        "required": ["username"],
    }
    timeout = 60
    environment = "backend"
    tested = True
    requires_credentials = ["IG_USER_ID", "META_ACCESS_TOKEN"]

    async def run(self, args: dict[str, Any], ctx: ToolContext) -> ToolResult:
        ig_id = ctx.credential("IG_USER_ID")
        token = ctx.credential("META_ACCESS_TOKEN")
        if not (ig_id and token):
            return _missing("IG_USER_ID", "social_insights",
                            "Connect an Instagram professional account to a Meta app, then set "
                            "IG_USER_ID (the account's Instagram user id) and META_ACCESS_TOKEN "
                            "on the server.", ctx)
        username = str(args["username"]).strip().lstrip("@")
        params = {"fields": f"business_discovery.username({username})"
                            "{followers_count,media_count,biography}",
                  "access_token": token}
        async with httpx.AsyncClient(timeout=45) as c:
            r = await c.get(f"{GRAPH}/{ig_id}", params=params)
        if r.status_code >= 400:
            return ToolResult(ok=False, error=f"Graph API returned {r.status_code}: {r.text[:200]}",
                              summary="social_insights: lookup failed")
        data = (r.json().get("business_discovery") or {})
        if not data:
            return ToolResult(ok=False, error=f"no public data for @{username}",
                              summary="social_insights: account not found")
        return ToolResult(
            ok=True,
            output={"username": username, "followers": data.get("followers_count"),
                    "media_count": data.get("media_count"),
                    "biography": data.get("biography", "")},
            summary=(f"social_insights: @{username} has {data.get('followers_count')} followers "
                     f"across {data.get('media_count')} posts"),
            sources=[{"title": f"Instagram @{username}", "url": f"https://instagram.com/{username}",
                      "retrieved": time.strftime("%Y-%m-%d")}],
            verified=True)


class ToolFindBuyers(Tool):
    name = "find_buyers"
    description = ("Work out where the buyers for a product actually gather, and turn that into "
                   "a concrete targeting plan: the exact search terms and hashtags buyers use, "
                   "the communities and marketplaces they shop in, and the interests and "
                   "audiences to target in ads. It gathers real evidence with web search and "
                   "records it; it does not invent audience sizes.")
    input_schema = {
        "type": "object",
        "properties": {
            "product": {"type": "string", "description": "What is being sold, e.g. 'linen shirts'."},
            "market": {"type": "string", "description": "Country or city, e.g. 'United Kingdom'."},
            "budget_note": {"type": "string"},
        },
        "required": ["product"],
    }
    timeout = 120
    environment = "backend"
    tested = True

    async def run(self, args: dict[str, Any], ctx: ToolContext) -> ToolResult:
        from .research import ToolSearchWeb
        product = str(args["product"]).strip()
        market = str(args.get("market") or "").strip()
        where = f" in {market}" if market else ""

        # Each probe is a real search; the results become the evidence for the plan.
        probes = {
            "communities": f"where do people buy {product}{where} online community forum",
            "marketplaces": f"best places to buy {product}{where} marketplace",
            "search_terms": f"{product} best {where} what buyers search for",
            "hashtags": f"{product} instagram hashtag community{where}",
            "competitor_audience": f"{product} brand instagram followers{where}",
        }
        searcher = ToolSearchWeb()
        findings: dict[str, list[dict[str, Any]]] = {}
        sources: list[dict[str, Any]] = []
        for label, q in probes.items():
            r = await searcher.execute({"query": q, "max_results": 5}, ctx)
            if r.ok and isinstance(r.output, dict):
                findings[label] = [{"title": x["title"], "url": x["url"], "snippet": x["snippet"]}
                                   for x in r.output.get("results", [])[:4]]
                sources.extend({"title": x["title"], "url": x["url"],
                                "retrieved": time.strftime("%Y-%m-%d")}
                               for x in r.output.get("results", [])[:4])

        if not findings:
            return ToolResult(
                ok=False,
                error="Web search returned nothing usable, so no buyer evidence was gathered.",
                summary=f"find_buyers: no evidence for {product!r}")

        plan = {
            "product": product, "market": market or "unspecified",
            "evidence": findings,
            "how_to_use": [
                "Advertise where the evidence says buyers already are, not where it is easy to post.",
                "Target the interests and lookalike audiences named in the competitor_audience results.",
                "Test the exact search_terms above as ad headlines — they mirror buyer language.",
                "Join the communities found, contribute usefully, and link only where rules allow.",
            ],
            "next_actions": [
                "Run research_ads on the product to see which competitors already pay for these buyers.",
                "Run social_insights on the competitor accounts found here to size their reach.",
                "Build the campaign with launch_ad_campaign, review it, then activate it.",
            ],
            "caveat": ("Audience sizes are not stated here because no source in this evidence gives "
                       "a verifiable number. Meta reports real audience sizes inside Ads Manager "
                       "when you set up the targeting."),
        }
        return ToolResult(
            ok=True, output=plan,
            summary=(f"find_buyers: {sum(len(v) for v in findings.values())} sources across "
                     f"{len(findings)} buyer channels for {product!r}"),
            sources=sources[:20], verified=True)


class ToolLaunchAdCampaign(Tool):
    name = "launch_ad_campaign"
    description = ("Create a Meta ad campaign, ad set and creative through the Marketing API. "
                   "The campaign is ALWAYS created PAUSED, so no money is spent until the "
                   "operator activates it in Ads Manager. Needs META_ACCESS_TOKEN, "
                   "META_AD_ACCOUNT_ID and META_PAGE_ID. A daily budget must be stated "
                   "explicitly.")
    input_schema = {
        "type": "object",
        "properties": {
            "name": {"type": "string"},
            "objective": {"type": "string",
                          "description": "e.g. OUTCOME_TRAFFIC, OUTCOME_SALES, OUTCOME_AWARENESS."},
            "daily_budget": {"type": "number",
                             "description": "Daily budget in the account currency, minimum 1.00."},
            "destination_url": {"type": "string"},
            "headline": {"type": "string"},
            "primary_text": {"type": "string"},
            "image_url": {"type": "string"},
            "countries": {"type": "array"},
            "age_min": {"type": "integer"},
            "age_max": {"type": "integer"},
        },
        "required": ["name", "daily_budget", "destination_url"],
    }
    timeout = 180
    environment = "backend"
    effects = True
    consequence = "consequential"
    default_enabled = False
    tested = True
    requires_credentials = ["META_ACCESS_TOKEN", "META_AD_ACCOUNT_ID", "META_PAGE_ID"]

    async def run(self, args: dict[str, Any], ctx: ToolContext) -> ToolResult:
        token = ctx.credential("META_ACCESS_TOKEN")
        account = ctx.credential("META_AD_ACCOUNT_ID")
        page = ctx.credential("META_PAGE_ID")
        if not (token and account and page):
            return _missing("META_ACCESS_TOKEN", "launch_ad_campaign",
                            "Create a Meta app with the ads_management permission, get an ad "
                            "account id and a Page id, then set META_ACCESS_TOKEN, "
                            "META_AD_ACCOUNT_ID and META_PAGE_ID on the server.", ctx)
        if not account.startswith("act_"):
            account = "act_" + account
        try:
            daily = float(args["daily_budget"])
        except (TypeError, ValueError):
            return ToolResult(ok=False, error="daily_budget must be a number",
                              summary="launch_ad_campaign: bad budget")
        if daily < 1:
            return ToolResult(ok=False, error="daily_budget must be at least 1.00",
                              summary="launch_ad_campaign: budget too low")

        objective = str(args.get("objective") or "OUTCOME_TRAFFIC")
        countries = args.get("countries") or ["US"]
        if isinstance(countries, str):
            countries = [countries]
        async with httpx.AsyncClient(timeout=90) as c:
            camp = await c.post(f"{GRAPH}/{account}/campaigns", data={
                "name": str(args["name"])[:200], "objective": objective,
                "status": "PAUSED", "special_ad_categories": "[]", "access_token": token})
            if camp.status_code >= 400:
                return ToolResult(ok=False,
                                  error=f"campaign creation failed: {camp.text[:300]}",
                                  summary="launch_ad_campaign: rejected")
            campaign_id = camp.json().get("id")

            adset = await c.post(f"{GRAPH}/{account}/adsets", data={
                "name": f"{args['name']} — ad set", "campaign_id": campaign_id,
                "daily_budget": int(round(daily * 100)),  # Meta expects minor units
                "billing_event": "IMPRESSIONS", "optimization_goal": "LINK_CLICKS",
                "bid_amount": 100,
                "targeting": json.dumps({
                    "geo_locations": {"countries": [str(x).upper()[:2] for x in countries]},
                    "age_min": int(args.get("age_min", 18)),
                    "age_max": int(args.get("age_max", 65))}),
                "status": "PAUSED", "access_token": token})
            if adset.status_code >= 400:
                return ToolResult(ok=False, error=f"ad set creation failed: {adset.text[:300]}",
                                  summary="launch_ad_campaign: ad set rejected")
            adset_id = adset.json().get("id")

            creative: dict[str, Any] = {
                "name": f"{args['name']} — creative",
                "object_story_spec": json.dumps({
                    "page_id": page,
                    "link_data": {
                        "link": str(args["destination_url"]),
                        "message": str(args.get("primary_text", ""))[:2000],
                        "name": str(args.get("headline", ""))[:200],
                        **({"picture": str(args["image_url"])}
                           if args.get("image_url") else {}),
                    },
                }),
                "access_token": token}
            cr = await c.post(f"{GRAPH}/{account}/adcreatives", data=creative)
            if cr.status_code >= 400:
                return ToolResult(ok=False, error=f"creative creation failed: {cr.text[:300]}",
                                  summary="launch_ad_campaign: creative rejected")
            creative_id = cr.json().get("id")

            ad = await c.post(f"{GRAPH}/{account}/ads", data={
                "name": str(args["name"])[:200], "adset_id": adset_id,
                "creative": json.dumps({"creative_id": creative_id}),
                "status": "PAUSED", "access_token": token})
            if ad.status_code >= 400:
                return ToolResult(ok=False, error=f"ad creation failed: {ad.text[:300]}",
                                  summary="launch_ad_campaign: ad rejected")
            ad_id = ad.json().get("id")

        return ToolResult(
            ok=True,
            output={"created": True, "status": "PAUSED", "campaign_id": campaign_id,
                    "adset_id": adset_id, "creative_id": creative_id, "ad_id": ad_id,
                    "daily_budget": daily,
                    "ads_manager": f"https://adsmanager.facebook.com/adsmanager/manage/campaigns?act={account}",
                    "note": ("Everything was created PAUSED. No budget is spent until you review "
                             "and activate it in Ads Manager.")},
            summary=(f"launch_ad_campaign: campaign '{args['name']}' built PAUSED at "
                     f"{daily:.2f}/day — nothing spends until you activate it"),
            verified=True)
