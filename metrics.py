"""Allowlisted, bounded accounting. Message usage is per request; result usage is per turn."""

import math
import re
import time

FIELDS = {
    "input": "input_tokens",
    "output": "output_tokens",
    "cacheRead": "cache_read_input_tokens",
    "cacheWrite": "cache_creation_input_tokens",
}
MODEL = re.compile(r"[A-Za-z0-9][A-Za-z0-9_.:/@-]{0,179}(?:\[1[mM]\])?")


def model_id(value):
    return isinstance(value, str) and bool(MODEL.fullmatch(value)) and "://" not in value and not value.lower().startswith(("sk-", "ghp_", "github_pat_"))


def context_record(payload):
    if not isinstance(payload, dict) or not model_id(payload.get("model")):
        return {}
    # rawMaxTokens is the full window, not the lower autocompact threshold.
    cap = number(payload.get("rawMaxTokens")) or number(payload.get("maxTokens"))
    used = number(payload.get("totalTokens"))
    if not cap or used is None:
        return {}
    return {"contextModel": payload["model"], "contextWindow": cap, "contextUsed": used,
            "contextSource": "get_context_usage"}



def number(n, *, money=False):
    if type(n) is int and 0 <= n <= 10**15:
        return n
    if money and type(n) is float and math.isfinite(n) and 0 <= n <= 10**12:
        return n
    return None


def counts(usage):
    if not isinstance(usage, dict):
        return {}
    return {k: usage[v] for k, v in FIELDS.items() if number(usage.get(v)) is not None}


def totals(models, cost, unknown=False):
    out = {}
    if (
        isinstance(models, dict)
        and models
        and all(isinstance(v, dict) for v in models.values())
    ):
        for k, f in [
            ("input", "inputTokens"),
            ("output", "outputTokens"),
            ("cacheRead", "cacheReadInputTokens"),
            ("cacheWrite", "cacheCreationInputTokens"),
        ]:
            vals = [number(v.get(f)) for v in models.values()]
            if all(n is not None for n in vals):
                out[k] = sum(vals)
        # Some native checkpoints expose the ledger only as per-model dollars.
        model_costs = [number(v.get("costUSD"), money=True) for v in models.values()]
        if cost is None and all(v is not None for v in model_costs):
            cost = round(sum(model_costs), 9)
    if not unknown and number(cost, money=True) is not None:
        out["costUsd"] = cost
    return out


def cost_delta(total, baseline):
    total, baseline = number(total, money=True), number(baseline, money=True)
    if total is None or baseline is None or total < baseline - 1e-9:
        return None
    return round(max(0, total - baseline), 9)


class ReplyLedger:
    """Result checkpoints include all earlier work in the native cost ledger."""

    def __init__(self, baseline=0):
        self.baseline = baseline

    def result(self, frame):
        total = totals(None, frame.get("total_cost_usd"), frame.get("hasUnknownModelCost") is True).get("costUsd")
        delta = cost_delta(total, self.baseline)
        self.baseline = total
        return delta


