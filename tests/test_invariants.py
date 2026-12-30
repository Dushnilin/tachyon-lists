#!/usr/bin/env python3
"""Проверка инвариантов и регрессий для собранных списков Tachyon."""

from __future__ import annotations

import hashlib
import ipaddress
import json
import re
import sys
from pathlib import Path
from typing import Any

ROOT_DIR = Path(__file__).resolve().parent.parent
if str(ROOT_DIR) not in sys.path:
    sys.path.insert(0, str(ROOT_DIR))

from build_lists import apply_tdlt_v1, build_tdlt_v1, compile_tsrs_v2, decode_tdlt_v1
SOURCES_FILE = ROOT_DIR / "sources.json"
CUSTOM_DIR = ROOT_DIR / "custom"
RELEASE_JSON_DIR = ROOT_DIR / "release" / "json"

_DOMAIN_LABEL_RE = re.compile(r"^[a-z0-9_](?:[a-z0-9_-]{0,61}[a-z0-9_])?$")
_DOMAIN_BAD_CHARS = set("/:\\$^*|,;?&=!@#[](){}<>\"'`~+\t\r\n")

_HOSTS_IGNORED_NAMES: frozenset[str] = frozenset({
    "localhost",
    "localhost.localdomain",
    "local",
    "broadcasthost",
    "ip6-localhost",
    "ip6-loopback",
    "ip6-localnet",
    "ip6-mcastprefix",
    "ip6-allnodes",
    "ip6-allrouters",
    "ip6-allhosts",
})

_ADBLOCK_ALLOWED_MODIFIERS: frozenset[str] = frozenset({
    "third-party",
    "all",
    "document",
    "popup",
    "important",
    "script",
    "image",
    "xmlhttprequest",
    "subdocument",
    "frame",
    "ping",
    "beacon",
})

REQUIRED_NEW_CATEGORIES: tuple[str, ...] = (
    "os_updates_cdn",
    "ru_banks_gov",
    "aws",
    "gcp",
    "akamai",
    "bunny",
    "cdn77",
    "cdn_all",
    "ads_hagezi_light",
    "oisd_big",
    "cdn_web_assets",
    "cloud_phones_emulators",
    "antidetect_browsers",
    "kz_inside",
)

AGGREGATE_COVERAGE_LISTS: tuple[str, ...] = (
    "ai_all",
    "games_all",
    "russia_outside",
    "cdn_all",
)


def _is_ip_literal(value: str) -> bool:
    candidate = value.strip()
    if "%" in candidate:
        candidate = candidate.split("%", 1)[0]
    try:
        ipaddress.ip_address(candidate)
        return True
    except ValueError:
        return False


def clean_domain(raw: str) -> str:
    d = raw.strip().lower()
    if not d:
        return ""
    if d.startswith("*."):
        d = d[2:]
    if d.endswith(".") and not d.endswith(".."):
        d = d[:-1]
    if not d or d.startswith(".") or ".." in d:
        return ""
    if any(c.isspace() for c in d) or any(c in _DOMAIN_BAD_CHARS for c in d):
        return ""
    if _is_ip_literal(d):
        return ""
    if not d.isascii():
        encoded_labels: list[str] = []
        for lbl in d.split("."):
            if not lbl:
                return ""
            if lbl.isascii():
                encoded_labels.append(lbl)
            else:
                try:
                    encoded_labels.append(lbl.encode("idna").decode("ascii").lower())
                except UnicodeError:
                    return ""
        d = ".".join(encoded_labels)
        if d.endswith(".") and not d.endswith(".."):
            d = d[:-1]
    if not d or len(d) > 253 or not d.isascii() or d.startswith(".") or ".." in d:
        return ""
    labels = d.split(".")
    for lbl in labels:
        if not _DOMAIN_LABEL_RE.match(lbl):
            return ""
    tld = labels[-1]
    if len(tld) < 2 or tld.isdigit() or "_" in tld:
        return ""
    return d


