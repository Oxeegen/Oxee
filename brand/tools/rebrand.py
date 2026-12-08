#!/usr/bin/env python3
"""Oxee brand layer: rewrite Conduit's user-visible branding to Oxee.

Two kinds of rewrite, both idempotent:

* Product name. Every whole-word "Conduit" that a user can see becomes
  "Oxee": text inside string literals in Dart, Swift and Kotlin (comments and
  identifiers are never touched), ARB translation values, iOS .strings and
  Info.plist values, Android resource text and labels, and the display names
  in the Xcode project. Tests get the same treatment so their assertions keep
  matching the strings they check.
* Identity. Bundle identifiers, the app group, the URL scheme, the Apple team
  and the links that point at the upstream project, from brand/brand.json.
* Agent name. Upstream's agent backend, "Hermes" or "Hermes Agent", is
  Oxeegen's own fork, "Oxee Hermes". Every translation (ARB values, every
  language), and a whole code literal whose renamed text is an English
  translation (the default connection and model name "Hermes Agent"; tests,
  so they keep matching what the widgets show). Other code literals keep the
  short name: English-only messages, protocol values, test data.

Run from the repository root after every upstream merge:

    python brand/tools/rebrand.py           # apply
    python brand/tools/rebrand.py --check   # list files that would change, exit 1

A merge conflict in a line this script owns resolves as "take upstream's side,
then run this script again".
"""

from __future__ import annotations

import argparse
import json
import re
import subprocess
import sys
from dataclasses import dataclass
from pathlib import Path
from typing import Callable

ROOT = Path(__file__).resolve().parents[2]
BRAND = json.loads((ROOT / "brand" / "brand.json").read_text(encoding="utf-8"))

NAME = BRAND["appName"]
UPSTREAM_NAME = BRAND["upstreamAppName"]
BUNDLE_ID = BRAND["bundleId"]
UPSTREAM_BUNDLE_ID = BRAND["upstreamBundleId"]
HERMES_NAME = BRAND["hermesName"]
UPSTREAM_HERMES_NAME = BRAND["upstreamHermesName"]

# Whole word only: "Conduit's" and "Conduit-Chat" match, "ConduitWidget",
# "askConduit" and "conduit_core" do not.
WORD = re.compile(r"(?<![A-Za-z0-9_$])" + UPSTREAM_NAME + r"(?![A-Za-z0-9_])")

# Never rewritten: vendored reference checkouts and generated output.
# conduit_protocol: the wire protocol between upstream's desktop app, its daemon
# and the phone (not shipped by Oxee); its tests compare against goldens.
EXCLUDED_PARTS = {"openwebui-src", "hermes-src", "third_party", "build", ".dart_tool", "Pods", ".git", "conduit_protocol"}
EXCLUDED_SUFFIXES = (".g.dart", ".freezed.dart", ".g.swift", ".mocks.dart")


def rename_word(text: str) -> str:
    return WORD.sub(NAME, text)


# "Hermes Agent" (and the titles "Agent Hermes" / "Agente Hermes") is the
# product's full name, so all of it becomes "Oxee Hermes"; any other
# whole-word "Hermes" gains the prefix. Never twice: "Oxee Hermes" is left.
_H = re.escape(UPSTREAM_HERMES_NAME)
HERMES_FULL = re.compile(r"(?<![A-Za-z0-9_$])(?:" + _H + r"[ -]Agent|Agente? " + _H + r")(?![A-Za-z0-9_])")
HERMES_WORD = re.compile(r"(?<![A-Za-z0-9_$])(?<!" + re.escape(NAME) + r" )" + _H + r"(?![A-Za-z0-9_])")


def rename_hermes(text: str) -> str:
    return HERMES_WORD.sub(HERMES_NAME, HERMES_FULL.sub(HERMES_NAME, text))


# ---------------------------------------------------------------------------
# String-literal scanner for Dart, Swift and Kotlin.
#
# Returns the character ranges that hold literal string text, excluding
# interpolated code (${...}, $name, \(...)), comments and code. Only those
# ranges are rewritten, so identifiers such as `ConduitHaptics` or a class
# named in an interpolation can never change.
# ---------------------------------------------------------------------------


