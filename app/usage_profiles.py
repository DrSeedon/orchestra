"""Owner dashboard projections of isolated subscription usage.

The first account keeps the original provider key. Keys are presentation aliases,
never evidence of identity by themselves (an account may move or be disabled).
"""
from __future__ import annotations

import hashlib
from datetime import datetime, timezone

from app.claude_profiles import ClaudeProfileError, require_profile_org
from app.provider_accounts import ProviderAccount, is_provider_account_disabled, load_provider_accounts

FAMILIES = {"claude": "Claude", "codex": "Codex", "antigravity": "Antigravity"}
_BASE_KEYS = {f"isolated_{family}" for family in FAMILIES}
_PERSONAL = {
    "anthropic", "anthropic_fable", "codex", "codex_spark", "grok",
    "antigravity_gemini", "antigravity_3p", "antigravity_argon",
}
_WINDOWS = {"five_hour": 300, "seven_day": 10080, "third_party_five_hour": 300,
            "third_party_seven_day": 10080}


def profile_label(provider: str, badge: str | None, display_name: str | None) -> str:
    name = FAMILIES[provider]
    if badge:
        return badge if badge.lower().startswith(provider + " ") else f"{name} {badge}"
    return display_name or f"{name} Team"


def profile_ref(account: ProviderAccount) -> str:
    # Separate login directories and pinned identities without storing either.
    identity = (account.provider, account.account_id, account.auth_home, account.expected_workspace_id)
    if account.claude_profile and account.claude_profile.expected_org_id:
        identity += (account.claude_profile.expected_org_id,)
    return hashlib.sha256("\0".join(identity).encode()).hexdigest()


def window_label(minutes: int) -> str:
    if minutes % 1440 == 0:
        return f"{minutes // 1440}d"
    if minutes % 60 == 0:
        return f"{minutes // 60}h"
    return f"{minutes}m"


def profile_windows(provider: str, data: dict) -> list[dict]:
    """Accept only observed percentages and known window ids, including real zero."""
    windows = []
    for key, default in _WINDOWS.items():
        third_party = key.startswith("third_party_")
        if third_party and provider != "antigravity":
            continue
        win = data.get(key)
        if not isinstance(win, dict):
            continue
        used = win.get("utilization")
        if isinstance(used, bool) or not isinstance(used, (int, float)) or not 0 <= used <= 100:
            continue
        minutes = win.get("window_minutes")
        if type(minutes) is not int or minutes <= 0:
            minutes = default
        reset = win.get("resets_at")
        try:
            if not isinstance(reset, str) or datetime.fromisoformat(reset).tzinfo is None:
                reset = None
        except ValueError:
            reset = None
        windows.append({
            "id": key, "label": ("3P " if third_party else "") + window_label(minutes),
            "utilization": used, "window_minutes": minutes, "resets_at": reset,
        })
    return windows


def window_data(windows: list[dict]) -> dict:
    return {win["id"]: {key: win[key] for key in ("utilization", "window_minutes", "resets_at")}
            for win in windows}


def current_windows(windows: list[dict], observed: float, now: float) -> list[dict]:
    """Keep old cycles in charts only, even when the refresh TTL hasn't elapsed."""
    return [
        win for win in windows if 0 <= now - observed < win["window_minutes"] * 60
        and (not win["resets_at"] or datetime.fromisoformat(win["resets_at"]).timestamp() > now)
    ]


def eligible(account: ProviderAccount) -> bool:
    if account.provider not in FAMILIES or not account.allow_dashboard or account.disabled:
        return False
    if account.provider == "claude":
        if account.claude_profile is None:
            return False
        # Cache hits skip the credential reader. Recheck even for warm observations.
        try:
            require_profile_org(account.claude_profile)
        except ClaudeProfileError:
            return False
    return not is_provider_account_disabled(account.account_id)