def parse_plain_domains(text: str) -> tuple[set[str], set[str]]:
    exact: set[str] = set()
    suffix: set[str] = set()
    for raw_line in text.splitlines():
        line = raw_line.split("#", 1)[0].strip()
        if not line or line.startswith(("!", "[", "@@")):
            continue

        parts = line.split()
        if len(parts) >= 2:
            if not _is_ip_literal(parts[0]):
                continue
            for host_tok in parts[1:]:
                if (
                    host_tok in _HOSTS_IGNORED_NAMES
                    or _is_ip_literal(host_tok)
                    or any(ch in host_tok for ch in "$*/|^,?=")
                ):
                    continue
                dom = clean_domain(host_tok)
                if dom and "." in dom:
                    suffix.add(dom)
            continue

        if line.startswith("||"):
            rest = line[2:]
            if "^" in rest:
                dom_part, after = rest.split("^", 1)
                if any(ch in dom_part for ch in "$*/|?=,~"):
                    continue
                if after:
                    if not after.startswith("$"):
                        continue
                    mods_raw = after[1:]
                    if not mods_raw or any(ch in mods_raw for ch in "~="):
                        continue
                    mods = [m.strip().lower() for m in mods_raw.split(",")]
                    if not mods or any(m not in _ADBLOCK_ALLOWED_MODIFIERS for m in mods):
                        continue
                line = dom_part
            else:
                if any(ch in rest for ch in "$*/|?=,"):
                    continue
                line = rest
        elif line.lower().startswith(("full:", "exact:", "domain:")):
            dom = clean_domain(line.split(":", 1)[1])
            if dom and "." in dom:
                exact.add(dom)
            continue
        else:
            if line.startswith("*."):
                line = line[2:]
            if any(ch in line for ch in "$*/|^,?="):
                continue

        dom = clean_domain(line)
        if dom and "." in dom:
            suffix.add(dom)
    return exact, suffix


def parse_exclude_file(path: Path) -> tuple[set[str], set[str], set[str], set[str], set[str]]:
    suffix_excludes: set[str] = set()
    exact_excludes: set[str] = set()
    cidr_excludes: set[str] = set()
    no_suffix_excludes: set[str] = set()
    keyword_excludes: set[str] = set()
    if not path.is_file():
        return suffix_excludes, exact_excludes, cidr_excludes, no_suffix_excludes, keyword_excludes

    for raw_line in path.read_text(encoding="utf-8").splitlines():
        entry = raw_line.split("#", 1)[0].split(";", 1)[0].strip()
        if not entry:
            continue
        lower = entry.lower()
        if lower.startswith(("full:", "exact:", "domain:")):
            dom = clean_domain(entry.split(":", 1)[1])
            if dom:
                exact_excludes.add(dom)
            continue
        if lower.startswith(("no_suffix:", "suffix_exact:")):
            dom = clean_domain(entry.split(":", 1)[1])
            if dom:
                no_suffix_excludes.add(dom)
            continue
        if lower.startswith(("keyword:", "domain_keyword:")):
            kw = entry.split(":", 1)[1].strip().lower()
            if kw:
                keyword_excludes.add(kw)
            continue
        if lower.startswith(("domain_suffix:", "suffix:")):
            dom = clean_domain(entry.split(":", 1)[1])
            if dom:
                suffix_excludes.add(dom)
            continue
        try:
            net = ipaddress.ip_network(entry, strict=False)
            cidr_excludes.add(str(net))
            continue
        except ValueError:
            # не CIDR, разбираем строку как домен
            pass
        dom = clean_domain(entry)
        if dom:
            suffix_excludes.add(dom)
    return suffix_excludes, exact_excludes, cidr_excludes, no_suffix_excludes, keyword_excludes


def is_domain_matched(dom: str, exact_set: set[str], suffix_set: set[str]) -> bool:
    if dom in exact_set or dom in suffix_set:
        return True
    if suffix_set:
        parts = dom.split(".")
        for i in range(1, len(parts)):
            if ".".join(parts[i:]) in suffix_set:
                return True
    return False