def _is_ident(ch: str) -> bool:
    return ch.isalnum() or ch == "_"


class _Scanner:
    def __init__(self, src: str, lang: str):
        self.src = src
        self.lang = lang
        self.n = len(src)
        self.spans: list[tuple[int, int]] = []

    def run(self) -> list[tuple[int, int]]:
        self.code(0, None)
        return self.spans

    def skip_block_comment(self, i: int) -> int:
        depth = 0
        while i < self.n:
            if self.src.startswith("/*", i):
                depth += 1
                i += 2
            elif self.src.startswith("*/", i):
                depth -= 1
                i += 2
                if depth == 0:
                    return i
            else:
                i += 1
        return i

    def code(self, i: int, closer: str | None) -> int:
        """Scan code until `closer` (unmatched) or EOF; return index after it."""
        src, n = self.src, self.n
        opener = {"}": "{", ")": "("}.get(closer or "", "")
        depth = 0
        while i < n:
            c = src[i]
            if src.startswith("//", i):
                j = src.find("\n", i)
                i = n if j < 0 else j
                continue
            if src.startswith("/*", i):
                i = self.skip_block_comment(i)
                continue
            if closer and c == opener:
                depth += 1
            elif closer and c == closer:
                if depth == 0:
                    return i + 1
                depth -= 1
            start = self.string_start(i)
            if start is not None:
                i = self.string(*start)
                continue
            if self.lang == "kotlin" and c == "'":
                # Char literal: '"' must not open a string.
                j = i + 1
                if j < n and src[j] == "\\":
                    j += 2
                else:
                    j += 1
                while j < n and src[j] != "'" and src[j] != "\n":
                    j += 1
                i = j + 1
                continue
            i += 1
        return i

    def string_start(self, i: int):
        """(content_start, quote, raw, hashes) if a string literal opens at i."""
        src = self.src
        prev = src[i - 1] if i > 0 else ""
        if self.lang == "dart":
            raw = False
            j = i
            if src[i] == "r" and not _is_ident(prev) and i + 1 < self.n and src[i + 1] in "'\"":
                raw = True
                j = i + 1
            elif src[i] not in "'\"":
                return None
            for q in ("'''", '"""', "'", '"'):
                if src.startswith(q, j):
                    return (j + len(q), q, raw, 0)
            return None
        if self.lang == "swift":
            j = i
            hashes = 0
            while j < self.n and src[j] == "#":
                hashes += 1
                j += 1
            if hashes and _is_ident(prev):
                return None
            for q in ('"""', '"'):
                if src.startswith(q, j):
                    return (j + len(q), q, hashes > 0, hashes)
            return None
        # kotlin
        for q in ('"""', '"'):
            if src.startswith(q, i):
                return (i + len(q), q, q == '"""', 0)
        return None

    def string(self, i: int, quote: str, raw: bool, hashes: int) -> int:
        src, n = self.src, self.n
        close = quote + "#" * hashes
        seg = i
        while i < n:
            if src.startswith(close, i):
                self.spans.append((seg, i))
                return i + len(close)
            c = src[i]
            if len(quote) == 1 and c == "\n":
                self.spans.append((seg, i))
                return i
            # Kotlin raw strings still interpolate; Dart and Swift raw strings do not.
            interpolates = not raw or self.lang == "kotlin"
            if c == "\\" and not raw:
                if self.lang == "swift" and src.startswith("\\(", i):
                    self.spans.append((seg, i))
                    i = self.code(i + 2, ")")
                    seg = i
                    continue
                i += 2
                continue
            if c == "$" and interpolates and self.lang in ("dart", "kotlin"):
                if src.startswith("${", i):
                    self.spans.append((seg, i))
                    i = self.code(i + 2, "}")
                    seg = i
                    continue
                if i + 1 < n and (src[i + 1].isalpha() or src[i + 1] == "_"):
                    self.spans.append((seg, i))
                    i += 1
                    while i < n and _is_ident(src[i]):
                        i += 1
                    seg = i
                    continue
            i += 1
        self.spans.append((seg, n))
        return n