class UsageProfiles:
    """One validated account view shared by all observations in a response."""

    def __init__(self):
        self.accounts: dict[str, ProviderAccount] = {}
        self.keys: dict[str, str] = {}
        self.labels: dict[str, str] = {}
        self.legacy: dict[str, list[str]] = {}
        seen = set()
        snapshot = load_provider_accounts()
        self.account_view_complete = not (snapshot.file_broken or snapshot.errors)
        for pid, account in snapshot.accounts.items():
            # Count hidden/latched accounts too. A colliding historic slug can
            # never be reassigned to the one remaining visible account.
            self.legacy.setdefault(pid.replace("-", "_"), []).append(pid)
            if not eligible(account):
                continue
            family = account.provider
            base = f"isolated_{family}"
            self.accounts[pid] = account
            self.keys[pid] = f"{base}:{pid}" if family in seen else base
            self.labels[pid] = profile_label(family, account.badge, account.display_name)
            seen.add(family)

    def _account(self, key: str, record: dict) -> ProviderAccount | None:
        pid = record.get("profile_id")
        base, sep, suffix = key.partition(":")
        if base in _BASE_KEYS:
            if sep:
                if pid is not None and pid != suffix:
                    return None
                pid = suffix
            account = self.accounts.get(pid) if isinstance(pid, str) else None
            if not account or base != f"isolated_{account.provider}":
                return None
        else:
            ids = self.legacy.get(key, [])
            if pid is None and len(ids) == 1:
                pid = ids[0]
            if pid not in ids:
                return None
            account = self.accounts.get(pid)
        if account and "profile_ref" in record and record["profile_ref"] != profile_ref(account):
            return None
        return account

    def normalize(self, providers: dict, timestamp: float) -> dict:
        """Re-key isolated records on read, without changing stored history."""
        result = {}
        for key, record in list(providers.items()):
            if key in _PERSONAL:
                continue
            if key not in self.legacy and not key.startswith("isolated_") and not (
                isinstance(record, dict) and "profile_id" in record
            ):
                continue
            del providers[key]
            if not isinstance(record, dict):
                continue
            account = self._account(key, record)
            if account is None:
                continue
            pid = account.account_id
            target = self.keys[pid]
            observed = record.get("observed_at", timestamp)
            if type(observed) not in (int, float) or not 0 < observed <= timestamp + 0.000001:
                continue
            raw = record.get("windows")
            windows = profile_windows(account.provider, {
                win["id"]: win for win in raw
                if isinstance(win, dict) and isinstance(win.get("id"), str)
            }) if isinstance(raw, list) and record.get("status") != "unavailable" else []
            observation = {"profile_id": pid, "label": self.labels[pid],
                           "windows": windows, "observed_at": observed}
            if not windows:
                if record.get("status") != "unavailable":
                    continue
                observation.update(status="unavailable", error="usage unavailable")
            # Prefer a real reading over an empty marker or duplicate legacy alias.
            if target not in result or (windows and (not result[target]["windows"] or key.startswith("isolated_"))):
                result[target] = observation
        providers.update(result)
        return result


class ProfileTimeline:
    """Collect real observations before other providers can displace them on the grid."""

    def __init__(self, profiles: UsageProfiles, end: datetime, hours: int, step_minutes: int):
        self.profiles = profiles
        self.start = end.timestamp() - hours * 3600
        self.recent = end.timestamp() - 14 * 86400
        self.step = step_minutes * 60
        self.points = {}

    def add(self, row: dict) -> None:
        ts = datetime.fromisoformat(row["ts"]).timestamp()
        for key, obs in self.profiles.normalize(row["providers"], ts).items():
            at = obs["observed_at"]
            if at <= self.start:
                continue
            # Older ranges retain one real sample per account, window set and
            # reset cycle per interval. Outages cannot replace a valid reading.
            slot = at if at >= self.recent else int(at // self.step)
            cycle = tuple((w["id"], w["resets_at"]) for w in obs["windows"])
            self.points[key, slot, cycle] = obs

    def rows(self) -> list[dict]:
        grouped = {}
        for (key, _, _), obs in self.points.items():
            grouped.setdefault(obs["observed_at"], {})[key] = obs
        return [{"ts": datetime.fromtimestamp(at, timezone.utc).isoformat(), "providers": grouped[at]}
                for at in sorted(grouped)]