def is_cidr_covered(target_cidr: str, cidrs: list[str]) -> bool:
    target = ipaddress.ip_network(target_cidr, strict=False)
    for item in cidrs:
        try:
            net = ipaddress.ip_network(item, strict=False)
        except ValueError:
            continue
        if net.version == target.version and target.subnet_of(net):
            return True
    return False


def is_cidr_overlapping(target_cidr: str, cidrs: list[str]) -> bool:
    target = ipaddress.ip_network(target_cidr, strict=False)
    for item in cidrs:
        try:
            net = ipaddress.ip_network(item, strict=False)
        except ValueError:
            continue
        if net.version == target.version and target.overlaps(net):
            return True
    return False


def load_release_rule(lid: str, cache: dict[str, dict[str, Any] | None]) -> dict[str, Any] | None:
    if lid in cache:
        return cache[lid]
    path = RELEASE_JSON_DIR / f"{lid}.json"
    if not path.is_file():
        cache[lid] = None
        return None
    doc = json.loads(path.read_text(encoding="utf-8"))
    rules = doc.get("rules", []) if isinstance(doc, dict) else []
    rule = rules[0] if rules and isinstance(rules[0], dict) else {}
    cache[lid] = rule
    return rule


def check_custom_conflicts(errors: list[str]) -> None:
    dom_dir = CUSTOM_DIR / "domains"
    exc_dir = CUSTOM_DIR / "exclude"
    if not (dom_dir.is_dir() and exc_dir.is_dir()):
        return
    for dom_file in sorted(dom_dir.glob("*.lst")):
        lid = dom_file.stem
        exc_file = exc_dir / f"{lid}.lst"
        if not exc_file.is_file():
            continue
        dom_exact, dom_suffix = parse_plain_domains(dom_file.read_text(encoding="utf-8"))
        exc_suf, exc_exact, _exc_cidr, exc_no_suffix, _exc_kw = parse_exclude_file(exc_file)
        for d in sorted(dom_exact):
            if is_domain_matched(d, exc_exact, exc_suf):
                errors.append(f"[custom-conflict] {lid}: exact domain {d!r} conflicts with custom/exclude/{lid}.lst")
        for s in sorted(dom_suffix):
            if s in exc_no_suffix or is_domain_matched(s, exc_exact, exc_suf):
                errors.append(f"[custom-conflict] {lid}: suffix domain {s!r} conflicts with custom/exclude/{lid}.lst")


def check_custom_domains_not_dropped(
    cfg_by_id: dict[str, dict[str, Any]],
    rule_cache: dict[str, dict[str, Any] | None],
    errors: list[str],
) -> None:
    dom_dir = CUSTOM_DIR / "domains"
    if not dom_dir.is_dir():
        return
    for dom_file in sorted(dom_dir.glob("*.lst")):
        lid = dom_file.stem
        if lid not in cfg_by_id:
            errors.append(f"[custom-dropped] orphaned custom/domains/{lid}.lst not in sources.json")
            continue
        rule = load_release_rule(lid, rule_cache)
        if rule is None:
            errors.append(f"[custom-dropped] missing release/json/{lid}.json for custom/domains/{lid}.lst")
            continue
        rel_exact = set(rule.get("domain", []))
        rel_suffix = set(rule.get("domain_suffix", []))
        dom_exact, dom_suffix = parse_plain_domains(dom_file.read_text(encoding="utf-8"))
        for d in sorted(dom_exact | dom_suffix):
            if not is_domain_matched(d, rel_exact, rel_suffix):
                errors.append(
                    f"[custom-dropped] {lid}: domain {d!r} from custom/domains/{lid}.lst missing in release/json/{lid}.json"
                )