def rewrite_string_literals(src: str, lang: str, rename: Callable[[str], str] = rename_word) -> str:
    spans = _Scanner(src, lang).run()
    out = []
    last = 0
    for start, end in sorted(spans):
        if start < last:
            continue
        out.append(src[last:start])
        out.append(rename(src[start:end]))
        last = end
    out.append(src[last:])
    return "".join(out)


# ---------------------------------------------------------------------------
# Resource formats
# ---------------------------------------------------------------------------

ARB_ENTRY = re.compile(r'^(  "([^"@][^"]*)": ")(.*)("\s*,?\s*)$')


def rewrite_arb(src: str) -> str:
    """Top-level translation values only; keys and @metadata stay upstream's."""
    lines = src.split("\n")
    for idx, line in enumerate(lines):
        m = ARB_ENTRY.match(line)
        if m:
            lines[idx] = m.group(1) + rename_hermes(rename_word(m.group(3))) + m.group(4)
    return "\n".join(lines)


def _english_translations() -> frozenset[str]:
    """The English ARB's values as Oxee ships them (rewritten in memory, so
    the answer does not depend on the order files are processed in)."""
    src = (ROOT / "lib/l10n/app_en.arb").read_text(encoding="utf-8").replace("\r\n", "\n")
    values = set()
    for line in rewrite_arb(src).split("\n"):
        m = ARB_ENTRY.match(line)
        if m:
            values.add(json.loads('"' + m.group(3) + '"'))
    return frozenset(values)


_EN_VALUES: frozenset[str] | None = None


def rename_hermes_literal(text: str) -> str:
    """A whole code literal naming Hermes, renamed when the renamed text is
    one of the English translations; any other literal is left as written
    (messages built in code, protocol values, test data). A bare "Hermes" is
    data too (a model or chat name), save in HERMES_TAB_TESTS."""
    global _EN_VALUES
    if _EN_VALUES is None:
        _EN_VALUES = _english_translations()
    if text == UPSTREAM_HERMES_NAME:
        return text
    renamed = rename_hermes(text)
    if renamed != text and renamed in _EN_VALUES:
        return renamed
    return text


def rewrite_dart_literals(src: str) -> str:
    src = rewrite_string_literals(src, "dart")
    return rewrite_string_literals(src, "dart", rename_hermes_literal)


# Tests where a bare "Hermes" is the agent's sidebar tab, labelled by the
# translation "sidebarHermesTab".
HERMES_TAB_TESTS = {
    "test/features/navigation/widgets/sidebar_page_test.dart",
    "test/features/navigation/widgets/sidebar_page_test_support.dart",
    "test/features/navigation/widgets/sliding_sidebar_test.dart",
}


def apply_hermes_tab_tests(rel: str, text: str) -> str:
    if rel not in HERMES_TAB_TESTS:
        return text
    return rewrite_string_literals(text, "dart", lambda s: HERMES_NAME if s == UPSTREAM_HERMES_NAME else s)


_HERMES_PHRASES: list[str] | None = None


def rename_hermes_messages(text: str) -> str:
    """A test literal that quotes a translation inside a longer message
    ("Delivery: Save in Hermes, Bot Chat: ..."): renamed when every Hermes in
    it then sits inside an English translation longer than the name itself.
    Model and chat names stay as written."""
    global _HERMES_PHRASES, _EN_VALUES
    renamed = rename_hermes(text)
    if renamed == text:
        return text
    if _HERMES_PHRASES is None:
        if _EN_VALUES is None:
            _EN_VALUES = _english_translations()
        _HERMES_PHRASES = [v for v in _EN_VALUES if HERMES_NAME in v and v != HERMES_NAME and "{" not in v]
    covered = [False] * len(renamed)
    for phrase in _HERMES_PHRASES:
        start = renamed.find(phrase)
        while start >= 0:
            covered[start:start + len(phrase)] = [True] * len(phrase)
            start = renamed.find(phrase, start + 1)
    for m in re.finditer(re.escape(HERMES_NAME), renamed):
        if not covered[m.start()]:
            return text
    return renamed


TEST_DIRS = re.compile(r"^(?:test/|integration_test/|packages/[^/]+/test/)")


def apply_hermes_test_messages(rel: str, text: str) -> str:
    if not (TEST_DIRS.match(rel) and rel.endswith(".dart")):
        return text
    return rewrite_string_literals(text, "dart", rename_hermes_messages)