class CostLedger:
    """Reconcile native cumulative money separately from token/context samples."""

    def __init__(self, epoch, baseline=0):
        self.epoch, self.start, self.baseline = epoch, baseline, baseline
        self.meters = {}
        self.dirty = set()

    def add(self, meter):
        self.meters[meter] = meter.bill = Bill()

    def touch(self, meter):
        self.dirty.add(meter)

    def checkpoint(self, anchor, total, *, background=(), cutoff=0):
        if total is None:
            return ()
        delta = cost_delta(total, self.baseline)
        if self.baseline is not None and delta is None:
            return ()  # A reset is not a bill for the intervening replies.
        self.baseline = total
        candidates = {anchor, *background, *self.dirty}
        samples = {}
        for meter, bill in self.meters.items():
            sample = {**bill.covered, **meter.priced_requests(settled_only=True, cutoff=cutoff)}
            if meter in candidates or sample != bill.covered:
                samples[meter] = sample
        estimates = {m: self.meters[m].pending(sample)[0] for m, sample in samples.items()}
        # A multi-reply interval's observed prices can be shown per reply, but
        # its unattributed remainder must stay on the session (never guess).
        exact = delta is not None and len(samples) == 1
        fit = delta is None or sum(e or 0 for e in estimates.values()) <= delta + 1e-9
        unassigned = delta or 0
        for meter, sample in samples.items():
            bill = self.meters[meter]
            if exact:
                bill.exact = round((bill.exact or 0) + delta, 9)
                meter.reply_cost = bill.exact if bill.estimated is None else None
                unassigned = 0
            elif estimates[meter] is not None:
                price = estimates[meter]
                bill.estimated = round((bill.estimated or 0) + price, 9)
                if fit:
                    unassigned -= price
            bill.covered.update(sample)
        marker = self.meters[anchor]
        marker.unassigned += max(0, unassigned)
        marker.checkpoint = {"epoch": self.epoch, "base": self.start, "total": total, "at": time.time_ns() // 1000}
        self.dirty.clear()
        return samples


class Bill:
    def __init__(self):
        self.exact = self.estimated = self.checkpoint = None
        self.covered = {}
        self.unassigned = 0

    def pending(self, sample):
        values = [None if v is None else max(0, v - (self.covered.get(k) or 0))
                  for k, v in sample.items() if k not in self.covered or v != self.covered[k]]
        known = [v for v in values if v is not None]
        return (round(sum(known), 9) if known else None), len(known) != len(values)

    def snapshot(self, sample):
        pending, incomplete = self.pending(sample)
        return {"exact": self.exact, "allocatedEstimate": self.estimated, "pending": pending, "incomplete": incomplete,
                **({"checkpoint": self.checkpoint} if self.checkpoint else {}),
                **({"unassigned": round(self.unassigned, 9)} if self.unassigned > 1e-9 else {})}


def historical_reply_costs(rows):
    """Project old receipts without treating a checkpoint as an individual bill."""
    by_session = {}
    for row in rows:
        if row["role"] != "assistant" or not (m := row.get("meta")):
            continue
        session = m.get("nativeSession")
        ledger = m.get("reportedTotals") or {}
        total = number(ledger.get("costUsd"), money=True)
        old = m.get("source") not in ("terminal", "native") and "replyCostUsd" not in m
        if old and total is not None:
            previous = by_session.get(session)
            # A first checkpoint is attributable only if the total usage is
            # demonstrably the same as this one reply (not a resume/fork).
            if session and session not in by_session and all(k in m and ledger.get(k) == m[k] for k in FIELDS):
                previous = 0
            row["meta"] = m = {**m, "replyCostUsd": cost_delta(total, previous)}
        if session and total is not None:
            by_session[session] = total
        elif session and any(m.get(k) for k in FIELDS):
            # The next cumulative result may include this unpriced reply too.
            by_session[session] = None
        if (total is not None and m.get("replyCostUsd") is None and "replyEstimatedCostUsd" not in m
                and m.get("steps") == 1 and model_id(m.get("contextModel")) and not m.get("reportedCostIncomplete")):
            # Earlier builds only kept the unsettled estimate after a result.
            # A single known request can be estimated from its saved counters.
            if (value := estimate(m["contextModel"], m)) is not None:
                row["meta"] = {**m, "replyEstimatedCostUsd": round(value, 9)}
    return rows


# USD per million for the standard token tiers reported by the official CLI.
# Bases verified offline against official CLI results with one usage field at
# a time. An unknown model or special tariff is not priced as an alias.
PRICES = {
    "claude-opus-5-6": (4, 20, .2), "claude-sonnet-5-6": (2, 10, .1),
    "claude-opus-5-5": (4, 20, .2), "claude-sonnet-5-5": (2, 10, .1),
    "claude-haiku-5-5": (.1, .5, .01), "claude-fable-5-2": (8, 40, .2),
    "claude-opus-4-7": (5, 25, .5), "claude-opus-4-6": (5, 25, .5),
    "claude-sonnet-4-6": (3, 15, .3), "claude-opus-4-5-20251101": (5, 25, .5),
    "claude-sonnet-4-5-20250929": (3, 15, .3), "claude-haiku-4-5-20251001": (1, 5, .1),
}


def estimate(model, rec):
    price = PRICES.get(model.removesuffix("[1m]"))
    if not price or rec.get("speed") not in (None, "standard") or rec.get("tier") not in (None, "standard"):
        return None
    if not any(k in rec for k in (*FIELDS, "webSearch")):
        return None
    inp, out, read = price
    write = rec.get("cacheWrite", 0)
    hour = min(write, rec.get("write1h", 0))
    search = rec.get("webSearch", 0) * .01
    return ((rec.get("input", 0) * inp + rec.get("output", 0) * out + rec.get("cacheRead", 0) * read
             + (write - hour) * inp * 1.25 + hour * inp * 2) / 1_000_000 + search)


def request_usage(raw):
    out = counts(raw)
    if not isinstance(raw, dict):
        return out
    if "input" in out:
        # Cache counters are optional on message_start when caching was not used.
        out.setdefault("cacheRead", 0)
        out.setdefault("cacheWrite", 0)
    cache = raw.get("cache_creation")
    if isinstance(cache, dict) and number(cache.get("ephemeral_1h_input_tokens")) is not None:
        out["write1h"] = cache["ephemeral_1h_input_tokens"]
    tools = raw.get("server_tool_use")
    if isinstance(tools, dict) and number(tools.get("web_search_requests")) is not None:
        out["webSearch"] = tools["web_search_requests"]
    for k, source in (("speed", "speed"), ("tier", "service_tier")):
        if isinstance(raw.get(source), str):
            out[k] = raw[source]
    return out


class Meter:
    def __init__(self):
        self.requests = {}
        self.request_times = {}
        self.streams = {}
        self.latest = None
        self.first = self.last_output = None
        self.final = None
        self.reply_cost = None
        self.settled = {}
        self.init_model = None
        self.bill = None

    def priced_requests(self, *, settled_only=False, cutoff=0):
        active = set(self.streams.values()) if settled_only else ()
        return {key: estimate(r["model"], r) for key, r in self.requests.items()
                if key not in active and (not cutoff or self.request_times.get(key, 0) <= cutoff)
                and (r.get("webSearch") or any(r.get(k, 0) for k in FIELDS))}

    def observe(self, frame):
        typ = frame.get("type")
        if typ == "result":
            self.final = frame
            self.settle()
            return
        child = frame.get("parent_tool_use_id") or ("sidechain" if frame.get("isSidechain") else None)
        if typ == "system" and frame.get("subtype") == "init" and model_id(frame.get("model")):
            self.init_model = frame["model"]
        e = frame.get("event") if typ == "stream_event" else {}
        if not isinstance(e, dict):
            return
        event = e.get("type")
        if typ == "assistant" or event == "message_start":
            if frame.get("error"):
                return
            msg = (frame if typ == "assistant" else e).get("message")
            if not isinstance(msg, dict):
                return
            key, model = msg.get("id"), msg.get("model")
            if not isinstance(key, str) or not key or not model_id(model) or model == "<synthetic>":
                return
            if key not in self.requests and not child:
                self.latest = key
            if when := frame.get("meterTime"):
                self.request_times[key] = min(when, self.request_times.get(key, when))
            rec = self.requests.setdefault(key, {"model": model})
            if event == "message_start":
                self.streams[child] = key
                if self.first is None:
                    self.first = time.monotonic()
            self.merge(rec, request_usage(msg.get("usage")))
        elif event == "message_delta" and child in self.streams:
            self.merge(self.requests[self.streams[child]], request_usage(e.get("usage")))
        elif event == "message_stop":
            self.streams.pop(child, None)

    def settle(self):
        streaming = set(self.streams.values())
        self.settled = {k: rec.copy() for k, rec in self.requests.items() if k not in streaming}

    def merge(self, target, update):
        # Delta usage is cumulative within one request. Replayed assistant
        # blocks, partial zeroes and child streams must not double-count it.
        if update.get("output", 0) > target.get("output", 0):
            self.last_output = time.monotonic()
        for k, v in update.items():
            if type(v) is int:
                target[k] = max(v, target.get(k, 0))
            else:
                target[k] = v

    @staticmethod
    def sum_counts(rows):
        return {k: sum(v.get(k, 0) for v in rows) for k in FIELDS if any(k in v for v in rows)}

    def snapshot(self):
        res = self.final or {}
        rows = list(self.requests.values())
        out = self.sum_counts(rows)
        for k, n in counts(res.get("usage")).items():
            out[k] = max(n, out.get(k, 0))
        if rows:
            out["steps"] = len(rows)
        for name, field in (("reportedApiMs", "duration_api_ms"), ("durationMs", "duration_ms")):
            if (n := number(res.get(field))) is not None:
                out[name] = n
        if self.first is not None and self.last_output is not None:
            out["liveMs"] = max(1, round((self.last_output - self.first) * 1000))
        ledger = totals(res.get("modelUsage"), res.get("total_cost_usd"), res.get("hasUnknownModelCost") is True)
        if self.final is not None and ledger:
            out["reportedTotals"] = ledger
        pending = []
        for key, orig in self.requests.items():
            if before := self.settled.get(key):
                delta = {k: n - before.get(k, 0) for k, n in orig.items()
                         if type(n) is int and n > before.get(k, 0)}
                if not delta:
                    continue
                if "write1h" in delta and "cacheWrite" not in delta:
                    # The final usage supplied the TTL split for already seen tokens.
                    delta["cacheWrite"] = 0
                pending.append({**{k: orig[k] for k in ("model", "speed", "tier") if k in orig}, **delta})
            else:
                pending.append(orig)
        if pending:
            out["unsettledUsage"] = self.sum_counts(pending)
            estimates = [estimate(r["model"], r) for r in pending if r.get("webSearch") or any(r.get(k, 0) for k in FIELDS)]
            if any(v is not None for v in estimates):
                out["estimatedCostUsd"] = round(sum(v for v in estimates if v is not None), 9)
            if not all(v is not None for v in estimates):
                out["estimateIncomplete"] = True
        if self.final is not None:
            # None explicitly means the reported interval is not attributable
            # (e.g. terminal checkpoint covering several replies).
            out["replyCostUsd"] = self.reply_cost
        prices = list(self.priced_requests().values())
        if known := [v for v in prices if v is not None]:
            out["replyEstimatedCostUsd"] = round(sum(known), 9)
        if any(v is None for v in prices):
            out["replyEstimateIncomplete"] = True
        if res.get("hasUnknownModelCost") is True:
            out["reportedCostIncomplete"] = True
        if self.bill:
            out["costLedger"] = self.bill.snapshot(self.priced_requests())
        last = self.requests.get(self.latest, {})
        if "input" in last:
            out["contextUsed"] = last["input"] + last.get("cacheRead", 0) + last.get("cacheWrite", 0)
            out["contextOutput"] = last.get("output", 0)
            key = last["model"]
            if self.init_model and self.init_model.lower().endswith("[1m]") and self.init_model[:-4] == key:
                key = self.init_model
            out["contextModel"] = key
            models = res.get("modelUsage")
            matched = models.get(key) if isinstance(models, dict) else None
            if isinstance(matched, dict) and number(matched.get("contextWindow")):
                out["contextWindow"] = matched["contextWindow"]
                out["contextSource"] = "result.modelUsage"
        return out