def check_regression_invariants(
    cfg_by_id: dict[str, dict[str, Any]],
    rule_cache: dict[str, dict[str, Any] | None],
    errors: list[str],
) -> None:
    def get_rule(lid: str) -> tuple[set[str], set[str], set[str], list[str]] | None:
        rule = load_release_rule(lid, rule_cache)
        if rule is None:
            errors.append(f"[invariant] missing release/json/{lid}.json")
            return None
        return (
            set(rule.get("domain", [])),
            set(rule.get("domain_suffix", [])),
            set(rule.get("domain_keyword", [])),
            list(rule.get("ip_cidr", [])),
        )

    def require_domains(lid: str, expected: tuple[str, ...]) -> None:
        data = get_rule(lid)
        if data is None:
            return
        exact_s, suf_s, _kw_s, _cidrs = data
        for dom in expected:
            if not is_domain_matched(dom, exact_s, suf_s):
                errors.append(f"[invariant] {lid}: expected domain {dom!r} not covered")

    def forbid_domains(lid: str, forbidden: tuple[str, ...]) -> None:
        data = get_rule(lid)
        if data is None:
            return
        exact_s, suf_s, _kw_s, _cidrs = data
        for dom in forbidden:
            if is_domain_matched(dom, exact_s, suf_s):
                errors.append(f"[invariant] {lid}: forbidden domain {dom!r} is matched")

    data = get_rule("twitch_ads")
    if data is not None:
        exact_s, suf_s, _, _ = data
        for dom in ("twitch.tv", "www.twitch.tv"):
            if dom not in exact_s:
                errors.append(f"[invariant] twitch_ads: expected exact domain {dom!r} in 'domain'")
            if dom in suf_s:
                errors.append(f"[invariant] twitch_ads: {dom!r} must not be in 'domain_suffix'")

    require_domains("youtube", ("lh3.googleusercontent.com",))
    require_domains("youtube_images", ("jnn-pa.googleapis.com",))
    require_domains("google_ai", ("antigravity.google", "antigravity-unleash.goog", "cloudcode-pa.googleapis.com"))
    require_domains("kimi", ("byteoversea.com", "volcengine.com"))

    forbid_domains("android_ads_block", ("byteoversea.com",))
    forbid_domains("telemetry_mobile_block", ("byteoversea.com",))

    for lid in ("discord", "discord_voice"):
        data = get_rule(lid)
        if data is not None:
            if not is_cidr_covered("35.217.0.0/16", data[3]):
                errors.append(f"[invariant] {lid}: expected CIDR 35.217.0.0/16 not covered")
            if is_cidr_overlapping("104.16.0.0/12", data[3]):
                errors.append(f"[invariant] {lid}: forbidden Cloudflare CIDR 104.16.0.0/12 is matched")
            if len(data[3]) < 700:
                errors.append(f"[invariant] {lid}: expected len(ip_cidr) >= 700 with live voice feed, got {len(data[3])}")

    data = get_rule("telegram")
    if data is not None:
        for cidr in ("149.154.160.0/20", "109.239.140.0/24"):
            if not is_cidr_covered(cidr, data[3]):
                errors.append(f"[invariant] telegram: expected CIDR {cidr} not covered")

    data = get_rule("vps_clouds")
    if data is not None:
        for cidr in ("76.76.21.0/24", "155.121.128.0/24", "155.248.28.0/22", "158.178.176.0/21"):
            if not is_cidr_covered(cidr, data[3]):
                errors.append(f"[invariant] vps_clouds: expected CIDR {cidr} not covered")
        if is_cidr_overlapping("78.208.0.0/13", data[3]):
            errors.append("[invariant] vps_clouds: forbidden Iliad Italia mobile block 78.208.0.0/13 is matched")

    data = get_rule("google_services")
    if data is not None:
        exact_s, suf_s, _, _ = data
        if "google.com" in suf_s:
            errors.append("[invariant] google_services: 'google.com' must not be in 'domain_suffix'")
        for dom in ("youtube.com", "gemini.google.com"):
            if is_domain_matched(dom, exact_s, suf_s):
                errors.append(f"[invariant] google_services: forbidden domain {dom!r} is matched")

    require_domains(
        "callofduty",
        (
            "demonware.net",
            "d2cyf1jgpkmugk.cloudfront.net",
            "cod-live-updates.activision.com",
            "fastdl.callofduty.com",
        ),
    )

    data = get_rule("et_spamhaus_block")
    if data is not None and is_cidr_overlapping("1.1.1.1/32", data[3]):
        errors.append("[invariant] et_spamhaus_block: forbidden IP 1.1.1.1/32 is matched")

    data = get_rule("fastly")
    if data is not None and len(data[3]) <= 500:
        errors.append(f"[invariant] fastly: expected len(ip_cidr) > 500, got {len(data[3])}")

    forbid_domains("shopping_global", ("amazonaws.com", "aws.com", "cloudfront.net", "primevideo.com"))
    forbid_domains("security_passwords", ("kaspersky.ru", "drweb.ru"))
    forbid_domains("cloud_gaming_remote", ("huggingface.co", "hf.co"))
    forbid_domains("ads_hagezi_pro", ("yandex.st",))
    forbid_domains("win_spy", ("wns.windows.com",))

    require_domains("push", ("push.apple.com", "wns.windows.com", "pushmessage.samsung.com"))
    require_domains("gitlab_notion", ("sentry.io",))
    require_domains("paas_db", ("mongodb.net",))
    require_domains("kick", ("live-video.net", "pusher.com"))

    require_domains("zoom_teams", ("teams.cloud.microsoft",))
    data = get_rule("zoom_teams")
    if data is not None and not is_cidr_covered("52.112.0.0/14", data[3]):
        errors.append("[invariant] zoom_teams: expected CIDR 52.112.0.0/14 not covered")

    forbid_domains("steam", ("steam.cdn.webra.ru",))

    require_domains("hodca", ("pki.goog",))
    forbid_domains("hodca", ("symcb.com", "atos.net"))

    forbid_domains("geoblock", ("googleapis.com", "play.googleapis.com", "google.com"))
    require_domains("geoblock", ("gemini.google.com",))
    require_domains("ai_all", ("statsigapi.net", "api.statsigcdn.com", "statsig.com"))
    require_domains(
        "cloud_phones_emulators",
        ("geelark.com", "vmos.com", "vmoscloud.com", "armcloud.net", "bluestacks.com", "ldcloud.net"),
    )
    require_domains(
        "antidetect_browsers",
        (
            "dolphin-anty.com",
            "dolphin-anty-api.com",
            "indigobrowser.com",
            "octobrowser.net",
            "adspower.com",
            "multilogin.com",
            "mlx.yt",
            "gologin.com",
            "browser.vision",
            "ls.app",
        ),
    )

    for lid in ("geoblock", "russia_inside"):
        data = get_rule(lid)
        if data is not None:
            kw_s = data[2]
            for kw in ("intel.", "dyson.", "deepl."):
                if kw in kw_s:
                    errors.append(f"[invariant] {lid}: forbidden domain_keyword {kw!r} present")

    for lid in REQUIRED_NEW_CATEGORIES:
        if lid not in cfg_by_id:
            errors.append(f"[invariant] required category {lid!r} missing from sources.json")
        rule = load_release_rule(lid, rule_cache)
        if rule is None:
            errors.append(f"[invariant] required category {lid!r} missing release/json/{lid}.json")
        elif not any(rule.get(k) for k in ("domain", "domain_suffix", "domain_keyword", "domain_regex", "ip_cidr")):
            errors.append(f"[invariant] required category {lid!r} has empty rules in release/json/{lid}.json")