def rewrite_dot_strings(src: str) -> str:
    """Keys too: they are the English source text of the Swift literals."""
    out = []
    for line in src.split("\n"):
        stripped = line.lstrip()
        out.append(line if stripped.startswith(("//", "/*", "*")) else rename_word(line))
    return "\n".join(out)


PLIST_STRING = re.compile(r"(<string>)(.*?)(</string>)", re.S)


def rewrite_plist(src: str) -> str:
    return PLIST_STRING.sub(lambda m: m.group(1) + rename_word(m.group(2)) + m.group(3), src)


XML_COMMENT = re.compile(r"<!--.*?-->", re.S)
XML_TEXT = re.compile(r">([^<]+)<")
XML_ATTR = re.compile(r'(android:(?:label|text|description|contentDescription|title|summary|hint)=")([^"]*)(")')


def rewrite_android_xml(src: str) -> str:
    parts = []
    last = 0
    for m in XML_COMMENT.finditer(src):
        parts.append(_rewrite_xml_segment(src[last:m.start()]))
        parts.append(m.group(0))
        last = m.end()
    parts.append(_rewrite_xml_segment(src[last:]))
    return "".join(parts)


def _rewrite_xml_segment(seg: str) -> str:
    seg = XML_TEXT.sub(lambda m: ">" + rename_word(m.group(1)) + "<", seg)
    return XML_ATTR.sub(lambda m: m.group(1) + rename_word(m.group(2)) + m.group(3), seg)


def rewrite_pbxproj(src: str) -> str:
    team = BRAND["appleTeamId"].strip()

    def display_name(m: re.Match) -> str:
        value = m.group(2).strip('"')
        value = {"ConduitWidget": NAME + " Widget", "ShareExtension": NAME}.get(value, rename_word(value))
        quoted = value if re.fullmatch(r"[A-Za-z0-9_.]+", value) else '"' + value + '"'
        return m.group(1) + quoted + ";"

    src = re.sub(r"(INFOPLIST_KEY_CFBundleDisplayName = )([^;]+);", display_name, src)
    src = re.sub(
        r"(PRODUCT_BUNDLE_IDENTIFIER = )" + re.escape(UPSTREAM_BUNDLE_ID) + r"([^;]*);",
        lambda m: m.group(1) + BUNDLE_ID + m.group(2) + ";",
        src,
    )
    src = re.sub(r"(APP_GROUP_ID = )group\.app\.cogwheel\.conduit\.[a-z0-9]+\.debug;", r"\g<1>" + BRAND["debugAppGroupId"] + ";", src)
    src = re.sub(r"(APP_GROUP_ID = )group\.app\.cogwheel\.conduit;", r"\g<1>" + BRAND["appGroupId"] + ";", src)
    src = re.sub(r'(APP_URL_SCHEME = )"conduit-debug";', r'\g<1>"' + BRAND["urlScheme"] + '-debug";', src)
    src = re.sub(r"(APP_URL_SCHEME = )conduit;", r"\g<1>" + BRAND["urlScheme"] + ";", src)
    # Upstream's team, or ours once brand.json names it. Empty means "pass
    # DEVELOPMENT_TEAM on the xcodebuild command line", which CI does.
    src = re.sub(r"(DEVELOPMENT_TEAM = )[^;]*;", lambda m: m.group(1) + (team or '""') + ";", src)
    return src


# ---------------------------------------------------------------------------
# Identity: exact replacements in named files. Each (old, new) pair must be
# found or already applied, so a moved upstream line fails loudly instead of
# silently shipping Conduit's identity.
# ---------------------------------------------------------------------------

