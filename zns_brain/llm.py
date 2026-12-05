"""Pluggable language-model providers for free talk (brain layer 6). The chat code only sees `Provider`.

Default: Anthropic Claude through the official `anthropic` SDK (pip install anthropic). The API key comes from the
environment (ANTHROPIC_API_KEY, or anything else the SDK resolves on its own); it is never read from or written to a
file here. No SDK or no key = `available()` is False, the brain tells Lua "no chat", and the menu option is hidden.

Tests use their own fake provider: nothing here touches the network unless `complete` is called on a real one.
"""

import json
import logging
import os

log = logging.getLogger("zns_brain.llm")

DEFAULT_MODEL = "claude-opus-5-5"     # newest default per the claude-api skill (cached 2026-10-06); override: --model

# the reply shape we ask for (structured output, so the text is always valid JSON)
REPLY_SCHEMA = {
    "type": "object",
    "properties": {
        "say": {"type": "string"},
        "tone": {"type": "string", "enum": ["warm", "neutral", "rude"]},
        "remember": {"type": "string"},
    },
    "required": ["say", "tone", "remember"],
    "additionalProperties": False,
}


class ProviderError(Exception):
    """The provider could not answer (network, auth, refusal, bad output). Chat falls back to a canned line."""


class Provider:
    name = "none"

    def available(self):
        return False

    def complete(self, system, messages, timeout):
        """system: str; messages: [{"role": "user"|"assistant", "content": str}]. Returns a dict
        {"say": str, "tone": "warm"|"neutral"|"rude", "remember": str} or raises ProviderError."""
        raise ProviderError("no provider")


class NullProvider(Provider):
    name = "off"


def parse_reply(text):
    """The model's JSON (structured output) -> dict. A plain-text answer is taken as the line itself."""
    text = (text or "").strip()
    try:
        data = json.loads(text)
    except ValueError:
        data = None
    if not isinstance(data, dict):
        return {"say": text, "tone": "neutral", "remember": ""}
    out = {"say": str(data.get("say") or ""), "tone": str(data.get("tone") or "neutral"),
           "remember": str(data.get("remember") or "")}
    if out["tone"] not in ("warm", "neutral", "rude"):
        out["tone"] = "neutral"
    return out


class AnthropicProvider(Provider):
    """Claude via the official SDK. Low effort and a small output cap: a survivor's one-line answer, fast and cheap.
    Server-side refusal fallbacks are on (`fallbacks: "default"`); a refusal that survives them, an error or a
    timeout raises ProviderError and the chat uses a canned line instead."""

    name = "anthropic"

    def __init__(self, model=None, max_tokens=2048, effort="low", fallbacks=None, env=os.environ, ledger=None):
        self.model = model or env.get("ZNS_LLM_MODEL") or DEFAULT_MODEL
        self.max_tokens = max_tokens      # thinking is always on for this model; the LINE length is capped by the guard
        self.effort = effort
        # server-side refusal fallbacks: not for Haiku (the claude-api reference: no server-side fallback there)
        self.fallbacks = ("haiku" not in self.model) if fallbacks is None else fallbacks
        self.ledger = ledger              # ai_budget.Ledger: the money caps (live mode); None = uncapped (tests)
        self.env = env
        self._client = None
        self._sdk = None

    def _load(self):
        if self._sdk is None:
            try:
                import anthropic  # noqa: F401  (optional dependency: only on Nin's server)
            except ImportError:
                self._sdk = False
                return False
            self._sdk = anthropic
        return self._sdk is not False

    def available(self):
        if not self._load():
            return False
        # the SDK can also find credentials elsewhere (auth profiles); we only turn chat on with an explicit key
        # in the environment so a fresh server never starts spending without Nin setting it up
        return bool(self.env.get("ANTHROPIC_API_KEY") or self.env.get("ANTHROPIC_AUTH_TOKEN"))

    def client(self):
        if self._client is None:
            self._client = self._sdk.Anthropic()
        return self._client

    def complete(self, system, messages, timeout):
        if not self.available():
            raise ProviderError("anthropic SDK or key missing")
        if self.ledger is not None:
            ok, why = self.ledger.allow("talk", self.model)
            if not ok:
                raise ProviderError(why)
        a = self._sdk
        kw = dict(model=self.model, max_tokens=self.max_tokens, system=system, messages=messages,
                  output_config={"effort": self.effort, "format": {"type": "json_schema", "schema": REPLY_SCHEMA}})
        c = self.client().with_options(timeout=timeout, max_retries=0)
        try:
            if self.fallbacks:
                resp = c.beta.messages.create(betas=["server-side-fallback-2026-07-01"], fallbacks="default", **kw)
            else:
                resp = c.messages.create(**kw)
        except a.BadRequestError as e:
            if self.fallbacks:
                # an account or model that doesn't take the fallback beta: drop it for good, try once without
                log.warning("bad request with fallbacks on (%s); retrying without them", e.message)
                self.fallbacks = False
                return self.complete(system, messages, timeout)
            raise ProviderError("bad request: " + str(e.message))
        except a.AuthenticationError:
            raise ProviderError("authentication failed (check ANTHROPIC_API_KEY)")
        except a.RateLimitError:
            raise ProviderError("rate limited")
        except a.APITimeoutError:
            raise ProviderError("timeout")
        except a.APIStatusError as e:
            raise ProviderError("api error %s" % e.status_code)
        except a.APIConnectionError:
            raise ProviderError("network error")
        if self.ledger is not None:
            from .ai_budget import usage_of
            self.ledger.record("talk", self.model, usage_of(resp))
        if resp.stop_reason == "refusal":
            raise ProviderError("refused")
        text = "".join(b.text for b in resp.content if getattr(b, "type", None) == "text")
        if not text.strip():
            raise ProviderError("empty answer (stop %s)" % resp.stop_reason)
        return parse_reply(text)


def make(name, model=None, ledger=None):
    if name in (None, "", "off", "none"):
        return NullProvider()
    if name == "anthropic":
        return AnthropicProvider(model=model, ledger=ledger)
    raise ValueError("unknown provider " + str(name))