def check_aggregate_coverage(
    cfg_by_id: dict[str, dict[str, Any]],
    rule_cache: dict[str, dict[str, Any] | None],
    errors: list[str],
) -> None:
    for agg_id in AGGREGATE_COVERAGE_LISTS:
        item_cfg = cfg_by_id.get(agg_id)
        if item_cfg is None:
            errors.append(f"[aggregate] {agg_id} missing from sources.json")
            continue
        inc_lists = [str(x).strip() for x in item_cfg.get("include_lists", []) if str(x).strip()]
        if not inc_lists:
            errors.append(f"[aggregate] {agg_id} has empty include_lists")
            continue

        agg_rule = load_release_rule(agg_id, rule_cache)
        if agg_rule is None:
            errors.append(f"[aggregate] missing release/json/{agg_id}.json")
            continue

        agg_exact = set(agg_rule.get("domain", []))
        agg_suffix = set(agg_rule.get("domain_suffix", []))
        agg_kw = set(agg_rule.get("domain_keyword", []))
        agg_rx = set(agg_rule.get("domain_regex", []))
        agg_cidrs = list(agg_rule.get("ip_cidr", []))
        agg_kind = str(item_cfg.get("kind", "domains"))

        exc_suf, exc_exact, exc_cidr, exc_no_suffix, exc_kw = parse_exclude_file(
            CUSTOM_DIR / "exclude" / f"{agg_id}.lst"
        )
        for dep in item_cfg.get("exclude_lists", []):
            dep_rule = load_release_rule(str(dep).strip(), rule_cache)
            if dep_rule:
                exc_exact.update(dep_rule.get("domain", []))
                exc_suf.update(dep_rule.get("domain_suffix", []))
                exc_cidr.update(dep_rule.get("ip_cidr", []))

        for child_id in inc_lists:
            if child_id not in cfg_by_id:
                errors.append(f"[aggregate] {agg_id}: include_lists target {child_id!r} not in sources.json")
                continue
            child_rule = load_release_rule(child_id, rule_cache)
            if child_rule is None:
                errors.append(f"[aggregate] {agg_id}: missing release/json/{child_id}.json")
                continue

            missing_domains: list[str] = []
            for d in child_rule.get("domain", []):
                if is_domain_matched(d, exc_exact, exc_suf):
                    continue
                if not is_domain_matched(d, agg_exact, agg_suffix):
                    missing_domains.append(d)
            for s in child_rule.get("domain_suffix", []):
                if s in exc_no_suffix or is_domain_matched(s, exc_exact, exc_suf):
                    continue
                if not is_domain_matched(s, agg_exact, agg_suffix):
                    missing_domains.append(s)
            if missing_domains:
                sample = ", ".join(missing_domains[:5])
                errors.append(
                    f"[aggregate] {agg_id} missing {len(missing_domains)} domain(s) from {child_id}: {sample}"
                )

            missing_kw = [kw for kw in child_rule.get("domain_keyword", []) if kw not in exc_kw and kw not in agg_kw]
            if missing_kw:
                errors.append(
                    f"[aggregate] {agg_id} missing {len(missing_kw)} keyword(s) from {child_id}: {', '.join(missing_kw[:5])}"
                )

            missing_rx = [rx for rx in child_rule.get("domain_regex", []) if rx not in agg_rx]
            if missing_rx:
                errors.append(f"[aggregate] {agg_id} missing {len(missing_rx)} regex(es) from {child_id}")

            if agg_kind in ("subnets", "mixed"):
                exc_cidr_list = list(exc_cidr)
                missing_cidrs = [
                    c
                    for c in child_rule.get("ip_cidr", [])
                    if not is_cidr_overlapping(c, exc_cidr_list) and not is_cidr_covered(c, agg_cidrs)
                ]
                if missing_cidrs:
                    errors.append(
                        f"[aggregate] {agg_id} missing {len(missing_cidrs)} CIDR(s) from {child_id}: {', '.join(missing_cidrs[:5])}"
                    )