IDENTITY: dict[str, list[tuple[str, str]]] = {
    "android/app/build.gradle.kts": [
        ('applicationId = "' + UPSTREAM_BUNDLE_ID + '"', 'applicationId = "' + BUNDLE_ID + '"'),
    ],
    "ios/Runner/Info.plist": [
        ("<string>" + UPSTREAM_BUNDLE_ID + ".share</string>", "<string>" + BUNDLE_ID + ".share</string>"),
        ("<string>" + UPSTREAM_BUNDLE_ID + ".widget</string>", "<string>" + BUNDLE_ID + ".widget</string>"),
    ],
    "ios/ConduitWidget/ConduitWidget.swift": [
        ('return "conduit"', 'return "' + BRAND["urlScheme"] + '"'),
    ],
    "android/app/src/main/kotlin/app/cogwheel/conduit/ConduitWidgetProvider.kt": [
        ('Uri.parse("conduit://', 'Uri.parse("' + BRAND["urlScheme"] + "://"),
    ],
    "lib/platform/home_widget_service.dart": [
        ("'group.app.cogwheel.conduit'", "'" + BRAND["appGroupId"] + "'"),
        ("'group.app.cogwheel.conduit.x2662v5dt2.debug'", "'" + BRAND["debugAppGroupId"] + "'"),
    ],
    # Wikipedia's API asks clients to name a contact in the User-Agent.
    "packages/conduit_ddgs/lib/src/engines/wikipedia.dart": [
        ("(https://github.com/cogwheel0/conduit) conduit_ddgs", "(" + BRAND["repoUrl"] + ") conduit_ddgs"),
    ],
    # About's source-repository row, and the desktop daemon's test of it.
    "packages/conduit_core/lib/features/support/support_links.dart": [
        ("const conduitRepositoryUrl = 'https://github.com/cogwheel0/conduit';",
         "const conduitRepositoryUrl = '" + BRAND["repoUrl"] + "';"),
    ],
    "apps/daemon/test/settings_parity_rpc_test.dart": [
        ("expect(about.repositoryUrl, 'https://github.com/cogwheel0/conduit');",
         "expect(about.repositoryUrl, '" + BRAND["repoUrl"] + "');"),
    ],
    # The refusal's core copy, split over two literals (so the Hermes rule
    # does not see a whole translation), must read like the renamed ARB
    # string hermesFilesOnlyForHermesModels: a folder test compares them.
    "packages/conduit_core/lib/features/hermes/models/hermes_files_rule.dart": [
        ("'Files added for Hermes go only to Hermes. Choose a Hermes model, or '",
         "'Files added for " + HERMES_NAME + " go only to " + HERMES_NAME + ". Choose an " + HERMES_NAME + " model, or '"),
    ],
    # MediaService.userAgent is renamed with the other literals.
    "apps/daemon/test/media_service_test.dart": [
        ("expect(headers.value(HttpHeaders.userAgentHeader), 'Conduit');",
         "expect(headers.value(HttpHeaders.userAgentHeader), '" + NAME + "');"),
    ],
    "lib/features/release_notes/data/release_links.dart": [
        ("'https://play.google.com/store/apps/details?id=" + UPSTREAM_BUNDLE_ID + "'", "'" + BRAND["playStoreUrl"] + "'"),
        ("'https://apps.apple.com/us/app/conduit-open-webui-client/id6749840287?action=write-review'", "'" + BRAND["appStoreReviewUrl"] + "'"),
    ],
    # Apple grants these two only on request, to the team that asked. Until
    # Oxeegen holds them the app must not claim them: signing fails, and the
    # PCC bridge traps on its first request if the flag says it may call.
    "ios/Runner/Runner.entitlements": [
        ("\t<key>com.apple.developer.private-cloud-compute</key>\n\t<true/>\n", ""),
        ("\t<key>com.apple.developer.carplay-voice-based-conversation</key>\n\t<true/>\n", ""),
        ("\t<key>aps-environment</key>\n\t<string>$(APS_ENVIRONMENT)</string>\n", ""),
    ],
    # Push needs a relay to Apple; Oxeegen runs none yet (Settings leaves
    # push out, lib/brand/oxee_brand.dart). So the app claims no push
    # (aps-environment, above) and the notification extension no App Group:
    # signing needs no extra capability on the Apple account.
    "ios/NotificationService/NotificationService.entitlements": [
        ("\t<key>com.apple.security.application-groups</key>\n\t<array>\n\t\t<string>$(APP_GROUP_ID)</string>\n\t</array>\n", ""),
    ],
    "ios/Flutter/PccSdk.xcconfig": [
        ("CONDUIT_PCC_ENTITLEMENT_FLAG = CONDUIT_PCC_ENTITLEMENT\n", "CONDUIT_PCC_ENTITLEMENT_FLAG =\n"),
    ],
    # Browser sign-in's redirect scheme stays upstream's "conduit" (it is what
    # an Open WebUI admin registers); the test checks it matches whatever its
    # case, so its "Conduit" is data, not the product name.
    "android/app/src/test/kotlin/app/cogwheel/conduit/BrowserAuthFlowStateTest.kt": [
        ('BrowserAuthRedirect.of("' + NAME + '", "OAuth", "/callback")',
         'BrowserAuthRedirect.of("' + UPSTREAM_NAME + '", "OAuth", "/callback")'),
    ],
}