def check_tdlt_roundtrip(errors: list[str]) -> None:
    base = compile_tsrs_v2(
        domains=["exact-keep.example", "exact-del.example"],
        suffixes=["suf-keep.example", "suf-del.example", "parent.example"],
        keywords=["kwkeep", "kwdel"],
        regexes=["^re-[0-9]+\\.example$"],
        ip_cidrs=["198.51.100.0/24", "2001:db9::/32"],
        total_rules=1,
    )
    target = compile_tsrs_v2(
        domains=["exact-keep.example", "exact-add.example"] + [f"pad-{i}.example" for i in range(40)],
        suffixes=["suf-keep.example", "suf-add.example", "parent.example"],
        keywords=["kwkeep", "kwadd"],
        regexes=["^re-[0-9]+\\.example$"],
        ip_cidrs=["198.51.100.0/25", "198.51.100.192/26", "203.0.113.0/24", "2001:db9::/33", "2001:dba::/32"],
        total_rules=1,
    )
    patch = build_tdlt_v1(base, target)
    if patch is None:
        errors.append("[tdlt] build_tdlt_v1 returned None for valid delta")
        return
    meta = decode_tdlt_v1(patch)
    if not meta["ops"]:
        errors.append("[tdlt] decoded patch has 0 operations")
    try:
        rebuilt = apply_tdlt_v1(base, patch)
    except Exception as exc:
        errors.append(f"[tdlt] apply_tdlt_v1 raised: {exc}")
        return
    if rebuilt != target:
        errors.append(f"[tdlt] rebuilt image bytes mismatch: got {len(rebuilt)} vs expected {len(target)}")