def apply_identity(rel: str, src: str) -> str:
    for old, new in IDENTITY.get(rel, []):
        if old in src:
            src = src.replace(old, new)
        elif new and new not in src:
            raise SystemExit(f"rebrand: {rel}: expected upstream text not found: {old!r}")
        # A removal (new == "") whose text is gone is already applied.
    return src


# ---------------------------------------------------------------------------
# File selection
# ---------------------------------------------------------------------------


@dataclass
class Rule:
    globs: tuple[str, ...]
    rewrite: Callable[[str], str]


RULES = [
    Rule(("lib/**/*.dart", "packages/*/lib/**/*.dart", "test/**/*.dart", "packages/*/test/**/*.dart", "integration_test/**/*.dart"),
         rewrite_dart_literals),
    Rule(("ios/Runner/**/*.swift", "ios/ShareExtension/**/*.swift", "ios/ConduitWidget/**/*.swift", "ios/RunnerTests/**/*.swift"),
         lambda s: rewrite_string_literals(s, "swift")),
    Rule(("android/app/src/**/*.kt",), lambda s: rewrite_string_literals(s, "kotlin")),
    Rule(("lib/l10n/*.arb",), rewrite_arb),
    Rule(("ios/Runner/*.lproj/*.strings", "ios/ShareExtension/*.lproj/*.strings", "ios/ConduitWidget/*.lproj/*.strings"),
         rewrite_dot_strings),
    Rule(("ios/Runner/Info.plist", "ios/ShareExtension/Info.plist", "ios/ConduitWidget/Info.plist"), rewrite_plist),
    Rule(("android/app/src/**/res/**/*.xml", "android/app/src/**/AndroidManifest.xml"), rewrite_android_xml),
    Rule(("ios/Runner.xcodeproj/project.pbxproj",), rewrite_pbxproj),
    # Developer guide for Open WebUI function authors: the product name in
    # its prose follows the app's messages. The protocol value the app sends,
    # "client": "conduit", is lowercase and stays.
    Rule(("docs/open-webui-functions.md",), rename_word),
    # The User-Agents pinned for LibreChat end with the app's product token.
    Rule(("packages/conduit_core/test/features/librechat/fixtures/user_agents.txt",), rename_word),
]


def source_files() -> set[str] | None:
    """Files git tracks, plus new ones it does not ignore. Generated output
    (gen-l10n's app_localizations_*.dart, build_runner's *.g.dart, ...) is
    git-ignored, so it is never rewritten or reported. None outside git."""
    try:
        listed = subprocess.run(["git", "ls-files", "--cached", "--others", "--exclude-standard"],
                                cwd=ROOT, capture_output=True, text=True, check=True).stdout
    except (OSError, subprocess.CalledProcessError):
        return None
    return set(listed.splitlines())


def selected_files() -> dict[Path, list[Callable[[str], str]]]:
    files: dict[Path, list[Callable[[str], str]]] = {}
    in_git = source_files()
    for rule in RULES:
        for pattern in rule.globs:
            for path in ROOT.glob(pattern):
                rel_parts = path.relative_to(ROOT).parts
                if not path.is_file() or EXCLUDED_PARTS.intersection(rel_parts):
                    continue
                if path.name.endswith(EXCLUDED_SUFFIXES):
                    continue
                if in_git is not None and path.relative_to(ROOT).as_posix() not in in_git:
                    continue
                files.setdefault(path, [])
                if rule.rewrite not in files[path]:
                    files[path].append(rule.rewrite)
    for rel in IDENTITY:
        files.setdefault(ROOT / rel, [])
    return files