def check_release_deltas(errors: list[str]) -> None:
    tachyon_dir = ROOT_DIR / "release" / "tachyon"
    delta_files = sorted(tachyon_dir.glob("*.trs.delta"))
    if not delta_files:
        errors.append("[tdlt] expected non-empty release/tachyon/*.trs.delta set")
        return
    for dpath in delta_files:
        lid = dpath.name[: -len(".trs.delta")]
        tpath = tachyon_dir / f"{lid}.trs"
        if not tpath.is_file():
            errors.append(f"[tdlt] orphan delta without base .trs: {dpath.name}")
            continue
        tbytes = tpath.read_bytes()
        dbytes = dpath.read_bytes()
        try:
            meta = decode_tdlt_v1(dbytes)
        except Exception as exc:
            errors.append(f"[tdlt] {dpath.name} failed decode_tdlt_v1: {exc}")
            continue
        trs_sha = hashlib.sha256(tbytes).hexdigest()
        if meta["target_sha256"] != trs_sha:
            errors.append(f"[tdlt] {dpath.name} target_sha256 != {lid}.trs")
        if len(dbytes) >= len(tbytes):
            errors.append(f"[tdlt] {dpath.name} ({len(dbytes)} B) is not smaller than {lid}.trs ({len(tbytes)} B)")


def main() -> int:
    if not SOURCES_FILE.is_file():
        print(f"[invariants] ERROR: missing {SOURCES_FILE}", file=sys.stderr)
        return 1

    cfg = json.loads(SOURCES_FILE.read_text(encoding="utf-8"))
    cfg_by_id: dict[str, dict[str, Any]] = {str(item["id"]): item for item in cfg.get("lists", [])}
    rule_cache: dict[str, dict[str, Any] | None] = {}
    errors: list[str] = []

    check_custom_conflicts(errors)
    check_custom_domains_not_dropped(cfg_by_id, rule_cache, errors)
    check_regression_invariants(cfg_by_id, rule_cache, errors)
    check_aggregate_coverage(cfg_by_id, rule_cache, errors)
    check_tdlt_roundtrip(errors)
    check_release_deltas(errors)

    if errors:
        for err in errors[:80]:
            print(f"[invariants] FAIL: {err}", file=sys.stderr)
        if len(errors) > 80:
            print(f"[invariants] FAIL: ... and {len(errors) - 80} more error(s)", file=sys.stderr)
        print(f"[invariants] FAILED with {len(errors)} error(s).", file=sys.stderr)
        return 1

    print(f"[invariants] OK: all regression and coverage invariants passed ({len(cfg_by_id)} categories).")
    return 0


if __name__ == "__main__":
    sys.exit(main())