# Grammar the plain rename gets wrong. Korean particles follow the sound the
# name ends on: "Oxee" ends on a vowel, so 을/이/은 become 를/가/는. Czech and
# Slovak decline "Conduit" (o Conduitu, o Conduite); "Oxee" is indeclinable.
LOCALE_FIXES: list[tuple[re.Pattern, list[tuple[str, str]]]] = [
    (re.compile(r"(app_ko\.arb|/ko\.lproj/)"), [(NAME + "을", NAME + "를"), (NAME + "이 ", NAME + "가 "), (NAME + "은", NAME + "는")]),
    (re.compile(r"(app_(cs|sk)\.arb|/(cs|sk)\.lproj/)"), [(UPSTREAM_NAME + "u", NAME), (UPSTREAM_NAME + "e", NAME)]),
]


def apply_locale_fixes(rel: str, text: str) -> str:
    for pattern, pairs in LOCALE_FIXES:
        if pattern.search(rel):
            for old, new in pairs:
                # Values only for ARB: never touch keys such as "aboutConduit".
                if rel.endswith(".arb"):
                    text = re.sub(r'(?m)^(  "[^"@][^"]*": ")(.*)$', lambda m: m.group(1) + _whole(m.group(2), old, new), text)
                else:
                    text = _whole(text, old, new)
    return text


# English article: "Conduit" took "a", "Oxee" takes "an". Only English text:
# code literals (English source strings), the English ARB and en.lproj, and
# the keys of every .strings file (they are the English source text, and must
# keep matching the Swift literals). Values in other languages stay: Spanish
# and Italian "a Oxee" means "to Oxee".
ARTICLE = re.compile(r"(?<![A-Za-z0-9_])([Aa]) " + NAME + r"(?![A-Za-z0-9_])")
STRINGS_LINE = re.compile(r'^(\s*"(?:[^"\\]|\\.)*")(\s*=.*)$', re.M)


def fix_english_articles(rel: str, text: str) -> str:
    def article(t: str) -> str:
        return ARTICLE.sub(lambda m: m.group(1) + "n " + NAME, t)

    if rel.endswith((".dart", ".swift", ".kt")) or rel == "lib/l10n/app_en.arb" or "/en.lproj/" in rel:
        return article(text)
    if rel.endswith(".strings"):
        return STRINGS_LINE.sub(lambda m: article(m.group(1)) + m.group(2), text)
    return text


def _whole(text: str, old: str, new: str) -> str:
    return re.sub(r"(?<![A-Za-z0-9_])" + re.escape(old) + r"(?![A-Za-z0-9_])", new, text)


def transform(path: Path, rewrites: list[Callable[[str], str]]) -> tuple[str, str]:
    raw = path.read_bytes()
    original = raw.decode("utf-8")
    # Keep the file's own line endings: Windows checkouts are CRLF.
    crlf = "\r\n" in original
    text = original.replace("\r\n", "\n") if crlf else original
    for rewrite in rewrites:
        text = rewrite(text)
    rel = path.relative_to(ROOT).as_posix()
    text = apply_locale_fixes(rel, text)
    text = apply_hermes_tab_tests(rel, text)
    text = apply_hermes_test_messages(rel, text)
    text = fix_english_articles(rel, text)
    text = apply_identity(rel, text)
    if crlf:
        text = text.replace("\n", "\r\n")
    return original, text


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("--check", action="store_true", help="report files that would change and exit 1")
    args = parser.parse_args()

    changed = []
    for path, rewrites in sorted(selected_files().items()):
        if not path.exists():
            raise SystemExit(f"rebrand: missing file {path.relative_to(ROOT)}")
        original, updated = transform(path, rewrites)
        if updated != original:
            changed.append(path.relative_to(ROOT).as_posix())
            if not args.check:
                path.write_bytes(updated.encode("utf-8"))

    for rel in changed:
        print(("would change: " if args.check else "rebranded: ") + rel)
    if args.check and changed:
        print(f"\n{len(changed)} file(s) still carry upstream branding. Run: python brand/tools/rebrand.py")
        return 1
    if not changed:
        print("rebrand: nothing to do")
    return 0


if __name__ == "__main__":
    sys.exit(main())
